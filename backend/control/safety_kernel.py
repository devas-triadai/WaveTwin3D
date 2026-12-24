"""Per-tick motion envelope, limits and coordinated stop for N paddles.

Not safety rated: see ARCHITECTURE.md section 7. In live operation the 1 kHz
loop runs in TwinCAT. This module is the reference for that loop and drives the
simulator. Call every method from one thread.

Each tick the wanted motion is ``envelope * (target + correction)``. If it
breaks any limit it is not used. The kernel latches a fault and stops all
paddles together, as ARCHITECTURE.md section 2 requires.

The coordinated stop gives every paddle the same linear equation of motion,

    theta'' = -(w^2 theta + 2 z w theta'),

with w and z shared by all paddles, so the difference between two neighbours
obeys it too. Its energy x^2 + (x'/w)^2 never grows. Choosing w so that this
energy is within limit^2 for every angle and every neighbour difference keeps
all of them inside their limits until the paddles rest at zero. The stop uses
only the last commanded motion, never the target, which may be what failed.

A paddle moving outward cannot stop exactly at its limit. Each tick therefore
also checks that a stop from the wanted motion would stay in every limit, and
trips while that is still true. A sea state within a few percent of the
acceleration limit can trip this check although it passed preflight.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from enum import IntEnum, IntFlag, StrEnum
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import ArrayLike, NDArray
from physics.basin import DEFAULT_CONFIG_PATH, Basin, load_basin

Array = NDArray[np.float64]
Flags = NDArray[np.uint32]

MIN_RAMP_S = 3.0
MAX_RAMP_S = 15.0

# Time over which an envelope changes direction part-way through a ramp.
_REVERSAL_S = 0.5
# Relative tolerances for floating-point noise, not extra allowance.
_POSITION_TOLERANCE = 1e-9
_RATE_TOLERANCE = 1e-6
# Fraction of the acceleration limit a stop uses unless it needs more to stay in limits.
_STOP_ACCELERATION = 0.5
_STOP_MAX_OMEGA = 8.0  # rad/s, sets how quickly the last fraction of a degree closes
_STOP_ROOM = 1e-4  # smallest distance to a limit, as a fraction of it, in the stop check


class SystemState(IntEnum):
    """Codes of ARCHITECTURE.md section 2.1. The kernel itself never enters INIT
    or SAFE_STOP; those belong to the supervisor and the safety chain."""

    INIT = 0
    IDLE = 1
    ARMED = 2
    RAMP_UP = 3
    RUNNING = 4
    RAMP_DOWN = 5
    SAFE_STOP = 6
    FAULT = 7


class FaultFlag(IntFlag):
    """Bits of ARCHITECTURE.md section 5.2."""

    DRIVE_FAULT = 1 << 0
    DRIVE_WARNING = 1 << 1
    NOT_OPERATIONAL = 1 << 2
    COMM_LOST = 1 << 3
    SYNC_LOST = 1 << 4
    FOLLOWING_ERROR = 1 << 5
    ANGLE_LIMIT = 1 << 6
    VELOCITY_LIMIT = 1 << 7
    NEIGHBOR_LIMIT = 1 << 8
    TORQUE_LIMIT = 1 << 9
    FORCE_SENSOR_FAULT = 1 << 10
    STO_ACTIVE = 1 << 11
    NOT_HOMED = 1 << 12
    LIMIT_SWITCH = 1 << 13
    ACCELERATION_LIMIT = 1 << 14


# A warning needs no stop, and a lost force sensor only disables that paddle's AWA.
# Every other bit stops the basin, including reserved ones.
_NON_TRIPPING = np.uint32(FaultFlag.DRIVE_WARNING | FaultFlag.FORCE_SENSOR_FAULT)


class StopReason(StrEnum):
    NONE = "none"
    OPERATOR = "operator"
    QUICK_STOP = "quick_stop"
    PADDLE_FAULT = "paddle_fault"
    LIMIT_EXCEEDED = "limit_exceeded"
    TARGET_INVALID = "target_invalid"


class KernelStateError(RuntimeError):
    """The command is not allowed in the current state (``INVALID_STATE``)."""


def _check_ramp(name: str, seconds: float) -> float:
    if not MIN_RAMP_S <= seconds <= MAX_RAMP_S:
        raise ValueError(f"{name} must be {MIN_RAMP_S:g} to {MAX_RAMP_S:g} s, got {seconds:g}")
    return float(seconds)


@dataclass(frozen=True)
class KernelSettings:
    cycle_s: float
    ramp_up_s: float
    ramp_down_s: float

    def __post_init__(self) -> None:
        if not 0.0 < self.cycle_s <= 0.004:
            raise ValueError("cycle_s must be above 0 and at most 0.004")
        _check_ramp("ramp_up_s", self.ramp_up_s)
        _check_ramp("ramp_down_s", self.ramp_down_s)

    @classmethod
    def from_config(cls, config: dict[str, Any]) -> KernelSettings:
        control = config["control"]
        return cls(
            cycle_s=control["ethercat_cycle_us"] * 1e-6,
            ramp_up_s=control["ramp_up_s"],
            ramp_down_s=control["ramp_down_s"],
        )


# --- Envelope --------------------------------------------------------------


class CosineEnvelope:
    """Raised-cosine gain between 0 and 1, with a continuous rate.

    The gain is (1 - cos(phase)) / 2. A full ramp takes the requested time and a
    partial one proportionally less. Reversing part-way turns the phase rate
    around over a short time, so the gain never has a corner.
    """

    def __init__(self, cycle_s: float) -> None:
        self._dt = cycle_s
        self._phase = 0.0
        self._rate = 0.0
        self._target_rate = 0.0

    @property
    def value(self) -> float:
        return 0.5 * (1.0 - math.cos(self._phase))

    @property
    def at_zero(self) -> bool:
        return self._phase == 0.0

    @property
    def at_one(self) -> bool:
        return self._phase == math.pi

    def rise(self, duration_s: float) -> None:
        self._target_rate = math.pi / duration_s

    def fall(self, duration_s: float) -> None:
        self._target_rate = -math.pi / duration_s

    def reset(self) -> None:
        self._phase = self._rate = self._target_rate = 0.0

    def step(self) -> float:
        if self.at_zero or self.at_one:
            # The gain is flat here, so any phase rate starts smoothly.
            self._rate = self._target_rate
        else:
            change = 2.0 * abs(self._target_rate) / _REVERSAL_S * self._dt
            self._rate += min(max(self._target_rate - self._rate, -change), change)
        self._phase = min(max(self._phase + self._rate * self._dt, 0.0), math.pi)
        return self.value


# --- Limits ----------------------------------------------------------------


class MotionLimiter:
    """The angle, velocity, acceleration and neighbour limits of one basin."""

    def __init__(self, basin: Basin, cycle_s: float) -> None:
        self.basin = basin
        self.cycle_s = cycle_s
        self._left, self._right = basin.neighbor_pairs.T
        self._chains = self._find_chains()
        # The largest angles that respect the neighbour limits of every paddle around them.
        self._max_angle = self._lower_envelope(basin.max_angle)

    def _find_chains(self) -> list[tuple[NDArray[np.int64], Array, slice]]:
        """Connected walls: paddle order, cumulative limit, and the rows to keep.

        A closed wall is laid out three times so the middle copy sees all its
        neighbours in both directions.
        """
        limits = self.basin.max_neighbor_difference
        following = {
            int(a): (int(b), float(limit))
            for a, b, limit in zip(self._left, self._right, limits, strict=True)
        }
        starts = sorted(set(range(self.basin.paddle_count)) - {int(b) for b in self._right})
        seen: set[int] = set()
        chains = []
        for start in [*starts, *range(self.basin.paddle_count)]:
            if start in seen:
                continue
            order, gaps, current = [start], [], start
            seen.add(start)
            closed = False
            while current in following:
                current, gap = following[current]
                gaps.append(gap)
                if current == start:
                    closed = True
                    break
                order.append(current)
                seen.add(current)
            count = len(order)
            if closed:
                order, gaps = order * 3, (gaps * 3)[:-1]
            keep = slice(count, 2 * count) if closed else slice(0, count)
            distance = np.concatenate([[0.0], np.cumsum(gaps)])
            chains.append((np.array(order, dtype=np.int64), distance, keep))
        return chains

    def _lower_envelope(self, angle: Array) -> Array:
        """Largest angles below ``angle`` that respect every neighbour limit."""
        out = np.empty_like(angle)
        for order, distance, keep in self._chains:
            x = angle[order]
            forward = np.minimum.accumulate(x - distance) + distance
            backward = np.minimum.accumulate((x + distance)[::-1])[::-1] - distance
            out[order[keep]] = np.minimum(forward, backward)[keep]
        return out

    def project(self, angle: Array) -> Array:
        """Move angles inside the angle and neighbour limits.

        Angles that already comply come back unchanged. Otherwise the result is
        midway between the tightest compliant envelopes above and below.
        """
        limited = np.clip(angle, -self._max_angle, self._max_angle)
        if self._neighbors_within(limited):
            return limited
        middle = 0.5 * (self._lower_envelope(limited) - self._lower_envelope(-limited))
        return np.clip(middle, -self._max_angle, self._max_angle)

    def _neighbors_within(self, angle: Array) -> bool:
        difference = np.abs(angle[self._left] - angle[self._right])
        return bool(np.all(difference <= self.basin.max_neighbor_difference))

    def violations(self, wanted: Array, angle: Array, velocity: Array) -> Flags:
        """Limit flags for moving from ``angle`` to ``wanted`` in one cycle."""
        basin, dt = self.basin, self.cycle_s
        new_velocity = (wanted - angle) / dt
        flags = np.zeros(basin.paddle_count, dtype=np.uint32)

        def mark(bad: NDArray[np.bool_], flag: FaultFlag) -> None:
            flags[bad] |= np.uint32(flag)

        position, rate = 1.0 + _POSITION_TOLERANCE, 1.0 + _RATE_TOLERANCE
        mark(np.abs(wanted) > basin.max_angle * position, FaultFlag.ANGLE_LIMIT)
        mark(np.abs(new_velocity) > basin.max_velocity * rate, FaultFlag.VELOCITY_LIMIT)
        mark(
            np.abs(new_velocity - velocity) > basin.max_acceleration * dt * rate,
            FaultFlag.ACCELERATION_LIMIT,
        )
        difference = np.abs(wanted[self._left] - wanted[self._right])
        bad = difference > basin.max_neighbor_difference * position
        mark(self._left[bad], FaultFlag.NEIGHBOR_LIMIT)
        mark(self._right[bad], FaultFlag.NEIGHBOR_LIMIT)
        return flags

    def clamp(self, wanted: Array, angle: Array, velocity: Array) -> tuple[Array, Array]:
        """Hard clamp of one cycle's motion; returns the new angle and velocity.

        If the limits conflict, angle and neighbour difference win, because
        exceeding them can make flaps collide.
        """
        basin, dt = self.basin, self.cycle_s
        change = basin.max_acceleration * dt
        new = np.clip((wanted - angle) / dt, velocity - change, velocity + change)
        new = np.clip(new, -basin.max_velocity, basin.max_velocity)
        new_angle = self.project(angle + new * dt)
        return new_angle, (new_angle - angle) / dt

    def stop_band(self, angle: Array, velocity: Array) -> tuple[float, float, Flags]:
        """Smallest and largest w^2 for which a stop from here stays in every limit.

        The smallest comes from the angle and neighbour limits, the largest from
        the velocity and acceleration limits. No compliant stop of this kind
        exists if the first exceeds the second. The flags name the paddles and
        limits that set the two values.
        """
        basin = self.basin
        # The velocity is a backward difference, so it belongs half a cycle back.
        middle = angle - 0.5 * self.cycle_s * velocity
        x = np.concatenate([middle, middle[self._left] - middle[self._right]])
        rate = np.concatenate([velocity, velocity[self._left] - velocity[self._right]])
        limit = np.concatenate([basin.max_angle, basin.max_neighbor_difference])
        room = np.maximum(limit**2 - x**2, (_STOP_ROOM * limit) ** 2)
        needed = rate**2 / room
        worst = int(np.argmax(needed))

        # Peak acceleration w^2 sqrt(x^2 + (v/w)^2) and peak velocity sqrt(v^2 + (w x)^2).
        square, speed2 = np.maximum(middle**2, 1e-24), velocity**2
        most = basin.max_acceleration
        by_acceleration = 2.0 * most**2 / (speed2 + np.sqrt(speed2**2 + 4.0 * square * most**2))
        by_velocity = np.maximum(basin.max_velocity**2 - speed2, 0.0) / square
        slowest, fastest = int(np.argmin(by_acceleration)), int(np.argmin(by_velocity))

        flags = np.zeros(basin.paddle_count, dtype=np.uint32)
        if worst < basin.paddle_count:
            flags[worst] = FaultFlag.ANGLE_LIMIT
        else:
            flags[basin.neighbor_pairs[worst - basin.paddle_count]] = FaultFlag.NEIGHBOR_LIMIT
        if by_acceleration[slowest] < by_velocity[fastest]:
            allowed = float(by_acceleration[slowest])
            flags[slowest] |= np.uint32(FaultFlag.ACCELERATION_LIMIT)
        else:
            allowed = float(by_velocity[fastest])
            flags[fastest] |= np.uint32(FaultFlag.VELOCITY_LIMIT)
        return float(needed[worst]), allowed, flags

    def stop_step(self, angle: Array, velocity: Array) -> Array:
        """Next angles of the coordinated stop described in the module docstring."""
        basin, dt = self.basin, self.cycle_s
        change = basin.max_acceleration * dt
        close = -angle / dt
        if np.all(np.abs(close) <= change) and np.all(np.abs(close - velocity) <= change):
            return np.zeros_like(angle)

        position, speed = np.abs(angle), np.abs(velocity)
        gentle = _STOP_ACCELERATION * basin.max_acceleration
        root = speed + np.sqrt(speed**2 + gentle * position)
        omega = min(float(np.min(gentle / np.maximum(root, 1e-12))), _STOP_MAX_OMEGA)
        needed, allowed, _ = self.stop_band(angle, velocity)
        omega = min(max(omega, math.sqrt(needed)), math.sqrt(allowed))

        # Critical damping if the remaining acceleration permits it.
        spare = basin.max_acceleration - omega**2 * position
        damping = float(np.min(spare / np.maximum(2.0 * omega * speed, 1e-12)))
        damping = min(max(damping, 0.0), 1.0)
        acceleration = -(omega**2) * angle - 2.0 * damping * omega * velocity
        return np.asarray(angle + (velocity + acceleration * dt) * dt)


# --- Kernel ----------------------------------------------------------------


@dataclass(frozen=True, eq=False)
class KernelOutput:
    """The command for one cycle, in paddle ``id`` order."""

    state: SystemState
    reason: StopReason
    envelope: float
    angle: Array  # rad
    velocity: Array  # rad/s
    fault_flags: Flags  # present inputs plus everything latched since the last reset


class SafetyKernel:
    """Soft start and stop, limits, and the latched coordinated stop.

    Commands change state only; motion happens in ``step``, once per cycle.
    """

    def __init__(self, basin: Basin, settings: KernelSettings) -> None:
        self.basin = basin
        self.settings = settings
        self.limiter = MotionLimiter(basin, settings.cycle_s)
        self._envelope = CosineEnvelope(settings.cycle_s)
        self._state = SystemState.IDLE
        self._reason = StopReason.NONE
        self._latched = False
        self._angle: Array = np.zeros(basin.paddle_count)
        self._velocity: Array = np.zeros(basin.paddle_count)
        self._latched_flags: Flags = np.zeros(basin.paddle_count, dtype=np.uint32)
        self._input_flags: Flags = np.zeros(basin.paddle_count, dtype=np.uint32)

    @classmethod
    def from_config(cls, path: str | Path = DEFAULT_CONFIG_PATH) -> SafetyKernel:
        basin = load_basin(path)  # validates against the schema
        config = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls(basin, KernelSettings.from_config(config))

    def with_basin(self, basin: Basin) -> SafetyKernel:
        """A kernel for changed limits. Only at rest; a latched stop stays latched."""
        self._require("a change of limits", SystemState.IDLE, SystemState.FAULT)
        new = SafetyKernel(basin, self.settings)
        new._state, new._reason, new._latched = self._state, self._reason, self._latched
        new._latched_flags = self._latched_flags.copy()
        new._input_flags = self._input_flags.copy()
        return new

    @property
    def state(self) -> SystemState:
        return self._state

    @property
    def reason(self) -> StopReason:
        """Why the paddles last stopped, or are stopping."""
        return self._reason

    # Commands

    def arm(self) -> None:
        self._require("arm", SystemState.IDLE)
        self._state = SystemState.ARMED

    def disarm(self) -> None:
        self._require("disarm", SystemState.ARMED)
        self._state = SystemState.IDLE

    def start(self, ramp_s: float | None = None) -> None:
        """Begin the soft start. ``ramp_s`` replaces the configured time once."""
        self._require("start", SystemState.ARMED)
        seconds = self.settings.ramp_up_s if ramp_s is None else _check_ramp("ramp_s", ramp_s)
        self._envelope.rise(seconds)
        self._reason = StopReason.NONE
        self._state = SystemState.RAMP_UP

    def stop(self, ramp_s: float | None = None) -> None:
        """Begin the soft stop, which ends in ARMED."""
        self._require("stop", SystemState.RAMP_UP, SystemState.RUNNING)
        seconds = self.settings.ramp_down_s if ramp_s is None else _check_ramp("ramp_s", ramp_s)
        self._envelope.fall(seconds)
        self._reason = StopReason.OPERATOR
        self._state = SystemState.RAMP_DOWN

    def quick_stop(self) -> None:
        """Latched coordinated stop, accepted in any state."""
        self._trip(StopReason.QUICK_STOP)

    def reset(self) -> None:
        """Clear a latched stop and go to IDLE. Never causes motion.

        Refused until the paddles are at rest and every fault input has cleared.
        """
        self._require("reset", SystemState.FAULT)
        active = self._tripping(self._input_flags)
        if np.any(active):
            ids = self.basin.paddle_id[active != 0].tolist()
            raise KernelStateError(f"reset refused: fault still active on paddles {ids}")
        self._latched = False
        self._latched_flags[:] = 0
        self._reason = StopReason.NONE
        self._envelope.reset()
        self._state = SystemState.IDLE

    def _require(self, command: str, *states: SystemState) -> None:
        if self._state not in states:
            raise KernelStateError(f"{command} is not allowed in {self._state.name}")

    # Cycle

    def step(
        self,
        target: ArrayLike | None,
        correction: ArrayLike | None = None,
        faults: ArrayLike | None = None,
    ) -> KernelOutput:
        """Advance one cycle.

        ``target`` is the full-amplitude angle for this cycle, already
        interpolated to the cycle rate. ``correction`` is the AWA angle.
        ``faults`` holds the ``FaultFlag`` bits each paddle reports now.
        A missing or non-finite target while moving trips a coordinated stop.
        """
        count = self.basin.paddle_count
        self._input_flags = (
            np.zeros(count, dtype=np.uint32)
            if faults is None
            else np.array(faults, dtype=np.uint32)
        )
        if self._input_flags.shape != (count,):
            raise ValueError(f"faults must have shape ({count},)")
        if np.any(self._tripping(self._input_flags)):
            self._trip(StopReason.PADDLE_FAULT, self._input_flags)

        if self._moving and not self._latched:
            self._follow(target, correction)
        # A trip inside _follow is acted on in this same cycle.
        if self._moving and self._latched:
            wanted = self.limiter.stop_step(self._angle, self._velocity)
            self._apply(wanted)
            if not np.any(self._angle) and not np.any(self._velocity):
                self._envelope.reset()
                self._state = SystemState.FAULT

        return KernelOutput(
            state=self._state,
            reason=self._reason,
            envelope=self._envelope.value,
            angle=self._angle.copy(),
            velocity=self._velocity.copy(),
            fault_flags=self._latched_flags | self._input_flags,
        )

    @property
    def _moving(self) -> bool:
        return self._state in (SystemState.RAMP_UP, SystemState.RUNNING, SystemState.RAMP_DOWN)

    @staticmethod
    def _tripping(flags: Flags) -> Flags:
        return np.asarray(flags & ~_NON_TRIPPING, dtype=np.uint32)

    def _follow(self, target: ArrayLike | None, correction: ArrayLike | None) -> None:
        if target is None:
            self._trip(StopReason.TARGET_INVALID)
            return
        wanted = np.array(target, dtype=float)
        if correction is not None:
            wanted = wanted + np.asarray(correction, dtype=float)
        if wanted.shape != (self.basin.paddle_count,) or not np.all(np.isfinite(wanted)):
            self._trip(StopReason.TARGET_INVALID)
            return

        wanted[~self.basin.enabled] = 0.0  # also without an AWA correction
        wanted *= self._envelope.step()
        flags = self.limiter.violations(wanted, self._angle, self._velocity)
        velocity = (wanted - self._angle) / self.settings.cycle_s
        needed, allowed, limiting = self.limiter.stop_band(wanted, velocity)
        if needed > allowed:
            flags |= limiting
        if np.any(flags):
            self._trip(StopReason.LIMIT_EXCEEDED, flags)
            return
        self._apply(wanted)
        if self._state is SystemState.RAMP_UP and self._envelope.at_one:
            self._state = SystemState.RUNNING
        elif self._state is SystemState.RAMP_DOWN and self._envelope.at_zero:
            self._velocity[:] = 0.0
            self._state = SystemState.ARMED

    def _apply(self, wanted: Array) -> None:
        """The only place the command changes, so nothing can bypass the clamp."""
        self._angle, self._velocity = self.limiter.clamp(wanted, self._angle, self._velocity)

    def _trip(self, reason: StopReason, flags: Flags | None = None) -> None:
        """Latch a stop. The first reason is kept; flags accumulate."""
        if flags is not None:
            self._latched_flags |= flags
        if self._latched:
            return
        self._latched = True
        self._reason = reason
        self._state = SystemState.RAMP_DOWN if self._moving else SystemState.FAULT
