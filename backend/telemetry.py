"""Binary telemetry frames and WebSocket fan-out (ARCHITECTURE.md section 5)."""

from __future__ import annotations

import asyncio
import json
from collections import deque
from typing import Any

import numpy as np
from control import FaultFlag
from numpy.typing import NDArray

MAGIC = 0x31575457
VERSION = 1
MSG_TELEMETRY = 1
MSG_REPLAY = 2  # the next frame of a recorded session
MSG_REPLAY_RESET = 3  # recorded frames that replace everything replayed before
FIELD_MASK = 0x001F

FLAG_SYNCHRONISED = 1 << 0
FLAG_AWA_ACTIVE = 1 << 1
FLAG_SAFETY_CLOSED = 1 << 2
FLAG_SIMULATED = 1 << 3
FLAG_RECORDING = 1 << 6

HEADER = np.dtype(
    [
        ("magic", "<u4"),
        ("version", "u1"),
        ("msg_type", "u1"),
        ("header_bytes", "<u2"),
        ("seq", "<u4"),
        ("paddle_count", "<u2"),
        ("field_mask", "<u2"),
        ("dc_time_ns", "<u8"),
        ("wave_time_s", "<f8"),
        ("config_crc32", "<u4"),
        ("system_state", "u1"),
        ("mode", "u1"),
        ("system_flags", "<u2"),
        ("envelope", "<f4"),
        ("sync_jitter_us", "<f4"),
        ("cycle_exec_us", "<f4"),
        ("wkc_error_count", "<u4"),
        ("drives_operational", "<u2"),
        ("paddles_faulted", "<u2"),
        ("reserved_0", "<u4"),
        ("vessel_motion", "<f4", (6,)),
        ("vessel_source", "<u4"),
        ("reserved_1", "<u4"),
    ]
)
ARRAYS = ("actual_angle", "target_angle", "torque_load", "awa_force", "fault_flags")
_FLAG_BITS = int(max(FaultFlag)).bit_length()


def frame_dtype(paddle_count: int) -> np.dtype[Any]:
    """The whole frame: the header, then one array of N 4-byte values per field."""
    kinds = ("<f4", "<f4", "<f4", "<f4", "<u4")
    return np.dtype(
        [("header", HEADER), *((n, k, (paddle_count,)) for n, k in zip(ARRAYS, kinds, strict=True))]
    )


class FrameEncoder:
    def __init__(self, paddle_count: int, config_crc32: int) -> None:
        self._frame = np.zeros(1, dtype=frame_dtype(paddle_count))
        header = self._frame["header"]
        header["magic"], header["version"], header["msg_type"] = MAGIC, VERSION, MSG_TELEMETRY
        header["header_bytes"] = HEADER.itemsize
        header["paddle_count"], header["field_mask"] = paddle_count, FIELD_MASK
        self.set_config(config_crc32)
        self._seq = 0

    def set_config(self, crc32: int) -> None:
        self._frame["header"]["config_crc32"] = crc32

    def encode(self, header: dict[str, Any], arrays: dict[str, NDArray[Any]]) -> bytes:
        self._seq = (self._seq + 1) & 0xFFFFFFFF
        self._frame["header"]["seq"] = self._seq
        for name, value in header.items():
            self._frame["header"][name] = value
        for name in ARRAYS:
            self._frame[name][0] = arrays[name]
        return self._frame.tobytes()


def decode_frame(data: bytes) -> np.void:
    """Decode a frame, rejecting a wrong magic, version or length."""
    if len(data) < HEADER.itemsize:
        raise ValueError("telemetry frame is too short")
    header = np.frombuffer(data, dtype=HEADER, count=1)[0]
    if header["magic"] != MAGIC or header["version"] != VERSION:
        raise ValueError("not a version 1 telemetry frame")
    dtype = frame_dtype(int(header["paddle_count"]))
    if len(data) != dtype.itemsize:
        raise ValueError(f"telemetry frame has {len(data)} bytes, expected {dtype.itemsize}")
    frame: np.void = np.frombuffer(data, dtype=dtype)[0]
    return frame


def flag_names(flags: int) -> list[str]:
    return [FaultFlag(1 << b).name or str(b) for b in range(_FLAG_BITS) if flags & (1 << b)]


def message(kind: str, data: dict[str, Any], message_id: str | None = None) -> str:
    body: dict[str, Any] = {"v": 1, "type": kind, "data": data}
    if message_id is not None:
        body["id"] = message_id
    return json.dumps(body)


class Client:
    """Outgoing queue of one WebSocket: every JSON message, but only the newest live frame.

    Replayed frames have their own queue, so they never hide the live state.
    """

    MAX_MESSAGES = 1000  # a client this far behind is disconnected
    MAX_REPLAY = 1200  # replayed frames kept for a slow client, oldest dropped first

    def __init__(self) -> None:
        self.messages: deque[str] = deque()
        self.frame: bytes | None = None
        self.replay: deque[bytes] = deque(maxlen=self.MAX_REPLAY)
        self.overrun = False
        self._wake = asyncio.Event()

    def put_message(self, text: str, first: bool = False) -> None:
        if len(self.messages) >= self.MAX_MESSAGES:
            self.overrun = True
        elif first:
            self.messages.appendleft(text)
        else:
            self.messages.append(text)
        self._wake.set()

    def put_frame(self, frame: bytes) -> None:
        self.frame = frame
        self._wake.set()

    def put_replay(self, frame: bytes) -> None:
        self.replay.append(frame)
        self._wake.set()

    def reset_replay(self, frames: bytes | None) -> None:
        """Forget unsent replay frames; ``frames`` is the new starting point."""
        self.replay.clear()
        if frames:
            self.put_replay(frames)

    async def get(self) -> str | bytes | None:
        """The next message or frame; None once the client has fallen too far behind."""
        while True:
            if self.overrun:
                return None
            if self.messages:
                return self.messages.popleft()
            if self.frame is not None:
                frame, self.frame = self.frame, None
                return frame
            if self.replay:
                return self.replay.popleft()
            self._wake.clear()
            await self._wake.wait()


class Hub:
    """All connected clients. Use from the event loop only."""

    def __init__(self) -> None:
        self.clients: set[Client] = set()

    def add(self) -> Client:
        client = Client()
        self.clients.add(client)
        return client

    def remove(self, client: Client) -> None:
        self.clients.discard(client)

    def publish_frame(self, frame: bytes) -> None:
        for client in self.clients:
            client.put_frame(frame)

    def publish_replay(self, frame: bytes) -> None:
        for client in self.clients:
            client.put_replay(frame)

    def reset_replay(self, frames: bytes | None) -> None:
        for client in self.clients:
            client.reset_replay(frames)

    def publish_event(self, kind: str, data: dict[str, Any]) -> None:
        text = message(kind, data)
        for client in self.clients:
            client.put_message(text)
