"""Measured or custom wave data from CSV text: a spectrum or an elevation record.

Every problem is a ValueError that names the line and column, because the
operator sees the text as it is.
"""

from __future__ import annotations

import csv
import math
from dataclasses import dataclass, field
from typing import Any, Literal

import numpy as np
from numpy.typing import NDArray

Array = NDArray[np.float64]

DataKind = Literal["custom_spectrum", "custom_time_series"]
DATA_KINDS = ("custom_spectrum", "custom_time_series")
COLUMNS: dict[str, tuple[str, str]] = {
    "custom_spectrum": ("frequency_hz", "energy_m2_s"),
    "custom_time_series": ("time_s", "elevation_m"),
}

_MAX_SPECTRUM_ROWS = 10_000
_MAX_SERIES_ROWS = 250_000
_MIN_ROWS = {"custom_spectrum": 3, "custom_time_series": 16}
MIN_RECORD_S = 10.0  # room for both ramps
MAX_RECORD_S = 1200.0
_PEAK_PERIOD_S = (0.2, 60.0)  # the same range as tp_s
_MAX_GAP = 3.0  # longest time step, relative to the usual one


def read_columns(text: str, columns: tuple[str, ...], max_rows: int) -> list[Array]:
    """The named columns of a CSV with a header row; other columns are ignored.

    Blank lines and lines that start with # are skipped.
    """
    positions: list[int] | None = None
    rows: list[list[float]] = []
    reader = csv.reader(text.removeprefix("\ufeff").splitlines(), skipinitialspace=True)
    try:
        for cells in reader:
            line = reader.line_num
            if not any(c.strip() for c in cells) or cells[0].lstrip().startswith("#"):
                continue
            if positions is None:
                names = [c.strip().lower() for c in cells]
                missing = [c for c in columns if c not in names]
                if missing:
                    hint = " Separate columns with commas." if len(cells) == 1 else ""
                    raise ValueError(
                        f"line {line}: the header must name the columns {', '.join(columns)}; "
                        f"{', '.join(missing)} is missing.{hint}"
                    )
                doubled = [c for c in columns if names.count(c) > 1]
                if doubled:
                    raise ValueError(f"line {line}: column {doubled[0]} appears twice")
                positions = [names.index(c) for c in columns]
                continue
            if len(rows) >= max_rows:
                raise ValueError(f"the file has more than {max_rows} data rows")
            row = []
            for name, position in zip(columns, positions, strict=True):
                cell = cells[position].strip() if position < len(cells) else ""
                try:
                    value = float(cell)
                except ValueError:
                    value = math.nan
                if not math.isfinite(value):
                    shown = f"{cell[:40]!r} is not a number" if cell else "the value is missing"
                    raise ValueError(f"line {line}, {name}: {shown}")
                row.append(value)
            rows.append(row)
    except csv.Error as error:
        raise ValueError(f"line {reader.line_num}: not valid CSV: {error}") from error
    if positions is None:
        raise ValueError("the file is empty")
    if not rows:
        raise ValueError("the file has a header but no data rows")
    return list(np.array(rows, dtype=float).T)


@dataclass(frozen=True, eq=False)
class WaveData:
    """``x`` is frequency (Hz) or time from zero (s); ``y`` is energy (m^2 s) or elevation (m)."""

    kind: DataKind
    x: Array
    y: Array
    notes: tuple[str, ...] = field(default=())

    @property
    def m0(self) -> float:
        """Variance of the surface elevation, m^2."""
        if self.kind == "custom_spectrum":
            return float(np.trapezoid(self.y, self.x))
        return float(np.var(self.y))

    @property
    def hs_m(self) -> float:
        return 4.0 * math.sqrt(self.m0)

    @property
    def peak_period_s(self) -> float:
        if self.kind == "custom_spectrum":
            return 1.0 / float(self.x[np.argmax(self.y)])
        # Periodogram averaged over neighbouring bins, as one bin alone is random.
        step = float(np.median(np.diff(self.x)))
        count = max(16, round(self.duration_s / step))
        even = np.interp(np.arange(count) * self.duration_s / count, self.x, self.y)
        power = np.abs(np.fft.rfft(even - even.mean()))[1:] ** 2
        power = np.convolve(power, [1.0, 2.0, 3.0, 2.0, 1.0], mode="same")
        return self.duration_s / float(np.argmax(power) + 1)

    @property
    def duration_s(self) -> float:
        """Length of an elevation record; 0 for a spectrum."""
        return float(self.x[-1]) if self.kind == "custom_time_series" else 0.0

    def summary(self) -> dict[str, Any]:
        series = self.kind == "custom_time_series"
        return {
            "rows": len(self.x),
            "hs_m": self.hs_m,
            "tp_s": self.peak_period_s,
            "duration_s": self.duration_s if series else None,
            "max_elevation_m": float(np.max(np.abs(self.y))) if series else None,
            "notes": list(self.notes),
        }


def parse_wave_data(kind: DataKind, text: str, depth: float) -> WaveData:
    """Read and check a CSV file. ``depth`` catches heights given in the wrong unit."""
    if kind not in DATA_KINDS:
        raise ValueError(f"kind must be one of {DATA_KINDS}, got {kind!r}")
    columns = COLUMNS[kind]
    spectrum = kind == "custom_spectrum"
    x, y = read_columns(text, columns, _MAX_SPECTRUM_ROWS if spectrum else _MAX_SERIES_ROWS)
    if len(x) < _MIN_ROWS[kind]:
        raise ValueError(f"at least {_MIN_ROWS[kind]} data rows are needed, got {len(x)}")
    falling = np.flatnonzero(np.diff(x) <= 0)
    if len(falling):
        i = int(falling[0])
        raise ValueError(
            f"{columns[0]} must rise from row to row, but data row {i + 2} has {x[i + 1]:g} "
            f"after {x[i]:g}"
        )
    return _spectrum(x, y, depth) if spectrum else _series(x, y, depth)


def _spectrum(frequency: Array, energy: Array, depth: float) -> WaveData:
    if frequency[0] < 0:
        raise ValueError(f"frequency_hz must not be negative, got {frequency[0]:g}")
    if np.any(energy < 0):
        i = int(np.argmax(energy < 0))
        raise ValueError(f"energy_m2_s must not be negative, data row {i + 1} has {energy[i]:g}")
    if frequency[0] == 0 and energy[0] > 0:
        raise ValueError("energy_m2_s must be 0 at 0 Hz, which is a level change and not a wave")
    if not np.any(energy > 0):
        raise ValueError("energy_m2_s is zero in every row")
    data = WaveData("custom_spectrum", frequency, energy)
    if data.hs_m >= depth:
        raise ValueError(
            f"the spectrum has Hs = {data.hs_m:.3g} m in {depth:g} m of water; "
            "check that energy_m2_s is in m^2 s (m^2/Hz)"
        )
    low, high = _PEAK_PERIOD_S
    if not low <= data.peak_period_s <= high:
        raise ValueError(
            f"the peak period is {data.peak_period_s:.3g} s, outside {low:g} to {high:g} s; "
            "check that frequency_hz is in Hz and not rad/s"
        )
    return data


def _series(time: Array, elevation: Array, depth: float) -> WaveData:
    steps = np.diff(time)
    usual = float(np.median(steps))
    widest = int(np.argmax(steps))
    if steps[widest] > _MAX_GAP * usual:
        raise ValueError(
            f"time_s has a gap of {steps[widest]:.3g} s after t = {time[widest]:g} s "
            f"(the usual step is {usual:.3g} s)"
        )
    time = time - time[0]
    if not MIN_RECORD_S <= time[-1] <= MAX_RECORD_S:
        raise ValueError(
            f"the record is {time[-1]:.4g} s long; it must be {MIN_RECORD_S:g} to {MAX_RECORD_S:g} s"
        )
    mean = float(np.mean(elevation))
    elevation = elevation - mean
    largest = float(np.max(np.abs(elevation)))
    if largest >= depth:
        raise ValueError(
            f"elevation_m reaches {largest:.3g} m in {depth:g} m of water; check that it is in m"
        )
    if largest < 1e-6:
        raise ValueError("elevation_m never changes, so there is no wave")
    notes = []
    if abs(mean) > 0.01 * largest:
        notes.append(f"The mean level of {mean:.3g} m was removed.")
    data = WaveData("custom_time_series", time, elevation, tuple(notes))
    if data.peak_period_s < 4.0 * usual:
        raise ValueError(
            f"time_s has a step of {usual:.3g} s, too coarse for waves of "
            f"{data.peak_period_s:.3g} s period: at least 4 samples per period are needed"
        )
    return data
