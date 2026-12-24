"""Virtual EtherCAT axes for shadow mode and offline tests.

Each axis is a CiA 402 drive with a cascaded servo loop, moving a flap against
the water. The numbers are model output, not measurements, and are flagged as
simulated in telemetry.

Water load on a flap, as a torque about the hinge:

    T = J_added theta'' + B theta' - T_reflected

B comes from the energy that the flap radiates as waves at a reference period,
using the same Biesel transfer function as the synthesiser. J_added is an
order-of-magnitude estimate. Reflections are a delayed fraction of the paddle's
own radiated load, which gives the AWA filter something to absorb. Hydrostatic
load is left out, as for a flap with water on both sides.

The config gives the motor's rated torque but no gear ratio. By default the
gear is sized so that a flap at its maximum angle and the reference period
loads the motor to ``design_load`` of rated torque. ``gear_ratio`` overrides it.

A drive that is off or faulted stops and then holds, as a self-locking gear
would. The real behaviour is an open question (ARCHITECTURE.md section 6.5).
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

import numpy as np
from physics import Basin
from physics.biesel import height_to_stroke_ratio
from physics.dispersion import wavenumber

from .base import (
    CSP_MODE,
    LINK_HEALTHY,
    Array,
    Link,
    MotionDriver,
    PdoCommand,
    PdoFeedback,
)
from .cia402 import (
    SW_FOLLOWING_ERROR,
    SW_WARNING,
    DriveState,
    drive_transition,
    encode_statusword,
)


class FaultKind(StrEnum):
    DRIVE_FAULT = "drive_fault"  # the drive trips and stops its axis
    JAM = "jam"  # the flap is blocked; the drive notices only when it has to move
    COMM_LOST = "comm_lost"  # the slave drops out; its last values freeze
    SYNC_LOST = "sync_lost"
    STO = "sto"
    FORCE_SENSOR = "force_sensor"  # broken wire; only affects AWA
    DRIVE_WARNING = "drive_warning"


ERROR_FOLLOWING = 0x8611
ERROR_COMMUNICATION = 0x7500
ERROR_INJECTED = 0xFF01  # manufacturer-specific range

_REFLECTION_RATE_HZ = 100.0


@dataclass(frozen=True)
class VirtualPlantSettings:
    position_gain: float = 60.0  # 1/s
    velocity_feedforward: float = 0.8  # below 1 leaves a realistic following lag
    velocity_time_constant_s: float = 0.004
    following_error_deg: float = 2.0
    following_error_timeout_s: float = 0.05
    reference_period_s: float = 2.5
    structural_inertia_kg_m2: float = 35.0
    added_inertia_coefficient: float = 0.1  # times density * width * hinge_depth^4
    design_load: float = 0.8
    gear_ratio: float | None = None
    reflection: float = 0.1
    realign_rate_deg_s: float = 10.0


class VirtualDriver(MotionDriver):
    simulated = True
    transition_timeout_s = 0.5

    def __init__(
        self,
        basin: Basin,
        config: dict[str, Any],
        settings: VirtualPlantSettings | None = None,
    ) -> None:
        cycle_s = config["control"]["ethercat_cycle_us"] * 1e-6
        super().__init__(basin, config, cycle_s)
        self.settings = plant = settings or VirtualPlantSettings()
        self._dt = cycle_s
        count = basin.paddle_count

        # Hydrodynamic load
        defaults = config["paddle_defaults"]
        width = np.array(
            [p.get("overrides", {}).get("width_m", defaults["width_m"]) for p in config["paddles"]]
        )
        density, depth, g = config["basin"]["water_density_kg_m3"], basin.depth, basin.gravity
        lever = basin.hinge_depth
        omega = 2.0 * math.pi / plant.reference_period_s
        k = float(wavenumber(np.array([omega]), depth, g)[0])
        group_speed = 0.5 * omega / k * (1.0 + 2.0 * k * depth / math.sinh(2.0 * k * depth))
        ratio = height_to_stroke_ratio(np.full(count, k), depth, basin.hinge_height)
        # Radiated power 1/2 rho g A^2 cg per width equals 1/2 B omega^2 theta^2.
        self._damping = density * g * group_speed * (ratio * lever / omega) ** 2 * width
        self._added = plant.added_inertia_coefficient * density * width * lever**4
        self._inertia = self._added + plant.structural_inertia_kg_m2
        self._lever = lever

        # Drive train
        rated = config["ethercat"]["rated_torque_nm"]
        if plant.gear_ratio is None:
            needed = basin.max_angle * np.hypot(omega**2 * self._inertia, omega * self._damping)
            self.gear_ratio = float(np.max(needed)) / (plant.design_load * rated)
        else:
            self.gear_ratio = plant.gear_ratio
        self._rated = self.gear_ratio * rated  # Nm at the flap
        self._window = math.radians(plant.following_error_deg)

        # Reflections from the far end, at the reference period's group speed
        travel_s = 2.0 * config["basin"]["length_m"] / group_speed
        self._reflection_ticks = max(1, round(1.0 / (_REFLECTION_RATE_HZ * cycle_s)))
        length = max(1, round(travel_s / (self._reflection_ticks * cycle_s)))
        self._radiated = deque([np.zeros(count)] * length, maxlen=length)

        # State
        self._tick = 0
        self._theta: Array = np.zeros(count)
        self._omega: Array = np.zeros(count)
        self._error_s: Array = np.zeros(count)
        self._drive = np.full(count, DriveState.SWITCH_ON_DISABLED, dtype=np.uint8)
        self._controlword = np.zeros(count, dtype=np.uint16)
        self._steady = False  # the last cycle changed no drive state
        self._error_code = np.zeros(count, dtype=np.uint16)
        self._realign = np.zeros(count, dtype=bool)
        self._injected: dict[int, FaultKind] = {}
        self._masks = {kind: np.zeros(count, dtype=bool) for kind in FaultKind}
        self._last: PdoFeedback | None = None

    def connect(self) -> None:
        """Nothing to open."""

    def close(self) -> None:
        self.disable()

    def take_over(self, old: VirtualDriver) -> None:
        """Continue from the flap positions and faults of a driver at standstill."""
        self._tick = old._tick
        self._theta = old._theta.copy()
        self._drive, self._error_code = old._drive.copy(), old._error_code.copy()
        self._realign = old._realign.copy()
        self._injected = dict(old._injected)
        self._masks = {kind: mask.copy() for kind, mask in old._masks.items()}

    # Fault injection

    @property
    def injected(self) -> dict[int, FaultKind]:
        """Active injected faults by paddle id."""
        return dict(self._injected)

    def inject_fault(self, paddle_id: int, kind: FaultKind = FaultKind.DRIVE_FAULT) -> None:
        """Hold a fault on one paddle until ``clear_faults``. Replaces an earlier one."""
        index = self._index(paddle_id)
        if paddle_id in self._injected:
            self._masks[self._injected[paddle_id]][index] = False
        kind = FaultKind(kind)
        self._injected[paddle_id] = kind
        self._masks[kind][index] = True
        self._realign[index] = False

    def clear_faults(self, paddle_id: int | None = None) -> list[int]:
        """Repair one paddle or all; returns the ids that had a fault.

        This removes the cause only: a tripped drive still needs a reset. The
        repair includes setting the flap upright once its drive is off, because
        arming is refused while a flap is out of line.
        """
        if paddle_id is not None:
            self._index(paddle_id)
        cleared = [i for i in self._injected if paddle_id in (None, i)]
        for i in cleared:
            index = self._index(i)
            self._masks[self._injected.pop(i)][index] = False
            self._realign[index] = True
        return cleared

    def _index(self, paddle_id: int) -> int:
        if not 1 <= paddle_id <= self.basin.paddle_count:
            raise ValueError(f"paddle_id must be 1 to {self.basin.paddle_count}, got {paddle_id}")
        return paddle_id - 1

    # Cycle

    def _transfer(self, command: PdoCommand) -> PdoFeedback:
        self._tick += 1
        self._step_drives(command)
        torque, force, own_force = self._step_plant(command)
        return self._feedback(torque, force, own_force)

    def _step_drives(self, command: PdoCommand) -> None:
        masks = self._masks
        if self._injected:
            tripped = masks[FaultKind.DRIVE_FAULT] | masks[FaultKind.COMM_LOST]
        else:
            tripped = np.zeros(self.basin.paddle_count, dtype=bool)
        before = self._drive
        if self._steady and np.array_equal(command.controlword, self._controlword):
            drive = before.copy()  # the same inputs left it unchanged last cycle
        else:
            drive = drive_transition(before, command.controlword, self._controlword, ~tripped)
        self._controlword = command.controlword
        self._error_code[(self._drive == DriveState.FAULT) & (drive != DriveState.FAULT)] = 0

        # A finished quick stop ends in Switch On Disabled (0x605A = 2).
        drive[(drive == DriveState.QUICK_STOP_ACTIVE) & (self._omega == 0.0)] = (
            DriveState.SWITCH_ON_DISABLED
        )
        late = (drive == DriveState.OPERATION_ENABLED) & (
            self._error_s >= self.settings.following_error_timeout_s
        )
        if np.any(late):
            drive[late] = DriveState.FAULT
            self._error_code[late] = ERROR_FOLLOWING
        if self._injected:
            new = tripped & (drive != DriveState.FAULT)
            self._error_code[new & masks[FaultKind.DRIVE_FAULT]] = ERROR_INJECTED
            self._error_code[new & masks[FaultKind.COMM_LOST]] = ERROR_COMMUNICATION
            drive[tripped] = DriveState.FAULT
            drive[masks[FaultKind.STO] & (drive != DriveState.FAULT)] = (
                DriveState.SWITCH_ON_DISABLED
            )
        self._steady = np.array_equal(drive, before)
        self._drive = drive

    def _step_plant(self, command: PdoCommand) -> tuple[Array, Array, Array]:
        """Advance the flaps one cycle: motor torque, sensor force, own-motion force."""
        plant, dt = self.settings, self._dt
        enabled = self._drive == DriveState.OPERATION_ENABLED
        target = self.kinematics.to_angle(command.target_position)
        feedforward = self.kinematics.rate_to_angle(target, command.velocity_offset)

        error = target - self._theta
        self._error_s = np.where(enabled & (np.abs(error) > self._window), self._error_s + dt, 0.0)
        wanted = plant.velocity_feedforward * feedforward + plant.position_gain * error
        servo = (wanted - self._omega) / plant.velocity_time_constant_s
        braking = self.basin.max_acceleration
        brake = np.clip(-self._omega / dt, -braking, braking)

        reflected = self._radiated[0]
        water = self._damping * self._omega - reflected
        active = enabled | (self._omega != 0.0)
        limit = command.max_torque * 1e-3 * self._rated
        torque = np.clip(self._inertia * np.where(enabled, servo, brake) + water, -limit, limit)
        # Without drive power the holding brake, not the motor, takes the load.
        acceleration = np.where(enabled, (torque - water) / self._inertia, brake)
        torque = np.where(active, torque, 0.0)
        if self._injected:
            jammed = self._masks[FaultKind.JAM]
            acceleration = np.where(jammed, 0.0, acceleration)
            self._omega = np.where(jammed, 0.0, self._omega)

        self._omega = self._omega + acceleration * dt
        self._theta = self._theta + self._omega * dt
        if np.any(self._realign):
            self._realign_flaps(enabled)

        own = -(self._damping * self._omega + self._added * acceleration)
        if self._tick % self._reflection_ticks == 0:
            self._radiated.append(plant.reflection * self._damping * self._omega)
        return torque, (own + reflected) / self._lever, own / self._lever

    def _realign_flaps(self, enabled: Any) -> None:
        """Set repaired flaps upright by hand, as maintenance would."""
        free = self._realign & ~enabled & (self._omega == 0.0)
        step = math.radians(self.settings.realign_rate_deg_s) * self._dt
        self._theta -= np.where(free, np.clip(self._theta, -step, step), 0.0)
        self._realign &= ~(free & (self._theta == 0.0))

    def _feedback(self, torque: Array, force: Array, own_force: Array) -> PdoFeedback:
        count, masks = self.basin.paddle_count, self._masks
        statusword = encode_statusword(self._drive)
        statusword[self._error_code == ERROR_FOLLOWING] |= np.uint16(SW_FOLLOWING_ERROR)
        link = np.full(count, LINK_HEALTHY, dtype=np.uint32)
        force_status = np.ones(count, dtype=np.uint16)
        position = self.kinematics.to_counts(self._theta)
        velocity = self.kinematics.rate_to_counts(self._theta, self._omega)
        torque_raw = np.rint(torque / self._rated * 1000.0).astype(np.int16)
        force_raw = np.rint(force * 100.0).astype(np.int32)

        if self._injected:
            statusword[masks[FaultKind.DRIVE_WARNING]] |= np.uint16(SW_WARNING)
            link[masks[FaultKind.SYNC_LOST]] &= ~np.uint32(Link.SYNCHRONISED)
            link[masks[FaultKind.STO]] |= np.uint32(Link.STO_ACTIVE)
            broken = masks[FaultKind.FORCE_SENSOR]
            force_status[broken] = 0b100
            force_raw[broken] = 0
            lost = masks[FaultKind.COMM_LOST]
            link[lost] = Link.HOMED
            if self._last is not None:
                for new, old in (
                    (statusword, self._last.statusword),
                    (position, self._last.position),
                    (velocity, self._last.velocity),
                    (torque_raw, self._last.torque),
                    (force_raw, self._last.force),
                ):
                    new[lost] = old[lost]

        self._last = PdoFeedback(
            statusword=statusword,
            mode_display=np.full(count, CSP_MODE, dtype=np.int8),
            position=position,
            velocity=velocity,
            torque=torque_raw,
            error_code=self._error_code.copy(),
            digital_inputs=np.zeros(count, dtype=np.uint32),
            force=force_raw,
            force_status=force_status,
            link=link,
            dc_time_ns=round(self._tick * self._dt * 1e9),
            wkc_error_count=0,
            safety_chain_closed=not masks[FaultKind.STO].any(),
            own_force_n=own_force,
        )
        return self._last
