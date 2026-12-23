"""Unit tests for backend/control: the safety kernel and the AWA filter."""

from __future__ import annotations

import copy
import json
import math

import numpy as np
import pytest
from control import (
    AwaFilter,
    AwaSettings,
    CosineEnvelope,
    FaultFlag,
    KernelSettings,
    KernelStateError,
    MotionLimiter,
    SafetyKernel,
    Stage,
    StopReason,
    SystemState,
    absorption_stages,
)
from control.awa_filter import peak_gain
from physics import SeaState, WaveSynthesizer, basin_from_config
from physics.basin import DEFAULT_CONFIG_PATH

CONFIG = json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
DT = 0.001
SETTINGS = KernelSettings(cycle_s=DT, ramp_up_s=3.0, ramp_down_s=3.0)


def make_config(count=16, closed=False, overrides=None):
    config = copy.deepcopy(CONFIG)
    config["paddle_count"] = count
    config["paddles"] = config["paddles"][:count]
    config["paddles"][-1]["right_neighbor_id"] = None
    if closed:
        radius = 1.0
        for i, paddle in enumerate(config["paddles"]):
            a = 2 * math.pi * i / count
            paddle["x_m"], paddle["y_m"] = radius * math.cos(a), radius * math.sin(a)
        config["paddles"][-1]["right_neighbor_id"] = 1
    for index, values in (overrides or {}).items():
        config["paddles"][index]["overrides"] = values
    return config


def make_basin(**kwargs):
    return basin_from_config(make_config(**kwargs))


@pytest.fixture
def basin():
    return make_basin()


@pytest.fixture
def kernel(basin):
    return SafetyKernel(basin, SETTINGS)


def snake(basin, amplitude_deg=10.0, omega=2.5, phase_step=0.2):
    """A travelling sine wave; returns target(t) in rad."""
    phase = phase_step * np.arange(basin.paddle_count)
    amplitude = math.radians(amplitude_deg)
    return lambda t: amplitude * np.sin(omega * t - phase)


class Run:
    """Steps a kernel along a target and records every output."""

    def __init__(self, kernel, target):
        self.kernel, self.target = kernel, target
        self.tick = 0
        self.outputs = []

    def step(self, **kwargs):
        self.tick += 1
        self.outputs.append(self.kernel.step(self.target(self.tick * DT), **kwargs))
        return self.outputs[-1]

    def steps(self, count, **kwargs):
        for _ in range(count):
            self.step(**kwargs)
        return self.outputs[-1]

    def until(self, state, limit_s=20.0, **kwargs):
        for _ in range(round(limit_s / DT)):
            if self.step(**kwargs).state is state:
                return self.outputs[-1]
        raise AssertionError(f"never reached {state.name}")

    def start(self):
        self.kernel.arm()
        self.kernel.start()
        return self.until(SystemState.RUNNING)

    @property
    def angles(self):
        return np.array([o.angle for o in self.outputs])


def assert_within_limits(basin, angles):
    """Check all four limits from the commanded angles alone, starting at rest."""
    left, right = basin.neighbor_pairs.T
    padded = np.vstack([np.zeros((2, basin.paddle_count)), angles])
    velocity = np.diff(padded, axis=0) / DT
    acceleration = np.diff(velocity, axis=0) / DT
    assert np.all(np.abs(angles) <= basin.max_angle * (1 + 1e-9))
    assert np.all(np.abs(velocity) <= basin.max_velocity * (1 + 1e-6))
    assert np.all(np.abs(acceleration) <= basin.max_acceleration * (1 + 1e-5))
    difference = np.abs(angles[:, left] - angles[:, right])
    assert np.all(difference <= basin.max_neighbor_difference * (1 + 1e-9))


def fault_on(count, index, flag=FaultFlag.DRIVE_FAULT):
    faults = np.zeros(count, dtype=np.uint32)
    faults[index] = flag
    return faults


# --- Settings and envelope -------------------------------------------------


def test_settings_and_limits_come_from_the_config_file():
    kernel = SafetyKernel.from_config()
    assert kernel.settings == KernelSettings(0.001, 5.0, 3.0)
    assert kernel.basin.paddle_count == 256
    assert np.rad2deg(kernel.basin.max_angle[0]) == pytest.approx(15.0)


@pytest.mark.parametrize("seconds", [0.0, 2.9, 15.1, math.nan])
def test_ramp_time_outside_3_to_15_s_is_rejected(kernel, seconds):
    with pytest.raises(ValueError):
        KernelSettings(DT, seconds, 3.0)
    with pytest.raises(ValueError):
        KernelSettings(DT, 3.0, seconds)
    kernel.arm()
    with pytest.raises(ValueError):
        kernel.start(ramp_s=seconds)
    assert kernel.state is SystemState.ARMED


@pytest.mark.parametrize("seconds", [3.0, 7.5, 15.0])
def test_envelope_is_a_raised_cosine_of_the_requested_length(seconds):
    envelope = CosineEnvelope(DT)
    envelope.rise(seconds)
    n = round(seconds / DT)
    values = np.array([envelope.step() for _ in range(n + 1)])
    t = np.minimum(np.arange(1, n + 2) * DT, seconds)
    np.testing.assert_allclose(values, 0.5 * (1 - np.cos(np.pi * t / seconds)), atol=1e-9)
    assert envelope.at_one
    envelope.fall(seconds)
    falling = np.array([envelope.step() for _ in range(n + 1)])
    np.testing.assert_allclose(falling, 1 - values, atol=1e-9)
    assert envelope.at_zero


def test_envelope_reversal_has_no_corner():
    envelope = CosineEnvelope(DT)
    envelope.rise(3.0)
    values = [envelope.step() for _ in range(1500)]
    envelope.fall(3.0)
    while not envelope.at_zero:
        values.append(envelope.step())
    # A corner would show as a second difference near rate / dt, about 1000 per s^2.
    assert np.max(np.abs(np.diff(values, 2))) / DT**2 < 5.0


# --- Normal operation ------------------------------------------------------


def test_soft_start_run_and_soft_stop(basin, kernel):
    target = snake(basin)
    run = Run(kernel, target)
    run.start()
    assert run.tick * DT == pytest.approx(3.0, abs=2 * DT)
    run.steps(2000)
    np.testing.assert_allclose(run.outputs[-1].angle, target(run.tick * DT), atol=1e-12)
    kernel.stop()
    begun = run.tick
    out = run.until(SystemState.ARMED)
    assert (run.tick - begun) * DT == pytest.approx(3.0, abs=2 * DT)
    assert out.reason is StopReason.OPERATOR
    assert not out.angle.any() and not out.velocity.any()
    assert_within_limits(basin, run.angles)


def test_ramp_time_can_be_set_per_command(basin, kernel):
    run = Run(kernel, snake(basin))
    kernel.arm()
    kernel.start(ramp_s=6.0)
    run.until(SystemState.RUNNING)
    assert run.tick * DT == pytest.approx(6.0, abs=2 * DT)


def test_soft_stop_during_ramp_up(basin, kernel):
    run = Run(kernel, snake(basin, 14.0, phase_step=0.1))
    kernel.arm()
    kernel.start()
    run.steps(1500)
    kernel.stop()
    run.until(SystemState.ARMED)
    assert_within_limits(basin, run.angles)


def test_no_motion_before_start(basin, kernel):
    run = Run(kernel, lambda t: np.full(basin.paddle_count, 0.1))
    run.steps(10)
    kernel.arm()
    run.steps(10)
    assert not run.angles.any()


def test_commands_are_refused_in_the_wrong_state(kernel):
    for command in (kernel.start, kernel.stop, kernel.disarm, kernel.reset):
        with pytest.raises(KernelStateError):
            command()
    kernel.arm()
    with pytest.raises(KernelStateError):
        kernel.arm()
    kernel.disarm()
    assert kernel.state is SystemState.IDLE


# --- Paddle fault ----------------------------------------------------------


@pytest.mark.parametrize("extra_ticks", [0, 310, 628, 940, 1257, 1885])
def test_mid_wave_single_paddle_fault_stops_all_paddles_together(basin, kernel, extra_ticks):
    run = Run(kernel, snake(basin, 12.0))
    run.start()
    run.steps(500 + extra_ticks)
    before = run.outputs[-1]
    assert np.max(np.abs(before.angle)) > math.radians(5)

    # One faulty paddle, for one cycle only: the stop must latch.
    out = run.step(faults=fault_on(basin.paddle_count, 7))
    assert out.state is SystemState.RAMP_DOWN
    assert out.reason is StopReason.PADDLE_FAULT
    begun = run.tick
    out = run.until(SystemState.FAULT)
    assert (run.tick - begun) * DT < 5.0
    assert not out.angle.any() and not out.velocity.any()
    assert np.flatnonzero(out.fault_flags).tolist() == [7]
    assert_within_limits(basin, run.angles)

    # It stays stopped, although the target keeps moving.
    run.steps(500)
    assert not run.angles[-500:].any()
    assert run.outputs[-1].state is SystemState.FAULT


@pytest.mark.parametrize("index", [0, 15])
def test_fault_on_an_end_paddle(basin, kernel, index):
    run = Run(kernel, snake(basin))
    run.start()
    run.step(faults=fault_on(basin.paddle_count, index))
    run.until(SystemState.FAULT)
    assert_within_limits(basin, run.angles)


def test_all_paddles_share_one_stopping_motion(basin, kernel):
    """Paddles with the same angle and velocity stay identical; the faulty one is not special."""
    run = Run(kernel, snake(basin, phase_step=0.0))
    run.start()
    run.steps(300)
    run.step(faults=fault_on(basin.paddle_count, 3))
    run.until(SystemState.FAULT)
    assert np.max(np.ptp(run.angles, axis=1)) < 1e-12


def test_fault_during_a_soft_stop_latches(basin, kernel):
    run = Run(kernel, snake(basin))
    run.start()
    kernel.stop()
    run.steps(500)
    run.step(faults=fault_on(basin.paddle_count, 2))
    run.until(SystemState.FAULT)
    assert_within_limits(basin, run.angles)


@pytest.mark.parametrize("flag", [FaultFlag.DRIVE_WARNING, FaultFlag.FORCE_SENSOR_FAULT])
def test_warnings_do_not_stop_the_basin(basin, kernel, flag):
    run = Run(kernel, snake(basin))
    run.start()
    out = run.step(faults=fault_on(basin.paddle_count, 4, flag))
    assert out.state is SystemState.RUNNING
    assert out.fault_flags[4] == flag


@pytest.mark.parametrize("bad", ["missing", "nan", "shape"])
def test_bad_target_stops_without_using_it(basin, kernel, bad):
    run = Run(kernel, snake(basin))
    run.start()
    values = {"missing": None, "nan": np.full(16, np.nan), "shape": np.zeros(3)}
    run.target = lambda t: values[bad]
    assert run.step().reason is StopReason.TARGET_INVALID
    run.until(SystemState.FAULT)
    assert_within_limits(basin, run.angles)


def test_stop_from_real_sea_states_close_to_the_limits():
    """Accepted JONSWAP motion at 99% of the limits, faulted at many moments."""
    basin = make_basin(count=48)
    synth = WaveSynthesizer(basin)
    sea = SeaState("jonswap", 60.0, hs_m=0.45, tp_s=2.5, direction_deg=25.0, spreading_s=4, seed=3)
    result = synth.synthesize(sea)
    if not result.accepted:
        sea = result.suggested_sea_state()
    time = np.arange(20001) * DT + 20.0
    trajectory = synth.synthesize(sea, time=time)
    assert trajectory.accepted

    kernel = SafetyKernel(basin, SETTINGS)
    run = Run(kernel, lambda t: trajectory.angle[min(round(t / DT), len(time) - 1)])
    run.start()
    for _ in range(16):
        assert run.steps(1013).state is SystemState.RUNNING
        branch = copy.deepcopy(run)
        branch.step(faults=fault_on(basin.paddle_count, 20))
        branch.until(SystemState.FAULT)
        assert_within_limits(basin, branch.angles)


# --- Quick stop and reset --------------------------------------------------


def test_quick_stop_then_reset_never_restarts_motion(basin, kernel):
    run = Run(kernel, snake(basin))
    run.start()
    run.steps(700)
    kernel.quick_stop()
    assert kernel.state is SystemState.RAMP_DOWN
    with pytest.raises(KernelStateError):
        kernel.reset()  # still moving
    with pytest.raises(KernelStateError):
        kernel.start()
    out = run.until(SystemState.FAULT)
    assert out.reason is StopReason.QUICK_STOP
    for command in (kernel.arm, kernel.start):
        with pytest.raises(KernelStateError):
            command()

    kernel.reset()
    assert kernel.state is SystemState.IDLE
    stopped = run.tick
    run.steps(1000)
    with pytest.raises(KernelStateError):
        kernel.start()  # reset alone does not arm
    kernel.arm()
    run.steps(1000)
    assert not run.angles[stopped:].any()
    assert run.outputs[-1].reason is StopReason.NONE

    kernel.start()
    run.until(SystemState.RUNNING)
    assert_within_limits(basin, run.angles)


@pytest.mark.parametrize("armed", [False, True])
def test_quick_stop_at_rest_latches_without_motion(kernel, armed):
    if armed:
        kernel.arm()
    kernel.quick_stop()
    assert kernel.state is SystemState.FAULT
    assert not kernel.step(np.full(16, 0.1)).angle.any()


def test_quick_stop_during_ramp_up(basin, kernel):
    run = Run(kernel, snake(basin))
    kernel.arm()
    kernel.start()
    run.steps(1400)
    kernel.quick_stop()
    run.until(SystemState.FAULT)
    assert_within_limits(basin, run.angles)


def test_reset_is_refused_while_the_fault_is_present(basin, kernel):
    run = Run(kernel, snake(basin))
    run.start()
    faults = fault_on(basin.paddle_count, 7)
    run.until(SystemState.FAULT, faults=faults)
    with pytest.raises(KernelStateError, match=r"\[8\]"):
        kernel.reset()
    assert run.step().fault_flags[7] == FaultFlag.DRIVE_FAULT  # latched
    kernel.reset()
    assert not run.step().fault_flags.any()


# --- Limits ----------------------------------------------------------------


def test_neighbor_jump_is_never_output_and_trips_all_paddles(basin, kernel):
    run = Run(kernel, snake(basin, 5.0))
    run.start()
    smooth = run.target

    def jump(t):
        angle = smooth(t).copy()
        angle[6] += math.radians(8)
        return angle

    run.target = jump
    out = run.step()
    assert out.state is SystemState.RAMP_DOWN
    assert out.reason is StopReason.LIMIT_EXCEEDED
    assert np.all(out.fault_flags[5:8] & FaultFlag.NEIGHBOR_LIMIT)
    assert not np.any(np.delete(out.fault_flags, [5, 6, 7]) & FaultFlag.NEIGHBOR_LIMIT)
    run.until(SystemState.FAULT)
    assert_within_limits(basin, run.angles)


@pytest.mark.parametrize(
    ("target", "flag"),
    [
        (dict(amplitude_deg=17.0, omega=1.5, phase_step=0.05), FaultFlag.ANGLE_LIMIT),
        (dict(amplitude_deg=14.0, omega=4.45, phase_step=0.05), FaultFlag.VELOCITY_LIMIT),
        (dict(amplitude_deg=5.0, omega=8.5, phase_step=0.05), FaultFlag.ACCELERATION_LIMIT),
        (dict(amplitude_deg=8.0, omega=2.0, phase_step=0.5), FaultFlag.NEIGHBOR_LIMIT),
    ],
)
def test_each_limit_trips_and_holds(basin, kernel, target, flag):
    run = Run(kernel, snake(basin, **target))
    kernel.arm()
    kernel.start()
    out = run.until(SystemState.FAULT)
    assert out.reason is StopReason.LIMIT_EXCEEDED
    assert np.any(out.fault_flags & flag)
    assert_within_limits(basin, run.angles)


@pytest.mark.parametrize("closed", [False, True])
def test_projection_enforces_angle_and_neighbor_limits(closed):
    basin = make_basin(
        closed=closed,
        overrides={
            5: {"neighbor_differential_limit_deg": 1.0},
            9: {"max_angle_deg": 4.0},
        },
    )
    limiter = MotionLimiter(basin, DT)
    left, right = basin.neighbor_pairs.T
    rng = np.random.default_rng(1)
    for scale in (0.02, 0.1, 0.5, 5.0):
        for _ in range(100):
            wanted = rng.normal(0.0, scale, basin.paddle_count)
            angle = limiter.project(wanted)
            assert np.all(np.abs(angle) <= basin.max_angle + 1e-12)
            difference = np.abs(angle[left] - angle[right])
            assert np.all(difference <= basin.max_neighbor_difference + 1e-12)
            np.testing.assert_allclose(limiter.project(angle), angle, atol=1e-12)


def test_clamp_enforces_velocity_and_acceleration(basin):
    limiter = MotionLimiter(basin, DT)
    zero = np.zeros(basin.paddle_count)
    _, velocity = limiter.clamp(np.full(16, 0.2), zero, zero)
    np.testing.assert_allclose(velocity, basin.max_acceleration * DT)
    _, velocity = limiter.clamp(np.full(16, 0.2), zero, basin.max_velocity)
    np.testing.assert_allclose(velocity, basin.max_velocity)


def test_per_paddle_override_is_enforced():
    basin = make_basin(overrides={3: {"max_angle_deg": 5.0}})
    kernel = SafetyKernel(basin, SETTINGS)
    run = Run(kernel, snake(basin, 7.0, phase_step=0.05))
    kernel.arm()
    kernel.start()
    out = run.until(SystemState.FAULT)
    assert np.flatnonzero(out.fault_flags & FaultFlag.ANGLE_LIMIT).tolist() == [3]
    assert np.max(np.abs(run.angles[:, 3])) <= math.radians(5.0) * (1 + 1e-9)


def test_kernel_trips_while_it_can_still_brake(basin, kernel):
    """Moving outward at speed, it must stop short of the limit, not at it."""
    run = Run(kernel, snake(basin, 25.0, omega=1.5, phase_step=0.02))
    kernel.arm()
    kernel.start()
    out = run.until(SystemState.FAULT)
    assert np.any(out.fault_flags & FaultFlag.ANGLE_LIMIT)
    assert_within_limits(basin, run.angles)


def test_unconnected_paddles_have_no_neighbor_limit():
    config = make_config(count=4)
    config["paddles"][1]["right_neighbor_id"] = None
    limiter = MotionLimiter(basin_from_config(config), DT)
    wanted = np.radians([10.0, 10.0, -10.0, -10.0])
    np.testing.assert_array_equal(limiter.project(wanted), wanted)


# --- AWA filter ------------------------------------------------------------

AWA = AwaSettings(cycle_s=DT, max_correction=math.radians(3.0), force_full_scale_n=1000.0)


def plant_loop(awa, plant_gain, seconds, kick_s=0.5):
    """Close the loop through a force that is ``plant_gain`` times the correction.

    A short push starts it. A positive gain is the worst case: motion in one
    direction causes force in the same direction. The force arrives 50 ms late,
    so a negative gain can oscillate as well.
    """
    delay = 50
    history = [0.0] * delay
    for i in range(round(seconds / DT)):
        push = 200.0 if i * DT < kick_s else 0.0
        history.append(awa.step([plant_gain * history[-delay] + push])[0])
    return np.array(history)


def test_awa_settings_come_from_the_config():
    settings = AwaSettings.from_config(CONFIG, plant_gain_n_per_rad=4000.0)
    assert settings.max_correction == pytest.approx(math.radians(3.0))
    assert settings.force_full_scale_n == 1000.0
    assert not AwaFilter(4, settings).enabled
    assert settings.gain_limit == pytest.approx(math.radians(3.0) / 1000.0)


def test_awa_disabled_gives_zero_and_toggle_is_smooth():
    awa = AwaFilter(3, AWA)
    omega = 2.5

    def advance(start, seconds):
        ticks = np.arange(round(start / DT), round((start + seconds) / DT))
        return np.array([awa.step(np.full(3, 500.0 * math.sin(omega * n * DT))) for n in ticks])

    assert not advance(0, 3).any()
    awa.enable()
    on = advance(3, 10)
    assert np.max(np.abs(on)) > math.radians(0.3)
    awa.disable()
    off = advance(13, 3)
    assert not off[1001:].any()
    history = np.concatenate([on, off])
    acceleration = np.diff(history, 2, axis=0) / DT**2
    assert np.max(np.abs(acceleration)) < math.radians(60)


def test_awa_velocity_is_in_phase_with_the_force():
    """A paddle that yields in phase with the force takes energy out of the wave."""
    awa = AwaFilter(1, AWA)
    awa.enable()
    omega = 2 * math.pi / 2.5
    t = np.arange(round(60 / DT)) * DT
    force = 300.0 * np.sin(omega * t)
    velocity = []
    for f in force:
        awa.step([f])
        velocity.append(awa.velocity[0])
    last = t >= 40.0
    phasor = np.exp(-1j * omega * t[last])
    lag = np.angle(np.sum(force[last] * phasor) / np.sum(np.array(velocity)[last] * phasor))
    assert abs(math.degrees(lag)) < 15


def test_awa_ignores_steady_load_and_expected_force():
    awa = AwaFilter(1, AWA)
    awa.enable()
    for _ in range(30000):
        steady = awa.step([500.0])
    assert abs(steady[0]) < 1e-6
    awa = AwaFilter(1, AWA)
    awa.enable()
    for i in range(3000):
        force = [400.0 * math.sin(i * DT * 3)]
        assert awa.step(force, expected_force=force)[0] == 0.0


def test_awa_requested_gain_is_limited():
    greedy = AwaSettings(DT, math.radians(3), 1000.0, gain_rad_per_n=1.0, plant_gain_n_per_rad=5e4)
    awa = AwaFilter(1, greedy)
    assert awa.gain_limited
    assert awa.gain == pytest.approx(0.5 / 5e4)
    modest = AwaFilter(1, AwaSettings(DT, math.radians(3), 1000.0, gain_rad_per_n=1e-6))
    assert not modest.gain_limited
    assert modest.gain == 1e-6


@pytest.mark.parametrize("sign", [1.0, -1.0])
@pytest.mark.parametrize("plant_gain", [1e3, 1e5, 1e6])
def test_awa_gain_limit_keeps_the_closed_loop_stable(plant_gain, sign):
    settings = AwaSettings(
        DT, math.radians(3), 1000.0, gain_rad_per_n=1.0, plant_gain_n_per_rad=plant_gain
    )
    awa = AwaFilter(1, settings)
    awa.enable()
    history = np.abs(plant_loop(awa, sign * plant_gain, 40.0))
    assert not awa.runaway_detected
    assert history[-5000:].max() < 1e-3 * history.max()


@pytest.mark.parametrize("sign", [1.0, -1.0])
def test_awa_ends_an_oscillation_if_the_plant_gain_was_wrong(sign):
    """The plant is 3000 times stronger than the filter was told."""
    awa = AwaFilter(1, AwaSettings(DT, math.radians(3), 1000.0, plant_gain_n_per_rad=1e3))
    awa.enable()
    history = plant_loop(awa, sign * 3e6, 60.0)
    assert np.max(np.abs(history)) <= math.radians(3) * (1 + 1e-12)
    assert awa.runaway_detected and not awa.enabled
    assert not history[-1000:].any()
    awa.enable()
    assert awa.enabled and not awa.runaway_detected


def test_awa_output_is_bounded_for_any_input():
    awa = AwaFilter(8, AWA)
    awa.enable()
    rng = np.random.default_rng(0)
    for _ in range(5000):
        force = rng.choice([1e12, -1e12, np.nan, np.inf, 0.0], 8)
        out = awa.step(force)
        assert np.all(np.isfinite(out))
        assert np.all(np.abs(out) <= AWA.max_correction)


def test_awa_lost_sensor_decays_smoothly_and_leaves_others_alone():
    lost, healthy = AwaFilter(2, AWA), AwaFilter(2, AWA)
    lost.enable()
    healthy.enable()
    history = []
    for i in range(20000):
        force = np.full(2, 500.0 * math.sin(2.5 * i * DT))
        history.append(lost.step(force, valid=[i < 5000, True]))
        reference = healthy.step(force)
        assert history[-1][1] == reference[1]
    history = np.array(history)
    assert abs(history[-1, 0]) < 1e-5
    assert np.max(np.abs(np.diff(history[:, 0], 2))) / DT**2 < math.radians(60)


def test_awa_rejects_unstable_filters():
    with pytest.raises(ValueError, match="unstable"):
        Stage((1.0,), (1.0, -1.0))
    with pytest.raises(ValueError, match="unstable"):
        Stage((1.0,), (1.0, 0.0, 1.21))


def test_awa_custom_fir_and_iir_match_direct_evaluation():
    fir = Stage((0.5, 0.3, 0.2))
    iir = Stage((0.4,), (2.0, -1.2, 0.5))
    settings = AwaSettings(DT, 1.0, 1.0, fade_s=DT, runaway_s=1e9)
    awa = AwaFilter(1, settings, [fir, iir])
    awa.enable()
    x = np.random.default_rng(2).uniform(-0.5, 0.5, 200)
    got = np.array([awa.step([v])[0] for v in x])
    mid = np.convolve(x, fir.b)[:200]
    y = np.zeros(202)
    for n in range(200):
        y[n + 2] = (0.4 * mid[n] + 1.2 * y[n + 1] - 0.5 * y[n]) / 2.0
    np.testing.assert_allclose(got, y[2:] / peak_gain([fir, iir]), atol=1e-12)


def test_awa_default_filter_peak_gain():
    stages = absorption_stages(DT)
    # At the high-pass corner the first two stages give 1/2; the low-pass takes off 0.5%.
    assert peak_gain(stages) == pytest.approx(0.5, rel=0.02)


# --- Kernel and AWA together -----------------------------------------------


def test_correction_is_added_and_then_dropped_by_a_fault(basin, kernel):
    awa = AwaFilter(basin.paddle_count, AWA)
    awa.enable()
    run = Run(kernel, snake(basin, 8.0))
    phase = 0.2 * np.arange(basin.paddle_count)
    kernel.arm()
    kernel.start()
    for i in range(8000):
        correction = awa.step(600.0 * np.sin(2.5 * i * DT - phase))
        out = run.step(correction=correction)
    assert out.state is SystemState.RUNNING
    np.testing.assert_allclose(out.angle, run.target(run.tick * DT) + correction, atol=1e-12)
    run.step(correction=correction, faults=fault_on(basin.paddle_count, 1))
    run.until(SystemState.FAULT, correction=np.full(16, 1.0))
    assert_within_limits(basin, run.angles)


def test_correction_cannot_push_past_a_limit(basin, kernel):
    run = Run(kernel, snake(basin, 14.0, phase_step=0.05))
    ramp = iter(np.linspace(0.0, math.radians(3), 20000))
    kernel.arm()
    kernel.start()
    for _ in range(12000):
        out = run.step(correction=np.full(16, next(ramp)))
    assert out.reason is StopReason.LIMIT_EXCEEDED
    assert out.state is SystemState.FAULT
    assert_within_limits(basin, run.angles)
