"""Unit tests: ITTC spectrum, white-noise synthesis, and the record shown before approval."""

from __future__ import annotations

import io
import math

import numpy as np
import pytest
from physics import (
    LimitViolation,
    OchiHubbleMode,
    SeaState,
    WaveSynthesizer,
    load_basin,
    parse_wave_data,
    spectra,
)
from physics.record import PREVIEW_POINTS, envelope_rows, sum_components
from schemas import SeaStateModel

BASE = {"duration_s": 60.0, "hs_m": 0.1, "tp_s": 2.5, "seed": 7}


@pytest.fixture(scope="module")
def synth():
    return WaveSynthesizer(load_basin())


def sea(spectrum="ittc", **changes):
    return SeaState(spectrum, **{**BASE, **changes})


def wavelab_ittc(f, fp, hs):
    """The formula of the reference file, WaveLab_Wave_Generation_Simulator.html."""
    return (5 / 16) * hs * hs * fp**4 * f**-5.0 * np.exp(-1.25 * (fp / f) ** 4)


class TestIttc:
    f = np.linspace(0.05, 20.0, 200_001)

    def density(self, hs, tp):
        return 2 * math.pi * spectra.ittc(2 * math.pi * self.f, hs, tp)  # per Hz

    @pytest.mark.parametrize(("hs", "tp"), [(0.15, 1.5), (0.45, 2.5)])
    def test_matches_wavelab_and_meets_hs_and_tp(self, hs, tp):
        density = self.density(hs, tp)
        np.testing.assert_allclose(density, wavelab_ittc(self.f, 1 / tp, hs), 1e-9, 1e-300)
        assert 4 * math.sqrt(np.trapezoid(density, self.f)) == pytest.approx(hs, rel=1e-3)
        assert self.f[np.argmax(density)] == pytest.approx(1 / tp, abs=2e-4)

    def test_is_the_two_parameter_pierson_moskowitz(self):
        w = 2 * math.pi * self.f
        np.testing.assert_allclose(
            spectra.ittc(w, 0.2, 2.0), spectra.pierson_moskowitz(w, 0.2, 2.0), rtol=1e-12
        )

    def test_rejects_bad_input_and_is_zero_at_zero(self):
        assert spectra.ittc(0.0, 1, 2) == 0
        for bad in [(0, 2), (1, 0), (math.nan, 2)]:
            with pytest.raises(ValueError, match="positive"):
                spectra.ittc(1.0, *bad)

    def test_makes_waves(self, synth):
        result = synth.synthesize(sea())
        assert result.accepted
        assert result.record.peak_period_s == pytest.approx(2.5)


class TestWhiteNoise:
    def test_inverse_fft_equals_the_direct_sum(self, synth):
        """The paddles and the elevation come from the same components."""
        noise = sea(method="noise", spreading_s=4, direction_deg=20)
        waves = synth.components(noise)
        result = synth.synthesize(noise)
        phasors = synth.paddle_phasors(waves)
        direct = synth._evaluate(waves.omega, phasors, result.time)
        fast = synth._evaluate_noise(waves, phasors, len(result.time))
        for name in ("u", "du", "ddu"):
            np.testing.assert_allclose(getattr(fast, name), getattr(direct, name), atol=1e-9)
        np.testing.assert_allclose(result.angle, np.arctan(direct.u), atol=1e-9)

        half = np.zeros(waves.fft_length // 2 + 1, dtype=complex)
        line = np.rint(waves.omega * waves.fft_length / (200 * math.pi)).astype(int)
        half[line] = waves.amplitude * waves.fft_length / 2
        elevation = np.fft.irfft(half, waves.fft_length)[: len(result.time)]
        np.testing.assert_allclose(result.record.elevation, elevation, atol=1e-9)

    def test_repeats_after_the_fft_length(self, synth):
        waves = synth.components(sea(method="noise", frequency_bins=64))
        n = waves.fft_length
        out = synth._evaluate_noise(waves, synth.paddle_phasors(waves), n + 50)
        np.testing.assert_allclose(out.u[n:], out.u[:50], atol=1e-12)

    @pytest.mark.parametrize("spectrum", ["jonswap", "tma", "pierson_moskowitz", "ittc"])
    def test_energy_is_the_target(self, synth, spectrum):
        waves = synth.components(sea(spectrum, method="noise"))
        assert 4 * math.sqrt(0.5 * np.sum(np.abs(waves.amplitude) ** 2)) == pytest.approx(0.1)

    def test_averages_to_the_target_shape_with_random_amplitudes(self, synth):
        def energy(method, seed):
            waves = synth.components(sea(method=method, seed=seed))
            return np.abs(waves.amplitude) ** 2

        target = energy("phase", 0)
        runs = np.array([energy("noise", seed) for seed in range(400)])
        strong = target > 0.05 * target.max()
        ratio = runs.mean(axis=0)[strong] / target[strong]
        assert np.mean(ratio) == pytest.approx(1, abs=0.03)
        assert np.all(np.abs(ratio - 1) < 0.3)
        # Exponentially distributed energy: its spread equals its mean.
        spread = runs.std(axis=0)[strong] / target[strong]
        assert np.mean(spread) == pytest.approx(1, abs=0.1)

    def test_seed_decides_the_waves(self, synth):
        first, same, other = (
            synth.components(sea(method="noise", seed=s)).amplitude for s in (1, 1, 2)
        )
        np.testing.assert_array_equal(first, same)
        assert not np.allclose(first, other)

    def test_shapes_an_uploaded_spectrum(self, synth):
        text = "frequency_hz,energy_m2_s\n0.2,0\n0.4,0.004\n0.6,0.001\n0.8,0\n"
        data = parse_wave_data("custom_spectrum", text, 1.8)
        custom = SeaState("custom_spectrum", 60.0, dataset_id="a", method="noise", wave_scale=0.5)
        waves = synth.components(custom, data)
        hs = 4 * math.sqrt(0.5 * np.sum(np.abs(waves.amplitude) ** 2))
        assert hs == pytest.approx(0.5 * data.hs_m)
        assert synth.synthesize(custom, data).record.density_m2_hz.max() == pytest.approx(0.001)


class TestBins:
    @pytest.mark.parametrize("method", ["phase", "noise"])
    @pytest.mark.parametrize("bins", [64, 512, 4096])
    def test_count_is_exact_and_energy_is_kept(self, synth, method, bins):
        waves = synth.components(sea(method=method, frequency_bins=bins))
        assert len(waves.omega) == bins
        assert 4 * math.sqrt(0.5 * np.sum(np.abs(waves.amplitude) ** 2)) == pytest.approx(0.1)

    def test_a_repeating_record_is_noted(self, synth):
        few = synth.synthesize(sea(frequency_bins=64))
        assert any("repeat every" in note for note in few.report.notes)
        enough = synth.synthesize(sea(frequency_bins=512))
        assert enough.report.notes == ()

    @pytest.mark.parametrize(
        "changes",
        [
            {"frequency_bins": 63},
            {"frequency_bins": 4097},
            {"method": "pink"},
            {"sample_rate_hz": 0},
            {"spectrum": "regular", "method": "noise"},
            {"spectrum": "regular", "frequency_bins": 512},
        ],
    )
    def test_bad_options_are_refused(self, changes):
        with pytest.raises(ValueError):
            sea(**changes)

    def test_random_seed_is_another_name_for_seed(self):
        body = {"spectrum": "ittc", "duration_s": 60}
        assert SeaStateModel(**body, random_seed=42).model_dump()["seed"] == 42
        assert SeaStateModel(**body, seed=42).seed == 42
        with pytest.raises(ValueError):
            SeaStateModel(**body, seed=1, random_seed=2)


class TestRecord:
    @pytest.mark.parametrize("method", ["phase", "noise"])
    def test_angle_is_the_real_command_of_the_critical_paddle(self, synth, method):
        result = synth.synthesize(sea("jonswap", method=method, direction_deg=20, spreading_s=4))
        record, peak = result.record, result.report.peaks["angle"]
        assert record.paddle_id == peak.paddle_ids[0]
        np.testing.assert_allclose(record.time, result.time)
        np.testing.assert_allclose(record.angle, result.angle[:, record.paddle_id - 1], atol=1e-9)
        assert np.abs(record.angle).max() == pytest.approx(peak.value)

    def test_calculated_hs(self, synth):
        assert synth.synthesize(sea(duration_s=250)).record.calculated_hs_m == pytest.approx(
            0.1, rel=0.01
        )
        # 4 sigma of a sine of height H is sqrt(2) H, as WaveLab shows it.
        regular = synth.synthesize(sea("regular")).record
        assert regular.calculated_hs_m == pytest.approx(0.1 * math.sqrt(2), rel=1e-3)
        assert len(regular.frequency_hz) == 0

    def test_sample_rate_changes_the_record_but_not_the_motion(self, synth):
        slow, usual = synth.synthesize(sea(sample_rate_hz=20)), synth.synthesize(sea())
        np.testing.assert_array_equal(slow.angle, usual.angle)
        assert len(slow.record.time) == 1201
        np.testing.assert_allclose(slow.record.elevation, usual.record.elevation[::5], atol=1e-12)
        with pytest.raises(ValueError, match="too low"):
            synth.synthesize(sea(sample_rate_hz=2))
        with pytest.raises(ValueError, match="samples"):
            synth.synthesize(sea(sample_rate_hz=1000, duration_s=1200))

    def test_target_spectrum(self, synth):
        for name in ("jonswap", "ittc", "tma"):
            record = synth.synthesize(sea(name)).record
            hs = 4 * math.sqrt(np.trapezoid(record.density_m2_hz, record.frequency_hz))
            assert hs == pytest.approx(0.1, rel=0.01)
        modes = {"swell": OchiHubbleMode(0.05, 4.0, 3), "wind_sea": OchiHubbleMode(0.08, 2.0, 3)}
        both = SeaState("ochi_hubble", 60.0, **modes)
        assert synth.synthesize(both).record.peak_period_s == pytest.approx(2.0, rel=0.02)

    def test_spectrum_of_an_uploaded_record_keeps_its_energy(self, synth):
        source = synth.synthesize(sea("jonswap", duration_s=120)).record
        data = parse_wave_data("custom_time_series", source.to_csv(), 1.8)
        custom = SeaState("custom_time_series", 120.0, dataset_id="a")
        record = synth.synthesize(custom, data).record
        assert len(record.frequency_hz) <= 200
        energy = np.trapezoid(record.density_m2_hz, record.frequency_hz)
        assert 4 * math.sqrt(energy) == pytest.approx(data.hs_m, rel=0.05)
        assert 1 / record.frequency_hz[np.argmax(record.density_m2_hz)] == pytest.approx(
            2.5, rel=0.15
        )

    @pytest.mark.parametrize("duration", [10.0, 300.0])
    def test_preview_is_short_and_keeps_every_peak(self, synth, duration):
        record = synth.synthesize(sea(duration_s=duration)).record
        preview = record.preview()
        time, eta = preview["preview_time_s"], preview["preview_eta_m"]
        angle = preview["preview_paddle_angle_deg"]
        assert len(time) == len(eta) == len(angle) <= PREVIEW_POINTS
        assert len(preview["preview_freq_hz"]) == len(preview["preview_spectrum_m2_hz"]) <= 2000
        assert np.all(np.diff(time) > 0)
        assert (time[0], time[-1]) == (0, duration)
        assert max(eta) == pytest.approx(record.elevation.max(), abs=1e-6)
        assert min(eta) == pytest.approx(record.elevation.min(), abs=1e-6)
        assert max(np.abs(angle)) == pytest.approx(np.degrees(np.abs(record.angle).max()), abs=1e-5)

    def test_a_refused_sea_state_still_shows_its_charts(self, synth):
        result = synth.synthesize(sea("jonswap", hs_m=0.9))
        assert isinstance(result, LimitViolation)
        assert np.abs(result.record.angle).max() > result.report.peaks["angle"].limit

    def test_csv_round_trip(self, synth):
        record = synth.synthesize(sea()).record
        text = record.to_csv()
        assert text.splitlines()[0] == f"time_s,elevation_m,paddle_{record.paddle_id}_angle_deg"
        table = np.loadtxt(io.StringIO(text), delimiter=",", skiprows=1)
        np.testing.assert_allclose(table[:, 1], record.elevation, atol=1e-9)
        np.testing.assert_allclose(np.radians(table[:, 2]), record.angle, atol=1e-8)


def test_envelope_rows_never_exceed_the_limit():
    noise = np.random.default_rng(0).standard_normal((2, 100_000))
    rows = envelope_rows(*noise)
    assert len(rows) <= PREVIEW_POINTS
    for values in noise:
        assert {int(values.argmin()), int(values.argmax())} <= set(rows.tolist())
    assert len(envelope_rows(noise[0][:2000])) == 2000


def test_sum_components_over_several_blocks():
    omega = np.array([1.0, 2.5])
    phasor = np.array([1 + 1j, -0.5j])
    t = np.arange(1500) / 50
    direct = (np.exp(1j * np.outer(t, omega)) @ phasor).real
    np.testing.assert_allclose(sum_components(omega, phasor, 50, 1500), direct, atol=1e-10)
