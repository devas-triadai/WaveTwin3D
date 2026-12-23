"""Active wave absorption: per-paddle force feedback to an angle correction.

A paddle absorbs a wave by yielding to it, with a velocity in phase with the
force that the wave applies. The default filter is therefore a leaky integrator
of force, with a high-pass so that steady hydrostatic load gives no offset, and
a low-pass against sensor noise. Any stable IIR or FIR cascade can replace it.

Four things keep it from running away:

1. Every stage must have its poles inside the unit circle, and input and output
   are both bounded, so the correction never exceeds ``max_correction``.
2. The filter's peak gain over all frequencies is limited so that full-scale
   force cannot ask for more than ``max_correction``.
3. Moving a paddle itself changes the measured force. If the largest such gain,
   ``plant_gain_n_per_rad``, is given, the peak gain is also held below
   ``stability_margin / plant_gain``. The loop gain is then below 1 at every
   frequency, so the loop is stable whatever the phase (small-gain theorem).
   The saturation and fade gains never exceed 1, so they preserve this.
4. If a paddle's force or correction still keeps hitting its limit, the filter fades itself out
   and stays off until ``enable`` is called again.

Without a measured plant gain only 1, 2 and 4 apply: the correction stays
bounded and an oscillation is ended, but it is not ruled out.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np
from numpy.typing import ArrayLike, NDArray

from .safety_kernel import CosineEnvelope

Array = NDArray[np.float64]

_RUNAWAY_DECAY = 0.1  # how fast time at the limit is forgotten, relative to real time


@dataclass(frozen=True)
class Stage:
    """b(z) / a(z), coefficients in rising powers of z^-1. An FIR stage has a = (1,)."""

    b: tuple[float, ...]
    a: tuple[float, ...] = (1.0,)

    def __post_init__(self) -> None:
        if not self.b or not self.a or not np.all(np.isfinite([*self.b, *self.a])):
            raise ValueError("filter coefficients must be finite and not empty")
        if self.a[0] == 0.0:
            raise ValueError("a[0] must not be zero")
        if np.any(np.abs(np.roots(self.a)) >= 1.0):
            raise ValueError("unstable filter: every pole must be inside the unit circle")


def absorption_stages(
    cycle_s: float, highpass_hz: float = 0.1, lowpass_hz: float = 1.0
) -> tuple[Stage, ...]:
    """High-pass, leaky integrator and low-pass, by the bilinear transform.

    Between the two corner frequencies the output lags the force by about 90
    degrees, so the paddle velocity is in phase with the force.
    """
    if not 0.0 < highpass_hz < lowpass_hz < 0.5 / cycle_s:
        raise ValueError("need 0 < highpass_hz < lowpass_hz < half the cycle rate")
    k = 2.0 / cycle_s

    def lowpass(hz: float) -> Stage:
        p = 2.0 * math.pi * hz
        return Stage((p / (k + p), p / (k + p)), (1.0, (p - k) / (p + k)))

    p = 2.0 * math.pi * highpass_hz
    highpass = Stage((k / (k + p), -k / (k + p)), (1.0, (p - k) / (p + k)))
    return (highpass, lowpass(highpass_hz), lowpass(lowpass_hz))


def peak_gain(stages: Sequence[Stage]) -> float:
    """Largest magnitude of the cascade's frequency response."""
    poles = np.concatenate([np.roots(stage.a) for stage in stages])
    w = np.concatenate([[0.0], np.geomspace(1e-7, math.pi, 8192), np.abs(np.angle(poles))])
    delay = np.exp(-1j * w)
    response = np.ones(len(w), dtype=complex)
    for stage in stages:
        response *= np.polyval(stage.b[::-1], delay) / np.polyval(stage.a[::-1], delay)
    return float(np.max(np.abs(response)))


@dataclass(frozen=True)
class AwaSettings:
    cycle_s: float
    max_correction: float  # rad
    force_full_scale_n: float
    enabled_by_default: bool = False
    gain_rad_per_n: float | None = None  # wanted peak gain; None means the largest allowed
    plant_gain_n_per_rad: float | None = None  # largest force per angle of paddle motion
    stability_margin: float = 0.5
    fade_s: float = 1.0
    runaway_s: float = 1.0  # time at the limit that switches the filter off

    def __post_init__(self) -> None:
        for name in ("cycle_s", "force_full_scale_n", "fade_s", "runaway_s"):
            value = getattr(self, name)
            if not (math.isfinite(value) and value > 0.0):
                raise ValueError(f"{name} must be positive")
        for name in ("max_correction", "gain_rad_per_n"):
            value = getattr(self, name)
            if value is not None and not (math.isfinite(value) and value >= 0.0):
                raise ValueError(f"{name} must not be negative")
        plant = self.plant_gain_n_per_rad
        if plant is not None and not (math.isfinite(plant) and plant > 0.0):
            raise ValueError("plant_gain_n_per_rad must be positive")
        if not 0.0 < self.stability_margin < 1.0:
            raise ValueError("stability_margin must be between 0 and 1")

    @classmethod
    def from_config(cls, config: dict[str, Any], **changes: Any) -> AwaSettings:
        """Settings from the basin config; ``changes`` sets fields it does not hold."""
        awa = config["awa"]
        values: dict[str, Any] = {
            "cycle_s": config["control"]["ethercat_cycle_us"] * 1e-6,
            "max_correction": math.radians(awa["max_correction_deg"]),
            "force_full_scale_n": awa["force_full_scale_n"],
            "enabled_by_default": awa["enabled_by_default"],
        }
        return cls(**(values | changes))

    @property
    def gain_limit(self) -> float:
        """Largest peak gain allowed, in rad/N."""
        limit = self.max_correction / self.force_full_scale_n
        if self.plant_gain_n_per_rad is not None:
            limit = min(limit, self.stability_margin / self.plant_gain_n_per_rad)
        return limit


class AwaFilter:
    """One filter per paddle, run together. Call ``step`` once per cycle."""

    def __init__(
        self,
        paddle_count: int,
        settings: AwaSettings,
        stages: Sequence[Stage] | None = None,
    ) -> None:
        if paddle_count < 1:
            raise ValueError("paddle_count must be at least 1")
        self.settings = settings
        self._count = paddle_count
        stages = absorption_stages(settings.cycle_s) if stages is None else tuple(stages)
        peak = peak_gain(stages) if stages else 0.0
        if peak <= 0.0:
            raise ValueError("the filter needs at least one stage with a non-zero response")

        limit = settings.gain_limit
        wanted = limit if settings.gain_rad_per_n is None else settings.gain_rad_per_n
        self.gain = min(wanted, limit)  # peak gain in use, rad/N
        self.gain_limited = wanted > limit
        self._scale = self.gain / peak

        self._stages: list[tuple[Array, Array, Array]] = []
        for stage in stages:
            order = max(len(stage.a), len(stage.b))
            b, a = np.zeros(order), np.zeros(order)
            b[: len(stage.b)] = np.asarray(stage.b) / stage.a[0]
            a[: len(stage.a)] = np.asarray(stage.a) / stage.a[0]
            # One spare row of zeros keeps the update free of special cases.
            self._stages.append((b, a, np.zeros((order, paddle_count))))

        self._fade = CosineEnvelope(settings.cycle_s)
        self._time_at_limit: Array = np.zeros(paddle_count)
        self._correction: Array = np.zeros(paddle_count)
        self._velocity: Array = np.zeros(paddle_count)
        self._enabled = False
        self._runaway = False
        if settings.enabled_by_default:
            self.enable()

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def runaway_detected(self) -> bool:
        """True if the filter switched itself off. Cleared by ``enable``."""
        return self._runaway

    @property
    def velocity(self) -> Array:
        """Rate of the last correction, rad/s."""
        return self._velocity.copy()

    def enable(self) -> None:
        """Fade in over ``fade_s``."""
        self._runaway = False
        self._time_at_limit[:] = 0.0
        self._enabled = True
        self._fade.rise(self.settings.fade_s)

    def disable(self) -> None:
        """Fade out over ``fade_s``."""
        self._enabled = False
        self._fade.fall(self.settings.fade_s)

    def reset(self) -> None:
        """Forget all history. Only for use at standstill: the correction jumps to 0."""
        for _, _, memory in self._stages:
            memory[:] = 0.0
        self._time_at_limit[:] = 0.0
        self._correction[:] = 0.0
        self._velocity[:] = 0.0
        self._fade.reset()
        if self._enabled:
            self._fade.rise(self.settings.fade_s)

    def step(
        self,
        force: ArrayLike,
        expected_force: ArrayLike | None = None,
        valid: ArrayLike | None = None,
    ) -> Array:
        """Angle correction in rad for this cycle.

        ``force`` is in N, positive when water pushes along ``wall_normal``. For
        torque feedback, divide by the lever arm first. ``expected_force`` is
        the force due to the wanted wave, so that only the rest is absorbed.
        A paddle that is not ``valid``, or whose force is not finite, gets zero
        input, and its correction decays through the filter without a jump.
        """
        settings = self.settings
        signal = self._per_paddle("force", force)
        if expected_force is not None:
            signal = signal - self._per_paddle("expected_force", expected_force)
        usable = np.isfinite(signal)
        if valid is not None:
            usable &= self._per_paddle("valid", valid) != 0.0
        full_scale = settings.force_full_scale_n
        at_full_scale = usable & (np.abs(signal) >= full_scale)
        signal = np.where(usable, np.clip(signal, -full_scale, full_scale), 0.0)

        # The filter also runs while disabled, so that enabling has no transient.
        signal = signal * self._scale
        for b, a, memory in self._stages:
            output = b[0] * signal + memory[0]
            memory[:-1] = memory[1:] + b[1:, None] * signal - a[1:, None] * output
            signal = output

        fade = self._fade.step()
        limit = settings.max_correction
        if self._enabled and limit > 0.0:
            self._watch(at_full_scale | (np.abs(signal) >= limit))
        # A hard clip, not a soft one: soft compression could hold a small
        # oscillation steady below the level that _watch detects.
        correction = fade * np.clip(signal, -limit, limit)
        self._velocity = (correction - self._correction) / settings.cycle_s
        self._correction = correction
        return correction.copy()

    def _watch(self, at_limit: NDArray[np.bool_]) -> None:
        dt = self.settings.cycle_s
        change = np.where(at_limit, dt, -_RUNAWAY_DECAY * dt)
        self._time_at_limit = np.maximum(self._time_at_limit + change, 0.0)
        if np.any(self._time_at_limit >= self.settings.runaway_s):
            self._runaway = True
            self.disable()

    def _per_paddle(self, name: str, values: ArrayLike) -> Array:
        array = np.asarray(values, dtype=float)
        if array.shape != (self._count,):
            raise ValueError(f"{name} must have shape ({self._count},)")
        return array
