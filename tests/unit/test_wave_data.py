"""TMA and uploaded wave data: parsing, synthesis and limits."""

from __future__ import annotations

import math

import numpy as np
import pytest
from physics import (
    LimitViolation,
    SeaState,
    WaveSynthesizer,
    basin_from_config,
    biesel,
    load_basin,
    parse_wave_data,
    spectra,
)
from physics.dispersion import wavenumber
from test_physics import CONFIG, OMEGA, config_with, fit_phasor, significant_height

DEPTH = 1.8


@pytest.fixture(scope="module")
def synth():
    return WaveSynthesizer(load_basin())


def as_csv(kind, x, y):
    header = "frequency_hz,energy_m2_s" if kind == "custom_spectrum" else "time_s,elevation_m"
    return header + "\n" + "\n".join(f"{a:.9g},{b:.9g}" for a, b in zip(x, y, strict=True))


def spectrum_data(hs=0.2, tp=2.5, high=1.6, count=400):
    f = np.linspace(0.05, high, count)
    s = spectra.jonswap(2 * np.pi * f, hs, tp) * 2 * np.pi
    return parse_wave_data("custom_spectrum", as_csv("custom_spectrum", f, s), DEPTH)


def series_data(eta, duration=60.0, rate=25.0):
    t = np.arange(round(duration * rate) + 1) / rate
    return parse_wave_data("custom_time_series", as_csv("custom_time_series", t, eta(t)), DEPTH)


def sea(kind, duration=60.0, **more):
    return SeaState(kind, duration, dataset_id="test", **more)


class TestTma:
    @pytest.mark.parametrize("depth", [0.5, 1.8, 20.0])
    def test_height_is_met_at_every_depth(self, depth):
        assert significant_height(spectra.tma(OMEGA, 0.3, 2.5, depth)) == pytest.approx(
            0.3, rel=1e-3
        )

    def test_deep_water_is_jonswap(self):
        np.testing.assert_allclose(
            spectra.tma(OMEGA, 0.3, 2.5, 500.0), spectra.jonswap(OMEGA, 0.3, 2.5), rtol=1e-3
        )

    def test_depth_factor_limits(self):
        w = np.array([1e-3, 0.01, 60.0])
        phi = spectra.depth_factor(w, DEPTH)
        # Shallow water: phi = omega^2 h / 2g.
        np.testing.assert_allclose(phi[:2], w[:2] ** 2 * DEPTH / (2 * 9.81), rtol=1e-3)
        assert phi[2] == pytest.approx(1.0)
        assert spectra.depth_factor(0.0, DEPTH) == 0

    def test_known_factor_at_kh_of_one(self):
        w = math.sqrt(9.81 / DEPTH * math.tanh(1.0))  # so that k h = 1
        expected = math.tanh(1.0) ** 2 / (1 + 2 / math.sinh(2.0))
        assert float(spectra.depth_factor(w, DEPTH)) == pytest.approx(expected, rel=1e-9)

    def test_runs_through_the_synthesizer(self, synth):
        tma = SeaState("tma", 60.0, hs_m=0.2, tp_s=2.5, spreading_s=4, direction_deg=25)
        waves = synth.components(tma)
        assert 4 * math.sqrt(np.sum(np.abs(waves.amplitude) ** 2) / 2) == pytest.approx(0.2)
        assert synth.synthesize(tma).accepted
        refused = synth.synthesize(tma.scaled(5.0))
        assert isinstance(refused, LimitViolation)
        assert synth.synthesize(refused.suggested_sea_state()).accepted


class TestParsing:
    @pytest.mark.parametrize(
        ("text", "message"),
        [
            ("", "empty"),
            ("frequency_hz,energy_m2_s\n", "no data rows"),
            ("f,S\n1,2\n", "line 1.*frequency_hz, energy_m2_s is missing"),
            ("frequency_hz;energy_m2_s\n1;2\n", "commas"),
            ("frequency_hz,energy_m2_s\n0.1,0\n0.2,abc\n", "line 3, energy_m2_s: 'abc'"),
            ("frequency_hz,energy_m2_s\n0.1,0\n0.2\n", "line 3, energy_m2_s: the value is missing"),
            ("frequency_hz,energy_m2_s\n0.1,nan\n", "line 2"),
            ("frequency_hz,energy_m2_s\n0.1,0\n0.2,1\n", "at least 3"),
            ("frequency_hz,energy_m2_s\n0.1,0\n0.3,.001\n0.2,0\n", "must rise.*data row 3"),
            ("frequency_hz,energy_m2_s\n0.1,0\n0.2,-1\n0.3,0\n", "negative, data row 2"),
            ("frequency_hz,energy_m2_s\n-0.1,0\n0.2,1\n0.3,0\n", "negative"),
            ("frequency_hz,energy_m2_s\n0,1\n0.2,1\n0.3,0\n", "0 Hz"),
            ("frequency_hz,energy_m2_s\n0.1,0\n0.2,0\n0.3,0\n", "zero in every row"),
            ("frequency_hz,energy_m2_s\n0.1,0\n0.4,900\n0.9,0\n", "Hs = "),
            ("frequency_hz,energy_m2_s\n10,0\n20,1e-6\n30,0\n", "rad/s"),
        ],
    )
    def test_bad_spectra_say_what_is_wrong(self, text, message):
        with pytest.raises(ValueError, match=message):
            parse_wave_data("custom_spectrum", text, DEPTH)

    def test_accepts_bom_comments_extra_columns_and_any_order(self):
        text = (
            "\ufeff# buoy 7\r\n Energy_m2_s ,note,frequency_hz\r\n"
            "0,a,0.1\r\n\r\n0.01,b,0.4\r\n0,c,0.9\r\n"
        )
        data = parse_wave_data("custom_spectrum", text, DEPTH)
        assert data.x.tolist() == [0.1, 0.4, 0.9]
        assert data.m0 == pytest.approx(0.004)

    @pytest.mark.parametrize(
        ("t", "eta", "message"),
        [
            (np.arange(0, 5, 0.05), None, "record is 4.95 s"),
            (np.arange(0, 1300, 0.1), None, "1200 s"),
            (np.r_[np.arange(0, 20, 0.05), np.arange(25, 40, 0.05)], None, "gap of"),
            (np.arange(0, 40, 0.05), lambda t: 150 * np.sin(2 * t), "check that it is in m"),
            (np.arange(0, 40, 0.05), lambda t: 0 * t + 0.3, "never changes"),
            (np.arange(0, 60, 1.0), None, "too coarse"),
        ],
    )
    def test_bad_records_say_what_is_wrong(self, t, eta, message):
        eta = eta or (lambda t: 0.05 * np.sin(2 * np.pi * t / 2.5))
        with pytest.raises(ValueError, match=message):
            parse_wave_data("custom_time_series", as_csv("custom_time_series", t, eta(t)), DEPTH)

    def test_record_starts_at_zero_and_loses_its_mean(self):
        t = np.arange(0, 30, 0.05)
        text = as_csv("custom_time_series", t + 100, 0.05 * np.sin(2 * np.pi * t / 2.5) + 0.4)
        data = parse_wave_data("custom_time_series", text, DEPTH)
        assert data.x[0] == 0 and abs(data.y.mean()) < 1e-12
        assert data.peak_period_s == pytest.approx(2.5, rel=0.05)
        assert "mean level" in data.notes[0]


class TestCustomSpectrum:
    def test_same_energy_and_shape_as_the_formula(self, synth):
        waves = synth.components(sea("custom_spectrum", 300.0), spectrum_data())
        energy = np.abs(waves.amplitude) ** 2 / 2
        assert 4 * math.sqrt(energy.sum()) == pytest.approx(spectrum_data().hs_m, rel=1e-6)
        density = energy / np.median(np.diff(waves.omega))
        peak = waves.omega > 1.5
        np.testing.assert_allclose(
            density[peak], spectra.jonswap(waves.omega[peak], 0.2, 2.5), atol=0.02 * density.max()
        )

    def test_a_peak_narrower_than_the_grid_keeps_its_energy(self, synth):
        text = "frequency_hz,energy_m2_s\n0.39999,0\n0.4,100\n0.40001,0\n"
        data = parse_wave_data("custom_spectrum", text, DEPTH)
        waves = synth.components(sea("custom_spectrum"), data)
        assert np.sum(np.abs(waves.amplitude) ** 2) / 2 == pytest.approx(data.m0, rel=1e-6)
        assert waves.omega == pytest.approx(0.4 * 2 * np.pi, rel=0.01)

    def test_over_limit_is_refused_with_a_scale_that_passes(self, synth):
        state = sea("custom_spectrum", spreading_s=4, direction_deg=25, seed=1)
        data = spectrum_data(hs=0.9)
        refused = synth.synthesize(state, data)
        assert isinstance(refused, LimitViolation) and not hasattr(refused, "angle")
        safe = refused.suggested_sea_state()
        assert safe.wave_scale == pytest.approx(refused.suggested_scale)
        assert synth.synthesize(safe, data).accepted

    def test_waves_the_paddles_cannot_make(self, synth):
        f = np.linspace(0.3, 5.0, 50)
        flat = parse_wave_data("custom_spectrum", as_csv("custom_spectrum", f, 0 * f + 1e-4), DEPTH)
        with pytest.raises(ValueError, match="of the wave energy is above"):
            synth.components(sea("custom_spectrum"), flat)
        high = "frequency_hz,energy_m2_s\n3.0,0\n3.5,0.001\n4,0\n"
        with pytest.raises(ValueError, match="100% of the wave energy is above"):
            synth.components(
                sea("custom_spectrum"), parse_wave_data("custom_spectrum", high, DEPTH)
            )

    def test_component_count_stays_bounded(self, synth):
        text = "frequency_hz,energy_m2_s\n0.018,0\n0.02,0.01\n0.03,1e-9\n1000,1e-9\n"
        data = parse_wave_data("custom_spectrum", text, DEPTH)
        assert len(synth.components(sea("custom_spectrum", 20.0), data).omega) <= 4100


class TestCustomTimeSeries:
    def test_regular_record_gives_the_biesel_stroke(self, synth):
        w = 2 * np.pi / 2.5
        data = series_data(lambda t: 0.05 * np.cos(w * t))
        result = synth.synthesize(sea("custom_time_series"), data)
        assert result.accepted
        middle = (result.time > 10) & (result.time < 50)
        x = np.tan(result.angle[middle]) * 1.65
        phasor = fit_phasor(result.time[middle], x, w)
        k = float(wavenumber(w, DEPTH))
        ratio = float(biesel.height_to_stroke_ratio(k, DEPTH, 0.15))
        np.testing.assert_allclose(phasor, -1j * 0.05 / ratio, rtol=0.01, atol=1e-4)

    def test_the_record_comes_back_at_the_origin(self, synth):
        source = synth.components(SeaState("jonswap", 120.0, hs_m=0.12, tp_s=2.5, seed=3))

        def eta(t):
            return np.real(np.exp(1j * np.outer(t, source.omega)) @ source.amplitude)

        data = series_data(eta, 120.0)
        for spreading in (None, 4):
            waves = synth.components(sea("custom_time_series", 120.0, spreading_s=spreading), data)
            t = np.arange(5, 115, 0.1)
            back = np.real(np.exp(1j * np.outer(t, waves.omega)) @ waves.amplitude)
            assert np.max(np.abs(back - eta(t))) < 0.05 * np.std(eta(t))

    def test_starts_and_ends_near_vertical_even_at_an_angle(self, synth):
        """The end of the record must not wrap round to the start of any paddle."""

        def burst(t):  # waves only in the last third
            return 0.05 * np.sin(2 * np.pi * t / 2.0) * np.clip((t - 40) / 5, 0, 1)

        result = synth.synthesize(sea("custom_time_series", direction_deg=40), series_data(burst))
        early = np.abs(result.angle[result.time < 15]).max()
        assert early < 0.02 * np.abs(result.angle).max()

    def test_fine_records_are_resampled_without_aliasing(self, synth):
        w = 2 * np.pi / 2.5
        # 99.6 Hz noise would appear as a 0.4 Hz wave in plain 100 Hz samples.
        data = series_data(
            lambda t: 0.05 * np.cos(w * t) + 0.005 * np.cos(2 * np.pi * 99.6 * t), rate=500.0
        )
        waves = synth.components(sea("custom_time_series"), data)
        assert waves.omega.max() < 2 * np.pi * 3
        t = np.arange(10, 50, 0.05)
        back = np.real(np.exp(1j * np.outer(t, waves.omega)) @ waves.amplitude)
        np.testing.assert_allclose(back, 0.05 * np.cos(w * t), atol=1.5e-3)

    def test_slow_drift_is_left_out_and_reported(self, synth):
        data = series_data(
            lambda t: 0.05 * np.sin(2 * np.pi * t / 2.0) + 0.01 * np.sin(2 * np.pi * t / 60)
        )
        result = synth.synthesize(sea("custom_time_series"), data)
        assert result.accepted
        assert any("slower than" in note for note in result.report.notes)

    def test_over_limit_is_refused_with_a_scale_that_passes(self, synth):
        data = series_data(lambda t: 0.6 * np.sin(2 * np.pi * t / 2.0))
        refused = synth.synthesize(sea("custom_time_series"), data)
        assert isinstance(refused, LimitViolation)
        assert 0 < refused.suggested_scale < 1
        assert synth.synthesize(refused.suggested_sea_state(), data).accepted

    def test_duration_can_only_shorten_the_record(self, synth):
        data = series_data(lambda t: 0.05 * np.sin(2 * np.pi * t / 2.0))
        assert synth.synthesize(sea("custom_time_series", 30.0), data).time[-1] == 30.0
        with pytest.raises(ValueError, match="longer than the record"):
            synth.synthesize(sea("custom_time_series", 61.0), data)


@pytest.mark.parametrize(
    "fields",
    [
        {"spectrum": "custom_spectrum"},
        {"spectrum": "custom_spectrum", "dataset_id": "a", "hs_m": 0.1},
        {"spectrum": "custom_time_series", "dataset_id": "a", "wave_scale": 0},
        {"spectrum": "jonswap", "hs_m": 0.1, "tp_s": 2.0, "wave_scale": 0.5},
        {"spectrum": "regular", "hs_m": 0.1, "tp_s": 2.0, "dataset_id": "a"},
    ],
)
def test_custom_fields_are_checked(fields):
    with pytest.raises(ValueError):
        SeaState(duration_s=60.0, **fields)


def test_data_must_match_the_sea_state(synth):
    with pytest.raises(ValueError, match="uploaded file"):
        synth.synthesize(sea("custom_spectrum"))
    with pytest.raises(ValueError, match="uploaded file"):
        synth.synthesize(sea("custom_time_series"), spectrum_data())


class TestDisabledPaddles:
    WAVE = SeaState("regular", 30.0, hs_m=0.1, tp_s=2.5)

    def test_it_stays_vertical_and_its_neighbours_are_held_to_the_difference_limit(self):
        basin = basin_from_config(config_with(paddle={9: {"overrides": {"enabled": False}}}))
        result = WaveSynthesizer(basin).synthesize(self.WAVE)
        assert result.accepted
        assert np.all(result.angle[:, 9] == 0) and np.any(result.angle[:, 8] != 0)
        assert "1 disabled" in result.report.notes[0]
        assert result.report.peaks["neighbor_difference"].paddle_ids in ((9, 10), (10, 11))
        # A wave that an intact wall can make is refused beside the gap.
        big = SeaState("regular", 30.0, hs_m=0.3, tp_s=2.5)
        assert WaveSynthesizer(load_basin()).synthesize(big).accepted
        refused = WaveSynthesizer(basin).synthesize(big)
        assert refused.report.violated == ("neighbor_difference",)

    def test_all_disabled_is_not_a_basin(self):
        off = {"overrides": {"enabled": False}}
        with pytest.raises(ValueError, match="at least one"):
            basin_from_config(config_with(paddle=dict.fromkeys(range(len(CONFIG["paddles"])), off)))
