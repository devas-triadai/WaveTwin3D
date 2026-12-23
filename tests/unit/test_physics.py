"""Unit tests for backend/physics."""

from __future__ import annotations

import copy
import csv
import json
import math

import netCDF4
import numpy as np
import pytest
from physics import (
    ConfigError,
    LimitViolation,
    OchiHubbleMode,
    PaddleTrajectory,
    SeaState,
    SecondOrderHooks,
    WaveSynthesizer,
    basin_from_config,
    biesel,
    load_basin,
    spectra,
)
from physics.basin import DEFAULT_CONFIG_PATH
from physics.dispersion import (
    DispersionConvergenceError,
    angular_frequency,
    wavenumber,
)
from scipy.integrate import quad
from scipy.optimize import brentq

G = 9.81
CONFIG = json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def basin():
    return load_basin()


@pytest.fixture(scope="module")
def synth(basin):
    return WaveSynthesizer(basin)


def config_with(count=None, paddle=None, **defaults):
    """The default config with changed paddle defaults, count or paddle entries."""
    config = copy.deepcopy(CONFIG)
    config["paddle_defaults"].update(defaults)
    if count is not None:
        pitch = config["basin"]["width_m"] / count
        config["paddle_count"] = count
        config["paddle_defaults"]["width_m"] = 0.98 * pitch
        config["paddles"] = [
            {
                "id": i + 1,
                "x_m": (i + 0.5) * pitch - config["basin"]["width_m"] / 2,
                "y_m": 0.0,
                "wall_normal": [0.0, 1.0],
                "right_neighbor_id": i + 2 if i + 1 < count else None,
                "ethercat": {"segment": 1, "axis_index": i + 1},
            }
            for i in range(count)
        ]
    for index, changes in (paddle or {}).items():
        config["paddles"][index].update(changes)
    return config


def synth_with(second_order=None, **kwargs):
    return WaveSynthesizer(basin_from_config(config_with(**kwargs)), second_order)


def fit_phasor(time, signal, *omegas):
    """Complex amplitudes of exp(i omega t) by a joint least-squares fit.

    Shape (frequencies, columns), or (columns,) for a single frequency.
    """
    phase = np.outer(time, omegas)
    design = np.hstack([np.cos(phase), -np.sin(phase)])
    solution = np.linalg.lstsq(design, signal, rcond=None)[0]
    real, imag = np.split(solution, 2)
    return np.squeeze(real + 1j * imag, axis=0) if len(omegas) == 1 else real + 1j * imag


# --- Dispersion ------------------------------------------------------------


class TestDispersion:
    def test_residual_from_shallow_to_deep(self):
        omega = np.logspace(-4, 2, 400)[:, None]
        depth = np.array([0.1, 1.8, 3.0, 50.0])
        k = wavenumber(omega, depth)
        assert k.shape == (400, 4)
        np.testing.assert_allclose(
            G * k * np.tanh(k * depth), np.broadcast_to(omega**2, k.shape), rtol=1e-12
        )

    @pytest.mark.parametrize("period", [0.7, 1.5, 2.5, 6.0, 20.0])
    def test_matches_bracketing_root_finder(self, period):
        w = 2 * math.pi / period
        expected = brentq(
            lambda k: G * k * math.tanh(k * 1.8) - w**2, 1e-6, 100, xtol=1e-14, rtol=1e-14
        )
        assert float(wavenumber(w, 1.8)) == pytest.approx(expected, rel=1e-11)

    def test_deep_and_shallow_limits(self):
        assert float(wavenumber(10.0, 50.0)) == pytest.approx(100 / G, rel=1e-12)
        assert float(wavenumber(1e-3, 1.8)) == pytest.approx(1e-3 / math.sqrt(G * 1.8), rel=1e-6)

    def test_round_trip_and_zero(self):
        k = np.array([0.0, 0.3, 5.0])
        np.testing.assert_allclose(wavenumber(angular_frequency(k, 1.8), 1.8), k, rtol=1e-12)

    def test_converges_quickly(self):
        wavenumber(np.logspace(-3, 2, 2000), 1.8, max_iterations=5)

    def test_reports_non_convergence(self):
        with pytest.raises(DispersionConvergenceError):
            wavenumber(2.0, 1.8, max_iterations=1)

    @pytest.mark.parametrize("omega, depth", [(-1, 1), (np.nan, 1), (np.inf, 1), (1, 0), (1, -2)])
    def test_rejects_bad_input(self, omega, depth):
        with pytest.raises(ValueError):
            wavenumber(omega, depth)


# --- Biesel ----------------------------------------------------------------


class TestBiesel:
    @pytest.mark.parametrize("d", [0.0, 0.15, 0.9, 1.7])
    @pytest.mark.parametrize("k", [0.05, 0.6, 2.0, 8.0])
    def test_matches_direct_depth_integral(self, k, d):
        """H/S = 4 sinh(kh) k int f(z) cosh(k(z+h)) dz / (sinh 2kh + 2kh)."""
        h = 1.8
        lever = h - d
        integral, _ = quad(
            lambda z: (1 + z / lever) * math.cosh(k * (z + h)), -lever, 0, epsabs=0, epsrel=1e-12
        )
        expected = 4 * math.sinh(k * h) * k * integral / (math.sinh(2 * k * h) + 2 * k * h)
        assert float(biesel.height_to_stroke_ratio(k, h, d)) == pytest.approx(expected, rel=1e-10)

    def test_floor_hinge_is_classic_formula(self):
        kh = np.linspace(0.2, 10, 50)
        classic = (
            4 * np.sinh(kh) / kh * (kh * np.sinh(kh) - np.cosh(kh) + 1) / (np.sinh(2 * kh) + 2 * kh)
        )
        np.testing.assert_allclose(
            biesel.height_to_stroke_ratio(kh / 1.8, 1.8, 0.0), classic, rtol=1e-11
        )

    def test_continuous_as_hinge_reaches_floor(self):
        k = np.array([0.3, 1.0, 4.0])
        np.testing.assert_allclose(
            biesel.height_to_stroke_ratio(k, 1.8, 1e-9),
            biesel.height_to_stroke_ratio(k, 1.8, 0.0),
            rtol=1e-8,
        )

    @pytest.mark.parametrize("d", [0.0, 0.15, 1.0])
    def test_shallow_limit(self, d):
        k = 1e-5
        assert float(biesel.height_to_stroke_ratio(k, 1.8, d)) == pytest.approx(
            k * (1.8 - d) / 2, rel=1e-8
        )

    @pytest.mark.parametrize("d", [0.0, 0.15, 1.0])
    def test_deep_limit_without_overflow(self, d):
        k, lever = 1e4, 1.8 - d
        ratio = float(biesel.height_to_stroke_ratio(k, 1.8, d))
        assert ratio == pytest.approx(2 * (1 - 1 / (k * lever)), rel=1e-10)

    def test_raised_hinge_needs_more_stroke(self):
        ratio = biesel.height_to_stroke_ratio(0.8, 1.8, np.linspace(0, 1.7, 30))
        assert np.all(np.diff(ratio) < 0)

    def test_angle_conversion(self):
        assert float(biesel.stroke_from_angle(math.radians(15), 1.65)) == pytest.approx(
            3.3 * math.tan(math.radians(15))
        )
        angles = np.radians([1, 11, 24])
        np.testing.assert_allclose(
            biesel.angle_from_stroke(biesel.stroke_from_angle(angles, 1.65), 1.65), angles
        )

    def test_architecture_reference_values(self):
        """ARCHITECTURE.md section 1.1: about 11.6 deg for 0.45 m, 20.8 deg for 0.84 m."""
        angle = np.degrees(biesel.angle_for_wave_height([0.45, 0.84], 2 * math.pi / 2.5, 1.8, 0.15))
        np.testing.assert_allclose(angle, [11.6, 20.8], atol=0.15)

    @pytest.mark.parametrize(
        "k, h, d", [(1, 1.8, 1.8), (1, 1.8, -0.1), (0, 1.8, 0), (1, 0, 0), (np.nan, 1, 0)]
    )
    def test_rejects_bad_geometry(self, k, h, d):
        with pytest.raises(ValueError):
            biesel.height_to_stroke_ratio(k, h, d)


class TestSecondOrderHooks:
    omega = np.array([2.0, 2.5, 3.0])
    k = wavenumber(omega, 1.8)
    a = np.array([[0.05 + 0.01j, 0.02j], [0.03, 0.01 - 0.02j], [0.04j, 0.03 + 0j]])

    def displacement(self, hooks):
        return biesel.second_order_displacement(
            hooks,
            omega=self.omega,
            k=self.k,
            beta=np.zeros(3),
            amplitude_at_paddle=self.a,
            depth=1.8,
            hinge_height=0.15,
        )

    def test_matches_explicit_double_sum(self):
        hooks = SecondOrderHooks(
            sub=lambda p: 0.3 * p.omega_n - 0.1j * p.k_m, super=lambda p: p.omega_n * p.omega_m
        )
        omega, x2 = self.displacement(hooks)
        t = np.linspace(0, 20, 300)
        actual = np.real(np.exp(1j * np.outer(t, omega)) @ x2)

        expected = np.zeros((300, 2))
        w = self.omega
        for m in range(3):
            for n in range(m, 3):
                delta = 0.5 if n == m else 1.0
                up = -1j * delta * w[n] * w[m] * self.a[n] * self.a[m]
                expected += np.real(np.exp(1j * (w[n] + w[m]) * t)[:, None] * up)
                if n > m:
                    down = -1j * (0.3 * w[n] - 0.1j * self.k[m]) * self.a[n] * np.conj(self.a[m])
                    expected += np.real(np.exp(1j * (w[n] - w[m]) * t)[:, None] * down)
        np.testing.assert_allclose(actual, expected, atol=1e-14)
        # 0.5 appears twice as a difference and 5.0 twice as a sum: merged.
        np.testing.assert_allclose(omega, [0.5, 1.0, 4.0, 4.5, 5.0, 5.5, 6.0])

    def test_bands_are_independent_and_metadata_is_passed(self):
        seen = []

        def hook(pairs):
            seen.append(pairs)
            return np.ones(len(pairs.omega_n))

        omega, _ = self.displacement(SecondOrderHooks(sub=hook))
        assert omega.max() < self.omega.min()
        assert seen[0].kind == "sub"
        assert seen[0].hinge_height == 0.15
        assert np.all(seen[0].omega_n > seen[0].omega_m)

    def test_rejects_bad_hooks(self):
        with pytest.raises(ValueError):
            SecondOrderHooks()
        with pytest.raises(ValueError):
            self.displacement(SecondOrderHooks(super=lambda p: np.nan * p.k_n))

    def test_requested_correction_is_never_silently_skipped(self, synth):
        with pytest.raises(NotImplementedError):
            synth.synthesize(SeaState("regular", 5, 0.1, 2.5, correction="schaffer_2nd_order"))

    def test_correction_reaches_the_paddles_and_grows_with_height_squared(self):
        corrected = synth_with(SecondOrderHooks(super=lambda p: 0.7 * np.ones(len(p.k_n))))
        w = 2 * math.pi / 2.5
        found = []
        for height in (0.05, 0.1):
            sea = SeaState("regular", 10, height, 2.5, 20.0, correction="schaffer_2nd_order")
            result = corrected.synthesize(sea)
            assert result.accepted
            x = np.tan(result.angle) * 1.65
            found.append(np.abs(fit_phasor(result.time, x, w, 2 * w)[1]))
        np.testing.assert_allclose(found[0], 0.5 * 0.7 * 0.025**2, rtol=1e-6)
        np.testing.assert_allclose(found[1], 4 * found[0], rtol=1e-6)


# --- Spectra ---------------------------------------------------------------


OMEGA = np.linspace(0, 60, 200_001)
SWELL = OchiHubbleMode(0.3, 4.0, 3.0)
WIND_SEA = OchiHubbleMode(0.2, 1.8, 1.2)


def significant_height(density):
    return 4 * math.sqrt(np.trapezoid(density, OMEGA))


class TestSpectra:
    @pytest.mark.parametrize("gamma", [1.0, 2.0, 3.3, 7.0])
    def test_jonswap_energy_and_peak(self, gamma):
        s = spectra.jonswap(OMEGA, 0.45, 2.5, gamma)
        assert significant_height(s) == pytest.approx(0.45, rel=1e-4)
        assert OMEGA[np.argmax(s)] == pytest.approx(2 * math.pi / 2.5, rel=1e-3)

    def test_gamma_is_the_peak_enhancement(self):
        wp = 2 * math.pi / 2.5
        w = np.array([wp, 3 * wp])  # enhancement is gamma at the peak and 1 far from it
        ratio = spectra.jonswap(w, 0.45, 2.5, 3.3) / spectra.pierson_moskowitz(w, 0.45, 2.5)
        assert ratio[0] / ratio[1] == pytest.approx(3.3, rel=1e-9)

    def test_pierson_moskowitz(self):
        s = spectra.pierson_moskowitz(OMEGA, 0.3, 2.0)
        assert significant_height(s) == pytest.approx(0.3, rel=1e-4)
        np.testing.assert_allclose(s, spectra.jonswap(OMEGA, 0.3, 2.0, 1.0), rtol=1e-8)
        w, wp = 4.0, math.pi
        explicit = 5 / 16 * 0.3**2 * wp**4 / w**5 * math.exp(-1.25 * (wp / w) ** 4)
        assert float(spectra.pierson_moskowitz(w, 0.3, 2.0)) == pytest.approx(explicit)

    def test_ochi_hubble(self):
        s = spectra.ochi_hubble(OMEGA, SWELL, WIND_SEA)
        assert significant_height(s) == pytest.approx(math.hypot(0.3, 0.2), rel=1e-4)
        interior = s[1:-1]
        peaks = OMEGA[1:-1][(interior > s[:-2]) & (interior > s[2:])]
        np.testing.assert_allclose(peaks, [2 * math.pi / 4.0, 2 * math.pi / 1.8], rtol=0.02)

    def test_zero_frequency_and_validation(self):
        assert spectra.jonswap(0.0, 1, 2) == 0
        for bad in [(0, 2, 3), (1, 0, 3), (1, 2, 0.5), (np.nan, 2, 3)]:
            with pytest.raises(ValueError):
                spectra.jonswap(1.0, *bad)

    @pytest.mark.parametrize("s", [1, 4, 25])
    def test_spreading_integrates_to_one(self, s):
        theta = np.linspace(-np.pi, np.pi, 20001)
        d = spectra.cos2s_spreading(theta, 0.4, s)
        assert np.trapezoid(d, theta) == pytest.approx(1, abs=1e-6)
        assert theta[np.argmax(d)] == pytest.approx(0.4, abs=1e-3)
        assert np.all(d[np.abs(theta - 0.4) > np.pi / 2] == 0)

    def test_sampled_directions_follow_the_distribution(self):
        delta = spectra.sample_directions(2000, 0.3, 4, np.random.default_rng(1)) - 0.3
        assert np.mean(delta) == pytest.approx(0, abs=2e-3)
        assert np.mean(np.sin(delta) ** 2) == pytest.approx(1 / (2 * 4 + 2), rel=0.01)

    def test_sampled_directions_respect_the_allowed_range(self):
        theta = spectra.sample_directions(500, 1.2, 1, np.random.default_rng(1), lambda d: d < 1.5)
        assert theta.max() <= 1.5


# --- Config ----------------------------------------------------------------


class TestBasin:
    def test_default_config(self, basin):
        assert basin.paddle_count == CONFIG["paddle_count"] == 256
        np.testing.assert_allclose(basin.hinge_height, 0.15)
        np.testing.assert_allclose(basin.max_angle, math.radians(15))
        assert len(basin.neighbor_pairs) == 255

    def test_per_paddle_override_and_lower_neighbor_limit(self):
        basin = basin_from_config(
            config_with(paddle={3: {"overrides": {"neighbor_differential_limit_deg": 1.0}}})
        )
        np.testing.assert_allclose(np.degrees(basin.max_neighbor_difference[1:5]), [3, 1, 1, 3])

    @pytest.mark.parametrize(
        "config",
        [
            {**CONFIG, "paddle_count": 255},
            config_with(hinge_depth_m=1.9),
            config_with(width_m=0.2),
            config_with(paddle={0: {"wall_normal": [0.0, 0.9]}}),
            config_with(paddle={0: {"right_neighbor_id": 1}}),
            config_with(paddle={0: {"right_neighbor_id": 3}}),
            config_with(paddle={0: {"id": 7}}),
        ],
    )
    def test_rejects_inconsistent_config(self, config):
        with pytest.raises(ConfigError):
            basin_from_config(config)

    def test_schema_is_enforced(self, tmp_path):
        schema = DEFAULT_CONFIG_PATH.with_name("basin_config.schema.json")
        (tmp_path / schema.name).write_bytes(schema.read_bytes())
        bad = config_with(max_angle_deg=90)
        (tmp_path / "bad.json").write_text(json.dumps(bad), encoding="utf-8")
        with pytest.raises(ConfigError, match="max_angle_deg"):
            load_basin(tmp_path / "bad.json")


# --- Synthesizer -----------------------------------------------------------


class TestPaddleMotion:
    @pytest.mark.parametrize("direction", [-40.0, 0.0, 25.0, 60.0])
    def test_256_paddle_snake(self, synth, basin, direction):
        height, period = 0.2, 2.5
        result = synth.synthesize(SeaState("regular", 10, height, period, direction))
        assert isinstance(result, PaddleTrajectory)
        assert result.angle.shape == (1001, 256)

        w = 2 * math.pi / period
        k = float(wavenumber(w, 1.8))
        phasor = fit_phasor(result.time, np.tan(result.angle) * 1.65, w)

        # Neighbours differ by exactly k sin(beta) times the pitch, all along the wall.
        pitch = 30 / 256
        shift = np.angle(phasor[1:] / phasor[:-1])
        np.testing.assert_allclose(shift, -k * math.sin(math.radians(direction)) * pitch, atol=1e-9)
        # End to end, the accumulated phase spans the whole wall.
        total = np.unwrap(np.angle(phasor))
        assert total[-1] - total[0] == pytest.approx(
            -k * math.sin(math.radians(direction)) * 255 * pitch, abs=1e-7
        )
        ratio = float(biesel.height_to_stroke_ratio(k, 1.8, 0.15))
        expected = height / 2 / ratio * math.cos(math.radians(direction))
        np.testing.assert_allclose(np.abs(phasor), expected, rtol=1e-9)

    def test_positive_direction_reaches_positive_x_last(self, synth):
        result = synth.synthesize(SeaState("regular", 2.5, 0.2, 2.5, 30.0))
        crest = result.time[np.argmax(result.angle[:, 100:106], axis=0)]
        assert np.all(np.diff(crest) >= 0) and crest[-1] > crest[0]

    def test_wave_is_in_phase_with_flap_velocity(self, synth):
        """The regular wave crest is at the wall at t = 0, so the flap moves inward fastest."""
        result = synth.synthesize(SeaState("regular", 2.5, 0.2, 2.5))
        np.testing.assert_allclose(result.angle[0], 0, atol=1e-12)
        assert np.all(result.velocity[0] > 0)
        np.testing.assert_allclose(result.velocity[0], result.velocity.max(axis=0))

    def test_velocity_and_acceleration_are_derivatives(self, synth):
        sea = SeaState("jonswap", 1, 0.1, 2.5, 25.0, spreading_s=4, seed=3)
        t = np.arange(4001) / 2000
        result = synth.synthesize(sea, time=t)
        numeric = np.gradient(result.angle, t, axis=0)[1:-1]
        np.testing.assert_allclose(result.velocity[1:-1], numeric, atol=1e-5)
        acceleration = np.gradient(result.velocity, t, axis=0)[1:-1]
        assert result.report.peaks["acceleration"].value == pytest.approx(
            np.abs(acceleration).max(), rel=1e-3
        )

    @pytest.mark.parametrize(
        "sea, hs",
        [
            (SeaState("jonswap", 60, 0.15, 2.5, spreading_s=4), 0.15),
            (SeaState("pierson_moskowitz", 60, 0.15, 2.5), 0.15),
            (SeaState("ochi_hubble", 60, swell=SWELL, wind_sea=WIND_SEA), math.hypot(0.3, 0.2)),
        ],
    )
    def test_components_carry_the_requested_energy(self, synth, sea, hs):
        waves = synth.components(sea)
        assert 4 * math.sqrt(np.sum(np.abs(waves.amplitude) ** 2) / 2) == pytest.approx(
            hs, rel=1e-12
        )

    def test_seed_controls_the_realisation(self, synth):
        def run(seed):
            return synth.synthesize(
                SeaState("jonswap", 5, 0.1, 2.5, spreading_s=4, seed=seed)
            ).angle

        np.testing.assert_array_equal(run(5), run(5))
        assert not np.allclose(run(5), run(6))

    def test_paddle_count_comes_from_config(self):
        result = synth_with(count=184).synthesize(SeaState("regular", 5, 0.2, 2.5, 25.0))
        assert result.accepted and result.angle.shape[1] == 184

    def test_each_paddle_uses_its_own_hinge(self):
        result = synth_with(paddle={0: {"overrides": {"hinge_depth_m": 1.2}}}).synthesize(
            SeaState("regular", 5, 0.05, 2.5)
        )
        w = 2 * math.pi / 2.5
        expected = biesel.angle_for_wave_height(0.05, w, 1.8, [0.6, 0.15])
        np.testing.assert_allclose(result.angle[:, :2].max(axis=0), expected, rtol=1e-3)

    def test_wall_normals_set_local_obliqueness(self):
        # One paddle faces the wave 60 deg off, another faces away.
        angle = math.radians(60)
        s = synth_with(
            paddle={
                0: {"wall_normal": [math.sin(angle), math.cos(angle)], "right_neighbor_id": None},
                1: {"wall_normal": [0.0, -1.0], "right_neighbor_id": None},
            }
        )
        result = s.synthesize(SeaState("regular", 5, 0.05, 2.5))
        peak = np.abs(np.tan(result.angle)).max(axis=0)
        assert peak[0] == pytest.approx(0.5 * peak[2], rel=1e-9)
        assert peak[1] == 0


class TestLimits:
    def assert_consistent(self, synth, violation):
        assert isinstance(violation, LimitViolation)
        assert violation.accepted is False
        assert violation.code == "LIMIT_EXCEEDED"
        assert 0 < violation.suggested_scale < violation.report.max_scale < 1
        assert violation.suggested_scale > 0.97 * violation.report.max_scale
        assert synth.synthesize(violation.suggested_sea_state()).accepted
        sea, limit = violation.sea_state, violation.report.max_scale
        assert synth.synthesize(sea.scaled(limit)).accepted
        assert not synth.synthesize(sea.scaled(limit * 1.0001)).accepted

    def test_mockup_sea_state_is_rejected(self, synth):
        """ARCHITECTURE.md finding 6."""
        violation = synth.synthesize(SeaState("jonswap", 120, 0.45, 2.5, seed=12345))
        self.assert_consistent(synth, violation)
        assert "angle" in violation.report.violated
        assert violation.report.peaks["angle"].value > math.radians(15)

    def test_rejection_is_structured_and_has_no_motion(self, synth):
        violation = synth.synthesize(SeaState("regular", 5, 0.84, 2.5))
        self.assert_consistent(synth, violation)
        assert not hasattr(violation, "angle") and not hasattr(violation, "to_csv")
        data = json.loads(json.dumps(violation.to_dict()))
        assert data["code"] == "LIMIT_EXCEEDED" and data["accepted"] is False
        assert data["violated"] == ["angle"]
        assert set(data["report"]["peaks"]) == {
            "angle",
            "velocity",
            "acceleration",
            "neighbor_difference",
        }
        assert f"{violation.suggested_scale:g}" in violation.message

    def test_max_scale_for_regular_wave_is_analytic(self, synth):
        violation = synth.synthesize(SeaState("regular", 5, 0.84, 2.5))
        k = wavenumber(2 * math.pi / 2.5, 1.8)
        limit_height = (
            2 * 1.65 * math.tan(math.radians(15)) * biesel.height_to_stroke_ratio(k, 1.8, 0.15)
        )
        # Knots at 100 Hz can miss the true crest by a fraction of a sample.
        assert violation.report.max_scale * 0.84 == pytest.approx(float(limit_height), rel=1e-3)

    def test_boundary(self, synth):
        w = 2 * math.pi / 2.5
        k = wavenumber(w, 1.8)
        height = float(
            biesel.stroke_from_angle(math.radians(15), 1.65)
            * biesel.height_to_stroke_ratio(k, 1.8, 0.15)
        )
        under = synth.synthesize(SeaState("regular", 5, height * 0.999, 2.5))
        assert under.accepted
        # Accepted motion is passed through at full size, not flattened at the limit.
        assert np.abs(under.angle).max() == pytest.approx(math.radians(15), rel=2e-3)
        assert not synth.synthesize(SeaState("regular", 5, height * 1.002, 2.5)).accepted

    @pytest.mark.parametrize(
        "name, changes",
        [
            ("velocity", {"max_angular_velocity_deg_s": 5.0}),
            ("acceleration", {"max_angular_acceleration_deg_s2": 10.0}),
            ("neighbor_difference", {"neighbor_differential_limit_deg": 0.2}),
        ],
    )
    def test_every_configured_limit_is_enforced(self, name, changes):
        s = synth_with(**changes)
        violation = s.synthesize(SeaState("regular", 5, 0.2, 2.0, 40.0))
        self.assert_consistent(s, violation)
        assert violation.report.violated == (name,)

    def test_one_weak_paddle_rejects_the_sea_state(self):
        s = synth_with(paddle={41: {"overrides": {"max_angle_deg": 2.0}}})
        violation = s.synthesize(SeaState("regular", 5, 0.2, 2.5))
        self.assert_consistent(s, violation)
        assert violation.report.peaks["angle"].paddle_ids == (42,)

    def test_scale_accounts_for_second_order(self):
        s = synth_with(SecondOrderHooks(super=lambda p: 3.0 * np.ones(len(p.k_n))))
        violation = s.synthesize(SeaState("regular", 5, 0.84, 2.5, correction="schaffer_2nd_order"))
        self.assert_consistent(s, violation)

    def test_accepted_report_has_headroom(self, synth):
        result = synth.synthesize(SeaState("regular", 5, 0.2, 2.5))
        assert result.report.violated == ()
        assert result.report.max_scale > 1
        assert result.report.peaks["angle"].value == pytest.approx(np.abs(result.angle).max())


class TestSeaStateValidation:
    @pytest.mark.parametrize(
        "kwargs",
        [
            {"spectrum": "sine", "hs_m": 1, "tp_s": 1},
            {"spectrum": "jonswap", "hs_m": 0.1},
            {"spectrum": "jonswap", "hs_m": -0.1, "tp_s": 2},
            {"spectrum": "jonswap", "hs_m": math.nan, "tp_s": 2},
            {"spectrum": "regular", "hs_m": 0.1, "tp_s": 2, "spreading_s": 4},
            {"spectrum": "ochi_hubble", "hs_m": 0.1, "tp_s": 2},
            {"spectrum": "jonswap", "hs_m": 0.1, "tp_s": 2, "correction": "third"},
        ],
    )
    def test_rejects_bad_fields(self, kwargs):
        with pytest.raises(ValueError):
            SeaState(duration_s=10, **kwargs)

    def test_from_protocol_dict(self):
        data = {
            "spectrum": "jonswap", "hs_m": 0.45, "tp_s": 2.5, "direction_deg": 25.0, "gamma": 3.3,
            "spreading_s": 4, "correction": "schaffer_2nd_order", "seed": 12345, "duration_s": 600,
        }  # fmt: skip
        assert SeaState.from_dict(data).seed == 12345
        with pytest.raises(ValueError, match="hs"):
            SeaState.from_dict({**data, "hs": 1})

    def test_impossible_waves_raise(self, synth):
        with pytest.raises(ValueError, match="faces"):
            synth.synthesize(SeaState("regular", 5, 0.1, 2.5, 120.0))
        with pytest.raises(ValueError, match="pitch"):
            synth.synthesize(SeaState("regular", 5, 0.001, 0.3))
        with pytest.raises(ValueError, match="increasing"):
            synth.synthesize(SeaState("regular", 5, 0.1, 2.5), time=[1, 0])


@pytest.fixture(scope="module")
def trajectory(synth):
    result = synth.synthesize(SeaState("jonswap", 3, 0.1, 2.5, 25.0, spreading_s=4))
    assert result.accepted
    return result


class TestExport:
    @pytest.mark.parametrize("quantity", ["angle", "velocity"])
    def test_csv_round_trip(self, trajectory, tmp_path, quantity):
        path = tmp_path / "out.csv"
        trajectory.to_csv(path, quantity)
        with open(path, newline="", encoding="utf-8") as file:
            header = next(csv.reader(file))
        assert header[0] == "time_s" and len(header) == 257
        assert header[1].startswith(quantity) and header[-1].endswith("_p256")
        data = np.loadtxt(path, delimiter=",", skiprows=1)
        np.testing.assert_allclose(data[:, 0], trajectory.time, atol=1e-9)
        np.testing.assert_allclose(data[:, 1:], getattr(trajectory, quantity), rtol=1e-9)

    def test_hdf5_round_trip(self, trajectory, tmp_path):
        path = tmp_path / "out.h5"
        trajectory.to_hdf5(path)
        assert path.read_bytes()[:8] == b"\x89HDF\r\n\x1a\n"
        with netCDF4.Dataset(str(path)) as file:
            np.testing.assert_array_equal(file["angle"][:], trajectory.angle)
            np.testing.assert_array_equal(file["velocity"][:], trajectory.velocity)
            np.testing.assert_array_equal(file["time"][:], trajectory.time)
            assert file["paddle_id"][-1] == 256
            assert SeaState.from_dict(json.loads(file.sea_state_json)) == trajectory.sea_state
            assert file.config_crc32 == trajectory.basin.config_crc32
            assert json.loads(file.preflight_json)["accepted"] is True
