"""HTTP endpoints for presets, calibration, recording and replay.

See ARCHITECTURE.md section 5.5. Replay locks every motion command inside the
supervisor, so no client can move a paddle while a recording is on screen.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Annotated, Any, Literal

from drivers import Kinematics, NotCommissionedError
from fastapi import APIRouter
from physics import Basin, ConfigError, SeaState, parse_wave_data, read_columns
from pydantic import Field, StringConstraints, model_validator
from schemas import Body, SeaStateModel
from storage import Database, Dataset, ReplayPlayer, SessionLibrary
from supervisor import CommandError, Supervisor
from telemetry import Hub

log = logging.getLogger(__name__)

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
Notes = Annotated[str, StringConstraints(max_length=2000)]
_MAX_TABLE_ROWS = 129


class PresetModel(Body):
    name: Name
    sea_state: SeaStateModel
    notes: Notes = ""
    overwrite: bool = False


class CalibrationModel(Body):
    """``angle_deg`` rises; ``position_counts`` only rises or only falls."""

    angle_deg: list[float] = Field(min_length=2, max_length=_MAX_TABLE_ROWS)
    position_counts: list[int] = Field(min_length=2, max_length=_MAX_TABLE_ROWS)
    notes: Notes = ""
    verified_by: Name | None = None


class CalibrationEditModel(Body):
    """Either the two columns, or ``csv`` text with columns of the same names.

    ``verified_by`` marks the table as verified. ``dry_run`` checks and returns
    the table without saving it.
    """

    angle_deg: list[float] | None = Field(default=None, min_length=2, max_length=_MAX_TABLE_ROWS)
    position_counts: list[int] | None = Field(
        default=None, min_length=2, max_length=_MAX_TABLE_ROWS
    )
    csv: str | None = Field(default=None, max_length=100_000)
    notes: Notes = ""
    verified_by: Name | None = None
    dry_run: bool = False

    def table(self) -> CalibrationModel:
        """The complete table. Raises ValueError naming the CSV line that is wrong."""
        angles, counts = self.angle_deg, self.position_counts
        if self.csv is not None:
            if angles is not None or counts is not None:
                raise ValueError("give either csv or angle_deg and position_counts, not both")
            columns = read_columns(self.csv, ("angle_deg", "position_counts"), _MAX_TABLE_ROWS)
            angles = columns[0].tolist()
            broken = [v for v in columns[1].tolist() if v != round(v)]
            if broken:
                raise ValueError(f"position_counts must be whole numbers, got {broken[0]:g}")
            counts = [round(v) for v in columns[1].tolist()]
        if angles is None or counts is None:
            raise ValueError("give csv, or both angle_deg and position_counts")
        if len(angles) < 2:
            raise ValueError("a calibration table needs at least 2 rows")
        return CalibrationModel(
            angle_deg=angles,
            position_counts=counts,
            notes=self.notes,
            verified_by=self.verified_by,
        )


class DatasetModel(Body):
    kind: Literal["custom_spectrum", "custom_time_series"]
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
    csv: str = Field(max_length=10_000_000)


class RecordModel(Body):
    name: Annotated[str, StringConstraints(strip_whitespace=True, max_length=80)] = ""
    notes: Notes = ""


class ReplayStartModel(Body):
    session_id: str
    position_s: float = Field(default=0.0, ge=0)


class PlayModel(Body):
    speed: float | None = None


class SpeedModel(Body):
    speed: float


class SeekModel(Body):
    """Either a time in the session, or a number of frames to move by."""

    position_s: float | None = Field(default=None, ge=0)
    step: int | None = None

    @model_validator(mode="after")
    def _one_of(self) -> SeekModel:
        if (self.position_s is None) == (self.step is None):
            raise ValueError("give either position_s or step")
        return self


def ok(result: Any) -> dict[str, Any]:
    return {"ok": True, "result": result}


@dataclass
class Storage:
    """Everything the storage endpoints need. Made when the server starts."""

    basin: Basin
    config: dict[str, Any]
    supervisor: Supervisor
    database: Database
    library: SessionLibrary
    player: ReplayPlayer
    # Recording and replay exclude each other, so starting either takes this.
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def control(self, command: Callable[[], Any]) -> Any:
        return await asyncio.wrap_future(self.supervisor.submit(command))

    async def start_recording(self, body: RecordModel) -> dict[str, Any]:
        async with self.lock:
            if self.player.active:
                raise CommandError("REPLAY_ACTIVE", "leave replay before recording")
            status = await self.control(self.supervisor.status)
            return await asyncio.to_thread(
                self.library.start,
                self.config,
                self.basin.config_crc32,
                status,
                body.name,
                body.notes,
            )

    async def stop_recording(self) -> dict[str, Any]:
        async with self.lock:
            return asdict(await asyncio.to_thread(self.library.stop))

    async def start_replay(self, body: ReplayStartModel) -> dict[str, Any]:
        async with self.lock:
            if self.library.recording is not None:
                raise CommandError("INVALID_STATE", "stop the recording before replaying")
            reader = await asyncio.to_thread(self.library.open, body.session_id)
            try:
                await self.control(self.supervisor.begin_replay)
                await self.player.open(reader, body.position_s)
            except BaseException:
                await self.player.close()
                await asyncio.to_thread(reader.close)
                self.supervisor.submit(self.supervisor.end_replay)
                raise
            return self._replay()

    async def stop_replay(self) -> dict[str, Any]:
        """Back to live. The lock opens only after the last replayed frame."""
        async with self.lock:
            await self.player.close()
            await self.control(self.supervisor.end_replay)
            return {}

    async def save_calibration(
        self, paddle_ids: range, body: CalibrationModel, dry_run: bool = False
    ) -> list[dict[str, Any]]:
        """Check the table against every paddle, then save it for all of them."""
        table = {
            "type": "table",
            "angle_deg": body.angle_deg,
            "position_counts": body.position_counts,
        }
        for paddle_id in paddle_ids:
            check_table(paddle_id, table, self.basin)
        if dry_run:
            return []
        async with self.lock:
            await self.control(self.supervisor.check_setup)
            saved = await asyncio.to_thread(
                self.database.save_calibrations,
                paddle_ids,
                body.angle_deg,
                body.position_counts,
                body.notes,
                body.verified_by,
            )
        return [asdict(t) for t in saved]

    async def remove_calibration(self, paddle_id: int) -> None:
        async with self.lock:
            await self.control(self.supervisor.check_setup)
            await asyncio.to_thread(self.database.remove_calibration, paddle_id)

    def _replay(self) -> dict[str, Any]:
        status = self.player.details()
        if status is None:
            raise CommandError("INVALID_STATE", "the replay has ended")
        return status


def live_calibration(database: Database, basin: Basin) -> dict[int, dict[str, Any]]:
    """The tables for the real drives. Refuses any set that is not fit to move them."""
    tables = database.calibration()
    if not tables:
        return {}
    unverified = [t.paddle_id for t in tables if t.verified_by is None]
    if unverified:
        raise NotCommissionedError(
            f"live mode is locked: the calibration of paddles {unverified} is not verified"
        )
    missing = sorted(set(basin.paddle_id.tolist()) - {t.paddle_id for t in tables})
    if missing:
        raise NotCommissionedError(
            f"live mode is locked: paddles {missing} have no calibration table but others do"
        )
    for table in tables:
        check_table(table.paddle_id, table.kinematics(), basin)
    return {t.paddle_id: t.kinematics() for t in tables}


def shadow_calibration(database: Database, basin: Basin) -> dict[int, dict[str, Any]]:
    """The tables for the simulator, without those that no longer fit the config."""
    usable = {}
    for table in database.calibration():
        try:
            check_table(table.paddle_id, table.kinematics(), basin)
        except ValueError as error:
            log.warning("calibration not used: %s", error)
        else:
            usable[table.paddle_id] = table.kinematics()
    return usable


def _dataset(row: Dataset, summary: dict[str, Any]) -> dict[str, Any]:
    return {"id": row.id, "kind": row.kind, "name": row.name, "summary": summary}


def check_table(paddle_id: int, table: dict[str, Any], basin: Basin) -> None:
    if not 1 <= paddle_id <= basin.paddle_count:
        raise ValueError(f"paddle_id must be 1 to {basin.paddle_count}, got {paddle_id}")
    try:
        Kinematics(table, float(basin.max_angle[paddle_id - 1]))
    except ConfigError as error:
        raise ConfigError(f"paddle {paddle_id}: {error}") from error


def router(storage: Callable[[], Storage]) -> APIRouter:
    api = APIRouter(prefix="/api/v1")

    # Presets

    @api.get("/presets")
    async def presets() -> dict[str, Any]:
        rows = await asyncio.to_thread(storage().database.presets)
        return ok({"presets": [asdict(p) for p in rows]})

    @api.get("/presets/{preset_id}")
    async def preset(preset_id: int) -> dict[str, Any]:
        return ok(asdict(await asyncio.to_thread(storage().database.preset, preset_id)))

    @api.post("/presets")
    async def save_preset(body: PresetModel) -> dict[str, Any]:
        """Saves the settings only. Loading one still needs a preflight."""
        sea = body.sea_state.model_dump()
        SeaState.from_dict(sea)  # raises ValueError for a combination that cannot run
        saved = await asyncio.to_thread(
            storage().database.save_preset, body.name, sea, body.notes, body.overwrite
        )
        return ok(asdict(saved))

    @api.delete("/presets/{preset_id}")
    async def delete_preset(preset_id: int) -> dict[str, Any]:
        await asyncio.to_thread(storage().database.delete_preset, preset_id)
        return ok({})

    # Uploaded wave data

    @api.post("/sea-state/datasets")
    async def upload(body: DatasetModel) -> dict[str, Any]:
        """Check and keep a CSV file. It moves nothing and still needs a preflight."""

        def save() -> dict[str, Any]:
            data = parse_wave_data(body.kind, body.csv, storage().basin.depth)
            return _dataset(
                storage().database.save_dataset(body.kind, body.name, body.csv), data.summary()
            )

        return ok(await asyncio.to_thread(save))

    @api.get("/sea-state/datasets/{dataset_id}")
    async def dataset(dataset_id: str) -> dict[str, Any]:
        def load() -> dict[str, Any]:
            row = storage().database.dataset(dataset_id)
            data = parse_wave_data(row.kind, row.csv, storage().basin.depth)  # type: ignore[arg-type]
            return _dataset(row, data.summary())

        return ok(await asyncio.to_thread(load))

    # Calibration. A table is used from the next mode change, change of paddle
    # limits or restart.

    @api.get("/calibration")
    async def calibration() -> dict[str, Any]:
        rows = await asyncio.to_thread(storage().database.calibration)
        return ok({"tables": [asdict(t) for t in rows]})

    @api.get("/calibration/{paddle_id}")
    async def calibration_history(paddle_id: int) -> dict[str, Any]:
        rows = await asyncio.to_thread(storage().database.calibration_history, paddle_id)
        return ok({"tables": [asdict(t) for t in rows]})

    @api.put("/calibration/{paddle_id}")
    async def save_calibration(paddle_id: int, body: CalibrationModel) -> dict[str, Any]:
        return ok((await storage().save_calibration(range(paddle_id, paddle_id + 1), body))[0])

    @api.delete("/calibration/{paddle_id}")
    async def remove_calibration(paddle_id: int) -> dict[str, Any]:
        await storage().remove_calibration(paddle_id)
        return ok({})

    # Recording

    @api.get("/sessions")
    async def sessions() -> dict[str, Any]:
        return ok(await asyncio.to_thread(storage().library.sessions))

    @api.get("/recording")
    async def recording() -> dict[str, Any]:
        return ok({"recording": storage().library.recording})

    @api.post("/recording/start")
    async def start_recording(body: RecordModel | None = None) -> dict[str, Any]:
        return ok(await storage().start_recording(body or RecordModel()))

    @api.post("/recording/stop")
    async def stop_recording() -> dict[str, Any]:
        return ok(await storage().stop_recording())

    # Replay

    @api.get("/replay")
    async def replay() -> dict[str, Any]:
        return ok({"replay": storage().player.details()})

    @api.post("/replay/start")
    async def start_replay(body: ReplayStartModel) -> dict[str, Any]:
        """Opens the session paused. Locks motion until ``replay/stop``."""
        return ok(await storage().start_replay(body))

    @api.post("/replay/play")
    async def play(body: PlayModel | None = None) -> dict[str, Any]:
        await storage().player.play(body.speed if body else None)
        return ok(storage().player.status())

    @api.post("/replay/speed")
    async def speed(body: SpeedModel) -> dict[str, Any]:
        await storage().player.set_speed(body.speed)
        return ok(storage().player.status())

    @api.post("/replay/pause")
    async def pause() -> dict[str, Any]:
        await storage().player.pause()
        return ok(storage().player.status())

    @api.post("/replay/seek")
    async def seek(body: SeekModel) -> dict[str, Any]:
        await storage().player.seek(body.position_s, body.step)
        return ok(storage().player.status())

    @api.post("/replay/stop")
    async def stop_replay() -> dict[str, Any]:
        return ok(await storage().stop_replay())

    return api


def open_storage(
    basin: Basin,
    config: dict[str, Any],
    supervisor: Supervisor,
    database: Database,
    recordings: Path,
    hub: Hub,
    post: Callable[..., None],
) -> Storage:
    """``post`` runs a call on the event loop from any thread."""

    def recording_changed(status: dict[str, Any] | None) -> None:
        supervisor.recording = status is not None
        post(hub.publish_event, "recording", {"recording": status})

    library = SessionLibrary(database, recordings, recording_changed)
    player = ReplayPlayer(hub, lambda status: hub.publish_event("replay", {"replay": status}))
    return Storage(basin, config, supervisor, database, library, player)
