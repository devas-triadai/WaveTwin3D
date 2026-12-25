"""N-paddle directional wave synthesis with preflight limit checks.

For wave components eta = sum Re{A_c exp(i(omega_c t - k_c p_c.r))}, travelling
along p_c, paddle i needs the still-water displacement

    X_i(t) = sum Re{ -i A_c cos(beta_ic) / c0_ic exp(i(omega_c t - k_c p_c.r_i)) }

where beta_ic is the angle between p_c and the paddle's wall normal and c0 is
the Biesel H/S. The phase lag along the wall is the "snake". The flap angle is
theta_i = atan(X_i / l_i), with l_i the hinge depth.

A sea state that breaks a limit anywhere in the record returns a
``LimitViolation``, which holds no motion data. Nothing is ever clipped.

Uploaded data takes the same path. A spectrum replaces the formula; an elevation
record is split into its Fourier components, whose measured phases are kept.

Random seas are made in one of two ways. ``phase`` gives every component its
target amplitude and a random phase. ``noise`` filters Gaussian white noise, so
the amplitudes are random too; its motion is computed with an inverse FFT.

The trajectory is at full amplitude from its first sample. The RT core applies
the ramp-up and ramp-down envelope.
"""

from __future__ import annotations

import csv
import json
import math
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path
from typing import Any, Literal

import netCDF4
import numpy as np
from numpy.typing import ArrayLike, NDArray
from scipy.integrate import cumulative_trapezoid
from scipy.interpolate import CubicSpline

from . import spectra
from .basin import Basin
from .biesel import SecondOrderHooks, height_to_stroke_ratio, second_order_displacement
from .dispersion import angular_frequency, wavenumber
from .record import MAX_SAMPLES, WaveRecord, sum_components
from .spectra import OchiHubbleMode
from .wave_data import DATA_KINDS, WaveData

Array = NDArray[np.float64]
ComplexArray = NDArray[np.complex128]

SpectrumName = Literal[
    "regular",
    "jonswap",
    "tma",
    "pierson_moskowitz",
    "ittc",
    "ochi_hubble",
    "custom_spectrum",
    "custom_time_series",
]
CorrectionName = Literal["none", "schaffer_2nd_order"]
MethodName = Literal["phase", "noise"]

_SPECTRA = ("regular", "jonswap", "tma", "pierson_moskowitz", "ittc", "ochi_hubble", *DATA_KINDS)
_METHODS = ("phase", "noise")
_NOT_RANDOM = ("regular", "custom_time_series")
_CORRECTIONS = ("none", "schaffer_2nd_order")

# Irregular seas: band relative to the peak frequency, and the shortest repeat period.
_BAND = (0.4, 4.0)
_MIN_REPEAT_PERIODS = 100.0
_BIN_RANGE = (64, 4096)  # of frequency_bins

# Uploaded data
_MAX_LOST_ENERGY = 0.05  # share above the paddles' highest frequency that is refused
_NOTED_LOSS = 0.001  # share that is worth telling the operator
_SERIES_BANDS = 200  # points of the spectrum shown for a record
_MAX_COMPONENTS = 4096  # beyond this only as many as the duration needs
# Fade at each end of a record. Not longer than the shortest ramp of the safety
# kernel (3 s), so the ramps always cover it.
_FADE_S = 3.0

# Taken off the largest passing scale. Covers peaks between 100 Hz knots.
_SUGGESTED_MARGIN = 0.01
# Rows per block; small enough that the working arrays stay in cache.
_CHUNK = 128
_PRODUCT_CHUNK = 2048  # rows per matrix product
_FFT_COLUMNS = 32  # paddles per inverse FFT, to bound its memory


# --- Sea state -------------------------------------------------------------


@dataclass(frozen=True)
class SeaState:
    """A requested sea state, with the field names of ``sea_state.preflight``.

    Direction is where the waves travel, measured from the main wall's normal
    (+y), positive toward +x. ``hs_m`` is the wave height for a regular wave.
    Ochi-Hubble takes ``swell`` and ``wind_sea`` instead of ``hs_m`` and
    ``tp_s``. ``spreading_s`` = None means long-crested.

    The two custom kinds take their waves from an uploaded file, named by
    ``dataset_id``. ``wave_scale`` multiplies its heights. An elevation record
    is reproduced at the origin, the centre of the main wall.

    ``method`` and ``frequency_bins`` are for random seas. The bins divide the
    band of the spectrum evenly; the waves repeat after bins / bandwidth seconds.
    None takes as many as it needs not to repeat within the record.

    ``sample_rate_hz`` sets the rate of the preview and the CSV export, not of the
    motion, which always has the config's knot rate. None means the knot rate.
    """

    spectrum: SpectrumName
    duration_s: float
    hs_m: float | None = None
    tp_s: float | None = None
    direction_deg: float = 0.0
    gamma: float = 3.3
    spreading_s: float | None = None
    correction: CorrectionName = "none"
    seed: int = 0
    swell: OchiHubbleMode | None = None
    wind_sea: OchiHubbleMode | None = None
    dataset_id: str | None = None
    dataset_name: str | None = None  # only for display
    wave_scale: float = 1.0
    method: MethodName = "phase"
    frequency_bins: int | None = None
    sample_rate_hz: float | None = None

    def __post_init__(self) -> None:
        if self.spectrum not in _SPECTRA:
            raise ValueError(f"spectrum must be one of {_SPECTRA}, got {self.spectrum!r}")
        if self.correction not in _CORRECTIONS:
            raise ValueError(f"correction must be one of {_CORRECTIONS}, got {self.correction!r}")
        if not math.isfinite(self.direction_deg):
            raise ValueError("direction_deg must be finite")
        spectra._require_positive(duration_s=self.duration_s)
        spectra._require_positive(wave_scale=self.wave_scale)
        if self.custom:
            if self.dataset_id is None:
                raise ValueError(f"{self.spectrum} needs an uploaded file (dataset_id)")
            if any(v is not None for v in (self.hs_m, self.tp_s, self.swell, self.wind_sea)):
                raise ValueError(f"{self.spectrum} takes heights and periods from its file")
        elif self.dataset_id is not None or self.wave_scale != 1.0:
            raise ValueError("dataset_id and wave_scale are only for uploaded data")
        elif self.spectrum == "ochi_hubble":
            if self.swell is None or self.wind_sea is None:
                raise ValueError("ochi_hubble needs swell and wind_sea")
            if self.hs_m is not None or self.tp_s is not None:
                raise ValueError("ochi_hubble takes heights and periods from its two modes")
        else:
            if self.hs_m is None or self.tp_s is None:
                raise ValueError(f"{self.spectrum} needs hs_m and tp_s")
            if self.swell is not None or self.wind_sea is not None:
                raise ValueError("swell and wind_sea are only for ochi_hubble")
            spectra._require_positive(hs_m=self.hs_m, tp_s=self.tp_s)
        if self.spreading_s is not None:
            if self.spectrum == "regular":
                raise ValueError("a regular wave has one direction; spreading_s must be None")
            spectra._require_positive(spreading_s=self.spreading_s)
        if self.method not in _METHODS:
            raise ValueError(f"method must be one of {_METHODS}, got {self.method!r}")
        if self.spectrum in _NOT_RANDOM and (self.method != "phase" or self.frequency_bins):
            raise ValueError(f"method and frequency_bins are not for {self.spectrum}")
        low, high = _BIN_RANGE
        if self.frequency_bins is not None and not low <= self.frequency_bins <= high:
            raise ValueError(f"frequency_bins must be {low} to {high}, got {self.frequency_bins}")
        if self.sample_rate_hz is not None:
            spectra._require_positive(sample_rate_hz=self.sample_rate_hz)

    @property
    def custom(self) -> bool:
        return self.spectrum in DATA_KINDS

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SeaState:
        unknown = set(data) - {f.name for f in fields(cls)}
        if unknown:
            raise ValueError(f"unknown sea state fields: {sorted(unknown)}")
        data = dict(data)
        for name in ("swell", "wind_sea"):
            if isinstance(data.get(name), dict):
                data[name] = OchiHubbleMode(**data[name])
        return cls(**data)

    def scaled(self, factor: float) -> SeaState:
        """The same sea with every wave height multiplied by ``factor``."""

        def mode(m: OchiHubbleMode | None) -> OchiHubbleMode | None:
            return None if m is None else replace(m, hs_m=m.hs_m * factor)

        return replace(
            self,
            hs_m=None if self.hs_m is None else self.hs_m * factor,
            swell=mode(self.swell),
            wind_sea=mode(self.wind_sea),
            wave_scale=self.wave_scale * factor if self.custom else 1.0,
        )


@dataclass(frozen=True, eq=False)
class WaveComponents:
    """First-order components; ``amplitude`` is complex and includes the phase."""

    omega: Array
    k: Array
    direction: Array  # rad, from +y toward +x
    amplitude: ComplexArray
    notes: tuple[str, ...] = ()  # what was left out of uploaded data
    # Knots per repeat if every omega is a Fourier frequency of such a record; else 0.
    fft_length: int = 0


# --- Results ---------------------------------------------------------------


@dataclass(frozen=True)
class Peak:
    """The most critical point for one limit. Units are rad, rad/s or rad/s^2."""

    value: float
    limit: float
    paddle_ids: tuple[int, ...]  # both paddles for the neighbour difference
    time_s: float

    @property
    def utilisation(self) -> float:
        return self.value / self.limit


@dataclass(frozen=True)
class PreflightReport:
    accepted: bool
    peaks: dict[str, Peak]  # angle, velocity, acceleration, neighbor_difference
    max_scale: float  # largest wave height factor that passes at every knot
    notes: tuple[str, ...] = ()

    @property
    def violated(self) -> tuple[str, ...]:
        return tuple(name for name, peak in self.peaks.items() if not _within(peak.utilisation))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class LimitViolation:
    """The sea state was refused. There is deliberately no trajectory here.

    ``record`` shows the engineer what was refused; it cannot be run or exported.
    """

    sea_state: SeaState
    report: PreflightReport
    suggested_scale: float
    record: WaveRecord
    code: Literal["LIMIT_EXCEEDED"] = "LIMIT_EXCEEDED"
    accepted: Literal[False] = False

    @property
    def message(self) -> str:
        details = []
        for name in self.report.violated:
            peak = self.report.peaks[name]
            unit = {"velocity": "deg/s", "acceleration": "deg/s^2"}.get(name, "deg")
            paddles = " and ".join(str(i) for i in peak.paddle_ids)
            details.append(
                f"{name} {math.degrees(peak.value):.2f} {unit} exceeds "
                f"{math.degrees(peak.limit):.2f} at paddle {paddles}, t = {peak.time_s:.2f} s"
            )
        return (
            "; ".join(details)
            + f". Multiply the wave height by {self.suggested_scale:g} or less to pass."
        )

    def suggested_sea_state(self) -> SeaState:
        return self.sea_state.scaled(self.suggested_scale)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "accepted": self.accepted,
            "message": self.message,
            "violated": list(self.report.violated),
            "suggested_scale": self.suggested_scale,
            "report": self.report.to_dict(),
        }


@dataclass(frozen=True, eq=False)
class PaddleTrajectory:
    """Accepted motion: position and velocity knots, shape (times, paddles)."""

    sea_state: SeaState
    report: PreflightReport
    basin: Basin
    time: Array
    angle: Array  # rad
    velocity: Array  # rad/s
    record: WaveRecord
    accepted: Literal[True] = True

    def to_csv(self, path: str | Path, quantity: Literal["angle", "velocity"] = "angle") -> None:
        """One row per knot: time_s, then one column per paddle, in rad or rad/s."""
        if quantity not in ("angle", "velocity"):
            raise ValueError("quantity must be 'angle' or 'velocity'")
        data = self.angle if quantity == "angle" else self.velocity
        unit = "rad" if quantity == "angle" else "rad_s"
        with open(path, "w", newline="", encoding="utf-8") as file:
            csv.writer(file, lineterminator="\n").writerow(
                ["time_s", *(f"{quantity}_{unit}_p{i}" for i in self.basin.paddle_id)]
            )
            np.savetxt(file, np.column_stack([self.time, data]), fmt="%.10g", delimiter=",")

    def to_hdf5(self, path: str | Path) -> None:
        """Lossless export with metadata.

        Written through the netCDF-4 library, whose files are ordinary HDF5
        and open in h5py, MATLAB and HDFView.
        """
        with netCDF4.Dataset(str(path), "w", format="NETCDF4") as file:
            file.format_version = "1.0"
            file.sea_state_json = json.dumps(asdict(self.sea_state))
            file.preflight_json = json.dumps(self.report.to_dict())
            file.config_crc32 = np.uint32(self.basin.config_crc32)
            file.createDimension("time", len(self.time))
            file.createDimension("paddle", self.basin.paddle_count)
            file.createDimension("axis", 2)
            layout: tuple[tuple[str, tuple[str, ...], str, NDArray[Any]], ...] = (
                ("time", ("time",), "s", self.time),
                ("paddle_id", ("paddle",), "1", self.basin.paddle_id),
                ("position", ("paddle", "axis"), "m", self.basin.position),
                ("angle", ("time", "paddle"), "rad", self.angle),
                ("velocity", ("time", "paddle"), "rad s-1", self.velocity),
            )
            for name, dimensions, units, values in layout:
                variable = file.createVariable(
                    name, values.dtype, dimensions, zlib=True, complevel=4, shuffle=True
                )
                variable.units = units
                variable[:] = values


# --- Synthesizer -----------------------------------------------------------


def _within(utilisation: float) -> bool:
    return utilisation <= 1.0 + 1e-9


@dataclass(frozen=True, eq=False)
class _Motion:
    """u = X / l and its time derivatives, for one order of the solution."""

    u: Array
    du: Array
    ddu: Array


class WaveSynthesizer:
    """Turns sea states into paddle trajectories for one basin."""

    def __init__(self, basin: Basin, second_order: SecondOrderHooks | None = None) -> None:
        self.basin = basin
        self.second_order = second_order

    # Components

    def components(self, sea: SeaState, data: WaveData | None = None) -> WaveComponents:
        """Discretise the sea state; the same seed always gives the same waves."""
        basin = self.basin
        mean = math.radians(sea.direction_deg)
        if not self._can_generate(np.array([mean]))[0]:
            raise ValueError(f"no paddle faces direction_deg = {sea.direction_deg:g}")

        if sea.custom and (data is None or data.kind != sea.spectrum):
            raise ValueError(f"{sea.spectrum} needs the data of its uploaded file")
        if sea.spectrum == "custom_time_series":
            assert data is not None
            return self._series_components(sea, data, mean)

        # A paddle pitch above half a wavelength also makes spurious oblique waves.
        k_limit = math.pi / basin.max_pitch
        if sea.spectrum == "regular":
            assert sea.hs_m is not None and sea.tp_s is not None
            omega_0, a_0 = spectra.regular_component(sea.hs_m, sea.tp_s)
            omega: Array = np.array([omega_0])
            k = wavenumber(omega, basin.depth, basin.gravity)
            if k[0] > k_limit:
                raise ValueError(
                    f"tp_s = {sea.tp_s:g} gives a wavelength below twice the paddle pitch"
                )
            return WaveComponents(omega, k, np.array([mean]), np.array([a_0], dtype=np.complex128))

        if sea.spectrum == "custom_spectrum":
            assert data is not None
            omega, k, amplitude, notes, length = self._spectrum_components(sea, data)
            rng = np.random.default_rng(sea.seed)
            return self._random_sea(sea, mean, rng, omega, k, amplitude, notes, length)

        periods, hs = self._peaks_and_height(sea)
        low, high = self._band(sea)
        if sea.frequency_bins is None:
            repeat = max(sea.duration_s, _MIN_REPEAT_PERIODS * max(periods))
            d_omega, length = self._lines(sea, repeat)
            first, last = math.ceil(low / d_omega), math.floor(high / d_omega)
        else:
            high = max(low, min(high, self._highest_omega()))
            repeat = self._repeat_of_bins(sea, low, high)
            d_omega, length = self._lines(sea, repeat)
            first = math.floor(low / d_omega) + 1
            last = first + sea.frequency_bins - 1
        omega = np.asarray(d_omega * np.arange(first, last + 1), dtype=np.float64)
        k = wavenumber(omega, basin.depth, basin.gravity)
        shortest_peak = np.array([2.0 * math.pi / min(periods)])
        if wavenumber(shortest_peak, basin.depth, basin.gravity)[0] > k_limit:
            raise ValueError("the spectral peak wavelength is below twice the paddle pitch")
        kept = k <= k_limit * (1.0 + 1e-9)
        omega, k = omega[kept], k[kept]

        amplitude = np.sqrt(2.0 * self._density(sea, omega) * d_omega)
        # Restore the small amount of energy outside the band.
        amplitude *= hs / (4.0 * math.sqrt(0.5 * float(np.sum(amplitude**2))))

        rng, notes = np.random.default_rng(sea.seed), self._repeat_note(sea, repeat)
        return self._random_sea(sea, mean, rng, omega, k, amplitude, notes, length)

    def _band(self, sea: SeaState) -> tuple[float, float]:
        """Lowest and highest omega of a formula spectrum."""
        periods, _ = self._peaks_and_height(sea)
        return (
            _BAND[0] * 2.0 * math.pi / max(periods),
            _BAND[1] * 2.0 * math.pi / min(periods),
        )

    def _lines(self, sea: SeaState, repeat: float) -> tuple[float, int]:
        """Spacing of the components in omega, and the FFT length: 0 for random phases.

        White noise needs a whole number of knots per repeat, so it rounds up.
        """
        if sea.method != "noise":
            return 2.0 * math.pi / repeat, 0
        rate = self.basin.knot_rate_hz
        length = math.ceil(repeat * rate - 1e-6)
        return 2.0 * math.pi * rate / length, length

    @staticmethod
    def _repeat_of_bins(sea: SeaState, low: float, high: float) -> float:
        assert sea.frequency_bins is not None
        if high <= low:
            raise ValueError("the whole spectrum is above the frequencies the paddles can make")
        return 2.0 * math.pi * sea.frequency_bins / (high - low)

    @staticmethod
    def _repeat_note(sea: SeaState, repeat: float) -> tuple[str, ...]:
        if sea.frequency_bins is None or repeat >= sea.duration_s:
            return ()
        needed = math.ceil(sea.frequency_bins * sea.duration_s / repeat)
        note = (
            f"With {sea.frequency_bins} frequency bins the waves repeat every {repeat:.1f} s. "
            f"This record needs {needed} bins not to repeat."
        )
        return (note,)

    def _random_sea(
        self,
        sea: SeaState,
        mean: float,
        rng: np.random.Generator,
        omega: Array,
        k: Array,
        amplitude: Array,
        notes: tuple[str, ...],
        length: int,
    ) -> WaveComponents:
        """Give each component a random phase, for noise also amplitude, and a direction."""
        if sea.method == "noise":
            line = self._fourier_lines(omega, length)
            phasor = spectra.shape_white_noise(amplitude, line, length, rng)
        else:
            phase = rng.uniform(0.0, 2.0 * math.pi, len(omega))
            phasor = np.asarray(amplitude * np.exp(1j * phase), dtype=np.complex128)
        direction = self._directions(sea, mean, rng, len(omega))
        return WaveComponents(omega, k, direction, phasor, notes, length)

    def _fourier_lines(self, omega: Array, length: int) -> NDArray[np.int64]:
        """Which Fourier line of a record of ``length`` knots each omega is."""
        rate = self.basin.knot_rate_hz
        return np.rint(omega * length / (2.0 * math.pi * rate)).astype(np.int64)

    def _directions(
        self, sea: SeaState, mean: float, rng: np.random.Generator, count: int
    ) -> Array:
        if sea.spreading_s is None:
            return np.full(count, mean)
        return spectra.sample_directions(count, mean, sea.spreading_s, rng, self._can_generate)

    # Uploaded data

    def _highest_omega(self) -> float:
        """The frequency whose wavelength is twice the paddle pitch."""
        basin = self.basin
        return float(angular_frequency(math.pi / basin.max_pitch, basin.depth, basin.gravity))

    @staticmethod
    def _check_lost(lost: float, highest: float) -> tuple[str, ...]:
        """Refuse or report the share of energy that the paddles cannot make."""
        hz = highest / (2.0 * math.pi)
        if lost > _MAX_LOST_ENERGY:
            raise ValueError(
                f"{lost:.0%} of the wave energy is above {hz:.2f} Hz, where waves are shorter "
                "than two paddle pitches and cannot be made"
            )
        if lost > _NOTED_LOSS:
            return (f"{lost:.1%} of the wave energy, above {hz:.2f} Hz, was left out.",)
        return ()

    def _spectrum_components(
        self, sea: SeaState, data: WaveData
    ) -> tuple[Array, Array, Array, tuple[str, ...], int]:
        """An uploaded spectrum on the synthesis grid: omega, k, amplitude, notes, FFT length.

        S is linear between the rows of the file. Each component gets the exact
        energy of its frequency bin, so a peak narrower than a bin keeps its energy.
        """
        basin, highest = self.basin, self._highest_omega()
        table, density = data.x * 2.0 * math.pi, data.y / (2.0 * math.pi)
        used = np.flatnonzero(density > 0)
        low = table[max(used[0] - 1, 0)]
        high = min(table[min(used[-1] + 1, len(table) - 1)], highest)
        repeat = max(sea.duration_s, _MIN_REPEAT_PERIODS * data.peak_period_s)
        if sea.frequency_bins is not None:
            repeat = self._repeat_of_bins(sea, low, high)
        elif high > low:
            repeat = max(
                sea.duration_s, min(repeat, 2.0 * math.pi * _MAX_COMPONENTS / (high - low))
            )
        d_omega, length = self._lines(sea, repeat)
        first = max(1, math.floor(low / d_omega))
        omega = d_omega * np.arange(first, math.floor(highest / d_omega + 1e-9) + 1, dtype=float)
        omega = omega[omega <= high + d_omega]
        if len(omega) == 0:
            self._check_lost(1.0, highest)

        edges = np.append(omega - 0.5 * d_omega, omega[-1] + 0.5 * d_omega)
        nodes = np.union1d(table, edges)
        inside = np.interp(nodes, table, density, left=0.0, right=0.0)
        # A file may start or end above zero: do not add a ramp outside its range.
        cumulative = np.zeros(len(nodes))
        within = (nodes >= table[0]) & (nodes <= table[-1])
        cumulative[within] = cumulative_trapezoid(inside[within], nodes[within], initial=0.0)
        cumulative[nodes > table[-1]] = data.m0
        energy = np.diff(np.interp(edges, nodes, cumulative))
        kept = energy > 0
        omega, energy = omega[kept], energy[kept]
        total = float(np.sum(energy))
        notes = self._check_lost(max(0.0, 1.0 - total / data.m0), highest)
        notes += self._repeat_note(sea, repeat)
        # The rest keeps its Hs, as for the formula spectra.
        amplitude = np.sqrt(2.0 * energy * data.m0 / total) * sea.wave_scale
        k = wavenumber(omega, basin.depth, basin.gravity)
        return omega, k, np.asarray(amplitude), notes, length

    def _series_components(self, sea: SeaState, data: WaveData, mean: float) -> WaveComponents:
        """Fourier components of an uploaded elevation record, phases included.

        The record is resampled to the knot rate, or a multiple of it if the
        file is finer, so that dropping the highest frequencies does not alias.
        """
        basin, highest = self.basin, self._highest_omega()
        if sea.duration_s > data.duration_s + 1e-6:
            raise ValueError(
                f"duration_s = {sea.duration_s:g} is longer than the record ({data.duration_s:g} s)"
            )
        finest = float(np.median(np.diff(data.x)))
        rate = basin.knot_rate_hz * max(1, math.ceil(1.0 / (finest * basin.knot_rate_hz) - 1e-6))
        time = np.arange(math.floor(sea.duration_s * rate + 1e-6) + 1) / rate
        elevation = CubicSpline(data.x, data.y)(np.minimum(time, data.duration_s))
        fade = np.clip(np.minimum(time, time[-1] - time) / _FADE_S, 0.0, 1.0)
        elevation = elevation * 0.5 * (1.0 - np.cos(math.pi * fade))

        # Oblique waves reach the ends of the wall earlier or later than its centre.
        # Silence after the record keeps its end from wrapping round to its start.
        k_limit = math.pi / basin.max_pitch
        slowest = 0.5 * highest / k_limit
        reach = float(np.max(np.hypot(*basin.position.T)))
        if sea.spreading_s is None:
            reach = float(np.max(np.abs(basin.position @ [math.sin(mean), math.cos(mean)])))
        count = len(time) + math.ceil(reach / slowest * rate)
        spectrum = np.fft.rfft(elevation, count) * 2.0 / count
        omega = 2.0 * math.pi * rate / count * np.arange(len(spectrum), dtype=np.float64)
        energy = np.abs(spectrum) ** 2
        energy[0] = 0.0
        share = np.cumsum(energy) / np.sum(energy)

        notes = self._check_lost(float(1.0 - share[omega <= highest][-1]), highest)
        # Slow drift needs huge strokes and is not a wave. As in the formula spectra,
        # the band starts well below the lowest frequency that carries real energy.
        lowest = 0.5 * float(omega[np.searchsorted(share, _MAX_LOST_ENERGY)])
        if lowest < math.pi / 60.0:
            raise ValueError("the record is mostly slow drift, with periods above 60 s")
        drift = float(share[omega < lowest][-1])
        if drift > _NOTED_LOSS:
            slow = f"{2.0 * math.pi / lowest:.1f} s"
            notes += (f"{drift:.1%} of the wave energy, slower than {slow}, was left out.",)

        band = (omega >= lowest) & (omega <= highest)
        omega = np.asarray(omega[band], dtype=np.float64)
        phasor = np.asarray(spectrum[band] * sea.wave_scale, dtype=np.complex128)
        direction = self._directions(sea, mean, np.random.default_rng(sea.seed), len(omega))
        k = wavenumber(omega, basin.depth, basin.gravity)
        return WaveComponents(omega, k, direction, phasor, notes)

    def _can_generate(self, direction: Array) -> NDArray[np.bool_]:
        """True where at least one paddle faces the direction of travel."""
        travel = np.stack([np.sin(direction), np.cos(direction)])
        normal = self.basin.wall_normal[self.basin.enabled]
        return np.asarray((normal @ travel).max(axis=0) > 1e-9)

    @staticmethod
    def _peaks_and_height(sea: SeaState) -> tuple[tuple[float, ...], float]:
        if sea.swell is not None and sea.wind_sea is not None:
            hs = math.hypot(sea.swell.hs_m, sea.wind_sea.hs_m)
            return (sea.swell.tp_s, sea.wind_sea.tp_s), hs
        assert sea.hs_m is not None and sea.tp_s is not None
        return (sea.tp_s,), sea.hs_m

    def _density(self, sea: SeaState, omega: Array) -> Array:
        if sea.swell is not None and sea.wind_sea is not None:
            return spectra.ochi_hubble(omega, sea.swell, sea.wind_sea)
        assert sea.hs_m is not None and sea.tp_s is not None
        if sea.spectrum == "ittc":
            return spectra.ittc(omega, sea.hs_m, sea.tp_s)
        if sea.spectrum == "pierson_moskowitz":
            return spectra.pierson_moskowitz(omega, sea.hs_m, sea.tp_s)
        if sea.spectrum == "tma":
            depth, gravity = self.basin.depth, self.basin.gravity
            return spectra.tma(omega, sea.hs_m, sea.tp_s, depth, sea.gamma, gravity)
        return spectra.jonswap(omega, sea.hs_m, sea.tp_s, sea.gamma)

    # Paddle motion

    def paddle_phasors(self, waves: WaveComponents) -> ComplexArray:
        """First-order X / l phasors, shape (components, paddles)."""
        basin = self.basin
        cos_beta = self._travel(waves) @ basin.wall_normal.T
        ratio = height_to_stroke_ratio(waves.k[:, None], basin.depth, basin.hinge_height[None, :])
        # Paddles facing away from a component do not contribute to it.
        gain = np.clip(cos_beta, 0.0, None) / (ratio * basin.hinge_depth) * basin.enabled
        return np.asarray(-1j * gain * self._incident(waves))

    @staticmethod
    def _travel(waves: WaveComponents) -> Array:
        return np.stack([np.sin(waves.direction), np.cos(waves.direction)], axis=1)

    def _incident(self, waves: WaveComponents) -> ComplexArray:
        """A_c exp(-i k_c p_c.r_i), shape (components, paddles)."""
        lag = waves.k[:, None] * (self._travel(waves) @ self.basin.position.T)
        return np.asarray(waves.amplitude[:, None] * np.exp(-1j * lag))

    def _second_order_phasors(
        self, waves: WaveComponents, hooks: SecondOrderHooks
    ) -> tuple[Array, ComplexArray]:
        basin = self.basin
        incident = self._incident(waves)
        travel = self._travel(waves)
        # Paddles that share a hinge depth and wall normal share the transfer function.
        keys = np.column_stack([basin.hinge_depth, basin.wall_normal])
        groups, member = np.unique(keys, axis=0, return_inverse=True)
        member = member.reshape(-1)
        omegas, blocks = [], []
        for index, (hinge_depth, nx, ny) in enumerate(groups):
            along = travel @ np.array([ny, -nx])
            beta = np.arctan2(along, travel @ np.array([nx, ny]))
            columns = np.flatnonzero(member == index)
            facing = (np.abs(beta) < np.pi / 2)[:, None] * basin.enabled[columns]
            omega, x2 = second_order_displacement(
                hooks,
                omega=waves.omega,
                k=waves.k,
                beta=beta,
                amplitude_at_paddle=incident[:, columns] * facing,
                depth=basin.depth,
                hinge_height=basin.depth - hinge_depth,
                gravity=basin.gravity,
            )
            block = np.zeros((len(omega), basin.paddle_count), dtype=complex)
            block[:, columns] = x2 / hinge_depth
            omegas.append(omega)
            blocks.append(block)
        # The pairing depends only on the frequencies, so every group agrees on omega.
        return omegas[0], np.asarray(sum(blocks))

    @staticmethod
    def _evaluate(omega: Array, phasor: ComplexArray, time: Array) -> _Motion:
        """Sum Re{phasor exp(i omega t)} and two time derivatives."""
        shape = (len(time), phasor.shape[1])
        out = _Motion(np.empty(shape), np.empty(shape), np.empty(shape))
        p, q, w = phasor.real, phasor.imag, omega[:, None]
        for start in range(0, len(time), _PRODUCT_CHUNK):
            rows = slice(start, start + _PRODUCT_CHUNK)
            angle = np.outer(time[rows], omega)
            c, s = np.cos(angle), np.sin(angle)
            out.u[rows] = c @ p - s @ q
            out.du[rows] = -(c @ (w * q)) - s @ (w * p)
            out.ddu[rows] = s @ (w**2 * q) - c @ (w**2 * p)
        return out

    def _evaluate_noise(self, waves: WaveComponents, phasor: ComplexArray, count: int) -> _Motion:
        """The same sums at the first ``count`` knots, by inverse FFT."""
        length = waves.fft_length
        line = self._fourier_lines(waves.omega, length)
        rows = np.arange(count) % length
        out = _Motion(*(np.empty((count, phasor.shape[1])) for _ in range(3)))
        w = waves.omega[:, None]
        for start in range(0, phasor.shape[1], _FFT_COLUMNS):
            columns = slice(start, start + _FFT_COLUMNS)
            part = phasor[:, columns] * (0.5 * length)
            for target, values in ((out.u, part), (out.du, 1j * w * part), (out.ddu, -(w**2) * part)):
                half = np.zeros((length // 2 + 1, part.shape[1]), dtype=np.complex128)
                half[line] = values
                target[:, columns] = np.fft.irfft(half, length, axis=0)[rows]
        return out

    @staticmethod
    def _flap(orders: list[_Motion], scale: float, rows: slice) -> tuple[Array, Array, Array]:
        """Angle, velocity and acceleration with wave height scaled by ``scale``.

        Order n of the solution grows with the n-th power of the wave height.
        """
        u, du, ddu = (
            np.asarray(sum(scale ** (n + 1) * getattr(m, name)[rows] for n, m in enumerate(orders)))
            for name in ("u", "du", "ddu")
        )
        g = 1.0 / (1.0 + u * u)
        velocity = du * g
        return np.arctan(u), velocity, ddu * g - 2.0 * u * velocity**2

    def _peaks(self, orders: list[_Motion], scale: float, time: Array) -> dict[str, Peak]:
        """The point closest to (or furthest past) each limit, over all knots."""
        basin = self.basin
        left, right = basin.neighbor_pairs.T
        best: dict[str, Peak] = {}
        for start in range(0, len(time), _CHUNK):
            theta, velocity, acceleration = self._flap(orders, scale, slice(start, start + _CHUNK))
            checks = [
                ("angle", theta, basin.max_angle),
                ("velocity", velocity, basin.max_velocity),
                ("acceleration", acceleration, basin.max_acceleration),
            ]
            if len(left):
                difference = theta[:, left] - theta[:, right]
                checks.append(("neighbor_difference", difference, basin.max_neighbor_difference))
            for name, values, limits in checks:
                magnitude = np.abs(values)
                row, column = np.unravel_index(int(np.argmax(magnitude / limits)), magnitude.shape)
                ids = basin.paddle_id
                paddles: tuple[int, ...]
                if name == "neighbor_difference":
                    paddles = (int(ids[left[column]]), int(ids[right[column]]))
                else:
                    paddles = (int(ids[column]),)
                peak = Peak(
                    float(magnitude[row, column]),
                    float(limits[column]),
                    paddles,
                    float(time[start + row]),
                )
                if name not in best or peak.utilisation > best[name].utilisation:
                    best[name] = peak
        return best

    def _max_scale(self, orders: list[_Motion], time: Array, peaks: dict[str, Peak]) -> float:
        """Largest wave height factor that passes at every knot.

        Solves for the scale on the few knots known to be critical, then checks
        the whole record. A knot that still fails joins the critical set. The
        critical knots alone can only overestimate the scale, so the first
        value to pass the full check is the largest one.
        """
        critical: set[int] = set()
        scale = 1.0
        for _ in range(20):
            critical |= {int(np.searchsorted(time, peak.time_s)) for peak in peaks.values()}
            rows = np.array(sorted(critical))
            subset = [_Motion(m.u[rows], m.du[rows], m.ddu[rows]) for m in orders]
            scale = self._solve_scale(subset, time[rows], scale)
            peaks = self._peaks(orders, scale, time)
            if _worst(peaks) <= 1.0:
                return scale
        while _worst(peaks) > 1.0:
            scale *= 0.99
            peaks = self._peaks(orders, scale, time)
        return scale

    def _solve_scale(self, orders: list[_Motion], time: Array, scale: float) -> float:
        """Fixed-point solve for a worst utilisation just under 1.

        Peaks are close to proportional to the wave height, so dividing by the
        utilisation converges in a few steps.
        """
        for _ in range(50):
            utilisation = _worst(self._peaks(orders, scale, time))
            if 1.0 - 1e-5 <= utilisation <= 1.0:
                break
            # Aim just inside the limit so that the accepted band can be reached.
            scale *= (1.0 - 5e-6) / utilisation
        return scale

    # Record for inspection and export

    def _record(
        self,
        sea: SeaState,
        data: WaveData | None,
        waves: WaveComponents,
        paddles: list[tuple[Array, ComplexArray]],
        paddle_id: int,
    ) -> WaveRecord:
        """Elevation and one paddle's angle at the requested sample rate.

        ``paddles`` holds omega and the X / l phasors of each order.
        """
        rate = sea.sample_rate_hz or self.basin.knot_rate_hz
        if rate <= float(waves.omega.max()) / math.pi:
            raise ValueError(
                f"sample_rate_hz = {rate:g} is too low for waves of "
                f"{waves.omega.max() / (2.0 * math.pi):.2f} Hz"
            )
        count = _sample_count(sea, rate)
        column = int(np.flatnonzero(self.basin.paddle_id == paddle_id)[0])
        u = sum(sum_components(omega, x[:, column], rate, count) for omega, x in paddles)
        frequency, density, peak_period = self._target_spectrum(sea, data, waves)
        return WaveRecord(
            sample_rate_hz=rate,
            time=np.arange(count) / rate,
            elevation=sum_components(waves.omega, waves.amplitude, rate, count),
            paddle_id=paddle_id,
            angle=np.arctan(u),
            frequency_hz=frequency,
            density_m2_hz=density,
            peak_period_s=peak_period,
        )

    def _target_spectrum(
        self, sea: SeaState, data: WaveData | None, waves: WaveComponents
    ) -> tuple[Array, Array, float]:
        """Frequency in Hz, S(f) in m^2/Hz and the peak period, over the band that is made."""
        if sea.spectrum == "regular":
            assert sea.tp_s is not None
            return np.empty(0), np.empty(0), sea.tp_s
        if sea.spectrum == "custom_spectrum":
            assert data is not None
            return data.x, data.y * sea.wave_scale**2, data.peak_period_s
        if sea.spectrum == "custom_time_series":
            assert data is not None
            # The energy of the record's own components, averaged over groups of lines.
            size = math.ceil(len(waves.omega) / _SERIES_BANDS)
            starts = np.arange(0, len(waves.omega), size)
            members = np.diff(np.append(starts, len(waves.omega)))
            hz = waves.omega / (2.0 * math.pi)
            spacing = float(hz[1] - hz[0]) if len(hz) > 1 else 1.0 / sea.duration_s
            energy = np.add.reduceat(0.5 * np.abs(waves.amplitude) ** 2, starts)
            return (
                np.add.reduceat(hz, starts) / members,
                energy / (members * spacing),
                data.peak_period_s,
            )
        low, high = self._band(sea)
        periods, _ = self._peaks_and_height(sea)
        # The peaks themselves are on the grid, so the curve reaches its full height.
        peaks = [2.0 * math.pi / period for period in periods]
        omega = np.union1d(np.linspace(low, min(high, self._highest_omega()), 1000), peaks)
        density = self._density(sea, omega)
        peak_period = 2.0 * math.pi / float(omega[np.argmax(density)])
        return omega / (2.0 * math.pi), 2.0 * math.pi * density, peak_period

    # Entry point

    def synthesize(
        self, sea: SeaState, data: WaveData | None = None, *, time: ArrayLike | None = None
    ) -> PaddleTrajectory | LimitViolation:
        """Compute theta_i(t) for every paddle and check it against every limit.

        ``data`` is the uploaded file of a custom sea state.

        ``time`` defaults to the config's knot rate over ``duration_s``. Limits
        are checked at these samples, so a coarse custom ``time`` weakens them.

        Bad input raises ValueError; a sea state that is valid but too large
        returns a LimitViolation. Check ``accepted`` before using the result.
        """
        hooks = None
        if sea.correction == "schaffer_2nd_order":
            if self.second_order is None:
                raise NotImplementedError(
                    "schaffer_2nd_order needs SecondOrderHooks with validated F+ and F- functions"
                )
            hooks = self.second_order

        if time is None:
            rate = self.basin.knot_rate_hz
            times = np.arange(round(sea.duration_s * rate) + 1) / rate
        else:
            times = np.asarray(time, dtype=float)
            if times.ndim != 1 or len(times) == 0 or not np.all(np.isfinite(times)):
                raise ValueError("time must be a non-empty 1-D array of finite values")
            if np.any(np.diff(times) <= 0):
                raise ValueError("time must be strictly increasing")

        _sample_count(sea, sea.sample_rate_hz or self.basin.knot_rate_hz)

        waves = self.components(sea, data)
        notes = waves.notes
        disabled = self.basin.paddle_count - int(np.count_nonzero(self.basin.enabled))
        if disabled:
            notes += (f"{disabled} disabled paddles stay vertical and make no waves.",)
        paddles = [(waves.omega, self.paddle_phasors(waves))]
        if waves.fft_length and time is None:
            orders = [self._evaluate_noise(waves, paddles[0][1], len(times))]
        else:
            orders = [self._evaluate(*paddles[0], times)]
        if hooks is not None:
            paddles.append(self._second_order_phasors(waves, hooks))
            orders.append(self._evaluate(*paddles[1], times))

        peaks = self._peaks(orders, 1.0, times)
        worst = _worst(peaks)
        report = PreflightReport(
            _within(worst), peaks, self._max_scale(orders, times, peaks), notes
        )
        record = self._record(sea, data, waves, paddles, peaks["angle"].paddle_ids[0])
        if not report.accepted:
            return LimitViolation(sea, report, _round_down(report.max_scale), record)

        angle, velocity, _ = self._flap(orders, 1.0, slice(None))
        return PaddleTrajectory(sea, report, self.basin, times, angle, velocity, record)


def _sample_count(sea: SeaState, rate: float) -> int:
    count = round(sea.duration_s * rate) + 1
    if count > MAX_SAMPLES:
        raise ValueError(
            f"{sea.duration_s:g} s at {rate:g} Hz is {count:,} samples; at most "
            f"{MAX_SAMPLES:,} are allowed"
        )
    return count


def _worst(peaks: dict[str, Peak]) -> float:
    return max(peak.utilisation for peak in peaks.values())


def _round_down(scale: float) -> float:
    """Apply the margin and round down to 3 significant digits."""
    target = scale * (1.0 - _SUGGESTED_MARGIN)
    step = 10.0 ** (math.floor(math.log10(target)) - 2)
    return float(f"{math.floor(target / step) * step:.3g}")
