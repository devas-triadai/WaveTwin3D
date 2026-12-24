"""The control loop: trajectory, AWA, safety kernel and driver, plus commands.

One thread owns all of them. Other threads call ``submit``, which queues a
command and returns a Future. In shadow mode the loop runs the whole system at
the EtherCAT cycle rate against the virtual driver. Windows cannot guarantee
1 ms deadlines, so late cycles are caught up and long delays are dropped
from simulated time.

In live mode the same loop feeds TwinCAT with knots, and TwinCAT must
interpolate, limit and supervise them (see ``drivers.twincat_ads_driver``).
"""

from __future__ import annotations

import logging
import math
import queue
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import Future
from dataclasses import asdict, dataclass, replace
from functools import partial
from typing import Any, Literal

import numpy as np
from control import (
    AwaFilter,
    AwaSettings,
    FaultFlag,
    KernelOutput,
    KernelSettings,
    KernelStateError,
    SafetyKernel,
    StopReason,
    SystemState,
)
from drivers import DriverFeedback, DriveState, FaultKind, Goal, MotionDriver, VirtualDriver
from numpy.typing import NDArray
from physics import Basin, ConfigError, PaddleTrajectory
from telemetry import (
    FLAG_AWA_ACTIVE,
    FLAG_RECORDING,
    FLAG_SAFETY_CLOSED,
    FLAG_SIMULATED,
    FLAG_SYNCHRONISED,
    FrameEncoder,
    flag_names,
)

log = logging.getLogger(__name__)

Mode = Literal["shadow", "live"]

_MAX_BATCH = 20  # cycles run before the loop looks at commands again
_MAX_LAG_S = 0.1  # delay beyond which simulated time is dropped
_SLEEP_S = 0.002
_END_MARGIN_S = 1.0  # rest left in the record after the automatic soft stop
_ALIGN_TOLERANCE = math.radians(0.5)  # largest flap offset that arming accepts
_IGNORED_FAULTS = np.uint32(FaultFlag.DRIVE_WARNING | FaultFlag.FORCE_SENSOR_FAULT)
_MOVING = (SystemState.RAMP_UP, SystemState.RUNNING, SystemState.RAMP_DOWN)


class CommandError(RuntimeError):
    """A refused command, with an error code of ARCHITECTURE.md section 5.3."""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.details = details or {}


class KnotInterpolator:
    """Cubic Hermite interpolation of an accepted trajectory."""

    def __init__(self, trajectory: PaddleTrajectory) -> None:
        self.trajectory = trajectory
        self._rate = trajectory.basin.knot_rate_hz
        self.duration_s = float(trajectory.time[-1])

    def __call__(self, time_s: float) -> NDArray[np.float64] | None:
        """Angles at ``time_s``, or None past the end of the record."""
        position = time_s * self._rate
        i = int(position + 1e-9)
        angle, velocity = self.trajectory.angle, self.trajectory.velocity
        if i >= len(angle) - 1:
            return None
        s = max(position - i, 0.0)
        s2, s3 = s * s, s * s * s
        h = 1.0 / self._rate
        return np.asarray(
            (2 * s3 - 3 * s2 + 1) * angle[i]
            + (3 * s2 - 2 * s3) * angle[i + 1]
            + ((s3 - 2 * s2 + s) * h) * velocity[i]
            + ((s3 - s2) * h) * velocity[i + 1]
        )


@dataclass
class _Pending:
    """A command that finishes only when the drives have followed."""

    name: Literal["arm", "reset"]
    future: Future[Any]
    ticks_left: int


class Supervisor:
    """Start with ``start``, or call ``run_ticks`` to step without a thread."""

    def __init__(
        self,
        basin: Basin,
        config: dict[str, Any],
        on_frame: Callable[[bytes], None] = lambda frame: None,
        on_event: Callable[[str, dict[str, Any]], None] = lambda kind, data: None,
        calibration: Mapping[int, dict[str, Any]] | None = None,
    ) -> None:
        control = config["control"]
        if control["trajectory_min_lead_ms"] < 3000.0 / control["trajectory_knot_rate_hz"]:
            raise ConfigError("trajectory_min_lead_ms must be at least three knot periods")
        self.basin = basin
        self.config = config
        self.kernel = SafetyKernel(basin, KernelSettings.from_config(config))
        self.awa = AwaFilter(basin.paddle_count, AwaSettings.from_config(config))
        self.mode: Mode = "shadow"
        self._on_frame, self._on_event = on_frame, on_event
        self._dt = self.kernel.settings.cycle_s
        self._heartbeat_s = control["operator_heartbeat_timeout_ms"] * 1e-3
        self._heartbeat_at = time.monotonic()

        self._interpolator: KnotInterpolator | None = None
        self._wave_ticks = 0
        self._stop_note: str | None = None
        self._pending: _Pending | None = None

        self._ticks = 0
        self._ticks_per_frame = 1.0 / (control["telemetry_rate_hz"] * self._dt)
        self._next_frame = self._ticks_per_frame
        self._encoder = FrameEncoder(basin.paddle_count, basin.config_crc32)
        self._no_faults = np.zeros(basin.paddle_count, dtype=np.uint32)
        self._frame_flags = self._no_faults.copy()
        self._frame_exec_us = 0.0
        self._frame_jitter_us = 0.0
        self.dropped_s = 0.0  # simulated time lost to delays

        self._queue: queue.SimpleQueue[tuple[Callable[[], Any], Future[Any]]] = queue.SimpleQueue()
        self._thread: threading.Thread | None = None
        self._stopping = threading.Event()
        self._submit_lock = threading.Lock()
        self._crashed = False
        self.recording = False  # only shown in telemetry; any thread may set it
        self._replaying = False
        self._configuring = False

        self._seen_state: tuple[Any, ...] = ()
        self._seen_flags = self._no_faults
        self._seen_segments: list[dict[str, Any]] = []
        self._output = self.kernel.step(None)
        self._feedback: DriverFeedback
        self._exchange_in: int
        driver = VirtualDriver(basin, config)
        driver.calibrate(calibration or {})
        self._install(driver)
        self._publish_changes()

    # --- Threading ---------------------------------------------------------

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="control-loop", daemon=True)
        self._thread.start()

    def shutdown(self) -> None:
        """Stop the loop and release the driver. A live PLC then stops the paddles itself."""
        self._stopping.set()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
        with self._submit_lock:
            self._crashed = True
            self._fail_queue()
        self.driver.close()

    def submit(self, command: Callable[[], Any]) -> Future[Any]:
        """Run ``command`` on the control thread. If it returns a Future, wait for that too."""
        future: Future[Any] = Future()
        with self._submit_lock:
            if self._crashed:
                future.set_exception(CommandError("INTERNAL", "the control loop has stopped"))
            else:
                self._queue.put((command, future))
        return future

    def run_ticks(self, count: int) -> None:
        """Run queued commands, then ``count`` cycles, in the calling thread."""
        self._run_commands()
        for _ in range(count):
            self._tick()

    def _run(self) -> None:
        origin, done = time.perf_counter(), 0
        try:
            while not self._stopping.is_set():
                self._run_commands()
                due = int((time.perf_counter() - origin) / self._dt) - done
                lag = due * self._dt
                if lag > _MAX_LAG_S:
                    self.dropped_s += lag
                    origin += lag
                    due = 0
                for _ in range(min(due, _MAX_BATCH)):
                    self._tick()
                    done += 1
                if due <= _MAX_BATCH:
                    time.sleep(_SLEEP_S)
        except Exception:
            log.exception("the control loop failed")
            with self._submit_lock:
                self._crashed = True
                self._fail_queue()
            try:
                self.driver.close()
            except Exception:
                log.exception("the driver did not close")
            self._on_event(
                "state", {"state": "FAULT", "mode": self.mode, "reason": "internal_error"}
            )

    def _run_commands(self) -> None:
        while True:
            try:
                command, future = self._queue.get_nowait()
            except queue.Empty:
                return
            if not future.set_running_or_notify_cancel():
                continue
            try:
                result = command()
            except KernelStateError as error:
                future.set_exception(CommandError("INVALID_STATE", str(error)))
            except Exception as error:  # noqa: BLE001 - passed to the caller
                future.set_exception(error)
            else:
                if isinstance(result, Future):
                    result.add_done_callback(partial(_copy, target=future))
                else:
                    future.set_result(result)
            self._publish_changes()

    def _fail_queue(self) -> None:
        error = CommandError("INTERNAL", "the control loop has stopped")
        while not self._queue.empty():
            _, future = self._queue.get_nowait()
            if future.set_running_or_notify_cancel():
                future.set_exception(error)
        self._finish(error)

    # --- Cycle -------------------------------------------------------------

    def _tick(self) -> None:
        begun = time.perf_counter()
        self._ticks += 1
        self._supervise()

        feedback = self._feedback
        target = None
        if self.kernel.state in _MOVING:
            self._wave_ticks += 1
            if self._interpolator is not None:
                target = self._interpolator(self._wave_ticks * self._dt)
        correction = self.awa.step(feedback.force_n, feedback.own_force_n, feedback.force_valid)
        self._output = self.kernel.step(target, correction, feedback.fault_flags)
        self._publish_changes()

        self._exchange_in -= 1
        if self._exchange_in <= 0:
            self._exchange_in = self._exchange_ticks
            self._feedback = self.driver.exchange(self._output.angle, self._output.velocity)
            self._frame_jitter_us = max(self._frame_jitter_us, self._feedback.raw.sync_jitter_us)
        self._service_pending(self._output)

        self._frame_flags |= self._output.fault_flags
        if self.driver.simulated:
            exec_us = (time.perf_counter() - begun) * 1e6
        else:
            exec_us = self._feedback.raw.cycle_exec_us
        self._frame_exec_us = max(self._frame_exec_us, exec_us)
        if self._ticks >= self._next_frame:
            self._next_frame += self._ticks_per_frame
            self._send_frame()

    def _supervise(self) -> None:
        """Soft stops that the operator did not ask for."""
        if self.kernel.state not in (SystemState.RAMP_UP, SystemState.RUNNING):
            return
        ramp = self.kernel.settings.ramp_down_s
        if self._interpolator is not None:
            left = self._interpolator.duration_s - self._wave_ticks * self._dt
            if left <= ramp + _END_MARGIN_S:
                self._auto_stop("end_of_record")
                return
        if self.mode == "live" and time.monotonic() - self._heartbeat_at > self._heartbeat_s:
            self._auto_stop("heartbeat_lost")

    def _auto_stop(self, note: str) -> None:
        self.kernel.stop()
        self._stop_note = note

    def _service_pending(self, output: KernelOutput) -> None:
        pending = self._pending
        if pending is None:
            return
        pending.ticks_left -= 1
        if pending.name == "arm":
            if self.kernel.state is not SystemState.IDLE:
                self._finish(self._refusal("arming was interrupted by a fault or quick stop"))
            elif self.driver.all_enabled:
                self.kernel.arm()
                self._finish(None)
            elif pending.ticks_left <= 0:
                late = self._feedback.drive_state != DriveState.OPERATION_ENABLED
                late &= self.basin.enabled
                self.driver.disable()
                self._finish(
                    CommandError(
                        "HARDWARE_UNAVAILABLE",
                        "some drives did not reach Operation Enabled",
                        {"paddle_ids": self._ids(late)},
                    )
                )
        else:
            # The kernel checks the flags of its own last cycle, so wait for both.
            clear = not np.any(self._tripping(self._feedback.fault_flags))
            drives_off = not np.any(self._feedback.drive_state == DriveState.OPERATION_ENABLED)
            if clear and drives_off and self._exchanged_since_reset():
                try:
                    self.kernel.reset()
                except KernelStateError:
                    return
                self._stop_note = None
                # The last output still shows the latched flags that were just cleared.
                self._output = replace(
                    self._output,
                    state=self.kernel.state,
                    reason=self.kernel.reason,
                    fault_flags=self._feedback.fault_flags,
                )
                self._finish(None)
            elif pending.ticks_left <= 0:
                self._finish(self._refusal("reset refused: the fault is still present"))
        self._publish_changes()

    def _exchanged_since_reset(self) -> bool:
        return self._feedback is not self._reset_feedback

    def _finish(self, error: Exception | None) -> None:
        pending, self._pending = self._pending, None
        if pending is None:
            return
        if error is None:
            pending.future.set_result(self.status())
        else:
            pending.future.set_exception(error)

    def _refusal(self, text: str) -> CommandError:
        flags = self._tripping(self._feedback.fault_flags)
        ids = self._ids(flags != 0)
        code = "SAFETY_OPEN" if np.any(flags & FaultFlag.STO_ACTIVE) else "INVALID_STATE"
        if ids:
            text += f" on paddles {ids}"
        return CommandError(code, text, {"paddle_ids": ids})

    def _ids(self, mask: NDArray[np.bool_]) -> list[int]:
        return [int(i) for i in self.basin.paddle_id[mask]]

    @staticmethod
    def _tripping(flags: NDArray[np.uint32]) -> NDArray[np.uint32]:
        return np.asarray(flags & ~_IGNORED_FAULTS, dtype=np.uint32)

    # --- Commands, run on the control thread through submit -----------------

    def arm(self) -> Future[Any]:
        """Enable the drives. ARMED once all of them hold position."""
        self._require_no_replay("arm")
        self._require_idle("arm")
        offset = np.abs(self._feedback.angle) > _ALIGN_TOLERANCE
        if np.any(offset):
            ids = self._ids(offset)
            raise CommandError(
                "INVALID_STATE",
                f"arm refused: paddles {ids} are not vertical and must be realigned first",
                {"paddle_ids": ids},
            )
        self.driver.enable()
        return self._wait_for("arm")

    def disarm(self) -> dict[str, Any]:
        self.kernel.disarm()
        self.driver.disable()
        return self.status()

    def start_motion(self, ramp_s: float | None = None) -> dict[str, Any]:
        """Begin the applied sea state from its first moment, with a soft start."""
        self._require_no_replay("start")
        if self.kernel.state is SystemState.ARMED:
            if self._interpolator is None:
                raise CommandError("INVALID_STATE", "start refused: no sea state is applied")
            ramp = self.kernel.settings.ramp_up_s if ramp_s is None else ramp_s
            self._check_duration(self._interpolator.duration_s, ramp)
        self.kernel.start(ramp_s)
        self.awa.reset()
        self._wave_ticks = 0
        self._stop_note = None
        self._heartbeat_at = time.monotonic()
        return self.status()

    def soft_stop(self, ramp_s: float | None = None) -> dict[str, Any]:
        self.kernel.stop(ramp_s)
        self._stop_note = None
        return self.status()

    def quick_stop(self) -> dict[str, Any]:
        """Latched coordinated stop, accepted in every state. Also cancels arm and reset."""
        self.kernel.quick_stop()
        self._finish(CommandError("INVALID_STATE", "cancelled by a quick stop"))
        self._sync_driver()
        return self.status()

    def reset(self) -> Future[Any]:
        """Clear a latched stop. Ends in IDLE with every drive off, so nothing can move."""
        self._require_no_replay("reset")
        if self.kernel.state is not SystemState.FAULT:
            raise CommandError("INVALID_STATE", f"reset is not allowed in {self.kernel.state.name}")
        self._require_nothing_pending("reset")
        self._reset_feedback = self._feedback
        self.driver.reset_faults()
        return self._wait_for("reset")

    def heartbeat(self) -> None:
        """The operator is present. Any thread may call this."""
        self._heartbeat_at = time.monotonic()

    def set_awa(self, enabled: bool) -> dict[str, Any]:
        self._require_no_replay("awa")
        if self.kernel.state not in (SystemState.IDLE, SystemState.ARMED):
            raise CommandError(
                "INVALID_STATE", f"awa is not allowed to change in {self.kernel.state.name}"
            )
        if enabled and self.mode == "live":
            raise CommandError(
                "INVALID_STATE", "AWA must run in the PLC in live mode, which is not available yet"
            )
        if enabled:
            self.awa.enable()
        else:
            self.awa.disable()
        return self.status()

    def check_sea_state(self, trajectory: PaddleTrajectory) -> None:
        self._check_duration(float(trajectory.time[-1]), self.kernel.settings.ramp_up_s)

    def apply_sea_state(self, trajectory: PaddleTrajectory) -> dict[str, Any]:
        self._require_no_replay("sea state")
        if self.kernel.state not in (SystemState.IDLE, SystemState.ARMED):
            raise CommandError(
                "INVALID_STATE", f"a sea state cannot be applied in {self.kernel.state.name}"
            )
        if trajectory.basin.config_crc32 != self.basin.config_crc32:
            raise CommandError(
                "INVALID_STATE", "the paddle limits have changed: run the preflight check again"
            )
        self.check_sea_state(trajectory)
        self._interpolator = KnotInterpolator(trajectory)
        self._wave_ticks = 0
        self._on_event("sea_state", {"sea_state": asdict(trajectory.sea_state)})
        return self.status()

    def _check_duration(self, duration_s: float, ramp_up_s: float) -> None:
        shortest = ramp_up_s + self.kernel.settings.ramp_down_s + _END_MARGIN_S
        if duration_s <= shortest:
            raise CommandError(
                "INVALID_MESSAGE", f"duration_s must be above {shortest:g} to fit both ramps"
            )

    def check_mode_change(self) -> None:
        self._require_no_replay("mode change")
        self._require_idle("mode change")

    def set_driver(self, mode: Mode, driver: MotionDriver) -> dict[str, Any]:
        """Swap to a connected driver. Only in IDLE, so with every drive off."""
        self.check_mode_change()
        if driver.basin.config_crc32 != self.basin.config_crc32:
            raise CommandError("INVALID_STATE", "the paddle setup has changed: try again")
        if mode == "live" and self.awa.enabled:
            raise CommandError("INVALID_STATE", "switch AWA off before live mode")
        old = self.driver
        self.mode = mode
        self._install(driver)
        old.close()
        return self.status()

    # Paddle setup. ``begin_setup`` keeps everything at rest while the new
    # config is checked and written; ``end_setup`` must always follow.

    def check_setup(self) -> None:
        """Paddle limits and calibration may change only at rest, in shadow mode.

        FAULT is allowed, because the kernel is in FAULT only once all paddles
        rest. It does not clear the fault: a disabled paddle's faults count too.
        """
        self._require_no_replay("paddle setup")
        self._require_nothing_pending("paddle setup")
        if self.mode == "live":
            raise CommandError(
                "INVALID_STATE", "paddle setup is locked in live mode: switch to shadow mode first"
            )
        if self.kernel.state not in (SystemState.IDLE, SystemState.FAULT):
            raise CommandError(
                "INVALID_STATE",
                f"paddle setup is locked in {self.kernel.state.name}: stop and disarm first",
            )

    def begin_setup(self) -> None:
        self.check_setup()
        self._configuring = True

    def end_setup(self) -> None:
        self._configuring = False

    def reconfigure(
        self, basin: Basin, config: dict[str, Any], driver: VirtualDriver
    ) -> dict[str, Any]:
        """Use new paddle limits. The loaded sea state was checked against the old
        ones, so it is unloaded. A latched stop and any flap out of line remain."""
        if not self._configuring:
            raise CommandError("INVALID_STATE", "paddle setup has not begun")
        old = self._virtual()
        driver.take_over(old)
        self.kernel = self.kernel.with_basin(basin)
        self.basin, self.config = basin, config
        self._install(driver)
        old.close()
        self._output = self.kernel.step(None, None, self._feedback.fault_flags)
        self._encoder.set_config(basin.config_crc32)
        self._on_event("config", {"config": config, "config_crc32": basin.config_crc32})
        if self._interpolator is not None:
            self._interpolator = None
            self._wave_ticks = 0
            self._on_event("sea_state", {"sea_state": None})
        return self.status()

    def begin_replay(self) -> dict[str, Any]:
        """Lock every command that leads to motion while a recording is on screen.

        Refused unless the drives are off, so an operator never watches a
        recording while the paddles move. ``quick_stop`` always stays available.
        """
        if self._replaying:
            return self.status()
        self._require_nothing_pending("replay")
        if self.kernel.state not in (SystemState.IDLE, SystemState.FAULT):
            raise CommandError(
                "INVALID_STATE", f"replay is not allowed in {self.kernel.state.name}: disarm first"
            )
        self._replaying = True
        return self.status()

    def end_replay(self) -> dict[str, Any]:
        self._replaying = False
        return self.status()

    def _require_no_replay(self, command: str) -> None:
        if self._replaying:
            raise CommandError("REPLAY_ACTIVE", f"{command} is locked while a session is replayed")

    def inject_fault(self, paddle_id: int, kind: FaultKind) -> dict[str, Any]:
        self._require_no_replay("fault injection")
        self._virtual().inject_fault(paddle_id, kind)
        return {"injected": self._injected()}

    def clear_faults(self, paddle_id: int | None) -> dict[str, Any]:
        self._require_no_replay("clearing faults")
        cleared = self._virtual().clear_faults(paddle_id)
        return {"cleared": cleared, "injected": self._injected()}

    def _virtual(self) -> VirtualDriver:
        if not isinstance(self.driver, VirtualDriver):
            raise CommandError("INVALID_STATE", "fault injection needs the virtual driver")
        return self.driver

    def _injected(self) -> list[dict[str, Any]]:
        if not isinstance(self.driver, VirtualDriver):
            return []
        return [{"paddle_id": i, "kind": k.value} for i, k in sorted(self.driver.injected.items())]

    def _install(self, driver: MotionDriver) -> None:
        self.driver = driver
        self._exchange_ticks = max(1, round(driver.exchange_period_s / self._dt))
        self._exchange_in = self._exchange_ticks
        zero = np.zeros(self.basin.paddle_count)
        self._feedback = driver.exchange(zero, zero)
        self._reset_feedback = self._feedback

    def _wait_for(self, name: Literal["arm", "reset"]) -> Future[Any]:
        ticks = round(self.driver.transition_timeout_s / self._dt)
        self._pending = _Pending(name, Future(), ticks)
        return self._pending.future

    def _require_nothing_pending(self, command: str) -> None:
        if self._configuring:
            raise CommandError("INVALID_STATE", f"{command} refused: the paddle setup is changing")
        if self._pending is not None:
            raise CommandError(
                "INVALID_STATE", f"{command} refused: {self._pending.name} is still in progress"
            )

    def _require_idle(self, command: str) -> None:
        if self.kernel.state is not SystemState.IDLE:
            raise CommandError(
                "INVALID_STATE", f"{command} is not allowed in {self.kernel.state.name}"
            )
        self._require_nothing_pending(command)

    # --- Reporting ---------------------------------------------------------

    @property
    def state(self) -> SystemState:
        """The kernel's state, shown as SAFE_STOP while the safety chain caused it."""
        state = self.kernel.state
        if state is SystemState.FAULT:
            flags = self._output.fault_flags | self._feedback.fault_flags
            if np.any(flags & FaultFlag.STO_ACTIVE):
                return SystemState.SAFE_STOP
        return state

    @property
    def reason(self) -> str:
        reason = self.kernel.reason
        if reason is StopReason.OPERATOR and self._stop_note is not None:
            return self._stop_note
        return reason.value

    def segments(self) -> list[dict[str, Any]]:
        feedback, size = self._feedback, self.driver.axes_in_segment
        return [
            {
                "segment": i + 1,
                "axes": int(size[i]),
                "operational": int(feedback.segment_operational[i]),
                "synchronised": bool(feedback.segment_synchronised[i]),
            }
            for i in range(len(size))
        ]

    def status(self) -> dict[str, Any]:
        feedback = self._feedback
        flags = self._output.fault_flags | feedback.fault_flags
        sea = None if self._interpolator is None else self._interpolator.trajectory.sea_state
        return {
            "state": self.state.name,
            "mode": self.mode,
            "reason": self.reason,
            "simulated": self.driver.simulated,
            "wave_time_s": self._wave_ticks * self._dt,
            "envelope": self._output.envelope,
            "sea_state": None if sea is None else asdict(sea),
            "awa": {
                "enabled": self.awa.enabled,
                "runaway_detected": self.awa.runaway_detected,
            },
            "drives_enabled": feedback.drives_enabled,
            "calibrated_paddles": len(self.driver.calibrated),
            "replay_lock": self._replaying,
            "segments": self.segments(),
            "faults": [
                {
                    "paddle_id": int(self.basin.paddle_id[i]),
                    "flags": int(flags[i]),
                    "names": flag_names(int(flags[i])),
                    "drive_error_code": int(feedback.error_code[i]),
                }
                for i in np.flatnonzero(flags)
            ],
            "injected_faults": self._injected(),
            "loop": {"cycles": self._ticks, "dropped_s": self.dropped_s},
        }

    def paddle(self, paddle_id: int) -> dict[str, Any]:
        """Drive details of one paddle that the telemetry frame does not carry."""
        if not 1 <= paddle_id <= self.basin.paddle_count:
            raise ValueError(f"paddle_id must be 1 to {self.basin.paddle_count}, got {paddle_id}")
        i, feedback = paddle_id - 1, self._feedback
        flags = int(self._output.fault_flags[i] | feedback.fault_flags[i])
        return {
            "paddle_id": paddle_id,
            **self.config["paddles"][i]["ethercat"],
            "drive_state": DriveState(int(feedback.drive_state[i])).name,
            "drive_error_code": int(feedback.error_code[i]),
            "flags": flags,
            "names": flag_names(flags),
        }

    def hello(self) -> dict[str, Any]:
        status = self.status()
        return {
            "config_crc32": self.basin.config_crc32,
            "config": self.config,
            **{k: status[k] for k in ("state", "mode", "sea_state", "segments")},
        }

    def _sync_driver(self) -> None:
        """Once the paddles are at rest in FAULT, take the drives' power off too."""
        if self.kernel.state is SystemState.FAULT and self.driver.goal is Goal.ENABLED:
            self.driver.quick_stop()

    def _publish_changes(self) -> None:
        self._sync_driver()
        state = (self.state, self.mode, self.reason)
        if state != self._seen_state:
            self._seen_state = state
            self._on_event("state", {"state": state[0].name, "mode": state[1], "reason": state[2]})
        flags = self._output.fault_flags
        for i in np.flatnonzero(flags != self._seen_flags):
            self._on_event(
                "fault",
                {
                    "paddle_id": int(self.basin.paddle_id[i]),
                    "flags": int(flags[i]),
                    "names": flag_names(int(flags[i])),
                    "drive_error_code": int(self._feedback.error_code[i]),
                    "active": bool(flags[i]),
                    "dc_time_ns": self._feedback.raw.dc_time_ns,
                },
            )
        self._seen_flags = flags

    def _send_frame(self) -> None:
        feedback, output = self._feedback, self._output
        segments = self.segments()
        if segments != self._seen_segments:
            self._seen_segments = segments
            self._on_event("segments", {"segments": segments})
        flags = self._frame_flags
        system_flags = (
            FLAG_SYNCHRONISED * bool(np.all(feedback.segment_synchronised))
            | FLAG_AWA_ACTIVE * self.awa.enabled
            | FLAG_SAFETY_CLOSED * feedback.raw.safety_chain_closed
            | FLAG_SIMULATED * self.driver.simulated
            | FLAG_RECORDING * self.recording
        )
        frame = self._encoder.encode(
            {
                "dc_time_ns": feedback.raw.dc_time_ns,
                "wave_time_s": self._wave_ticks * self._dt,
                "system_state": self.state,
                "mode": int(self.mode == "live"),
                "system_flags": system_flags,
                "envelope": output.envelope,
                "sync_jitter_us": self._frame_jitter_us,
                "cycle_exec_us": self._frame_exec_us,
                "wkc_error_count": feedback.raw.wkc_error_count,
                "drives_operational": feedback.drives_enabled,
                "paddles_faulted": np.count_nonzero(flags),
            },
            {
                "actual_angle": feedback.angle,
                "target_angle": output.angle,
                "torque_load": feedback.torque_percent,
                "awa_force": feedback.force_n,
                "fault_flags": flags,
            },
        )
        self._frame_flags = self._no_faults.copy()
        self._frame_exec_us = self._frame_jitter_us = 0.0
        self._on_frame(frame)


def _copy(source: Future[Any], *, target: Future[Any]) -> None:
    error = source.exception()
    if error is not None:
        target.set_exception(error)
    else:
        target.set_result(source.result())
