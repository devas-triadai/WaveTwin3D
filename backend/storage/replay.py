"""Plays a recorded session back to every connected client.

Positions are frames of the recording, so the same position always gives the
same bytes. Playback sends every frame in order and skips none; only the pacing
depends on the clock. A seek first sends the seconds before the new position,
so that the oscilloscope shows what was recorded there.

Use from the event loop only. File access runs in a worker thread.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from telemetry import MSG_REPLAY_RESET, Hub

from .database import StorageError
from .session_file import SessionReader

log = logging.getLogger(__name__)

HISTORY_S = 11.0  # a little more than the oscilloscope shows
MIN_SPEED, MAX_SPEED = 0.1, 8.0
_MAX_BURST = 240  # frames sent at once before the pace is given up


def _check_speed(speed: float | None) -> None:
    if speed is not None and not MIN_SPEED <= speed <= MAX_SPEED:
        raise ValueError(f"speed must be {MIN_SPEED:g} to {MAX_SPEED:g}")


class ReplayPlayer:
    def __init__(self, hub: Hub, on_change: Callable[[dict[str, Any] | None], None]) -> None:
        self._hub, self._on_change = hub, on_change
        self._reader: SessionReader | None = None
        self._index = 0
        self._speed = 1.0
        self._task: asyncio.Task[None] | None = None
        self._error: str | None = None
        self._lock = asyncio.Lock()  # one command at a time

    @property
    def active(self) -> bool:
        return self._reader is not None

    def status(self) -> dict[str, Any] | None:
        """Position and session, or None when no session is open."""
        reader = self._reader
        if reader is None:
            return None
        return {
            "session_id": reader.info.id,
            "name": reader.info.name,
            "started_at": reader.info.started_at,
            "mode": reader.info.mode,
            "simulated": reader.info.simulated,
            "complete": reader.complete,
            "dropped_frames": reader.dropped_frames,
            "state": "playing" if self._task is not None else "paused",
            "speed": self._speed,
            "frame": self._index,
            "frame_count": reader.frame_count,
            "position_s": float(reader.time[self._index]),
            "duration_s": reader.duration_s,
            "error": self._error,
        }

    def details(self) -> dict[str, Any] | None:
        """``status`` plus the parts that do not change while a session is open."""
        status, reader = self.status(), self._reader
        if status is None or reader is None:
            return None
        return {
            **status,
            "config": reader.info.config,
            "config_crc32": reader.info.config_crc32,
            "first_seq": reader.first_seq,
            "events": [e for e in reader.events if e["type"] in ("state", "sea_state")],
        }

    async def open(self, reader: SessionReader, position_s: float = 0.0) -> None:
        """Show a session, paused. Replaces the one that is open."""
        async with self._lock:
            await self._halt()
            await self._release()
            self._reader, self._speed, self._error = reader, 1.0, None
            self._index = reader.index_at(position_s)
            await self._show()

    async def play(self, speed: float | None = None) -> None:
        """Play from here, or from the start if the end was reached."""
        async with self._lock:
            reader = self._require()
            _check_speed(speed)
            await self._halt()
            if speed is not None:
                self._speed = speed
            if self._index >= reader.frame_count - 1:
                self._index = 0
                await self._show(announce=False)
            self._begin()
            self._on_change(self.status())

    async def set_speed(self, speed: float) -> None:
        """Change the pace from here on, playing or paused."""
        async with self._lock:
            self._require()
            _check_speed(speed)
            was_playing = self._task is not None
            await self._halt()
            self._speed = speed
            if was_playing:
                self._begin()
            self._on_change(self.status())

    async def pause(self) -> None:
        async with self._lock:
            self._require()
            await self._halt()
            self._on_change(self.status())

    async def seek(self, position_s: float | None = None, step: int | None = None) -> None:
        """Go to a time, or move by whole frames. Keeps playing if it was."""
        async with self._lock:
            reader = self._require()
            was_playing = self._task is not None
            await self._halt()
            if step is not None:
                self._index = min(max(self._index + step, 0), reader.frame_count - 1)
            elif position_s is not None:
                self._index = reader.index_at(position_s)
            await self._show(announce=False)
            if was_playing and self._index < reader.frame_count - 1:
                self._begin()
            self._on_change(self.status())

    async def resend(self) -> None:
        """Bring a client that has just connected up to date."""
        async with self._lock:
            if self._reader is not None:
                was_playing = self._task is not None
                await self._halt()
                await self._show()
                if was_playing:
                    self._begin()
                    self._on_change(self.status())

    async def close(self) -> None:
        async with self._lock:
            await self._halt()
            if self._reader is not None:
                await self._release()
                self._hub.reset_replay(None)
                self._on_change(None)

    # Everything below runs with the lock held, except the playback task itself.

    def _require(self) -> SessionReader:
        if self._reader is None:
            raise StorageError("no replay is in progress", "INVALID_STATE")
        return self._reader

    async def _release(self) -> None:
        reader, self._reader = self._reader, None
        self._index = 0
        if reader is not None:
            await asyncio.to_thread(reader.close)

    async def _halt(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def _begin(self) -> None:
        self._task = asyncio.create_task(self._play(), name="replay")

    async def _show(self, announce: bool = True) -> None:
        """Send the recent past and the current frame in one message."""
        reader = self._require()
        first = reader.index_at(max(float(reader.time[self._index]) - HISTORY_S, 0.0))
        frames = await asyncio.to_thread(reader.frames, first, self._index + 1, MSG_REPLAY_RESET)
        self._hub.reset_replay(b"".join(frames))
        if announce:  # other clients need the session's config before its frames
            self._on_change(self.details())

    async def _play(self) -> None:
        reader = self._require()
        clock = asyncio.get_running_loop().time
        try:
            begun, origin = clock(), float(reader.time[self._index])
            while self._index < reader.frame_count - 1:
                await asyncio.sleep(1.0 / reader.info.rate_hz)
                due = reader.index_at(origin + (clock() - begun) * self._speed)
                if due <= self._index:
                    continue
                if due - self._index > _MAX_BURST:  # this PC was busy: slip, never skip
                    due = self._index + _MAX_BURST
                    begun, origin = clock(), float(reader.time[due])
                for frame in await asyncio.to_thread(reader.frames, self._index + 1, due + 1):
                    self._hub.publish_replay(frame)
                    self._index += 1
        except Exception as error:
            log.exception("the replay stopped")
            self._error = str(error) or type(error).__name__
        self._task = None
        self._on_change(self.status())
