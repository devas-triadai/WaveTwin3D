"""Endpoints of the Paddle Setup tab: per-paddle limits and linkage calibration.

Limits are written back to ``basin_config.json`` and used at once, by the
preflight, the safety kernel and the simulator together. Everything here is
refused while the drives are on, in live mode and during replay; the
supervisor decides that on the control thread.
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import zlib
from collections.abc import Callable, Iterable
from dataclasses import asdict
from pathlib import Path
from typing import Any

from drivers import VirtualDriver
from fastapi import APIRouter
from physics import Basin, ConfigError, basin_from_config, check_schema
from pydantic import Field, model_validator
from schemas import Body
from storage import StorageError
from storage_api import CalibrationEditModel, Storage, check_table, ok, shadow_calibration
from supervisor import CommandError

_LIMITS = ("max_angle_deg", "max_angular_velocity_deg_s", "max_angular_acceleration_deg_s2")


class OverridesModel(Body):
    """Only the fields that are sent change. ``null`` goes back to the basin default."""

    max_angle_deg: float | None = Field(default=None, gt=0, le=45)
    max_angular_velocity_deg_s: float | None = Field(default=None, gt=0)
    max_angular_acceleration_deg_s2: float | None = Field(default=None, gt=0)
    enabled: bool | None = None

    @model_validator(mode="after")
    def _not_empty(self) -> OverridesModel:
        if not self.model_fields_set:
            raise ValueError("give at least one field to change")
        return self


class PaddleRange(Body):
    """Paddles ``first_id`` to ``last_id``, both included."""

    first_id: int
    last_id: int


class BulkOverridesModel(PaddleRange):
    overrides: OverridesModel


class BulkCalibrationModel(PaddleRange):
    calibration: CalibrationEditModel


# --- Config file -----------------------------------------------------------


def format_config(config: dict[str, Any]) -> bytes:
    """The config as file bytes, with one line per paddle to keep it readable."""
    text = json.dumps({**config, "paddles": []}, indent=2, ensure_ascii=False)
    rows = ",\n".join("    " + json.dumps(p, ensure_ascii=False) for p in config["paddles"])
    head, tail = text.rsplit('"paddles": []', 1)
    return f'{head}"paddles": [\n{rows}\n  ]{tail}\n'.encode()


def write_config(path: Path, data: bytes, expected_crc32: int) -> None:
    """Replace the file in one step, unless somebody else has changed it."""
    temporary = path.with_name(path.name + ".tmp")
    try:
        if zlib.crc32(path.read_bytes()) != expected_crc32:
            raise StorageError(
                f"{path.name} was changed outside this server: restart the server first",
                "INVALID_STATE",
            )
        with open(temporary, "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    except OSError as error:
        temporary.unlink(missing_ok=True)
        raise StorageError(f"{path.name} could not be written: {error}") from error


def with_overrides(
    config: dict[str, Any], paddle_ids: Iterable[int], changes: dict[str, Any]
) -> tuple[dict[str, Any], bool]:
    """A changed copy of ``config``, and whether it withdraws the limits' sign-off.

    A limit raised above what was signed off has not been verified, so
    ``limits_verified`` goes back to false. Lowering one or switching a paddle
    off does not need a new sign-off.
    """
    new = copy.deepcopy(config)
    defaults, raised = config["paddle_defaults"], False
    for paddle_id in paddle_ids:
        paddle = new["paddles"][paddle_id - 1]
        old = paddle.pop("overrides", {})
        overrides = {**old, **changes}
        if overrides.get("enabled") is True:
            overrides["enabled"] = None  # the default
        overrides = {k: v for k, v in overrides.items() if v is not None}
        if overrides:
            paddle["overrides"] = overrides
        raised |= any(
            overrides.get(k, defaults[k]) > old.get(k, defaults[k]) for k in _LIMITS if k in changes
        )
    revoked = raised and bool(new["commissioning"]["limits_verified"])
    if revoked:
        new["commissioning"].update(limits_verified=False, approved_by=None, approved_on=None)
    return new, revoked


# --- Endpoints -------------------------------------------------------------


def router(
    path: Path, storage: Callable[[], Storage], basin_changed: Callable[[Basin], None]
) -> APIRouter:
    api = APIRouter(prefix="/api/v1")

    def paddles(first: int, last: int) -> range:
        count = storage().basin.paddle_count
        if not 1 <= first <= last <= count:
            raise ValueError(
                f"paddles must be a range within 1 to {count}, got {first} to {last}"
                if first != last
                else f"paddle_id must be 1 to {count}, got {first}"
            )
        return range(first, last + 1)

    async def change(paddle_ids: range, body: OverridesModel) -> dict[str, Any]:
        store = storage()
        changes = body.model_dump(include=body.model_fields_set)
        async with store.lock:
            if store.library.recording is not None:
                raise CommandError(
                    "INVALID_STATE", "stop the recording first: it belongs to the present config"
                )
            await store.control(store.supervisor.begin_setup)
            try:
                revoked = await _apply(store, paddle_ids, changes)
            finally:
                await store.control(store.supervisor.end_setup)
            return {
                "paddles": [store.config["paddles"][i - 1] for i in paddle_ids],
                "config_crc32": store.basin.config_crc32,
                "sign_off_withdrawn": revoked,
            }

    async def _apply(store: Storage, paddle_ids: range, changes: dict[str, Any]) -> bool:
        config, revoked = with_overrides(store.config, paddle_ids, changes)
        if config == store.config:
            return False

        def prepare() -> tuple[Basin, VirtualDriver]:
            check_schema(config, path)
            data = format_config(config)
            basin = basin_from_config(config, zlib.crc32(data))
            for table in store.database.calibration():
                if table.paddle_id not in paddle_ids:
                    continue
                try:
                    check_table(table.paddle_id, table.kinematics(), store.basin)
                except ConfigError:
                    continue  # it was not in use before either
                check_table(table.paddle_id, table.kinematics(), basin)
            driver = VirtualDriver(basin, config)
            driver.calibrate(shadow_calibration(store.database, basin))
            write_config(path, data, store.basin.config_crc32)
            return basin, driver

        basin, driver = await asyncio.to_thread(prepare)
        await store.control(lambda: store.supervisor.reconfigure(basin, config, driver))
        store.basin, store.config = basin, config
        basin_changed(basin)
        return revoked

    @api.get("/basin/config")
    async def basin_config() -> dict[str, Any]:
        """The config in use, and why paddle setup is locked, if it is."""
        store = storage()
        locked = None
        try:
            await store.control(store.supervisor.check_setup)
        except CommandError as error:
            locked = str(error)
        return ok(
            {
                "config": store.config,
                "config_crc32": store.basin.config_crc32,
                "locked": locked,
            }
        )

    @api.put("/basin/paddles/overrides")
    async def bulk_overrides(body: BulkOverridesModel) -> dict[str, Any]:
        return ok(await change(paddles(body.first_id, body.last_id), body.overrides))

    @api.put("/basin/paddles/{paddle_id}/overrides")
    async def overrides(paddle_id: int, body: OverridesModel) -> dict[str, Any]:
        """Written to the config file and used at once. Unloads the sea state."""
        return ok(await change(paddles(paddle_id, paddle_id), body))

    @api.get("/paddles/{paddle_id}/calibration")
    async def calibration(paddle_id: int) -> dict[str, Any]:
        """The table in use, or null for the config's scaling, and every revision."""
        paddles(paddle_id, paddle_id)
        store = storage()

        def load() -> dict[str, Any]:
            active = store.database.active_calibration(paddle_id)
            history = store.database.calibration_history(paddle_id)
            return {
                "paddle_id": paddle_id,
                "active": None if active is None else asdict(active),
                "history": [asdict(t) for t in history],
            }

        return ok(await asyncio.to_thread(load))

    async def calibrate(paddle_ids: range, body: CalibrationEditModel) -> dict[str, Any]:
        table = body.table()
        saved = await storage().save_calibration(paddle_ids, table, body.dry_run)
        return {
            "angle_deg": table.angle_deg,
            "position_counts": table.position_counts,
            "saved": saved,
        }

    @api.put("/paddles/calibration")
    async def bulk_calibration(body: BulkCalibrationModel) -> dict[str, Any]:
        """The same table for a range of paddles, all of them or none."""
        return ok(await calibrate(paddles(body.first_id, body.last_id), body.calibration))

    @api.put("/paddles/{paddle_id}/calibration")
    async def save_calibration(paddle_id: int, body: CalibrationEditModel) -> dict[str, Any]:
        """Adds a revision. Used from the next mode change, change of limits or restart."""
        return ok(await calibrate(paddles(paddle_id, paddle_id), body))

    return api
