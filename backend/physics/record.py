"""The record an engineer inspects before approving a sea state.

It holds the elevation and one flap's command at the requested sample rate, and
the target spectrum. It is for charts and for the CSV export only: the drives
follow the knots of ``PaddleTrajectory``, and limits are checked on those.
"""

from __future__ import annotations

import io
from dataclasses import dataclass
from itertools import pairwise
from typing import Any

import numpy as np
from numpy.typing import NDArray

Array = NDArray[np.float64]

PREVIEW_POINTS = 2000
MAX_SAMPLES = 1_000_000


@dataclass(frozen=True, eq=False)
class WaveRecord:
    sample_rate_hz: float
    time: Array  # s
    elevation: Array  # m, at the centre of the main wall
    paddle_id: int  # the paddle closest to its angle limit
    angle: Array  # rad, that paddle's command at full amplitude, before the ramps
    # The target density over the frequencies used. Empty for a regular wave, which has none.
    frequency_hz: Array
    density_m2_hz: Array
    peak_period_s: float

    @property
    def calculated_hs_m(self) -> float:
        """4 sigma of the record itself, so it differs a little from the requested Hs."""
        return 4.0 * float(np.std(self.elevation))

    def preview(self) -> dict[str, Any]:
        """The ``preview_*`` arrays of the preflight answer, each of at most 2,000 points."""
        rows = envelope_rows(self.elevation, self.angle)
        lines = envelope_rows(self.density_m2_hz)
        return {
            "preview_time_s": np.round(self.time[rows], 6).tolist(),
            "preview_eta_m": np.round(self.elevation[rows], 6).tolist(),
            "preview_paddle_angle_deg": np.round(np.degrees(self.angle[rows]), 5).tolist(),
            "preview_paddle_id": self.paddle_id,
            "preview_freq_hz": np.round(self.frequency_hz[lines], 6).tolist(),
            "preview_spectrum_m2_hz": np.round(self.density_m2_hz[lines], 9).tolist(),
        }

    def to_csv(self) -> str:
        """All samples. The first two columns can be uploaded again as a wave record."""
        text = io.StringIO()
        text.write(f"time_s,elevation_m,paddle_{self.paddle_id}_angle_deg\n")
        columns = np.column_stack([self.time, self.elevation, np.degrees(self.angle)])
        np.savetxt(text, columns, fmt=("%.6f", "%.9f", "%.7f"), delimiter=",")
        return text.getvalue()


def envelope_rows(*series: Array, limit: int = PREVIEW_POINTS) -> NDArray[np.int64]:
    """Rows that keep the shape of long series: the extremes of each short stretch.

    Taking every n-th row instead would cut the crests, and the chart would then
    disagree with the reported peaks.
    """
    count = len(series[0])
    if count <= limit:
        return np.arange(count)
    stretches = (limit - 2) // (2 * len(series))
    edges = np.linspace(0, count, stretches + 1).astype(int)
    rows = {0, count - 1}
    for start, stop in pairwise(edges):
        for values in series:
            part = values[start:stop]
            rows |= {int(start + np.argmin(part)), int(start + np.argmax(part))}
    return np.array(sorted(rows))


def sum_components(
    omega: Array, phasor: NDArray[np.complex128], rate_hz: float, count: int
) -> Array:
    """sum Re{phasor exp(i omega t)} at ``count`` evenly spaced times from 0."""
    block = max(1, min(512, 4_000_000 // len(omega)))
    turn = np.exp(1j * np.outer(np.arange(block) / rate_hz, omega))
    out = np.empty(count)
    for start in range(0, count, block):
        values = turn @ (phasor * np.exp(1j * omega * (start / rate_hz)))
        out[start : start + block] = values.real[: count - start]
    return out
