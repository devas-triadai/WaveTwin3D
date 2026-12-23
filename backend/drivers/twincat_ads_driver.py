"""TwinCAT 3 (XAR) driver over ADS.

Python stays outside the 1 ms loop. At the knot rate it writes one block with
the controlword, target position and velocity of every axis, and reads one
block back. The PLC program owns the hard real-time work, and must:

* interpolate the position and velocity knots to the EtherCAT cycle (cubic
  Hermite), and apply its own angle, rate and neighbour limits;
* start a coordinated ramp-down and then disable the drives if ``sequence``
  stops changing for longer than its watchdog time;
* copy ``sequence`` to ``sequence_echo`` once it has used the knot;
* fill in ``magic``, ``version`` and the two block sizes with SIZEOF().

PLC symbols, with the default pack mode (8 bytes). Axis arrays are indexed by
``(segment - 1) * max_axes_per_segment + axis_index``:

    GVL_WaveTwin.stCommand : ST_Command   COMMAND_HEADER, then ARRAY OF COMMAND_AXIS
    GVL_WaveTwin.stStatus  : ST_Status    STATUS_HEADER, then ARRAY OF STATUS_AXIS

The per-axis layouts are the PDO maps of ARCHITECTURE.md section 6.1, and
``link`` holds the bits of ``drivers.base.Link``. The PLC program is not part
of this repository yet, so this driver has only been tested against a fake.

The driver refuses to exist unless the config marks both the limits and the
scaling as verified.
"""

from __future__ import annotations

import ctypes
import logging
import math
from collections.abc import Callable
from typing import Any, Protocol

import numpy as np
from physics import Basin

from .base import (
    CSP_MODE,
    DriverError,
    Link,
    MotionDriver,
    PdoCommand,
    PdoFeedback,
    require_commissioned,
)

log = logging.getLogger(__name__)

COMMAND_SYMBOL = "GVL_WaveTwin.stCommand"
STATUS_SYMBOL = "GVL_WaveTwin.stStatus"
CONTRACT_MAGIC = 0x50545457  # the bytes "WTTP"
CONTRACT_VERSION = 1

COMMAND_HEADER = np.dtype(
    [
        ("magic", "<u4"),
        ("version", "<u4"),
        ("sequence", "<u4"),
        ("config_crc32", "<u4"),
        ("knot_time_ns", "<u8"),
        ("exchange_period_us", "<u4"),
        ("axis_slots", "<u4"),
    ]
)
COMMAND_AXIS = np.dtype(  # 0x1600
    [
        ("controlword", "<u2"),
        ("mode", "i1"),
        ("pad", "u1"),
        ("target_position", "<i4"),
        ("velocity_offset", "<i4"),
        ("torque_offset", "<i2"),
        ("max_torque", "<u2"),
    ]
)
STATUS_HEADER = np.dtype(
    [
        ("magic", "<u4"),
        ("version", "<u4"),
        ("command_bytes", "<u4"),
        ("status_bytes", "<u4"),
        ("sequence_echo", "<u4"),
        ("wkc_error_count", "<u4"),
        ("dc_time_ns", "<u8"),
        ("sync_jitter_us", "<f4"),
        ("cycle_exec_us", "<f4"),
        ("safety_chain_closed", "<u4"),
        ("reserved", "<u4"),
    ]
)
STATUS_AXIS = np.dtype(  # 0x1A00, the AWA force input, then bus status
    [
        ("statusword", "<u2"),
        ("mode_display", "i1"),
        ("pad", "u1"),
        ("position", "<i4"),
        ("velocity", "<i4"),
        ("torque", "<i2"),
        ("error_code", "<u2"),
        ("following_error", "<i4"),
        ("digital_inputs", "<u4"),
        ("force", "<i4"),
        ("force_status", "<u2"),
        ("force_counter", "<u2"),
        ("link", "<u4"),
        ("reserved", "<u4"),
    ]
)

_BY_HANDLE = 0xF005  # ADSIGRP_SYM_VALBYHND
_STATE_RUN = 5  # ADSSTATE_RUN
_TIMEOUT_MS = 100
_STALE_EXCHANGES = 5  # exchanges without PLC progress that count as a lost link


class AdsConnection(Protocol):
    """The part of ``pyads.Connection`` in use."""

    def open(self) -> None: ...
    def close(self) -> None: ...
    def set_timeout(self, ms: int) -> None: ...
    def read_state(self) -> tuple[int, int] | None: ...
    def get_handle(self, data_name: str) -> int | None: ...
    def release_handle(self, handle: int) -> None: ...
    def read(
        self, index_group: int, index_offset: int, plc_datatype: Any, return_ctypes: bool = ...
    ) -> Any: ...
    def write(self, index_group: int, index_offset: int, value: Any, plc_datatype: Any) -> None: ...


def _open_pyads(ams_net_id: str, port: int) -> AdsConnection:
    # Importing pyads loads TcAdsDll.dll, which exists only where TwinCAT is installed.
    try:
        import pyads
    except OSError as error:
        raise DriverError(f"TwinCAT ADS is not installed on this PC: {error}") from error
    return pyads.Connection(ams_net_id, port)  # type: ignore[no-any-return]


def _block(size: int) -> type[ctypes.Structure]:
    """A ctypes structure of raw bytes, which pyads passes through unconverted."""
    return type("_Block", (ctypes.Structure,), {"_fields_": [("data", ctypes.c_ubyte * size)]})


class TwinCatAdsDriver(MotionDriver):
    simulated = False

    def __init__(
        self,
        basin: Basin,
        config: dict[str, Any],
        connect: Callable[[str, int], AdsConnection] = _open_pyads,
    ) -> None:
        require_commissioned(config)
        ethercat = config["ethercat"]
        if ethercat["hal"] != "twincat_ads" or not ethercat["ams_net_id"]:
            raise DriverError(
                "live mode needs ethercat.hal = 'twincat_ads' and an ethercat.ams_net_id"
            )
        super().__init__(basin, config, 1.0 / basin.knot_rate_hz)
        self._open_connection = connect
        self._connection: AdsConnection | None = None
        self._handles: list[int] = []
        self._failure: str | None = "not connected"
        self._echo = -1
        self._dc_time = -1
        self._stale = 0

        slots = self.axes.slot_count
        self._command = np.zeros(
            1, dtype=np.dtype([("header", COMMAND_HEADER), ("axes", COMMAND_AXIS, (slots,))])
        )
        self._status = np.zeros(
            1, dtype=np.dtype([("header", STATUS_HEADER), ("axes", STATUS_AXIS, (slots,))])
        )
        self._command_type = _block(self._command.nbytes)
        self._status_type = _block(self._status.nbytes)
        header = self._command["header"]
        header["magic"], header["version"] = CONTRACT_MAGIC, CONTRACT_VERSION
        header["config_crc32"] = basin.config_crc32
        header["exchange_period_us"] = round(self.exchange_period_s * 1e6)
        header["axis_slots"] = slots
        self._command["axes"]["mode"] = CSP_MODE

    @property
    def failure(self) -> str | None:
        """Why the link is down, or None while it works."""
        return self._failure

    # Connection

    def connect(self) -> None:
        require_commissioned(self.config)
        self._disconnect()
        ethercat = self.config["ethercat"]
        connection = self._open_connection(ethercat["ams_net_id"], ethercat["ads_port"])
        try:
            connection.open()
            self._connection = connection
            connection.set_timeout(_TIMEOUT_MS)
            state = connection.read_state()
            if state is None or state[0] != _STATE_RUN:
                raise DriverError(f"the PLC is not in RUN (ADS state {state})")
            for symbol in (COMMAND_SYMBOL, STATUS_SYMBOL):
                handle = connection.get_handle(symbol)
                if handle is None:
                    raise DriverError(f"no handle for {symbol}")
                self._handles.append(handle)
            self._read_status()
            self._check_contract()
        except DriverError:
            self._disconnect()
            raise
        except Exception as error:  # pyads raises ADSError, RuntimeError and OSError
            self._disconnect()
            raise DriverError(f"cannot connect to TwinCAT: {error}") from error
        self._stale = 0
        self._echo = self._dc_time = -1
        self._failure = None

    def close(self) -> None:
        """Tell the drives to disable, then disconnect. If that message is lost,
        the PLC's watchdog on ``sequence`` stops them."""
        if self._failure is None:
            self._command["axes"]["controlword"] = 0
            self._command["header"]["sequence"] += 1
            try:
                self._write_command()
            except Exception as error:  # noqa: BLE001 - any ADS failure
                log.warning("could not send the final disable command: %s", error)
        self._disconnect()

    def _disconnect(self) -> None:
        connection, self._connection = self._connection, None
        handles, self._handles = self._handles, []
        self._failure = self._failure or "disconnected"
        if connection is None:
            return
        try:
            for handle in handles:
                connection.release_handle(handle)
        except Exception as error:  # noqa: BLE001 - any ADS failure
            log.debug("could not release an ADS handle: %s", error)
        try:
            connection.close()
        except Exception as error:  # noqa: BLE001 - any ADS failure
            log.warning("could not close the ADS connection: %s", error)

    def _check_contract(self) -> None:
        header = self._status["header"][0]
        got = tuple(int(header[n]) for n in ("magic", "version", "command_bytes", "status_bytes"))
        want = (CONTRACT_MAGIC, CONTRACT_VERSION, self._command.nbytes, self._status.nbytes)
        if got != want:
            raise DriverError(
                "the PLC interface does not match (magic, version, command bytes, status bytes): "
                f"expected {want}, got {got}"
            )

    def reset_faults(self) -> None:
        """Also reconnects a lost link. Only used at standstill, so it may block briefly."""
        super().reset_faults()
        if self._failure is not None:
            try:
                self.connect()
            except DriverError as error:
                log.warning("reconnect failed: %s", error)

    # Cycle

    def _write_command(self) -> None:
        assert self._connection is not None
        block = self._command_type.from_buffer_copy(self._command.tobytes())
        self._connection.write(_BY_HANDLE, self._handles[0], block, self._command_type)

    def _read_status(self) -> None:
        assert self._connection is not None
        block = self._connection.read(
            _BY_HANDLE, self._handles[1], self._status_type, return_ctypes=True
        )
        self._status = np.frombuffer(bytes(block), dtype=self._status.dtype)

    def _transfer(self, command: PdoCommand) -> PdoFeedback:
        header, axes, slot = self._command["header"], self._command["axes"][0], self.axes.slot
        header["sequence"] = command.sequence
        header["knot_time_ns"] = round(command.sequence * self.exchange_period_s * 1e9)
        axes["controlword"][slot] = command.controlword
        axes["target_position"][slot] = command.target_position
        axes["velocity_offset"][slot] = command.velocity_offset
        axes["max_torque"][slot] = command.max_torque

        # A failure latches. Commands then stop, so the PLC's watchdog also acts.
        if self._failure is None:
            try:
                self._write_command()
                self._read_status()
                self._check_progress()
            except Exception as error:  # noqa: BLE001 - any ADS failure
                self._failure = str(error) or type(error).__name__
                log.error("ADS link lost: %s", self._failure)
        return self._feedback()

    def _check_progress(self) -> None:
        """Detect a PLC that answers but has stopped using commands or cycling."""
        self._check_contract()
        header = self._status["header"][0]
        echo, dc_time = int(header["sequence_echo"]), int(header["dc_time_ns"])
        moving = echo != self._echo and dc_time != self._dc_time
        self._stale = 0 if moving else self._stale + 1
        self._echo, self._dc_time = echo, dc_time
        if self._stale >= _STALE_EXCHANGES:
            raise DriverError("the PLC has stopped processing commands")

    def _feedback(self) -> PdoFeedback:
        header = self._status["header"][0]
        axes = self._status["axes"][0][self.axes.slot]
        link = axes["link"] if self._failure is None else np.zeros_like(axes["link"])
        chain_closed = bool(header["safety_chain_closed"])
        if not chain_closed and self._failure is None:
            link = link | np.uint32(Link.STO_ACTIVE)

        def finite(name: str) -> float:
            value = float(header[name])
            return value if math.isfinite(value) else 0.0

        return PdoFeedback(
            statusword=axes["statusword"],
            mode_display=axes["mode_display"],
            position=axes["position"],
            velocity=axes["velocity"],
            torque=axes["torque"],
            error_code=axes["error_code"],
            digital_inputs=axes["digital_inputs"],
            force=axes["force"],
            force_status=axes["force_status"],
            link=link,
            dc_time_ns=int(header["dc_time_ns"]),
            sync_jitter_us=finite("sync_jitter_us"),
            cycle_exec_us=finite("cycle_exec_us"),
            wkc_error_count=int(header["wkc_error_count"]),
            safety_chain_closed=chain_closed,
        )
