"""Uploaded wave data and Paddle Setup through the real server, on a copied config."""

from __future__ import annotations

import json
import math
import sqlite3
import zlib

import numpy as np
import pytest
from control import FaultFlag, SystemState
from drivers import DriveState, FaultKind, TwinCatAdsDriver, VirtualDriver
from fastapi.testclient import TestClient
from main import create_app
from paddle_setup import format_config, with_overrides
from physics import basin_from_config, load_basin
from physics.basin import DEFAULT_CONFIG_PATH
from storage import Database
from test_driver_and_api import (
    CONFIG,
    MODERATE,
    Api,
    FakePlc,  # noqa: F401 - used by the plc fixture
    Rig,
    live_config,
    live_config_path,  # noqa: F401
    next_frame,
    next_json,
    plc,  # noqa: F401
)
from test_storage_api import client_for

TABLE = {"angle_deg": [-20, 0, 20], "position_counts": [-900000, 0, 1000000]}


class SetupApi(Api):
    def get(self, path):
        response = self.client.get(f"/api/v1/{path}")
        assert response.status_code == 200, response.text
        return response.json()["result"]

    def put(self, path, status=200, **body):
        response = self.client.put(f"/api/v1/{path}", json=body)
        assert response.status_code == status, response.text
        answer = response.json()
        return answer["result"] if status == 200 else answer["error"]


@pytest.fixture
def config_path(tmp_path):
    for name in ("basin_config.json", "basin_config.schema.json"):
        (tmp_path / name).write_bytes(DEFAULT_CONFIG_PATH.with_name(name).read_bytes())
    return tmp_path / "basin_config.json"


@pytest.fixture
def api(config_path):
    with client_for(config_path.parent, config_path) as client:
        yield SetupApi(client)


def on_disk(path):
    return json.loads(path.read_text(encoding="utf-8"))


# --- Uploaded wave data ----------------------------------------------------


def series_csv(amplitude, duration=40.0):
    t = np.arange(0, duration + 0.01, 0.05)
    rows = (f"{a:.2f},{amplitude * math.sin(2 * math.pi * a / 2.5):.6f}" for a in t)
    return "time_s,elevation_m\n" + "\n".join(rows)


def custom(dataset, duration, **more):
    return {
        "spectrum": dataset["kind"],
        "dataset_id": dataset["id"],
        "dataset_name": dataset["name"],
        "duration_s": duration,
        **more,
    }


@pytest.mark.parametrize("kind", ["custom_spectrum", "custom_time_series"])
def test_upload_is_checked_scaled_and_run(api, kind):
    if kind == "custom_spectrum":
        text = "frequency_hz,energy_m2_s\n0.2,0\n0.4,0.6\n0.6,0.05\n1.0,0\n"
    else:
        text = series_csv(0.6)
    data = api.ok("sea-state/datasets", kind=kind, name="waves.csv", csv=text)
    assert data["summary"]["tp_s"] == pytest.approx(2.5, rel=0.05)
    assert api.get(f"sea-state/datasets/{data['id']}") == data

    refused = api.ok("sea-state/preflight", **custom(data, 40.0))
    assert refused["accepted"] is False
    rejection = refused["rejection"]
    assert 0 < rejection["safe_scale_factor"] < 1
    api.refused("sea-state/apply", 422, "LIMIT_EXCEEDED", preflight_id=refused["preflight_id"])
    safe = rejection["suggested_sea_state"]
    assert safe["wave_scale"] == pytest.approx(rejection["safe_scale_factor"])

    accepted = api.ok("sea-state/preflight", **safe)
    assert accepted["accepted"] is True
    api.ok("presets", name="Uploaded", sea_state=safe)
    api.ok("sea-state/apply", preflight_id=accepted["preflight_id"])
    api.ok("motion/arm")
    api.ok("motion/start", ramp_s=3.0)
    assert api.wait("RUNNING")["sea_state"]["dataset_name"] == "waves.csv"
    api.ok("motion/soft-stop")
    api.wait("ARMED")


def test_bad_uploads_name_the_problem(api):
    def refused(kind, text):
        error = api.refused(
            "sea-state/datasets", 422, "INVALID_MESSAGE", kind=kind, name="x.csv", csv=text
        )
        return error["message"]

    assert "line 3" in refused("custom_spectrum", "frequency_hz,energy_m2_s\n0.1,0\n0.2,?\n0.3,0\n")
    assert "elevation_m is missing" in refused("custom_time_series", "time_s,eta\n0,0\n")
    assert api.client.get("/api/v1/sea-state/datasets/nope").status_code == 404
    missing = {"id": "nope", "name": "x", "kind": "custom_spectrum"}
    api.refused("sea-state/preflight", 404, "NOT_FOUND", **custom(missing, 40.0))
    data = api.ok(
        "sea-state/datasets", kind="custom_time_series", name="x.csv", csv=series_csv(0.02)
    )
    api.refused("sea-state/preflight", 422, "INVALID_MESSAGE", **custom(data, 99.0))
    wrong = {**data, "kind": "custom_spectrum"}
    api.refused("sea-state/preflight", 422, "INVALID_MESSAGE", **custom(wrong, 30.0))


def test_a_version_1_database_gains_the_dataset_table(tmp_path):
    path = tmp_path / "old.sqlite3"
    database = Database(path)
    database.save_preset("Kept", MODERATE)
    database.close()
    raw = sqlite3.connect(path)
    raw.executescript("DROP TABLE datasets; PRAGMA user_version = 1;")
    raw.close()
    database = Database(path)
    try:
        assert database.presets()[0].name == "Kept"
        saved = database.save_dataset("custom_spectrum", "a", "text")
        assert database.save_dataset("custom_spectrum", "b", "text").id == saved.id
        assert database.dataset(saved.id).name == "b"
    finally:
        database.close()


# --- Overrides -------------------------------------------------------------


def test_the_shipped_config_is_written_back_unchanged():
    data = DEFAULT_CONFIG_PATH.read_bytes().replace(b"\r\n", b"\n")
    assert format_config(json.loads(data)) == data


def test_an_override_is_written_and_used_at_once(api, config_path):
    before = api.get("basin/config")
    assert before["locked"] is None and before["config"]["paddle_count"] == 256
    checked = api.ok("sea-state/preflight", **MODERATE)
    api.ok("sea-state/apply", preflight_id=checked["preflight_id"])
    with api.telemetry() as socket:
        next_json(socket, "hello")
        changed = api.put("basin/paddles/7/overrides", max_angle_deg=1.0)
        event = next_json(socket, "config")["data"]
        assert event["config_crc32"] == changed["config_crc32"] != before["config_crc32"]
        while next_frame(socket)["header"]["config_crc32"] != changed["config_crc32"]:
            pass
    assert changed["paddles"][0]["overrides"] == {"max_angle_deg": 1.0}
    assert on_disk(config_path)["paddles"][6]["overrides"] == {"max_angle_deg": 1.0}
    assert zlib.crc32(config_path.read_bytes()) == changed["config_crc32"]
    assert load_basin(config_path).max_angle[6] == pytest.approx(math.radians(1))

    # What was checked against the old limit can no longer run.
    assert api.status()["sea_state"] is None
    api.refused("sea-state/apply", 422, "INVALID_MESSAGE", preflight_id=checked["preflight_id"])
    refused = api.ok("sea-state/preflight", **MODERATE)
    assert refused["accepted"] is False and refused["peaks"]["angle"]["paddle_ids"] == [7]

    api.put("basin/paddles/7/overrides", max_angle_deg=None)
    assert "overrides" not in on_disk(config_path)["paddles"][6]
    assert config_path.read_bytes() == DEFAULT_CONFIG_PATH.read_bytes().replace(b"\r\n", b"\n")
    assert api.ok("sea-state/preflight", **MODERATE)["accepted"]


def test_bulk_overrides_and_a_restart(api, config_path):
    bulk = {"max_angular_velocity_deg_s": 30, "max_angular_acceleration_deg_s2": 200}
    done = api.put("basin/paddles/overrides", first_id=1, last_id=64, overrides=bulk)
    assert len(done["paddles"]) == 64
    basin = load_basin(config_path)
    np.testing.assert_allclose(np.degrees(basin.max_velocity[[0, 63, 64]]), [30, 30, 60])
    np.testing.assert_allclose(np.degrees(basin.max_acceleration[[0, 63, 64]]), [200, 200, 300])
    api.put("basin/paddles/5/overrides", max_angle_deg=10)
    assert on_disk(config_path)["paddles"][4]["overrides"] == {**bulk, "max_angle_deg": 10}
    with client_for(config_path.parent / "again", config_path) as client:
        restarted = SetupApi(client).get("basin/config")["config"]
        assert restarted["paddles"][63]["overrides"] == bulk


def test_bad_overrides_change_nothing(api, config_path):
    before = config_path.read_bytes()
    for path, body in (
        ("basin/paddles/7/overrides", {"max_angle_deg": 60}),
        ("basin/paddles/7/overrides", {"max_angle_deg": 0}),
        ("basin/paddles/7/overrides", {"max_angular_velocity_deg_s": -1}),
        ("basin/paddles/7/overrides", {"width_m": 1}),
        ("basin/paddles/7/overrides", {}),
        ("basin/paddles/257/overrides", {"enabled": False}),
        ("basin/paddles/overrides", {"first_id": 9, "last_id": 3, "overrides": {"enabled": False}}),
        ("basin/paddles/overrides", {"first_id": 1, "last_id": 257, "overrides": {"enabled": 0}}),
        (
            "basin/paddles/overrides",
            {"first_id": 1, "last_id": 256, "overrides": {"enabled": False}},
        ),
    ):
        assert api.put(path, 422, **body)["code"] == "INVALID_MESSAGE"
    assert config_path.read_bytes() == before
    # An edit made by hand is not overwritten.
    config_path.write_bytes(before + b"\n")
    assert "outside" in api.put("basin/paddles/7/overrides", 409, enabled=False)["message"]
    assert config_path.read_bytes() == before + b"\n"
    assert api.ok("motion/arm")["state"] == "ARMED"  # the failed change left no lock


def test_setup_is_locked_while_armed_running_recording_and_in_replay(api, config_path):
    before = config_path.read_bytes()

    def locked(code="INVALID_STATE"):
        errors = [
            api.put("basin/paddles/7/overrides", 409, enabled=False),
            api.put("paddles/7/calibration", 409, **TABLE),
            api.put("calibration/7", 409, **TABLE),
            api.put("paddles/calibration", 409, first_id=1, last_id=4, calibration=TABLE),
        ]
        assert {e["code"] for e in errors} == {code}
        assert api.client.delete("/api/v1/calibration/3").status_code == 409
        assert api.get("basin/config")["locked"]

    api.put("paddles/3/calibration", **TABLE)
    checked = api.ok("sea-state/preflight", **MODERATE)
    api.ok("sea-state/apply", preflight_id=checked["preflight_id"])
    api.ok("motion/arm")
    locked()
    api.ok("motion/start", ramp_s=3.0)
    locked()
    api.wait("RUNNING")
    locked()
    api.ok("motion/soft-stop")
    api.wait("ARMED")
    api.ok("motion/disarm")

    api.ok("recording/start")
    assert "recording" in api.put("basin/paddles/7/overrides", 409, enabled=False)["message"]
    api.wait("IDLE")
    while api.get("recording")["recording"]["frames"] < 30:
        pass
    session = api.ok("recording/stop")
    api.ok("replay/start", session_id=session["id"])
    locked("REPLAY_ACTIVE")
    api.ok("replay/stop")
    assert config_path.read_bytes() == before
    assert len(api.get("paddles/7/calibration")["history"]) == 0


def test_a_disabled_paddle_stays_down_while_the_others_run(api):
    api.put("basin/paddles/42/overrides", enabled=False)
    small = {**MODERATE, "hs_m": 0.05}
    checked = api.ok("sea-state/preflight", **small)
    assert checked["accepted"] and "disabled" in checked["notes"][0]
    api.ok("sea-state/apply", preflight_id=checked["preflight_id"])
    api.ok("awa", enabled=True)
    assert api.ok("motion/arm")["drives_enabled"] == 255
    assert api.get("paddles/42")["drive_state"] == "SWITCH_ON_DISABLED"
    with api.telemetry() as socket:
        api.ok("motion/start", ramp_s=3.0)
        api.wait("RUNNING")
        moved = np.zeros(256)
        for _ in range(60):
            frame = next_frame(socket)
            moved = np.maximum(moved, np.abs(frame["actual_angle"]))
            moved = np.maximum(moved, np.abs(frame["target_angle"]))
    assert moved[41] < 1e-6
    assert np.delete(moved, 41).min() > 1e-3


def test_disabling_a_broken_paddle_does_not_clear_its_fault(api):
    api.ok("faults/inject", paddle_id=42)
    api.wait("FAULT")
    api.refused("motion/reset", 409, "INVALID_STATE")
    api.put("basin/paddles/42/overrides", enabled=False)
    status = api.status()
    assert status["state"] == "FAULT"
    assert status["injected_faults"] == [{"paddle_id": 42, "kind": "drive_fault"}]
    api.refused("motion/reset", 409, "INVALID_STATE")
    api.ok("faults/clear", paddle_id=42)  # repaired
    assert api.ok("motion/reset")["state"] == "IDLE"
    assert api.ok("motion/arm")["drives_enabled"] == 255


@pytest.mark.parametrize(("kind", "state"), [("drive_fault", "FAULT"), ("sto", "SAFE_STOP")])
def test_a_fault_of_a_disabled_paddle_stops_the_others(api, kind, state):
    api.put("basin/paddles/42/overrides", enabled=False)
    assert api.ok("motion/arm")["drives_enabled"] == 255
    api.ok("faults/inject", paddle_id=42, kind=kind)
    api.wait(state)


def disabled_rig(paddle_id=42):
    config, _ = with_overrides(CONFIG, [paddle_id], {"enabled": False})
    return Rig(basin_from_config(config), config)


def test_a_disabled_flap_that_tips_over_stops_its_neighbours():
    rig = disabled_rig()
    rig.do(rig.supervisor.arm)
    rig.driver._theta[41] = math.radians(1.5)
    rig.supervisor.run_ticks(5)
    assert rig.supervisor.state is SystemState.FAULT
    assert rig.feedback.fault_flags[41] == 0  # the drives are off again, so it only blocks arming
    assert rig.supervisor.kernel._latched_flags[41] & FaultFlag.FOLLOWING_ERROR
    rig.do(rig.supervisor.reset)
    rig.refused(rig.supervisor.arm, "INVALID_STATE")


def test_a_change_of_limits_does_not_set_a_stuck_flap_upright():
    rig = Rig(load_basin())
    rig.driver._theta[9] = math.radians(4)
    rig.do(lambda: rig.supervisor.inject_fault(9, FaultKind.JAM))
    config, _ = with_overrides(CONFIG, [1], {"max_angle_deg": 10.0})
    basin = basin_from_config(config, 1)
    rig.refused(
        lambda: rig.supervisor.reconfigure(basin, config, VirtualDriver(basin, config)),
        "INVALID_STATE",
    )
    rig.do(rig.supervisor.begin_setup)
    rig.refused(rig.supervisor.arm, "INVALID_STATE")
    rig.do(lambda: rig.supervisor.reconfigure(basin, config, VirtualDriver(basin, config)))
    rig.do(rig.supervisor.end_setup)
    assert rig.driver.injected == {9: FaultKind.JAM}
    assert "[10]" in str(rig.refused(rig.supervisor.arm, "INVALID_STATE"))
    assert rig.supervisor.kernel.limiter.basin is basin
    assert rig.feedback.drive_state[0] == DriveState.SWITCH_ON_DISABLED


def test_raising_a_limit_withdraws_the_sign_off_and_lowering_does_not():
    config = live_config()
    config["commissioning"].update(approved_by="A. Engineer", approved_on="2026-12-01")
    lower, withdrawn = with_overrides(config, [1], {"max_angle_deg": 10.0, "enabled": False})
    assert not withdrawn and lower["commissioning"]["limits_verified"] is True
    higher, withdrawn = with_overrides(lower, [1], {"max_angle_deg": None})
    assert withdrawn and higher["commissioning"]["limits_verified"] is False
    assert higher["commissioning"]["approved_by"] is None
    assert config["commissioning"]["limits_verified"] is True  # a copy was changed


def test_live_mode_locks_setup_and_uses_the_new_config(live_config_path, plc, tmp_path):  # noqa: F811
    app = create_app(
        live_config_path,
        live_driver=lambda basin, config: TwinCatAdsDriver(basin, config, lambda *a: plc),
        database=tmp_path / "db.sqlite3",
        recordings=tmp_path / "recordings",
    )
    with TestClient(app, base_url="http://127.0.0.1:8080") as client:
        api = SetupApi(client)
        crc = api.put("basin/paddles/3/overrides", max_angle_deg=12)["config_crc32"]
        assert api.ok("mode", mode="live")["mode"] == "live"
        assert api.client.app.state.supervisor.driver.basin.config_crc32 == crc
        assert "live mode" in api.put("basin/paddles/3/overrides", 409, enabled=False)["message"]
        api.ok("mode", mode="shadow")
        assert api.put("basin/paddles/3/overrides", max_angle_deg=20)["sign_off_withdrawn"]
        api.refused("mode", 403, "NOT_COMMISSIONED", mode="live")


# --- Calibration -----------------------------------------------------------


def test_calibration_edit_import_verify_and_history(api):
    empty = api.get("paddles/5/calibration")
    assert (empty["active"], empty["history"]) == (None, [])
    first = api.put("paddles/5/calibration", **TABLE, notes="by hand")
    assert first["saved"][0]["verified_by"] is None

    text = "angle_deg,position_counts\n-20,-900100\n0,0\n20,1000100\n"
    preview = api.put("paddles/5/calibration", csv=text, dry_run=True)
    assert preview["position_counts"] == [-900100, 0, 1000100] and preview["saved"] == []
    assert len(api.get("paddles/5/calibration")["history"]) == 1
    api.put("paddles/5/calibration", csv=text, verified_by="A. Engineer")
    now = api.get("paddles/5/calibration")
    assert now["active"]["verified_by"] == "A. Engineer"
    assert [t["position_counts"][0] for t in now["history"]] == [-900100, -900000]
    # Paddle limits are applied with a new driver, which loads the table.
    assert api.status()["calibrated_paddles"] == 0
    api.put("basin/paddles/9/overrides", max_angle_deg=12)
    assert api.status()["calibrated_paddles"] == 1


def test_bad_calibration_is_refused_with_a_reason(api):
    def refused(path="paddles/5/calibration", **body):
        return api.put(path, 422, **body)["message"]

    header = "angle_deg,position_counts\n"
    assert "line 3" in refused(csv=header + "-20,0\n0,x\n20,9\n")
    assert "whole numbers" in refused(csv=header + "-20,0\n0,1.5\n20,9\n")
    assert "position_counts is missing" in refused(csv="angle_deg,mm\n1,2\n")
    assert "cover the maximum angle" in refused(csv=header + "-10,0\n10,5\n")
    assert "monotonic" in refused(csv=header + "-20,0\n0,5\n20,1\n")
    assert "at least 2" in refused(csv=header + "-20,0\n")
    assert "not both" in refused(csv=header, **TABLE)
    assert refused(angle_deg=[-20, 20])
    assert refused("paddles/300/calibration", **TABLE)


def test_bulk_calibration_is_all_or_nothing(api):
    api.put("basin/paddles/30/overrides", max_angle_deg=25)  # the table reaches only 20
    bulk = {"first_id": 1, "last_id": 64, "calibration": {**TABLE, "verified_by": "A. Engineer"}}
    assert "paddle 30" in api.put("paddles/calibration", 422, **bulk)["message"]
    assert api.get("calibration")["tables"] == []
    api.put("basin/paddles/30/overrides", max_angle_deg=None)
    assert len(api.put("paddles/calibration", **bulk)["saved"]) == 64
    assert [t["paddle_id"] for t in api.get("calibration")["tables"]] == list(range(1, 65))
    # And the other way round: a limit may not outgrow the table.
    error = api.put(
        "basin/paddles/overrides", 422, first_id=60, last_id=70, overrides={"max_angle_deg": 25}
    )
    assert "paddle 60" in error["message"]
