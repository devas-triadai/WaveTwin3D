"""One recorded session: every telemetry frame, losslessly, in an HDF5 file.

Written through the netCDF-4 library, whose files are ordinary HDF5 and open in
h5py, MATLAB and HDFView. Each field of the telemetry frame is one variable with
``time`` as its first dimension, so a replayed frame has the recorded bytes.

The HDF5 library is not thread-safe, so every call into it holds ``HDF5_LOCK``.
"""

from __future__ import annotations

import json
import threading
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import netCDF4
import numpy as np
from numpy.typing import NDArray
from telemetry import (
    ARRAYS,
    FIELD_MASK,
    HEADER,
    MAGIC,
    MSG_REPLAY,
    MSG_TELEMETRY,
    VERSION,
    frame_dtype,
)

from .database import StorageError

FORMAT_VERSION = 1
BLOCK_FRAMES = 60  # one HDF5 chunk, and the most that a crash can lose
_CACHED_BLOCKS = 32

HDF5_LOCK = threading.RLock()

# The same in every frame of a session, so kept as attributes or not at all.
_CONSTANT = {
    "magic",
    "version",
    "msg_type",
    "header_bytes",
    "paddle_count",
    "field_mask",
    "config_crc32",
    "reserved_0",
    "reserved_1",
}
# ``seq`` is written last in every block: a row without it was not finished.
_HEADER_FIELDS = (*(n for n in HEADER.names or () if n not in _CONSTANT and n != "seq"), "seq")
_UNITS = {
    "actual_angle": "rad",
    "target_angle": "rad",
    "torque_load": "percent of rated torque",
    "awa_force": "N",
    "fault_flags": "bit field, ARCHITECTURE.md section 5.2",
    "dc_time_ns": "ns",
    "wave_time_s": "s",
    "sync_jitter_us": "us",
    "cycle_exec_us": "us",
    "vessel_motion": "m, m, m, rad, rad, rad",
}


@dataclass(frozen=True)
class SessionInfo:
    """What a file says about itself, enough to replay it on any PC."""

    id: str
    name: str
    notes: str
    started_at: str
    mode: str
    simulated: bool
    config: dict[str, Any]
    config_crc32: int

    @property
    def paddle_count(self) -> int:
        return int(self.config["paddle_count"])

    @property
    def rate_hz(self) -> float:
        return float(self.config["control"]["telemetry_rate_hz"])


class SessionWriter:
    def __init__(self, path: Path, info: SessionInfo) -> None:
        self.frames = 0
        self._dtype = frame_dtype(info.paddle_count)
        self._events = 0
        with HDF5_LOCK:
            # noclobber: a recording is never overwritten.
            self._file = netCDF4.Dataset(str(path), "w", format="NETCDF4", clobber=False)
            file = self._file
            file.setncatts(
                {
                    "title": "WaveTwin 3D session",
                    "format_version": np.int32(FORMAT_VERSION),
                    "session_id": info.id,
                    "session_name": info.name,
                    "notes": info.notes,
                    "started_at": info.started_at,
                    "mode": info.mode,
                    "simulated": np.int32(info.simulated),
                    "config_json": json.dumps(info.config),
                    "config_crc32": np.uint32(info.config_crc32),
                    "telemetry_rate_hz": info.rate_hz,
                    "complete": np.int32(0),
                    "dropped_frames": np.int64(0),
                }
            )
            file.createDimension("time", None)
            file.createDimension("event", None)
            file.createDimension("paddle", info.paddle_count)
            file.createDimension("dof", 6)
            for name in _HEADER_FIELDS:
                kind = HEADER[name]
                shape = (("dof",), (6,)) if kind.shape else ((), ())
                variable = file.createVariable(
                    name,
                    kind.base,
                    ("time", *shape[0]),
                    chunksizes=(1024, *shape[1]),
                    fill_value=False,
                )
                variable.units = _UNITS.get(name, "1")
            for name in ARRAYS:
                variable = file.createVariable(
                    name,
                    self._dtype[name].base,
                    ("time", "paddle"),
                    compression="zlib",
                    complevel=1,
                    shuffle=True,
                    chunksizes=(BLOCK_FRAMES, info.paddle_count),
                    fill_value=False,
                )
                variable.units = _UNITS[name]
            file.createVariable("event_frame", "i8", ("event",), chunksizes=(1024,))
            file.createVariable("event_json", str, ("event",), chunksizes=(1024,))
            file.sync()

    def append(self, frames: list[bytes]) -> None:
        """Write whole frames and flush them to disk."""
        if not frames:
            return
        block = np.frombuffer(b"".join(frames), dtype=self._dtype)
        rows = slice(self.frames, self.frames + len(block))
        with HDF5_LOCK:
            variables = self._file.variables
            for name in ARRAYS:
                variables[name][rows] = block[name]
            for name in _HEADER_FIELDS:
                variables[name][rows] = block["header"][name]
            self._file.sync()
        self.frames += len(block)

    def add_event(self, kind: str, data: dict[str, Any], frames_before: int = 0) -> None:
        """Something that happened after ``frames_before`` frames not yet appended."""
        with HDF5_LOCK:
            self._file["event_frame"][self._events] = self.frames + frames_before
            self._file["event_json"][self._events] = json.dumps({"type": kind, "data": data})
        self._events += 1

    def close(self, dropped_frames: int = 0) -> None:
        with HDF5_LOCK:
            if self._file.isopen():
                self._file.dropped_frames = np.int64(dropped_frames)
                self._file.complete = np.int32(1)
                self._file.close()

    def abandon(self) -> None:
        """Close after an error, leaving the file marked as incomplete."""
        with HDF5_LOCK:
            if self._file.isopen():
                self._file.close()


class SessionReader:
    """Random access to the frames of one file. Safe to use from any thread."""

    def __init__(self, path: Path) -> None:
        with HDF5_LOCK:
            try:
                self._file = netCDF4.Dataset(str(path), "r")
            except (OSError, RuntimeError) as error:
                raise StorageError(f"cannot open {path.name}: {error}", "UNREADABLE") from error
            try:
                self._load()
            except StorageError:
                self._file.close()
                raise
            except Exception as error:  # noqa: BLE001 - any file can be given to us
                self._file.close()
                raise StorageError(
                    f"{path.name} is not a WaveTwin session: {error}", "UNREADABLE"
                ) from error

    def _load(self) -> None:
        file = self._file
        if "session_id" not in file.ncattrs():
            raise ValueError("it has no session_id")
        if int(file.format_version) != FORMAT_VERSION:
            raise ValueError(f"format version {file.format_version} is not supported")
        file.set_auto_mask(False)
        self.info = SessionInfo(
            id=str(file.session_id),
            name=str(file.session_name),
            notes=str(file.notes),
            started_at=str(file.started_at),
            mode=str(file.mode),
            simulated=bool(file.simulated),
            config=json.loads(file.config_json),
            config_crc32=int(file.config_crc32),
        )
        self.complete = bool(file.complete)
        self.dropped_frames = int(file.dropped_frames)
        if file.dimensions["paddle"].size != self.info.paddle_count:
            raise ValueError("its paddle count does not match its config")

        seq = file["seq"][:].astype(np.int64)
        # seq starts at 1, so 0 marks rows that a crash cut short.
        unfinished = np.flatnonzero(seq == 0)
        self.frame_count = int(unfinished[0]) if len(unfinished) else len(seq)
        # One frame per telemetry period, so seq is a clock. Unlike dc_time_ns, it
        # never jumps when the driver changes, and it shows frames that were lost.
        self.first_seq = int(seq[0]) if self.frame_count else 0
        ticks = (seq[: self.frame_count] - seq[0]) % 2**32 if self.frame_count else seq[:0]
        if np.any(np.diff(ticks) <= 0):
            raise ValueError("its frames are not in order")
        self.time: NDArray[np.float64] = ticks / self.info.rate_hz

        self._dtype = frame_dtype(self.info.paddle_count)
        self._header = np.zeros(self.frame_count, dtype=HEADER)
        header = self._header
        header["magic"], header["version"], header["msg_type"] = MAGIC, VERSION, MSG_TELEMETRY
        header["header_bytes"], header["field_mask"] = HEADER.itemsize, FIELD_MASK
        header["paddle_count"] = self.info.paddle_count
        header["config_crc32"] = self.info.config_crc32
        for name in _HEADER_FIELDS:
            header[name] = file[name][: self.frame_count]
        self._blocks: OrderedDict[int, NDArray[Any]] = OrderedDict()

        self.events: list[dict[str, Any]] = []
        for frame, text in zip(file["event_frame"][:], file["event_json"][:], strict=True):
            if text and self.frame_count:
                index = min(int(frame), self.frame_count - 1)
                self.events.append({"time_s": float(self.time[index]), **json.loads(text)})

    @property
    def duration_s(self) -> float:
        return float(self.time[-1]) if self.frame_count else 0.0

    @property
    def sea_state(self) -> dict[str, Any] | None:
        """The last sea state that was loaded during the session."""
        seas = [e["data"]["sea_state"] for e in self.events if e["type"] == "sea_state"]
        return seas[-1] if seas else None

    def index_at(self, time_s: float) -> int:
        """The newest frame at ``time_s`` on the session clock, clamped to the session."""
        index = int(np.searchsorted(self.time, time_s + 1e-6, side="right")) - 1
        return min(max(index, 0), max(self.frame_count - 1, 0))

    def frames(self, start: int, stop: int, msg_type: int = MSG_REPLAY) -> list[bytes]:
        """Frames ``start`` up to ``stop`` as recorded, except for their message type."""
        start, stop = max(start, 0), min(stop, self.frame_count)
        out: list[bytes] = []
        while start < stop:
            number, offset = divmod(start, BLOCK_FRAMES)
            count = min(stop - start, BLOCK_FRAMES - offset)
            part = self._block(number)[offset : offset + count].copy()
            part["header"]["msg_type"] = msg_type
            out += [row.tobytes() for row in part]
            start += count
        return out

    def _block(self, number: int) -> NDArray[Any]:
        with HDF5_LOCK:
            block = self._blocks.get(number)
            if block is None:
                rows = slice(
                    number * BLOCK_FRAMES, min((number + 1) * BLOCK_FRAMES, self.frame_count)
                )
                block = np.zeros(rows.stop - rows.start, dtype=self._dtype)
                block["header"] = self._header[rows]
                try:
                    for name in ARRAYS:
                        block[name] = self._file[name][rows]
                except (OSError, RuntimeError) as error:
                    raise StorageError(
                        f"the recording is damaged: {error}", "UNREADABLE"
                    ) from error
                self._blocks[number] = block
                if len(self._blocks) > _CACHED_BLOCKS:
                    self._blocks.popitem(last=False)
            self._blocks.move_to_end(number)
            return block

    def close(self) -> None:
        with HDF5_LOCK:
            if self._file.isopen():
                self._file.close()
