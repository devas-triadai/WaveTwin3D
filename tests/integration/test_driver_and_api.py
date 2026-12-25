"""Integration tests: drivers, control loop, HTTP API and WebSocket telemetry.

Most tests step the supervisor without its thread, so they are exact and fast.
The API tests run the real threaded server in shadow mode.
"""

from __future__ import annotations

import copy
import itertools
import json
import math
import subprocess
import sys
import time

import numpy as np
import pytest
from control import FaultFlag, SystemState
from drivers import (
    DriverError,
    DriveState,
    FaultKind,
    MotionDriver,
    NotCommissionedError,
    TwinCatAdsDriver,
    VirtualDriver,
)
from drivers.base import LINK_HEALTHY, AxisMap, Kinematics
from drivers.cia402 import (
    CW_FAULT_RESET,
    Goal,
    controlwords,
    decode_statusword,
    drive_transition,
    encode_statusword,
)
from drivers.twincat_ads_driver import (
    COMMAND_AXIS,
    COMMAND_HEADER,
    CONTRACT_MAGIC,
    STATUS_AXIS,
    STATUS_HEADER,
)
from fastapi.testclient import TestClient
from main import create_app
from physics import ConfigError, SeaState, WaveSynthesizer, basin_from_config, load_basin
from physics.basin import DEFAULT_CONFIG_PATH
from starlette.websockets import WebSocketDisconnect
from supervisor import CommandError, Supervisor
from telemetry import (
    FLAG_AWA_ACTIVE,
    FLAG_SAFETY_CLOSED,
    FLAG_SIMULATED,
    FLAG_SYNCHRONISED,
    HEADER,
    Client,
    decode_frame,
)

CONFIG = json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
N = CONFIG["paddle_count"]
DT = 0.001
MODERATE = {
    "spectrum": "regular",
    "hs_m": 0.15,
    "tp_s": 2.5,
    "direction_deg": 20.0,
    "duration_s": 60.0,
}
OVER_LIMIT = {
    "spectrum": "jonswap",
    "hs_m": 0.9,
    "tp_s": 2.5,
    "direction_deg": 25.0,
    "spreading_s": 4,
    "seed": 12345,
    "duration_s": 60.0,
}


def live_config():
    config = copy.deepcopy(CONFIG)
    config["commissioning"].update(limits_verified=True, kinematics_verified=True)
    config["ethercat"].update(hal="twincat_ads", ams_net_id="127.0.0.1.1.1")
    return config


@pytest.fixture(scope="module")
def basin():
    return load_basin()


@pytest.fixture(scope="module")
def trajectory(basin):
    result = WaveSynthesizer(basin).synthesize(SeaState(**MODERATE))
    assert result.accepted
    return result


class Rig:
    """A supervisor stepped by hand, with everything it published."""

    def __init__(self, basin, config=CONFIG):
        self.frames, self.events = [], []
        self.supervisor = Supervisor(
            basin, config, self.frames.append, lambda kind, data: self.events.append((kind, data))
        )

    def do(self, command, ticks=1000):
        future = self.supervisor.submit(command)
        for _ in range(ticks):
            self.supervisor.run_ticks(1)
            if future.done():
                break
        return future.result(timeout=0)

    def refused(self, command, code):
        with pytest.raises(CommandError) as caught:
            self.do(command)
        assert caught.value.code == code
        return caught.value

    def until(self, state, limit_s=20.0):
        for _ in range(round(limit_s / DT)):
            if self.supervisor.state is state:
                return
            self.supervisor.run_ticks(1)
        raise AssertionError(f"never reached {state.name}, still {self.supervisor.state.name}")

    def run_waves(self, trajectory):
        self.do(lambda: self.supervisor.apply_sea_state(trajectory))
        assert self.do(self.supervisor.arm)["state"] == "ARMED"
        self.do(self.supervisor.start_motion)
        self.until(SystemState.RUNNING)

    @property
    def driver(self):
        return self.supervisor.driver

    @property
    def feedback(self):
        return self.supervisor._feedback


@pytest.fixture
def rig(basin):
    return Rig(basin)


def faults_by_id(status):
    return {f["paddle_id"]: f["names"] for f in status["faults"]}


# --- CiA 402 ---------------------------------------------------------------


def test_statuswords_decode_as_in_the_contract():
    words = np.array([0x0000, 0x0240, 0x0231, 0x0233, 0x1237, 0x0217, 0x021F, 0x0218], dtype="u2")
    assert decode_statusword(words).tolist() == list(DriveState)
    states = np.array(list(DriveState), dtype=np.uint8)
    np.testing.assert_array_equal(decode_statusword(encode_statusword(states)), states)


def test_enable_sequence_and_fault_reset_need_the_right_controlwords():
    state = np.array([DriveState.SWITCH_ON_DISABLED], dtype=np.uint8)
    previous = np.zeros(1, dtype=np.uint16)
    healthy = np.ones(1, dtype=bool)
    sent, seen = [], []
    for _ in range(4):
        word = controlwords(state, Goal.ENABLED)
        state = drive_transition(state, word, previous, healthy)
        previous = word
        sent.append(int(word[0]))
        seen.append(DriveState(state[0]))
    assert sent == [0x06, 0x07, 0x0F, 0x0F]
    assert seen[:3] == [
        DriveState.READY_TO_SWITCH_ON,
        DriveState.SWITCHED_ON,
        DriveState.OPERATION_ENABLED,
    ]

    fault = np.array([DriveState.FAULT], dtype=np.uint8)
    for goal in Goal:
        assert controlwords(fault, goal)[0] == 0  # never reset without being asked
    word = controlwords(fault, Goal.DISABLED, reset_faults=True)
    assert word[0] == CW_FAULT_RESET
    # A level is not an edge.
    assert drive_transition(fault, word, word, healthy)[0] == DriveState.FAULT
    assert drive_transition(fault, word, 0 * word, healthy)[0] == DriveState.SWITCH_ON_DISABLED


# --- Driver configuration --------------------------------------------------


def test_axes_map_to_four_segments_of_64(basin):
    axes = AxisMap.from_config(CONFIG)
    assert np.bincount(axes.segment).tolist() == [64, 64, 64, 64]
    np.testing.assert_array_equal(axes.slot, np.arange(256))


def test_bad_axis_maps_and_kinematics_are_rejected():
    config = copy.deepcopy(CONFIG)
    config["paddles"][5]["ethercat"] = config["paddles"][4]["ethercat"]
    with pytest.raises(ConfigError, match="share"):
        AxisMap.from_config(config)
    config["paddles"][5]["ethercat"] = {"segment": 5, "axis_index": 1}
    with pytest.raises(ConfigError, match="range"):
        AxisMap.from_config(config)
    table = {"type": "table", "angle_deg": [-10, 0, 10], "position_counts": [0, 5, 9]}
    with pytest.raises(ConfigError, match="cover"):
        Kinematics(table, math.radians(15))


@pytest.mark.parametrize("sign", [1, -1])
def test_table_kinematics_round_trip(sign):
    degrees = np.linspace(-20, 20, 41)
    counts = np.rint(sign * 1e7 * np.sin(np.radians(degrees))).astype(int)
    table = {"type": "table", "angle_deg": degrees.tolist(), "position_counts": counts.tolist()}
    kinematics = Kinematics(table, math.radians(15))
    angle = np.radians([-14.3, -0.2, 0.0, 7.7])
    np.testing.assert_allclose(kinematics.to_angle(kinematics.to_counts(angle)), angle, atol=1e-6)
    rate = np.array([0.5, -0.5, 1.0, 0.1])
    got = kinematics.rate_to_angle(angle, kinematics.rate_to_counts(angle, rate))
    np.testing.assert_allclose(got, rate, atol=1e-6)


# --- Virtual driver --------------------------------------------------------


def drive_sine(driver, seconds, amplitude_deg=10.0, start_tick=0):
    """Exchange a travelling wave; returns the feedback of every cycle and the commands."""
    phase, omega = 0.1 * np.arange(N), 2 * math.pi / 2.5
    amplitude = math.radians(amplitude_deg)
    history, commands = [], []
    for i in range(start_tick, start_tick + round(seconds / DT)):
        ramp = min(i * DT / 2.0, 1.0)
        angle = ramp * amplitude * np.sin(omega * i * DT - phase)
        rate = ramp * amplitude * omega * np.cos(omega * i * DT - phase)
        history.append(driver.exchange(angle, rate))
        commands.append(angle)
    return history, np.array(commands)


def enabled_driver(basin):
    driver = VirtualDriver(basin, CONFIG)
    driver.enable()
    zero = np.zeros(N)
    for _ in range(10):
        driver.exchange(zero, zero)
    assert driver.all_enabled
    return driver


def test_256_channel_throughput(basin):
    """The whole driver cycle must fit easily in the 1 ms period for 256 axes."""
    driver = enabled_driver(basin)
    zero = np.zeros(N)
    best = math.inf
    for _ in range(5):  # the best block is least affected by other load on the PC
        begun = time.perf_counter()
        for _ in range(500):
            feedback = driver.exchange(zero, zero)
        best = min(best, (time.perf_counter() - begun) / 500)
    assert feedback.angle.shape == feedback.torque_percent.shape == (256,)
    assert feedback.segment_operational.tolist() == [64] * 4
    assert best < DT, f"{best * 1e6:.0f} us per cycle"


def test_control_loop_throughput(basin, trajectory):
    """Trajectory, AWA, kernel, driver and telemetry together, in real time or better."""
    rig = Rig(basin)
    rig.do(lambda: rig.supervisor.set_awa(True))
    rig.run_waves(trajectory)
    best = math.inf
    for _ in range(5):
        begun = time.perf_counter()
        rig.supervisor.run_ticks(500)
        best = min(best, (time.perf_counter() - begun) / 500)
    assert rig.supervisor.state is SystemState.RUNNING
    assert best < DT, f"{best * 1e6:.0f} us per cycle"


def test_servo_lags_and_load_follows_the_water(basin):
    history, commands = drive_sine(enabled_driver(basin), 7.0)
    settled = slice(4500, None)
    actual = np.array([f.angle for f in history])[settled]
    torque = np.array([f.torque_percent for f in history])[settled]
    velocity = np.array([f.velocity for f in history])[settled]
    error = np.abs(actual - commands[settled])
    assert 0.01 < math.degrees(error.max()) < 0.5
    # The feedback matches the command best a few cycles late.
    paddle = 40
    shifts = [
        np.abs(actual[30:, paddle] - commands[settled][30 - lag : len(actual) - lag, paddle]).max()
        for lag in range(30)
    ]
    assert 1 <= int(np.argmin(shifts)) <= 15
    # Mostly wave radiation, so the torque is largely in phase with velocity.
    assert np.corrcoef(torque[:, paddle], velocity[:, paddle])[0, 1] > 0.8
    assert 30 < np.abs(torque).max() < 80
    assert not history[-1].fault_flags.any()


def test_load_grows_with_wave_height(basin):
    small, _ = drive_sine(enabled_driver(basin), 5.0, 5.0)
    large, _ = drive_sine(enabled_driver(basin), 5.0, 10.0)
    ratio = np.abs(large[-1].torque_percent).max() / np.abs(small[-1].torque_percent).max()
    assert ratio == pytest.approx(2.0, rel=0.05)


def test_disabled_drives_do_not_move(basin):
    driver = VirtualDriver(basin, CONFIG)
    for _ in range(200):
        feedback = driver.exchange(np.full(N, 0.1), np.zeros(N))
    assert not feedback.angle.any()
    assert np.all(feedback.drive_state == DriveState.SWITCH_ON_DISABLED)


def test_enabling_away_from_the_command_does_not_jump(basin):
    driver = enabled_driver(basin)
    drive_sine(driver, 0.5)
    driver.quick_stop()
    zero = np.zeros(N)
    for _ in range(300):
        feedback = driver.exchange(zero, zero)
    held = feedback.angle
    assert np.all(feedback.drive_state == DriveState.SWITCH_ON_DISABLED)
    assert np.abs(held).max() > math.radians(0.2)
    driver.enable()
    speeds = [np.abs(driver.exchange(zero, zero).velocity).max() for _ in range(500)]
    assert driver.all_enabled
    assert max(speeds) < math.radians(1.0)


# --- Fault handling through the control loop -------------------------------


def test_fault_paddle_42_stops_all_paddles_and_latches(rig, trajectory):
    rig.run_waves(trajectory)
    rig.supervisor.run_ticks(600)
    assert np.abs(rig.feedback.angle).max() > math.radians(1)
    rig.do(lambda: rig.supervisor.inject_fault(42, FaultKind.DRIVE_FAULT))
    rig.supervisor.run_ticks(3)
    status = rig.supervisor.status()
    assert (status["state"], status["reason"]) == ("RAMP_DOWN", "paddle_fault")
    assert list(faults_by_id(status)) == [42]
    assert "DRIVE_FAULT" in faults_by_id(status)[42]
    assert status["faults"][0]["drive_error_code"] == 0xFF01

    rig.until(SystemState.FAULT)
    rig.supervisor.run_ticks(300)
    healthy = np.arange(N) != 41
    assert np.abs(rig.feedback.angle[healthy]).max() < math.radians(0.1)
    assert rig.feedback.drives_enabled == 0
    assert any(k == "fault" and d["paddle_id"] == 42 and d["active"] for k, d in rig.events)

    # The cause must go first, then reset, and the flap must be upright to arm.
    error = rig.refused(rig.supervisor.reset, "INVALID_STATE")
    assert error.details["paddle_ids"] == [42]
    assert rig.supervisor.state is SystemState.FAULT
    rig.do(lambda: rig.supervisor.clear_faults(42))
    assert rig.do(rig.supervisor.reset)["state"] == "IDLE"
    assert rig.supervisor.status()["faults"] == []
    rig.supervisor.run_ticks(2000)
    rig.run_waves(trajectory)
    assert any(k == "fault" and d["paddle_id"] == 42 and not d["active"] for k, d in rig.events)


def test_jam_paddle_12_is_found_by_its_following_error(rig, trajectory):
    rig.do(lambda: rig.supervisor.inject_fault(12, FaultKind.JAM))
    rig.supervisor.run_ticks(100)
    assert rig.supervisor.status()["faults"] == []  # a jam at rest shows nothing
    rig.do(lambda: rig.supervisor.apply_sea_state(trajectory))
    rig.do(rig.supervisor.arm)
    rig.do(rig.supervisor.start_motion)
    rig.until(SystemState.RAMP_DOWN)
    rig.until(SystemState.FAULT)
    rig.supervisor.run_ticks(100)
    names = faults_by_id(rig.supervisor.status())
    assert list(names) == [12]
    assert {"FOLLOWING_ERROR", "DRIVE_FAULT", "TORQUE_LIMIT"} & set(names[12])
    assert rig.feedback.angle[11] == 0.0


def test_jam_mid_wave_leaves_the_flap_where_it_stuck(rig, trajectory):
    rig.run_waves(trajectory)
    while abs(rig.feedback.angle[11]) < math.radians(2):
        rig.supervisor.run_ticks(1)
    rig.do(lambda: rig.supervisor.inject_fault(12, FaultKind.JAM))
    rig.supervisor.run_ticks(2)
    stuck = rig.feedback.angle[11]
    rig.until(SystemState.FAULT)
    rig.supervisor.run_ticks(300)
    assert rig.feedback.angle[11] == pytest.approx(stuck, abs=1e-6)
    # The drive can be reset, but arming would drag a flap that is out of line.
    rig.do(rig.supervisor.reset)
    error = rig.refused(rig.supervisor.arm, "INVALID_STATE")
    assert error.details["paddle_ids"] == [12]
    rig.do(lambda: rig.supervisor.clear_faults(12))
    rig.supervisor.run_ticks(2000)
    assert rig.do(rig.supervisor.arm)["state"] == "ARMED"


@pytest.mark.parametrize(
    ("kind", "flag"),
    [(FaultKind.COMM_LOST, "COMM_LOST"), (FaultKind.SYNC_LOST, "SYNC_LOST")],
)
def test_bus_faults_name_the_segment(rig, trajectory, kind, flag):
    rig.run_waves(trajectory)
    rig.do(lambda: rig.supervisor.inject_fault(100, kind))  # on segment 2
    rig.supervisor.run_ticks(40)
    status = rig.supervisor.status()
    assert status["state"] == "RAMP_DOWN"
    assert flag in faults_by_id(status)[100]
    assert [s["synchronised"] for s in status["segments"]] == [True, False, True, True]
    assert not decode_frame(rig.frames[-1])["header"]["system_flags"] & FLAG_SYNCHRONISED
    kinds = [d for k, d in rig.events if k == "segments"]
    assert not kinds[-1]["segments"][1]["synchronised"]


def test_sto_shows_as_safe_stop_and_blocks_reset(rig, trajectory):
    rig.run_waves(trajectory)
    rig.do(lambda: rig.supervisor.inject_fault(7, FaultKind.STO))
    rig.until(SystemState.SAFE_STOP)
    rig.supervisor.run_ticks(20)
    assert not decode_frame(rig.frames[-1])["header"]["system_flags"] & FLAG_SAFETY_CLOSED
    rig.refused(rig.supervisor.reset, "SAFETY_OPEN")
    rig.do(lambda: rig.supervisor.clear_faults(None))
    assert rig.do(rig.supervisor.reset)["state"] == "IDLE"


@pytest.mark.parametrize("kind", [FaultKind.FORCE_SENSOR, FaultKind.DRIVE_WARNING])
def test_harmless_faults_are_reported_without_a_stop(rig, trajectory, kind):
    rig.run_waves(trajectory)
    rig.do(lambda: rig.supervisor.inject_fault(9, kind))
    rig.supervisor.run_ticks(200)
    assert rig.supervisor.state is SystemState.RUNNING
    assert list(faults_by_id(rig.supervisor.status())) == [9]


# --- State transitions -----------------------------------------------------


def test_quick_stop_then_reset_never_restarts_motion(rig, trajectory):
    rig.run_waves(trajectory)
    rig.supervisor.run_ticks(600)
    assert rig.do(rig.supervisor.quick_stop)["state"] == "RAMP_DOWN"
    rig.refused(rig.supervisor.reset, "INVALID_STATE")  # still moving
    rig.until(SystemState.FAULT)
    assert rig.supervisor.reason == "quick_stop"
    for command in (rig.supervisor.arm, rig.supervisor.start_motion, rig.supervisor.soft_stop):
        rig.refused(command, "INVALID_STATE")
    rig.supervisor.run_ticks(200)
    assert rig.feedback.drives_enabled == 0

    assert rig.do(rig.supervisor.reset)["state"] == "IDLE"
    rest = rig.feedback.angle.copy()
    for _ in range(1000):
        rig.supervisor.run_ticks(1)
        assert rig.feedback.drives_enabled == 0
    assert rig.supervisor.state is SystemState.IDLE
    np.testing.assert_array_equal(rig.feedback.angle, rest)
    rig.refused(rig.supervisor.start_motion, "INVALID_STATE")  # reset does not arm

    assert rig.do(rig.supervisor.arm)["state"] == "ARMED"
    rig.supervisor.run_ticks(1000)
    assert rig.supervisor.state is SystemState.ARMED  # and arm does not start
    assert np.abs(rig.feedback.angle).max() < math.radians(0.1)


@pytest.mark.parametrize("ticks", [0, 1, 2])
def test_quick_stop_cancels_arming(rig, ticks):
    arming = rig.supervisor.submit(rig.supervisor.arm)
    rig.supervisor.run_ticks(ticks)
    rig.do(rig.supervisor.quick_stop)
    with pytest.raises(CommandError):
        arming.result(timeout=0)
    rig.supervisor.run_ticks(50)
    assert rig.supervisor.state is SystemState.FAULT
    assert rig.feedback.drives_enabled == 0


def test_arming_fails_if_a_drive_does_not_enable(rig):
    driver = rig.driver
    transfer = driver._transfer

    def stuck(command):
        command.controlword[3] = 0
        return transfer(command)

    driver._transfer = stuck
    error = rig.refused(rig.supervisor.arm, "HARDWARE_UNAVAILABLE")
    assert error.details["paddle_ids"] == [4]
    rig.supervisor.run_ticks(5)
    assert rig.supervisor.state is SystemState.IDLE
    assert rig.feedback.drives_enabled == 0


def test_waves_soft_stop_before_the_record_ends(basin):
    sea = SeaState(**{**MODERATE, "duration_s": 10.0})
    rig = Rig(basin)
    rig.run_waves(WaveSynthesizer(basin).synthesize(sea))
    rig.until(SystemState.ARMED)
    assert rig.supervisor.reason == "end_of_record"
    assert rig.supervisor._wave_ticks * DT < 10.0
    assert rig.do(rig.supervisor.start_motion)["state"] == "RAMP_UP"


def test_start_needs_a_sea_state_long_enough_for_both_ramps(rig, basin):
    rig.do(rig.supervisor.arm)
    rig.refused(rig.supervisor.start_motion, "INVALID_STATE")
    short = WaveSynthesizer(basin).synthesize(SeaState(**{**MODERATE, "duration_s": 5.0}))
    rig.refused(lambda: rig.supervisor.apply_sea_state(short), "INVALID_MESSAGE")


def test_awa_responds_to_reflections_and_stays_small(basin, trajectory):
    rig = Rig(basin)

    def correction():
        planned = rig.supervisor._interpolator(rig.supervisor._wave_ticks * DT)
        return np.abs(rig.supervisor._output.angle - planned).max()

    rig.do(lambda: rig.supervisor.set_awa(True))
    rig.run_waves(trajectory)
    # The paddles' own waves are not mistaken for reflections, which take about 17 s.
    assert correction() < 1e-6
    rig.supervisor.run_ticks(16000)
    assert rig.supervisor.state is SystemState.RUNNING
    assert 1e-6 < correction() < math.radians(CONFIG["awa"]["max_correction_deg"])


def test_a_crash_of_the_loop_is_reported_and_releases_the_driver(basin):
    rig = Rig(basin)
    closed = []
    rig.driver._transfer = lambda command: 1 / 0
    rig.driver.close = lambda: closed.append(True)
    rig.supervisor.start()
    rig.supervisor._thread.join(timeout=5)
    assert closed
    with pytest.raises(CommandError) as caught:
        rig.supervisor.submit(rig.supervisor.status).result(timeout=1)
    assert caught.value.code == "INTERNAL"
    assert rig.events[-1][1]["reason"] == "internal_error"


# --- TwinCAT driver --------------------------------------------------------


class FakePlc:
    """Stands in for ``pyads.Connection`` and a PLC: 256 drives that follow at once."""

    def __init__(self, slots=256):
        self.command = np.zeros(1, np.dtype([("h", COMMAND_HEADER), ("a", COMMAND_AXIS, (slots,))]))
        self.status = np.zeros(1, np.dtype([("h", STATUS_HEADER), ("a", STATUS_AXIS, (slots,))]))
        header = self.status["h"]
        header["magic"], header["version"] = CONTRACT_MAGIC, 1
        header["command_bytes"], header["status_bytes"] = self.command.nbytes, self.status.nbytes
        header["safety_chain_closed"] = 1
        axes = self.status["a"]
        axes["link"], axes["force_status"], axes["mode_display"] = LINK_HEALTHY, 1, 8
        self.state = np.full(slots, DriveState.SWITCH_ON_DISABLED, dtype=np.uint8)
        self.previous = np.zeros(slots, dtype=np.uint16)
        axes["statusword"] = encode_statusword(self.state)
        self.run_state, self.running, self.offline = 5, True, False
        self.is_open, self.writes = False, 0

    def open(self):
        self.is_open = True

    def close(self):
        self.is_open = False

    def set_timeout(self, ms):
        pass

    def read_state(self):
        return self.run_state, 0

    def get_handle(self, name):
        return {"GVL_WaveTwin.stCommand": 1, "GVL_WaveTwin.stStatus": 2}[name]

    def release_handle(self, handle):
        pass

    def write(self, group, handle, value, kind):
        assert (group, handle, type(value)) == (0xF005, 1, kind)
        if self.offline:
            raise RuntimeError("timeout elapsed")
        self.writes += 1
        self.command = np.frombuffer(bytes(value), dtype=self.command.dtype)
        if not self.running:
            return
        axes, words = self.status["a"][0], self.command["a"][0]["controlword"].copy()
        healthy = np.ones(len(words), dtype=bool)
        self.state = drive_transition(self.state, words, self.previous, healthy)
        self.state[self.state == DriveState.QUICK_STOP_ACTIVE] = DriveState.SWITCH_ON_DISABLED
        self.previous = words
        enabled = self.state == DriveState.OPERATION_ENABLED
        axes["statusword"] = encode_statusword(self.state)
        target = self.command["a"][0]["target_position"]
        axes["position"] = np.where(enabled, target, axes["position"])
        self.status["h"]["sequence_echo"] = self.command["h"]["sequence"]
        self.status["h"]["dc_time_ns"] += 10_000_000

    def read(self, group, handle, kind, return_ctypes=False):
        assert (group, handle, return_ctypes) == (0xF005, 2, True)
        if self.offline:
            raise RuntimeError("timeout elapsed")
        return kind.from_buffer_copy(self.status.tobytes())


@pytest.fixture
def plc():
    return FakePlc()


@pytest.fixture
def ads(basin, plc):
    driver = TwinCatAdsDriver(basin, live_config(), connect=lambda net_id, port: plc)
    driver.connect()
    return driver


def test_ads_layout_matches_the_pdo_map():
    assert COMMAND_AXIS.itemsize == 16
    assert [COMMAND_AXIS.fields[n][1] for n in COMMAND_AXIS.names] == [0, 2, 3, 4, 8, 12, 14]
    assert STATUS_AXIS.fields["force"][1] == 24
    assert (STATUS_AXIS.itemsize, COMMAND_HEADER.itemsize, STATUS_HEADER.itemsize) == (40, 32, 48)
    offsets = [STATUS_AXIS.fields[n][1] for n in STATUS_AXIS.names[:9]]
    assert offsets == [0, 2, 3, 4, 8, 12, 14, 16, 20]


@pytest.mark.parametrize("field", ["limits_verified", "kinematics_verified"])
@pytest.mark.parametrize("value", [False, None, 1, "true"])
def test_ads_driver_is_locked_without_commissioning(basin, plc, field, value):
    config = live_config()
    config["commissioning"][field] = value
    with pytest.raises(NotCommissionedError, match=field):
        TwinCatAdsDriver(basin, config, connect=lambda *a: plc)
    # Also if the config changes between creation and connection.
    driver = TwinCatAdsDriver(basin, good := live_config(), connect=lambda *a: plc)
    good["commissioning"][field] = value
    with pytest.raises(NotCommissionedError):
        driver.connect()
    assert not plc.is_open and plc.writes == 0


def test_ads_enable_move_fault_and_reset(ads, plc):
    zero = np.zeros(N)
    ads.enable()
    for _ in range(6):
        feedback = ads.exchange(zero, zero)
    assert ads.all_enabled and feedback.drives_enabled == N
    angle = np.linspace(-0.1, 0.1, N)
    for _ in range(3):
        feedback = ads.exchange(angle, zero)
    np.testing.assert_allclose(feedback.angle, angle, atol=1e-7)
    assert np.all(plc.command["a"]["mode"] == 8)
    assert np.all(plc.command["a"]["max_torque"] == 1000)

    plc.state[41] = DriveState.FAULT
    feedback = ads.exchange(angle, zero)
    assert np.flatnonzero(feedback.fault_flags).tolist() == [41]
    assert feedback.fault_flags[41] == FaultFlag.DRIVE_FAULT | FaultFlag.NOT_OPERATIONAL
    for _ in range(10):  # a fault is never reset without being asked
        assert ads.exchange(angle, zero).drive_state[41] == DriveState.FAULT
    ads.reset_faults()
    for _ in range(8):
        feedback = ads.exchange(zero, zero)
    assert np.all(feedback.drive_state == DriveState.SWITCH_ON_DISABLED)
    assert not feedback.fault_flags.any()


@pytest.mark.parametrize("failure", ["offline", "frozen"])
def test_ads_link_loss_latches_until_reset(ads, plc, failure):
    zero = np.zeros(N)
    ads.enable()
    for _ in range(6):
        ads.exchange(zero, zero)
    plc.offline, plc.running = failure == "offline", failure != "frozen"
    for _ in range(8):
        feedback = ads.exchange(zero, zero)
    assert np.all(feedback.fault_flags & FaultFlag.COMM_LOST)
    assert not feedback.segment_synchronised.any()

    plc.offline, plc.running = False, True
    writes = plc.writes
    assert np.all(ads.exchange(zero, zero).fault_flags & FaultFlag.COMM_LOST)
    assert plc.writes == writes  # silent, so the PLC's own watchdog acts
    ads.reset_faults()
    for _ in range(4):
        feedback = ads.exchange(zero, zero)
    assert not feedback.fault_flags.any() and feedback.drives_enabled == 0


def test_ads_open_safety_chain_reports_sto(ads, plc):
    plc.status["h"]["safety_chain_closed"] = 0
    feedback = ads.exchange(np.zeros(N), np.zeros(N))
    assert np.all(feedback.fault_flags & FaultFlag.STO_ACTIVE)


@pytest.mark.parametrize("problem", ["stopped", "version", "size", "exception"])
def test_ads_connect_failures_are_clean(basin, plc, problem):
    if problem == "stopped":
        plc.run_state = 6
    elif problem == "version":
        plc.status["h"]["version"] = 2
    elif problem == "size":
        plc.status["h"]["command_bytes"] = 1
    else:
        plc.offline = True
    driver = TwinCatAdsDriver(basin, live_config(), connect=lambda *a: plc)
    with pytest.raises(DriverError):
        driver.connect()
    assert not plc.is_open and plc.writes == 0


def test_ads_close_disables_the_drives(ads, plc):
    ads.enable()
    for _ in range(6):
        ads.exchange(np.zeros(N), np.zeros(N))
    ads.close()
    assert not plc.is_open
    assert np.all(plc.state == DriveState.SWITCH_ON_DISABLED)


def test_drivers_import_without_twincat():
    """pyads loads a TwinCAT DLL on import, so it must stay out of shadow mode."""
    code = "import sys, main; sys.exit('pyads' in sys.modules)"
    backend = DEFAULT_CONFIG_PATH.parents[1] / "backend"
    assert subprocess.run([sys.executable, "-c", code], cwd=backend, check=False).returncode == 0


def test_live_mode_runs_and_stops_through_the_supervisor(basin, plc, trajectory):
    config = live_config()
    rig = Rig(basin, config)
    driver = TwinCatAdsDriver(basin, config, connect=lambda *a: plc)
    driver.connect()
    assert rig.do(lambda: rig.supervisor.set_driver("live", driver))["mode"] == "live"
    rig.refused(lambda: rig.supervisor.inject_fault(1, FaultKind.JAM), "INVALID_STATE")
    rig.refused(lambda: rig.supervisor.set_awa(True), "INVALID_STATE")
    rig.run_waves(trajectory)
    rig.refused(rig.supervisor.check_mode_change, "INVALID_STATE")
    before = plc.writes
    rig.supervisor.run_ticks(1000)
    assert plc.writes - before == 100  # the knot rate, not the 1 kHz loop
    frame = decode_frame(rig.frames[-1])["header"]
    assert frame["mode"] == 1 and not frame["system_flags"] & FLAG_SIMULATED

    rig.supervisor._heartbeat_at -= 10.0
    rig.supervisor.run_ticks(1)
    assert rig.supervisor.state is SystemState.RAMP_DOWN
    assert rig.supervisor.reason == "heartbeat_lost"
    rig.until(SystemState.ARMED)
    rig.do(rig.supervisor.disarm)
    rig.supervisor.run_ticks(20)
    assert np.all(plc.state == DriveState.SWITCH_ON_DISABLED)


# --- HTTP and WebSocket ----------------------------------------------------


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    folder = tmp_path_factory.mktemp("server")
    app = create_app(database=folder / "test.sqlite3", recordings=folder / "recordings")
    with TestClient(app, base_url="http://127.0.0.1:8080") as client:
        yield client


@pytest.fixture
def api(server):
    """The running server, returned to IDLE in shadow mode after each test."""
    yield Api(server)
    api = Api(server)
    api.post("faults/clear")
    if api.status()["state"] != "IDLE":
        api.post("motion/quick-stop")
        api.wait("FAULT", "SAFE_STOP")
        api.ok("motion/reset")
    api.ok("awa", enabled=False)


class Api:
    def __init__(self, client):
        self.client = client

    def post(self, path, **body):
        return self.client.post(f"/api/v1/{path}", json=body or None)

    def ok(self, path, **body):
        response = self.post(path, **body)
        assert response.status_code == 200, response.text
        assert response.json()["ok"] is True
        return response.json()["result"]

    def refused(self, path, status, code, **body):
        response = self.post(path, **body)
        assert response.status_code == status, response.text
        assert response.json()["ok"] is False
        error = response.json()["error"]
        assert error["code"] == code
        return error

    def status(self):
        return self.client.get("/api/v1/status").json()["result"]

    def wait(self, *states, limit_s=15.0):
        deadline = time.monotonic() + limit_s
        while time.monotonic() < deadline:
            status = self.status()
            if status["state"] in states:
                return status
            time.sleep(0.02)
        raise AssertionError(f"never reached {states}, still {status['state']}")

    def telemetry(self):
        return self.client.websocket_connect(
            "ws://127.0.0.1:8080/ws/v1", subprotocols=["wavetwin.v1"]
        )


def next_json(socket, kind):
    for _ in range(2000):
        received = socket.receive()
        if received.get("text"):
            message = json.loads(received["text"])
            if message["type"] == kind:
                return message
    raise AssertionError(f"no {kind} message")


def next_frame(socket):
    for _ in range(2000):
        received = socket.receive()
        if received.get("bytes"):
            return decode_frame(received["bytes"])
    raise AssertionError("no telemetry frame")


def test_over_limit_sea_state_is_rejected_with_a_safe_scale(api):
    result = api.ok("sea-state/preflight", **OVER_LIMIT)
    assert result["accepted"] is False
    rejection = result["rejection"]
    assert rejection["code"] == "LIMIT_EXCEEDED" and rejection["violated"]
    assert 0 < rejection["safe_scale_factor"] < 1
    error = api.refused(
        "sea-state/apply", 422, "LIMIT_EXCEEDED", preflight_id=result["preflight_id"]
    )
    assert error["details"]["safe_scale_factor"] == rejection["safe_scale_factor"]
    # The suggestion is a complete request, and it passes.
    suggested = rejection["suggested_sea_state"]
    assert suggested["hs_m"] == pytest.approx(0.9 * rejection["safe_scale_factor"])
    assert api.ok("sea-state/preflight", **suggested)["accepted"] is True


@pytest.mark.parametrize(
    "change",
    [
        {"hs_m": -1},
        {"tp_s": None},
        {"spectrum": "tsunami"},
        {"unknown": 1},
        {"duration_s": 1e6},
        {"correction": "schaffer_2nd_order"},
        {"method": "noise"},  # a regular wave is not random
        {"spectrum": "jonswap", "frequency_bins": 10},
        {"spectrum": "jonswap", "method": "pink"},
        {"sample_rate_hz": 5},
        {"seed": 1, "random_seed": 2},
    ],
)
def test_bad_sea_states_are_refused(api, change):
    error = api.refused("sea-state/preflight", 422, "INVALID_MESSAGE", **{**MODERATE, **change})
    assert error["message"]


NOISE = {
    "spectrum": "ittc",
    "hs_m": 0.15,
    "tp_s": 2.5,
    "duration_s": 120.0,
    "method": "noise",
    "frequency_bins": 512,
    "random_seed": 99,
    "sample_rate_hz": 50.0,
}


def export(api, **params):
    return api.client.get("/api/v1/preflight/export.csv", params=params)


def test_preflight_answers_with_metrics_and_chart_data(api):
    result = api.ok("sea-state/preflight", **NOISE)
    assert result["accepted"] is True
    metrics = result["metrics"]
    assert metrics["calculated_hs_m"] == pytest.approx(0.15, rel=0.1)
    assert metrics["peak_period_s"] == pytest.approx(2.5)
    assert (metrics["sample_count"], metrics["dt_s"]) == (6001, 0.02)
    peaks = result["peaks"]
    assert metrics["peak_angle_deg"] == pytest.approx(math.degrees(peaks["angle"]["value"]))
    assert metrics["peak_velocity_deg_s"] == pytest.approx(
        math.degrees(peaks["velocity"]["value"])
    )
    assert result["preview_paddle_id"] == peaks["angle"]["paddle_ids"][0]
    names = ("preview_time_s", "preview_eta_m", "preview_paddle_angle_deg")
    assert len({len(result[name]) for name in names}) == 1
    assert 1000 < len(result["preview_time_s"]) <= 2000
    assert len(result["preview_freq_hz"]) == len(result["preview_spectrum_m2_hz"]) > 100
    loaded = api.ok("sea-state/apply", preflight_id=result["preflight_id"])["sea_state"]
    assert (loaded["method"], loaded["frequency_bins"], loaded["seed"]) == ("noise", 512, 99)


def test_export_gives_the_verified_record(api):
    result = api.ok("sea-state/preflight", **NOISE)
    response = export(api, preflight_id=result["preflight_id"])
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert "attachment" in response.headers["content-disposition"]
    lines = response.text.splitlines()
    assert lines[0] == f"time_s,elevation_m,paddle_{result['preview_paddle_id']}_angle_deg"
    assert len(lines) == 1 + result["metrics"]["sample_count"]
    assert export(api).text == response.text  # the newest one


def test_export_refuses_what_has_not_passed(api):
    assert export(api, preflight_id="nonsense").status_code == 404
    rejected = api.ok("sea-state/preflight", **OVER_LIMIT)
    assert len(rejected["preview_eta_m"]) > 0  # shown, but not exported
    assert rejected["metrics"]["peak_angle_deg"] > 15
    for params in ({}, {"preflight_id": rejected["preflight_id"]}):
        response = export(api, **params)
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "LIMIT_EXCEEDED"


def test_api_full_run_quick_stop_and_reset(api):
    preflight = api.ok("sea-state/preflight", **MODERATE)
    assert preflight["accepted"] and preflight["max_scale"] > 1
    assert set(preflight["peaks"]) == {"angle", "velocity", "acceleration", "neighbor_difference"}
    applied = api.ok("sea-state/apply", preflight_id=preflight["preflight_id"])
    assert applied["sea_state"]["hs_m"] == 0.15
    api.refused("motion/start", 409, "INVALID_STATE")
    api.refused("motion/start", 409, "INVALID_STATE", ramp_s=3.0)
    assert api.ok("motion/arm")["drives_enabled"] == 256
    api.refused("mode", 409, "INVALID_STATE", mode="shadow")
    api.refused("motion/start", 422, "INVALID_MESSAGE", ramp_s=1.0)
    assert api.ok("motion/start", ramp_s=3.0)["state"] == "RAMP_UP"
    api.wait("RUNNING")

    assert api.ok("motion/soft-stop")["state"] == "RAMP_DOWN"
    api.wait("ARMED")
    api.ok("motion/start", ramp_s=3.0)
    time.sleep(1.0)
    assert api.ok("motion/quick-stop")["state"] == "RAMP_DOWN"
    assert api.wait("FAULT")["reason"] == "quick_stop"
    assert api.ok("motion/reset")["state"] == "IDLE"
    time.sleep(0.5)
    status = api.status()
    assert status["state"] == "IDLE" and status["drives_enabled"] == 0
    api.refused("motion/start", 409, "INVALID_STATE")


def test_api_fault_injection(api):
    result = api.ok("faults/inject", paddle_id=42)
    assert result["injected"] == [{"paddle_id": 42, "kind": "drive_fault"}]
    status = api.wait("FAULT")
    assert "DRIVE_FAULT" in faults_by_id(status)[42]
    error = api.refused("motion/reset", 409, "INVALID_STATE")
    assert error["details"]["paddle_ids"] == [42]
    assert api.ok("faults/clear", paddle_id=42)["cleared"] == [42]
    assert api.ok("motion/reset")["faults"] == []
    api.refused("faults/inject", 422, "INVALID_MESSAGE", paddle_id=257)
    api.refused("faults/inject", 422, "INVALID_MESSAGE", paddle_id=1, kind="gremlins")


def test_api_reports_the_cia402_state_of_one_paddle(api):
    def paddle(paddle_id):
        return api.client.get(f"/api/v1/paddles/{paddle_id}")

    drive = paddle(65).json()["result"]
    assert (drive["segment"], drive["axis_index"]) == (2, 1)
    assert drive["drive_state"] == "SWITCH_ON_DISABLED" and drive["names"] == []
    api.ok("motion/arm")
    assert paddle(65).json()["result"]["drive_state"] == "OPERATION_ENABLED"
    api.ok("faults/inject", paddle_id=65)
    api.wait("FAULT")
    drive = paddle(65).json()["result"]
    assert drive["drive_state"] == "FAULT" and "DRIVE_FAULT" in drive["names"]
    assert drive["drive_error_code"] != 0
    assert paddle(0).status_code == paddle(257).status_code == 422


def test_live_mode_is_blocked_by_the_shipped_config(api):
    error = api.refused("mode", 403, "NOT_COMMISSIONED", mode="live")
    assert "limits_verified" in error["message"] and "kinematics_verified" in error["message"]
    assert api.status()["mode"] == "shadow"
    assert api.ok("mode", mode="shadow")["mode"] == "shadow"


@pytest.fixture
def live_config_path(tmp_path):
    schema = DEFAULT_CONFIG_PATH.with_name("basin_config.schema.json")
    (tmp_path / schema.name).write_bytes(schema.read_bytes())
    path = tmp_path / "basin_config.json"
    path.write_text(json.dumps(live_config()), encoding="utf-8")
    return path


def test_mode_toggle_with_a_commissioned_config(live_config_path, plc, tmp_path):
    def driver(basin, config) -> MotionDriver:
        return TwinCatAdsDriver(basin, config, connect=lambda *a: plc)

    app = create_app(
        live_config_path,
        live_driver=driver,
        database=tmp_path / "test.sqlite3",
        recordings=tmp_path / "recordings",
    )
    with TestClient(app, base_url="http://127.0.0.1:8080") as client:
        api = Api(client)
        api.ok("awa", enabled=True)
        api.refused("mode", 409, "INVALID_STATE", mode="live")
        assert not plc.is_open
        api.ok("awa", enabled=False)
        plc.offline = True
        api.refused("mode", 503, "HARDWARE_UNAVAILABLE", mode="live")
        plc.offline = False
        live = api.ok("mode", mode="live")
        assert (live["mode"], live["simulated"]) == ("live", False)
        assert api.ok("motion/arm")["state"] == "ARMED"
        api.refused("mode", 409, "INVALID_STATE", mode="shadow")
        api.ok("motion/disarm")
        shadow = api.ok("mode", mode="shadow")
        assert (shadow["mode"], shadow["simulated"]) == ("shadow", True)
        assert not plc.is_open


def test_telemetry_stream_is_60_hz_with_all_fields(api):
    with api.telemetry() as socket:
        assert socket.accepted_subprotocol == "wavetwin.v1"
        hello = json.loads(socket.receive_text())
        assert hello["type"] == "hello"
        assert hello["data"]["config"]["paddle_count"] == 256
        assert [s["synchronised"] for s in hello["data"]["segments"]] == [True] * 4

        first = next_frame(socket)
        begun, last = time.perf_counter(), first
        while time.perf_counter() - begun < 2.0:
            last = next_frame(socket)
        elapsed = time.perf_counter() - begun
        produced = int(last["header"]["seq"] - first["header"]["seq"]) / elapsed
        assert produced == pytest.approx(60, rel=0.1)
        header = last["header"]
        span = int(header["dc_time_ns"] - first["header"]["dc_time_ns"]) * 1e-9
        assert span == pytest.approx(elapsed, rel=0.1)
        assert header["header_bytes"] == HEADER.itemsize == 96
        assert last.nbytes == 96 + 20 * 256
        assert header["config_crc32"] == load_basin().config_crc32
        assert header["system_flags"] == FLAG_SYNCHRONISED | FLAG_SAFETY_CLOSED | FLAG_SIMULATED


def test_telemetry_shows_motion_faults_and_segments(api):
    preflight = api.ok("sea-state/preflight", **MODERATE)
    api.ok("sea-state/apply", preflight_id=preflight["preflight_id"])
    api.ok("awa", enabled=True)
    with api.telemetry() as socket:
        api.ok("motion/arm")
        assert next_json(socket, "state")["data"]["state"] == "ARMED"
        api.ok("motion/start", ramp_s=3.0)
        api.wait("RUNNING")
        while next_frame(socket)["header"]["system_state"] != SystemState.RUNNING:
            pass
        frame = next_frame(socket)
        assert frame["header"]["system_flags"] & FLAG_AWA_ACTIVE
        assert frame["header"]["drives_operational"] == 256
        for name in ("actual_angle", "target_angle", "torque_load", "awa_force"):
            assert np.ptp(frame[name]) > 0, name
        np.testing.assert_allclose(
            frame["actual_angle"], frame["target_angle"], atol=math.radians(0.5)
        )

        api.ok("faults/inject", paddle_id=200, kind="comm_lost")
        fault = next_json(socket, "fault")["data"]
        assert fault["paddle_id"] == 200 and "COMM_LOST" in fault["names"]
        segments = next_json(socket, "segments")["data"]["segments"]
        assert [s["synchronised"] for s in segments] == [True, True, True, False]
        for _ in itertools.repeat(None, 200):
            frame = next_frame(socket)
            if frame["fault_flags"][199]:
                break
        assert np.flatnonzero(frame["fault_flags"]).tolist() == [199]


def test_websocket_accepts_only_heartbeats(api):
    with api.telemetry() as socket:
        socket.send_text(json.dumps({"v": 1, "type": "heartbeat", "id": "a"}))
        reply = next_json(socket, "reply")
        assert reply["id"] == "a" and reply["data"]["ok"]
        for text in ("not json", "[]", json.dumps({"v": 1, "type": "motion.start", "id": "b"})):
            socket.send_text(text)
            assert next_json(socket, "reply")["data"]["error"]["code"] == "INVALID_MESSAGE"


@pytest.mark.parametrize(
    "headers",
    [{"origin": "http://evil.example"}, {"origin": "null"}, {"host": "evil.example:8080"}],
)
def test_other_web_sites_cannot_send_commands(server, headers):
    assert server.post("/api/v1/motion/quick-stop", headers=headers).status_code == 403
    assert Api(server).status()["state"] == "IDLE"
    with (
        pytest.raises(WebSocketDisconnect),
        server.websocket_connect("ws://127.0.0.1:8080/ws/v1", headers=dict(headers)),
    ):
        pass


def test_own_pages_are_accepted_with_the_content_policy(server):
    response = server.get("/api/v1/status", headers={"origin": "http://127.0.0.1:8080"})
    assert response.status_code == 200
    assert "default-src 'self'" in response.headers["content-security-policy"]


@pytest.mark.asyncio
async def test_a_slow_client_loses_frames_but_no_messages():
    client = Client()
    for i in range(5):
        client.put_frame(bytes([i]))
        client.put_message(str(i))
    assert [await client.get() for _ in range(6)] == ["0", "1", "2", "3", "4", b"\x04"]


def test_accepted_sea_state_close_to_the_limits_runs_in_shadow_mode(basin):
    """The virtual drives must be able to follow whatever preflight accepts."""
    synthesizer = WaveSynthesizer(basin)
    refused = synthesizer.synthesize(SeaState(**OVER_LIMIT))
    accepted = synthesizer.synthesize(refused.suggested_sea_state())
    rig = Rig(basin)
    rig.run_waves(accepted)
    rig.supervisor.run_ticks(30000)
    assert rig.supervisor.state is SystemState.RUNNING, rig.supervisor.status()["faults"]


def test_basin_with_another_paddle_count():
    config = copy.deepcopy(CONFIG)
    config["paddle_count"] = 10
    config["paddles"] = config["paddles"][:10]
    config["paddles"][-1]["right_neighbor_id"] = None
    rig = Rig(basin_from_config(config), config)
    rig.do(rig.supervisor.arm)
    rig.supervisor.run_ticks(20)
    assert len(decode_frame(rig.frames[-1])["actual_angle"]) == 10
