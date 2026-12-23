"""The recordings folder and its index in the database.

A recording describes itself, so files copied in from another control PC are
found and indexed too. Methods block on disk access: call them off the event
loop, except ``put_frame`` and ``put_event``, which never block.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import asdict, replace
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from .database import Database, NotFoundError, SessionRow, StorageError, utc_now
from .recorder import SessionRecorder
from .session_file import SessionInfo, SessionReader

log = logging.getLogger(__name__)


def _row(reader: SessionReader, file: str, status: str) -> SessionRow:
    info = reader.info
    return SessionRow(
        id=info.id,
        file=file,
        name=info.name,
        notes=info.notes,
        status=status,
        started_at=info.started_at,
        duration_s=reader.duration_s,
        frames=reader.frame_count,
        dropped_frames=reader.dropped_frames,
        paddle_count=info.paddle_count,
        config_crc32=info.config_crc32,
        mode=info.mode,
        simulated=info.simulated,
        sea_state=reader.sea_state,
    )


class SessionLibrary:
    def __init__(
        self,
        database: Database,
        folder: Path,
        on_change: Callable[[dict[str, Any] | None], None] = lambda status: None,
    ) -> None:
        self.database, self.folder = database, folder
        self._on_change = on_change
        self._lock = threading.Lock()
        self._recorder: SessionRecorder | None = None
        folder.mkdir(parents=True, exist_ok=True)
        self._recover()

    def _recover(self) -> None:
        """Index what a crash or power cut left of unfinished recordings."""
        for row in self.database.sessions():
            if row.status != "recording":
                continue
            row = replace(row, status="interrupted")
            try:
                reader = SessionReader(self.folder / row.file)
                try:
                    row = _row(reader, row.file, "interrupted")
                finally:
                    reader.close()
            except StorageError as error:
                log.warning("recording %s could not be recovered: %s", row.file, error)
                row = replace(row, status="failed")
            self.database.put_session(row)

    # --- Recording ---------------------------------------------------------

    @property
    def recording(self) -> dict[str, Any] | None:
        """The recording in progress, or None."""
        recorder = self._recorder
        if recorder is None:
            return None
        return {
            "session_id": recorder.info.id,
            "name": recorder.info.name,
            "started_at": recorder.info.started_at,
            "frames": recorder.frames,
            "dropped_frames": recorder.dropped_frames,
        }

    def start(
        self,
        config: dict[str, Any],
        config_crc32: int,
        status: dict[str, Any],
        name: str = "",
        notes: str = "",
    ) -> dict[str, Any]:
        """Begin recording. ``status`` is the supervisor's status right now."""
        started = utc_now()
        session_id = uuid4().hex
        local = datetime.fromisoformat(started).astimezone()
        info = SessionInfo(
            id=session_id,
            name=name or f"Session {local:%Y-%m-%d %H:%M:%S}",
            notes=notes,
            started_at=started,
            mode=status["mode"],
            simulated=status["simulated"],
            config=config,
            config_crc32=config_crc32,
        )
        file = f"{local:%Y%m%d-%H%M%S}_{session_id[:8]}.h5"
        with self._lock:
            if self._recorder is not None:
                raise StorageError("a recording is already in progress", "INVALID_STATE")
            recorder = SessionRecorder(self.folder / file, info, on_failure=self._failed)
            try:
                self.database.put_session(
                    SessionRow(
                        id=session_id,
                        file=file,
                        name=info.name,
                        notes=notes,
                        status="recording",
                        started_at=started,
                        duration_s=0.0,
                        frames=0,
                        dropped_frames=0,
                        paddle_count=info.paddle_count,
                        config_crc32=config_crc32,
                        mode=info.mode,
                        simulated=info.simulated,
                        sea_state=status["sea_state"],
                    )
                )
            except BaseException:
                recorder.stop()
                raise
            recorder.put_event("state", {k: status[k] for k in ("state", "mode", "reason")})
            recorder.put_event("sea_state", {"sea_state": status["sea_state"]})
            self._recorder = recorder
        self._on_change(self.recording)
        result = self.recording
        if result is None:
            raise StorageError(f"the recording failed: {recorder.error}")
        return result

    def stop(self) -> SessionRow:
        """Finish the recording and index it."""
        recorder = self._recorder
        if recorder is None:
            raise StorageError("no recording is in progress", "INVALID_STATE")
        # The lock is not held here: a failing recorder needs it to finish.
        recorder.stop()
        self._finish(recorder)
        return self.database.session(recorder.info.id)

    def put_frame(self, frame: bytes) -> None:
        recorder = self._recorder
        if recorder is not None:
            recorder.put_frame(frame)

    def put_event(self, kind: str, data: dict[str, Any]) -> None:
        recorder = self._recorder
        if recorder is not None:
            recorder.put_event(kind, data)

    def _failed(self, text: str) -> None:
        # On the recorder's thread. ``start`` may still hold the lock; it then
        # finishes first.
        recorder = self._recorder
        if recorder is None:
            with self._lock:
                recorder = self._recorder
        if recorder is not None:
            self._finish(recorder)

    def _finish(self, recorder: SessionRecorder) -> None:
        with self._lock:
            if self._recorder is not recorder:
                return
            row = self.database.session(recorder.info.id)
            row = replace(row, frames=recorder.frames, dropped_frames=recorder.dropped_frames)
            try:
                reader = SessionReader(recorder.path)
                try:
                    row = _row(reader, row.file, "complete")
                finally:
                    reader.close()
            except StorageError as error:
                log.warning("%s", error)
                row = replace(row, status="failed")
            if recorder.error is not None:
                row = replace(row, status="failed", dropped_frames=recorder.dropped_frames)
            self.database.put_session(row)
            self._recorder = None
        self._on_change(None)

    # --- Sessions ----------------------------------------------------------

    def sessions(self) -> dict[str, Any]:
        """Every session, newest first, and the files that could not be read."""
        problems = self._import_new_files()
        out = []
        for row in self.database.sessions():
            item = asdict(row)
            path = self.folder / row.file
            if path.is_file():
                item["size_bytes"] = path.stat().st_size
            else:
                item.update(status="missing", size_bytes=0)
            out.append(item)
        return {"folder": str(self.folder), "sessions": out, "problems": problems}

    def _import_new_files(self) -> list[dict[str, str]]:
        problems = []
        with self._lock:
            rows = {row.id: row for row in self.database.sessions()}
            known = {row.file for row in rows.values()}
            for path in sorted(self.folder.glob("*.h5")):
                if path.name in known:
                    continue
                try:
                    reader = SessionReader(path)
                except StorageError as error:
                    problems.append({"file": path.name, "message": str(error)})
                    continue
                try:
                    old = rows.get(reader.info.id)
                    if old is not None and (self.folder / old.file).is_file():
                        text = f"{path.name} is a copy of {old.file}"
                        problems.append({"file": path.name, "message": text})
                        continue
                    status = "complete" if reader.complete else "interrupted"
                    self.database.put_session(_row(reader, path.name, status))
                finally:
                    reader.close()
        return problems

    def open(self, session_id: str) -> SessionReader:
        row = self.database.session(session_id)
        if row.status == "recording":
            raise StorageError("this session is still being recorded", "INVALID_STATE")
        path = self.folder / row.file
        if not path.is_file():
            raise NotFoundError(f"the file {row.file} is not in {self.folder}")
        reader = SessionReader(path)
        if reader.frame_count == 0:
            reader.close()
            raise StorageError("this session holds no frames", "UNREADABLE")
        return reader

    def close(self) -> None:
        if self._recorder is not None:
            self.stop()
