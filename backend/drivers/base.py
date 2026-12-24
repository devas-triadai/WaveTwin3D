"""The driver interface: angles in, angles and health out, CiA 402 in between.

``MotionDriver`` holds everything that must not differ between the simulator
and the hardware: unit conversion, the CiA 402 master, jump-free enabling and
the fault flags. A driver only moves process data, in ``_transfer``.

Call ``exchange`` and every command from one thread.
"""

from __future__ import annotations

import math
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass
from enum import IntFlag
from typing import Any, Protocol

import numpy as np
from control import FaultFlag
from numpy.typing import NDArray
from physics import Basin, ConfigError

from .cia402 import (
    SW_FOLLOWING_ERROR,
    SW_WARNING,
    DriveState,
    Goal,
    States,
    controlwords,
    decode_statusword,
)

Array = NDArray[np.float64]
Mask = NDArray[np.bool_]

CSP_MODE = 8
_TORQUE_LIMIT_S = 0.1  # time at the torque limit that raises TORQUE_LIMIT
_RESET_EXCHANGES = 5  # length of the fault reset pulse
_DISABLED_DRIFT = math.radians(1.0)  # largest tilt of a disabled flap while others move
_ALIGN_RATE = math.radians(0.5)  # rad/s, closes the small offset left when enabling


class DriverError(RuntimeError):
    """The driver cannot do what was asked (``HARDWARE_UNAVAILABLE``)."""


class NotCommissionedError(DriverError):
    """Live operation is locked (``NOT_COMMISSIONED``)."""


def require_commissioned(config: dict[str, Any]) -> None:
    """Refuse live operation until limits and scaling are both marked verified."""
    missing = [
        name
        for name in ("limits_verified", "kinematics_verified")
        if config.get("commissioning", {}).get(name) is not True
    ]
    if missing:
        raise NotCommissionedError(
            "live mode is locked: commissioning."
            + " and commissioning.".join(missing)
            + " not true"
        )


# --- Configuration ---------------------------------------------------------


class Kinematics:
    """Flap angle (rad) to drive counts, linear or from a calibrated table."""

    def __init__(self, data: dict[str, Any], max_angle: float) -> None:
        if data["type"] == "linear":
            scale = data["counts_per_rad"] * (-1.0 if data["invert"] else 1.0)
            angle = np.array([-max_angle, max_angle]) * 2.0
            counts = angle * scale
        else:
            angle = np.radians(data["angle_deg"])
            counts = np.array(data["position_counts"], dtype=float)
            if len(angle) != len(counts):
                raise ConfigError("kinematics: angle_deg and position_counts differ in length")
            steps = np.diff(counts)
            if np.any(np.diff(angle) <= 0) or not (np.all(steps > 0) or np.all(steps < 0)):
                raise ConfigError("kinematics: the table must be strictly monotonic")
            if angle[0] > -max_angle or angle[-1] < max_angle:
                raise ConfigError("kinematics: the table must cover the maximum angle")
        if np.max(np.abs(counts)) >= 2**31:
            raise ConfigError("kinematics: positions do not fit in 32 bits")
        self._linear = float(scale) if data["type"] == "linear" else None
        self._angle, self._counts = angle, counts
        self._slope = np.diff(counts) / np.diff(angle)

    def _slope_at(self, angle: Array) -> Any:
        if self._linear is not None:
            return self._linear
        index = np.searchsorted(self._angle, angle, side="right") - 1
        return self._slope[np.clip(index, 0, len(self._slope) - 1)]

    def to_counts(self, angle: Array) -> NDArray[np.int32]:
        if self._linear is not None:
            counts = angle * self._linear
        else:
            counts = np.interp(angle, self._angle, self._counts)
        return np.asarray(np.rint(counts), dtype=np.int32)

    def to_angle(self, counts: NDArray[Any]) -> Array:
        if self._linear is not None:
            return np.asarray(counts / self._linear)
        order = slice(None) if self._counts[-1] > self._counts[0] else slice(None, None, -1)
        return np.asarray(np.interp(counts, self._counts[order], self._angle[order]))

    def rate_to_counts(self, angle: Array, rate: Array) -> NDArray[np.int32]:
        return np.asarray(np.rint(rate * self._slope_at(angle)), dtype=np.int32)

    def rate_to_angle(self, angle: Array, counts: NDArray[Any]) -> Array:
        return np.asarray(counts / self._slope_at(angle))


class AngleScaling(Protocol):
    """Conversion between flap angles (rad) and drive counts, for all paddles at once."""

    def to_counts(self, angle: Array) -> NDArray[np.int32]: ...
    def to_angle(self, counts: NDArray[Any]) -> Array: ...
    def rate_to_counts(self, angle: Array, rate: Array) -> NDArray[np.int32]: ...
    def rate_to_angle(self, angle: Array, counts: NDArray[Any]) -> Array: ...


class PaddleKinematics:
    """A different ``Kinematics`` for each paddle, evaluated together.

    Rod-driven flaps are not linear, and no two linkages are quite the same.
    Past the ends of a table the angle is held, as ``Kinematics`` does.
    """

    def __init__(self, paddles: list[Kinematics]) -> None:
        size = max(len(k._angle) for k in paddles)
        shape = (len(paddles), size)
        # Unused breakpoints lie at infinity, so no angle ever reaches them.
        self._angle, self._angle_counts = np.full(shape, np.inf), np.zeros(shape)
        self._counts, self._counts_angle = np.full(shape, np.inf), np.zeros(shape)
        self._slope = np.zeros((len(paddles), size - 1))
        self._last = np.array([len(k._angle) - 2 for k in paddles])
        self._rows = np.arange(len(paddles))
        for i, k in enumerate(paddles):
            n = len(k._angle)
            order = slice(None) if k._counts[-1] > k._counts[0] else slice(None, None, -1)
            self._angle[i, :n], self._angle_counts[i, :n] = k._angle, k._counts
            self._counts[i, :n], self._counts_angle[i, :n] = k._counts[order], k._angle[order]
            self._slope[i, : n - 1] = k._slope

    def _segment(self, breakpoints: Array, x: Array) -> NDArray[np.int64]:
        index = np.count_nonzero(breakpoints <= x[:, None], axis=1) - 1
        return np.asarray(np.clip(index, 0, self._last))

    def _interpolate(self, xs: Array, ys: Array, x: Array) -> Array:
        i, rows = self._segment(xs, x), self._rows
        x0, y0 = xs[rows, i], ys[rows, i]
        part = np.clip((x - x0) / (xs[rows, i + 1] - x0), 0.0, 1.0)
        return np.asarray(y0 + part * (ys[rows, i + 1] - y0))

    def to_counts(self, angle: Array) -> NDArray[np.int32]:
        counts = self._interpolate(self._angle, self._angle_counts, angle)
        return np.asarray(np.rint(counts), dtype=np.int32)

    def to_angle(self, counts: NDArray[Any]) -> Array:
        return self._interpolate(self._counts, self._counts_angle, counts.astype(float))

    def rate_to_counts(self, angle: Array, rate: Array) -> NDArray[np.int32]:
        slope = self._slope[self._rows, self._segment(self._angle, angle)]
        return np.asarray(np.rint(rate * slope), dtype=np.int32)

    def rate_to_angle(self, angle: Array, counts: NDArray[Any]) -> Array:
        return np.asarray(counts / self._slope[self._rows, self._segment(self._angle, angle)])


@dataclass(frozen=True, eq=False)
class AxisMap:
    """Paddles to EtherCAT axes. Arrays are in paddle ``id`` order, 0-based."""

    segment_count: int
    max_axes_per_segment: int
    segment: NDArray[np.int64]
    slot: NDArray[np.int64]  # segment * max_axes_per_segment + axis

    @classmethod
    def from_config(cls, config: dict[str, Any]) -> AxisMap:
        ethercat = config["ethercat"]
        segments, axes = ethercat["segment_count"], ethercat["max_axes_per_segment"]
        segment = np.array([p["ethercat"]["segment"] for p in config["paddles"]])
        axis = np.array([p["ethercat"]["axis_index"] for p in config["paddles"]])
        if segment.max() > segments or axis.max() > axes:
            raise ConfigError("a paddle's EtherCAT segment or axis_index is out of range")
        slot = (segment - 1) * axes + axis - 1
        if len(np.unique(slot)) != len(slot):
            raise ConfigError("two paddles share one EtherCAT axis")
        return cls(segments, axes, segment - 1, slot)

    @property
    def slot_count(self) -> int:
        return self.segment_count * self.max_axes_per_segment


# --- Process data ----------------------------------------------------------


class Link(IntFlag):
    """Per-axis bus status that the CiA 402 objects do not carry."""

    OPERATIONAL = 1 << 0  # slave in OP
    DATA_VALID = 1 << 1  # working counter correct
    SYNCHRONISED = 1 << 2  # distributed clock error in range
    HOMED = 1 << 3
    STO_ACTIVE = 1 << 4


LINK_HEALTHY = int(Link.OPERATIONAL | Link.DATA_VALID | Link.SYNCHRONISED | Link.HOMED)
_CONNECTED = int(Link.OPERATIONAL | Link.DATA_VALID)


@dataclass(frozen=True, eq=False)
class PdoCommand:
    """RxPDO 0x1600 for every paddle."""

    sequence: int
    controlword: NDArray[np.uint16]
    target_position: NDArray[np.int32]
    velocity_offset: NDArray[np.int32]  # counts/s
    max_torque: int  # 0.1 %


@dataclass(frozen=True, eq=False)
class PdoFeedback:
    """TxPDO 0x1A00, the AWA force input and bus diagnostics for every paddle."""

    statusword: NDArray[np.uint16]
    mode_display: NDArray[np.int8]
    position: NDArray[np.int32]
    velocity: NDArray[np.int32]  # counts/s
    torque: NDArray[np.int16]  # 0.1 %
    error_code: NDArray[np.uint16]
    digital_inputs: NDArray[np.uint32]
    force: NDArray[np.int32]  # 0.01 N
    force_status: NDArray[np.uint16]
    link: NDArray[np.uint32]
    dc_time_ns: int = 0
    sync_jitter_us: float = 0.0
    cycle_exec_us: float = 0.0
    wkc_error_count: int = 0
    safety_chain_closed: bool = True
    own_force_n: Array | None = None  # the part of force caused by the paddle's own motion


@dataclass(frozen=True, eq=False)
class DriverFeedback:
    """One exchange in SI units, in paddle ``id`` order."""

    angle: Array  # rad
    velocity: Array  # rad/s
    torque_percent: Array  # of rated torque, signed
    force_n: Array  # positive when water pushes along wall_normal
    force_valid: Mask
    own_force_n: Array | None
    fault_flags: NDArray[np.uint32]
    drive_state: States
    error_code: NDArray[np.uint16]
    segment_synchronised: Mask  # one per segment
    segment_operational: NDArray[np.int64]  # axes in OP, one per segment
    raw: PdoFeedback

    @property
    def drives_enabled(self) -> int:
        return int(np.count_nonzero(self.drive_state == DriveState.OPERATION_ENABLED))


# --- Driver ----------------------------------------------------------------


class MotionDriver(ABC):
    """N servo axes behind one interface.

    The drive of a disabled paddle is never enabled. Its own drive faults are
    then only warnings, but bus and safety faults still stop the basin, and so
    does the flap if it leaves the vertical while its neighbours are driven.
    """

    simulated: bool = False
    transition_timeout_s: float = 2.0  # longest time to enable all drives or clear faults

    def __init__(self, basin: Basin, config: dict[str, Any], exchange_period_s: float) -> None:
        ethercat = config["ethercat"]
        self.basin = basin
        self.config = config
        self.exchange_period_s = exchange_period_s
        self.axes = AxisMap.from_config(config)
        self.kinematics: AngleScaling = Kinematics(
            ethercat["kinematics"], float(basin.max_angle.max())
        )
        self.calibrated: frozenset[int] = frozenset()  # paddle ids with their own table
        self._max_torque_percent = float(ethercat["max_torque_percent"])
        self.axes_in_segment = np.bincount(self.axes.segment, minlength=self.axes.segment_count)

        count = basin.paddle_count
        self._off = ~basin.enabled
        self._some_off = bool(self._off.any())
        self._goal = Goal.DISABLED
        self._sequence = 0
        self._reset_exchanges = 0
        self._state: States = np.zeros(count, dtype=np.uint8)
        self._following: Mask = np.zeros(count, dtype=bool)
        self._was_enabled: Mask = np.zeros(count, dtype=bool)
        self._target: Array = np.zeros(count)
        self._actual: Array = np.zeros(count)
        self._offset: Array = np.zeros(count)
        self._saturated_s: Array = np.zeros(count)

    def calibrate(self, tables: Mapping[int, dict[str, Any]]) -> None:
        """Use a measured table, in config form, for each paddle id in ``tables``.

        The other paddles keep the scaling of the config. Only before the first
        exchange: a change of scaling moves every position that the drive reports.
        """
        if self._sequence:
            raise DriverError("calibration can only change before the driver is in use")
        if not tables:
            return
        shared = self.config["ethercat"]["kinematics"]
        limit = self.basin.max_angle
        self.kinematics = PaddleKinematics(
            [
                Kinematics(tables.get(int(i), shared), float(limit[i - 1]))
                for i in self.basin.paddle_id
            ]
        )
        self.calibrated = frozenset(tables)

    # For drivers

    @abstractmethod
    def connect(self) -> None:
        """Open the connection. Raises DriverError. Must not enable any drive."""

    @abstractmethod
    def close(self) -> None:
        """Release the connection. The drives must stop by themselves."""

    @abstractmethod
    def _transfer(self, command: PdoCommand) -> PdoFeedback:
        """Send one set of outputs and return the latest inputs. Must not raise
        for a lost connection: report it by clearing the ``Link`` bits."""

    # Commands. They set a goal; the drives follow during later exchanges.

    def enable(self) -> None:
        """Take all healthy drives to Operation Enabled, holding position."""
        self._set_goal(Goal.ENABLED)

    def disable(self) -> None:
        self._set_goal(Goal.DISABLED)

    def quick_stop(self) -> None:
        """Drive-level quick stop, which ends with the drives disabled."""
        self._set_goal(Goal.QUICK_STOP)

    def reset_faults(self) -> None:
        """Pulse fault reset on the faulted axes. Leaves every drive disabled."""
        self._set_goal(Goal.DISABLED)
        self._reset_exchanges = _RESET_EXCHANGES

    @property
    def goal(self) -> Goal:
        return self._goal

    @property
    def all_enabled(self) -> bool:
        ready = (self._was_enabled & self._following) | self._off
        return self._goal is Goal.ENABLED and bool(np.all(ready))

    def _judge_disabled(self, flags: NDArray[np.uint32]) -> None:
        """A disabled paddle: its drive faults are warnings, its tilt is a fault."""
        own = np.uint32(FaultFlag.DRIVE_FAULT | FaultFlag.FOLLOWING_ERROR | FaultFlag.TORQUE_LIMIT)
        downgraded = self._off & ((flags & own) != 0)
        flags[downgraded] = (flags[downgraded] & ~own) | np.uint32(FaultFlag.DRIVE_WARNING)
        if self._goal is Goal.ENABLED:
            tilted = self._off & (np.abs(self._actual) > _DISABLED_DRIFT)
            flags[tilted] |= np.uint32(FaultFlag.FOLLOWING_ERROR)

    def _set_goal(self, goal: Goal) -> None:
        self._goal = goal
        self._reset_exchanges = 0
        self._was_enabled[:] = False

    # Cycle

    def exchange(self, angle: Array, velocity: Array) -> DriverFeedback:
        """Command one set of angles (rad) and rates (rad/s); returns the latest feedback.

        An axis that is not enabled is always sent its own position, so it
        cannot jump when it is. Any offset from ``angle`` at that moment then
        closes slowly.
        """
        enabled = self._state == DriveState.OPERATION_ENABLED
        started = enabled & ~self._following
        if np.any(started):
            self._offset[started] = self._target[started] - angle[started]
        if np.any(self._offset):
            step = _ALIGN_RATE * self.exchange_period_s
            self._offset -= np.clip(self._offset, -step, step)
        self._following = enabled
        self._target = np.where(enabled, angle + self._offset, self._actual)

        reset = self._reset_exchanges > 0
        self._reset_exchanges -= reset
        self._sequence = (self._sequence + 1) & 0xFFFFFFFF
        words = controlwords(self._state, self._goal, reset)
        if self._some_off:
            words[self._off] = controlwords(self._state[self._off], Goal.DISABLED, reset)
        raw = self._transfer(
            PdoCommand(
                sequence=self._sequence,
                controlword=words,
                target_position=self.kinematics.to_counts(self._target),
                velocity_offset=self.kinematics.rate_to_counts(
                    self._target, np.where(enabled, velocity, 0.0)
                ),
                max_torque=round(self._max_torque_percent * 10.0),
            )
        )
        return self._decode(raw)

    def _decode(self, raw: PdoFeedback) -> DriverFeedback:
        state = decode_statusword(raw.statusword)
        enabled = (state == DriveState.OPERATION_ENABLED) & (raw.mode_display == CSP_MODE)
        self._state = state
        self._actual = self.kinematics.to_angle(raw.position)
        if self._goal is Goal.ENABLED:
            self._was_enabled |= enabled

        torque: Array = raw.torque.astype(float) * 0.1
        at_limit = np.abs(torque) >= self._max_torque_percent - 0.05
        self._saturated_s = np.where(at_limit, self._saturated_s + self.exchange_period_s, 0.0)
        connected = (raw.link & _CONNECTED) == _CONNECTED
        synchronised = (raw.link & Link.SYNCHRONISED) != 0
        faulted = (state == DriveState.FAULT) | (state == DriveState.FAULT_REACTION)
        force_valid = connected & ((raw.force_status & 0b101) == 0b001)

        flags = np.zeros(self.basin.paddle_count, dtype=np.uint32)
        for bad, flag in (
            (faulted, FaultFlag.DRIVE_FAULT),
            ((raw.statusword & SW_WARNING) != 0, FaultFlag.DRIVE_WARNING),
            (self._was_enabled & ~enabled, FaultFlag.NOT_OPERATIONAL),
            (~connected, FaultFlag.COMM_LOST),
            (~synchronised, FaultFlag.SYNC_LOST),
            (
                (enabled | faulted) & ((raw.statusword & SW_FOLLOWING_ERROR) != 0),
                FaultFlag.FOLLOWING_ERROR,
            ),
            (self._saturated_s >= _TORQUE_LIMIT_S, FaultFlag.TORQUE_LIMIT),
            (~force_valid, FaultFlag.FORCE_SENSOR_FAULT),
            ((raw.link & Link.STO_ACTIVE) != 0, FaultFlag.STO_ACTIVE),
            ((raw.link & Link.HOMED) == 0, FaultFlag.NOT_HOMED),
            ((raw.digital_inputs & 0b11) != 0, FaultFlag.LIMIT_SWITCH),
        ):
            flags |= bad * np.uint32(flag)

        if self._some_off:
            self._judge_disabled(flags)

        segments = self.axes.segment_count
        good = np.bincount(self.axes.segment, connected & synchronised, segments)
        operational = np.bincount(self.axes.segment, connected, segments)
        return DriverFeedback(
            angle=self._actual,
            velocity=self.kinematics.rate_to_angle(self._actual, raw.velocity),
            torque_percent=torque,
            force_n=raw.force.astype(float) * 0.01,
            force_valid=force_valid,
            own_force_n=raw.own_force_n,
            fault_flags=flags,
            drive_state=state,
            error_code=raw.error_code,
            segment_synchronised=good == self.axes_in_segment,
            segment_operational=operational.astype(np.int64),
            raw=raw,
        )
