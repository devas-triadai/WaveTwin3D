"""SQLite store for presets, uploaded wave data, session metadata and calibration.

The recordings themselves are HDF5 files (``session_file``). Everything here
can be called from any thread; calls are serialised.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, fields
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 2

_SCHEMA = """
CREATE TABLE presets (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE COLLATE NOCASE,
    sea_state   TEXT NOT NULL,
    notes       TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE TABLE sessions (
    id             TEXT PRIMARY KEY,
    file           TEXT NOT NULL UNIQUE,
    name           TEXT NOT NULL,
    notes          TEXT NOT NULL,
    status         TEXT NOT NULL
                   CHECK (status IN ('recording', 'complete', 'interrupted', 'failed')),
    started_at     TEXT NOT NULL,
    duration_s     REAL NOT NULL,
    frames         INTEGER NOT NULL,
    dropped_frames INTEGER NOT NULL,
    paddle_count   INTEGER NOT NULL,
    config_crc32   INTEGER NOT NULL,
    mode           TEXT NOT NULL,
    simulated      INTEGER NOT NULL,
    sea_state      TEXT
);
-- Every saved table is kept, so an earlier calibration can always be traced.
CREATE TABLE calibration (
    id              INTEGER PRIMARY KEY,
    paddle_id       INTEGER NOT NULL CHECK (paddle_id >= 1),
    angle_deg       TEXT NOT NULL,
    position_counts TEXT NOT NULL,
    notes           TEXT NOT NULL,
    verified_by     TEXT,
    created_at      TEXT NOT NULL,
    active          INTEGER NOT NULL
);
CREATE UNIQUE INDEX one_active_table ON calibration (paddle_id) WHERE active = 1;
"""
# Added by version 2. The CSV text is kept as uploaded.
_DATASETS = """
CREATE TABLE datasets (
    id          TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,
    name        TEXT NOT NULL,
    csv         TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
"""


class StorageError(RuntimeError):
    """The request conflicts with what is stored, or the storage failed."""

    code = "STORAGE_ERROR"

    def __init__(self, text: str, code: str | None = None) -> None:
        super().__init__(text)
        if code is not None:
            self.code = code


class NotFoundError(StorageError):
    code = "NOT_FOUND"


@dataclass(frozen=True)
class Preset:
    id: int
    name: str
    sea_state: dict[str, Any]
    notes: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class Dataset:
    """An uploaded wave file. The id is a hash of its kind and content."""

    id: str
    kind: str
    name: str
    csv: str
    created_at: str


@dataclass(frozen=True)
class SessionRow:
    id: str
    file: str  # name inside the recordings folder
    name: str
    notes: str
    status: str
    started_at: str
    duration_s: float
    frames: int
    dropped_frames: int
    paddle_count: int
    config_crc32: int
    mode: str
    simulated: bool
    sea_state: dict[str, Any] | None


@dataclass(frozen=True)
class CalibrationTable:
    """Flap angle to drive counts for one paddle, measured on its rod linkage."""

    id: int
    paddle_id: int
    angle_deg: list[float]
    position_counts: list[int]
    notes: str
    verified_by: str | None
    created_at: str

    def kinematics(self) -> dict[str, Any]:
        """In the form of ``ethercat.kinematics`` in the basin config."""
        return {
            "type": "table",
            "angle_deg": self.angle_deg,
            "position_counts": self.position_counts,
        }


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


_JSON_COLUMNS = {"sea_state", "angle_deg", "position_counts"}
_SESSION_COLUMNS = tuple(f.name for f in fields(SessionRow))


def _build[T](kind: type[T], row: sqlite3.Row) -> T:
    values = {}
    for name in (f.name for f in fields(kind)):  # type: ignore[arg-type]
        value = row[name]
        if name in _JSON_COLUMNS and value is not None:
            value = json.loads(value)
        values[name] = bool(value) if name == "simulated" else value
    return kind(**values)


class Database:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        try:
            self._db.execute("PRAGMA journal_mode = WAL")
            self._db.execute("PRAGMA synchronous = FULL")
            self._create()
        except BaseException:
            self._db.close()
            raise

    def _create(self) -> None:
        version = self._db.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise StorageError(
                f"{self.path} was written by a newer WaveTwin (schema {version}, "
                f"this version reads {SCHEMA_VERSION})"
            )
        if version < SCHEMA_VERSION:
            script = _DATASETS if version == 1 else _SCHEMA + _DATASETS
            # One script, so a crash cannot leave half of the tables behind.
            self._db.executescript(
                f"BEGIN IMMEDIATE; {script} PRAGMA user_version = {SCHEMA_VERSION}; COMMIT;"
            )

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    def _all(self, sql: str, *values: Any) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, values).fetchall()

    # --- Presets -----------------------------------------------------------

    def presets(self) -> list[Preset]:
        return [_build(Preset, r) for r in self._all("SELECT * FROM presets ORDER BY name")]

    def preset(self, preset_id: int) -> Preset:
        rows = self._all("SELECT * FROM presets WHERE id = ?", preset_id)
        if not rows:
            raise NotFoundError(f"there is no preset {preset_id}")
        return _build(Preset, rows[0])

    def save_preset(
        self, name: str, sea_state: dict[str, Any], notes: str = "", overwrite: bool = False
    ) -> Preset:
        """Names are unique whatever their case. An existing one needs ``overwrite``."""
        now, text = utc_now(), json.dumps(sea_state)
        with self._transaction() as db:
            found = db.execute("SELECT id FROM presets WHERE name = ?", (name,)).fetchone()
            if found is None:
                row = db.execute(
                    "INSERT INTO presets (name, sea_state, notes, created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, ?) RETURNING *",
                    (name, text, notes, now, now),
                ).fetchone()
            elif overwrite:
                row = db.execute(
                    "UPDATE presets SET name = ?, sea_state = ?, notes = ?, updated_at = ?"
                    " WHERE id = ? RETURNING *",
                    (name, text, notes, now, found["id"]),
                ).fetchone()
            else:
                raise StorageError(f"a preset named {name!r} already exists", "ALREADY_EXISTS")
        return _build(Preset, row)

    def delete_preset(self, preset_id: int) -> None:
        with self._transaction() as db:
            if db.execute("DELETE FROM presets WHERE id = ?", (preset_id,)).rowcount == 0:
                raise NotFoundError(f"there is no preset {preset_id}")

    # --- Uploaded wave data --------------------------------------------------

    def dataset(self, dataset_id: str) -> Dataset:
        rows = self._all("SELECT * FROM datasets WHERE id = ?", dataset_id)
        if not rows:
            raise NotFoundError(
                f"the uploaded wave file {dataset_id} is not stored here: upload it again"
            )
        return _build(Dataset, rows[0])

    def save_dataset(self, kind: str, name: str, csv: str) -> Dataset:
        """The same content again replaces only the name."""
        dataset_id = hashlib.sha256(f"{kind}\n{csv}".encode()).hexdigest()[:16]
        with self._transaction() as db:
            row = db.execute(
                "INSERT INTO datasets (id, kind, name, csv, created_at) VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT (id) DO UPDATE SET name = excluded.name RETURNING *",
                (dataset_id, kind, name, csv, utc_now()),
            ).fetchone()
        return _build(Dataset, row)

    # --- Sessions ----------------------------------------------------------

    def sessions(self) -> list[SessionRow]:
        """Newest first."""
        rows = self._all("SELECT * FROM sessions ORDER BY started_at DESC, id")
        return [_build(SessionRow, r) for r in rows]

    def session(self, session_id: str) -> SessionRow:
        rows = self._all("SELECT * FROM sessions WHERE id = ?", session_id)
        if not rows:
            raise NotFoundError(f"there is no session {session_id}")
        return _build(SessionRow, rows[0])

    def put_session(self, row: SessionRow) -> None:
        """Insert the session, or replace the row that has its id."""
        values = [getattr(row, name) for name in _SESSION_COLUMNS]
        values[-1] = None if row.sea_state is None else json.dumps(row.sea_state)
        names, marks = ", ".join(_SESSION_COLUMNS), ", ".join("?" * len(_SESSION_COLUMNS))
        updates = ", ".join(f"{n} = excluded.{n}" for n in _SESSION_COLUMNS[1:])
        with self._transaction() as db:
            db.execute(
                f"INSERT INTO sessions ({names}) VALUES ({marks})"
                f" ON CONFLICT (id) DO UPDATE SET {updates}",
                values,
            )

    # --- Calibration -------------------------------------------------------

    def calibration(self) -> list[CalibrationTable]:
        """The table in use for each calibrated paddle, in paddle order."""
        rows = self._all("SELECT * FROM calibration WHERE active = 1 ORDER BY paddle_id")
        return [_build(CalibrationTable, r) for r in rows]

    def calibration_history(self, paddle_id: int) -> list[CalibrationTable]:
        """Every table ever saved for one paddle, newest first."""
        rows = self._all(
            "SELECT * FROM calibration WHERE paddle_id = ? ORDER BY id DESC", paddle_id
        )
        return [_build(CalibrationTable, r) for r in rows]

    def active_calibration(self, paddle_id: int) -> CalibrationTable | None:
        rows = self._all("SELECT * FROM calibration WHERE paddle_id = ? AND active = 1", paddle_id)
        return _build(CalibrationTable, rows[0]) if rows else None

    def save_calibration(
        self,
        paddle_id: int,
        angle_deg: list[float],
        position_counts: list[int],
        notes: str = "",
        verified_by: str | None = None,
    ) -> CalibrationTable:
        """Put a new table in use. The caller has checked it against ``Kinematics``."""
        return self.save_calibrations([paddle_id], angle_deg, position_counts, notes, verified_by)[
            0
        ]

    def save_calibrations(
        self,
        paddle_ids: Iterable[int],
        angle_deg: list[float],
        position_counts: list[int],
        notes: str = "",
        verified_by: str | None = None,
    ) -> list[CalibrationTable]:
        """Put the same new table in use for several paddles, all of them or none."""
        angles, counts, now = json.dumps(angle_deg), json.dumps(position_counts), utc_now()
        rows = []
        with self._transaction() as db:
            for paddle_id in paddle_ids:
                db.execute("UPDATE calibration SET active = 0 WHERE paddle_id = ?", (paddle_id,))
                rows.append(
                    db.execute(
                        "INSERT INTO calibration (paddle_id, angle_deg, position_counts, notes,"
                        " verified_by, created_at, active) VALUES (?, ?, ?, ?, ?, ?, 1)"
                        " RETURNING *",
                        (paddle_id, angles, counts, notes, verified_by, now),
                    ).fetchone()
                )
        return [_build(CalibrationTable, row) for row in rows]

    def remove_calibration(self, paddle_id: int) -> None:
        """Take a paddle's table out of use. It stays in the history."""
        with self._transaction() as db:
            changed = db.execute(
                "UPDATE calibration SET active = 0 WHERE paddle_id = ? AND active = 1", (paddle_id,)
            )
            if changed.rowcount == 0:
                raise NotFoundError(f"paddle {paddle_id} has no calibration table")
