"""Records telemetry without holding up the control loop.

``put_frame`` runs on the control thread and only appends to a queue. A separate
thread compresses the frames and writes them, one second at a time.
"""

from __future__ import annotations

import logging
import queue
import shutil
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .database import StorageError
from .session_file import BLOCK_FRAMES, SessionInfo, SessionWriter

log = logging.getLogger(__name__)

MAX_QUEUED = 3600  # a minute of frames, about 19 MB for 256 paddles
MIN_FREE_BYTES = 1_000_000_000
_EVENTS = ("state", "fault", "segments", "sea_state")


class SessionRecorder:
    """Writes one session. Made when recording starts and used once."""

    def __init__(
        self,
        path: Path,
        info: SessionInfo,
        on_failure: Callable[[str], None] = lambda text: None,
        max_queued: int = MAX_QUEUED,
    ) -> None:
        free = shutil.disk_usage(path.parent).free
        if free < 2 * MIN_FREE_BYTES:
            raise StorageError(f"only {free / 1e9:.1f} GB free: too little to record", "DISK_FULL")
        self.path, self.info = path, info
        self.dropped_frames = 0
        self.error: str | None = None
        self._on_failure = on_failure
        self._max_queued = max_queued
        self._closed = False
        # None ends the recording; a tuple is an event, bytes are a frame.
        self._queue: queue.SimpleQueue[bytes | tuple[str, dict[str, Any]] | None] = (
            queue.SimpleQueue()
        )
        self._writer = SessionWriter(path, info)
        self._thread = threading.Thread(target=self._run, name="session-recorder", daemon=True)
        self._thread.start()

    @property
    def frames(self) -> int:
        """Frames safely on disk."""
        return self._writer.frames

    def put_frame(self, frame: bytes) -> None:
        """Never blocks. If the disk is a minute behind, frames are dropped and counted."""
        if self._closed:
            return
        if self._queue.qsize() >= self._max_queued:
            self.dropped_frames += 1
            return
        self._queue.put(frame)

    def put_event(self, kind: str, data: dict[str, Any]) -> None:
        if not self._closed and kind in _EVENTS:
            self._queue.put((kind, data))

    def stop(self) -> None:
        """Write everything queued so far and close the file. Blocks until done."""
        self._closed = True
        self._queue.put(None)
        self._thread.join()

    def _run(self) -> None:
        try:
            self._write()
            self._writer.close(self.dropped_frames)
        except Exception as error:
            log.exception("the recording failed")
            self._closed = True
            self.error = str(error) or type(error).__name__
            try:
                self._writer.abandon()
            except Exception:
                log.exception("the recording did not close")
            self._on_failure(self.error)

    def _write(self) -> None:
        block: list[bytes] = []
        while (item := self._queue.get()) is not None:
            if isinstance(item, bytes):
                block.append(item)
                if len(block) == BLOCK_FRAMES:
                    self._writer.append(block)
                    block = []
                    if shutil.disk_usage(self.path.parent).free < MIN_FREE_BYTES:
                        raise StorageError("the disk is nearly full", "DISK_FULL")
            else:
                self._writer.add_event(*item, frames_before=len(block))
        self._writer.append(block)
