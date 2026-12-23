"""Presets, calibration, recording and replay through the real threaded server."""

from __future__ import annotations

import json
import time

import numpy as np
import pytest
from drivers import TwinCatAdsDriver
from fastapi.testclient import TestClient
from main import create_app
from telemetry import FLAG_RECORDING, HEADER, MSG_REPLAY, MSG_REPLAY_RESET, MSG_TELEMETRY
from test_driver_and_api import (
    MODERATE,
    Api,
    FakePlc,  # noqa: F401 - used by the plc fixture
    live_config_path,  # noqa: F401
    plc,  # noqa: F401
)

SIZE = 96 + 20 * 256


def client_for(folder, *args, **kwargs):
    app = create_app(
        *args, database=folder / "db.sqlite3", recordings=folder / "recordings", **kwargs
    )
    return TestClient(app, base_url="http://127.0.0.1:8080")


@pytest.fixture(scope="module")
def folder(tmp_path_factory):
    return tmp_path_factory.mktemp("storage")


@pytest.fixture(scope="module")
def api(folder):
    with client_for(folder) as client:
        yield Api(client)


def get(api, path):
    response = api.client.get(f"/api/v1/{path}")
    assert response.status_code == 200, response.text
    return response.json()["result"]


def split(data):
    return [data[i : i + SIZE] for i in range(0, len(data), SIZE)]


def as_live(frame):
    return frame[:5] + bytes([MSG_TELEMETRY]) + frame[6:]


@pytest.fixture(scope="module")
def recorded(api):
    """Records waves, a fault and the stop, next to what a client saw meanwhile."""
    preflight = api.ok("sea-state/preflight", **MODERATE)
    seen = {}
    with api.telemetry() as socket:
        started = api.ok("recording/start", name="Fault run", notes="paddle 42")
        api.refused("recording/start", 409, "INVALID_STATE")
        api.ok("sea-state/apply", preflight_id=preflight["preflight_id"])
        api.ok("motion/arm")
        api.refused("replay/start", 409, "INVALID_STATE", session_id=started["session_id"])
        api.ok("motion/start", ramp_s=3.0)
        begun = time.monotonic()
        while time.monotonic() - begun < 4.0:
            data = socket.receive().get("bytes")
            if data:
                seen[int.from_bytes(data[8:12], "little")] = data
        api.ok("faults/inject", paddle_id=42)
        api.wait("FAULT")
        dropped = api.status()["loop"]["dropped_s"]
        row = api.ok("recording/stop")
    api.ok("faults/clear")
    api.ok("motion/reset")
    return row, seen, dropped


def test_recording_is_complete_and_matches_the_live_stream(api, recorded):
    row, seen, dropped = recorded
    assert (row["status"], row["name"], row["dropped_frames"]) == ("complete", "Fault run", 0)
    assert row["sea_state"]["hs_m"] == 0.15
    assert row["duration_s"] == pytest.approx((row["frames"] - 1) / 60)
    assert dropped == 0  # the control loop kept real time
    listed = get(api, "sessions")["sessions"][0]
    assert listed["id"] == row["id"] and listed["size_bytes"] > 0

    api.ok("replay/start", session_id=row["id"], position_s=3.0)
    try:
        with api.telemetry() as socket:
            hello = json.loads(socket.receive_text())["data"]["replay"]
            assert hello["session_id"] == row["id"]
            reset = next_replay(socket)
    finally:
        api.ok("replay/stop")
    frames = [as_live(f) for f in split(reset)]
    common = [f for f in frames if int.from_bytes(f[8:12], "little") in seen]
    assert len(common) > 100
    for frame in common:
        assert frame == seen[int.from_bytes(frame[8:12], "little")]
    flags = np.frombuffer(frames[-1], HEADER, 1)["system_flags"][0]
    assert flags & FLAG_RECORDING


def next_replay(socket, limit=4000):
    for _ in range(limit):
        data = socket.receive().get("bytes")
        if data and data[5] in (MSG_REPLAY, MSG_REPLAY_RESET):
            return data
    raise AssertionError("no replayed frame")


def test_replay_scrubs_plays_and_pauses(api, recorded):
    row = recorded[0]
    with api.telemetry() as socket:
        opened = api.ok("replay/start", session_id=row["id"])
        assert opened["state"] == "paused" and opened["frame"] == 0
        assert opened["config"]["paddle_count"] == 256
        states = [e["data"]["state"] for e in opened["events"] if e["type"] == "state"]
        assert states[0] == "IDLE" and states[-1] == "FAULT"
        assert len(split(next_replay(socket))) == 1

        first = api.ok("replay/seek", position_s=2.0)
        assert first["position_s"] == pytest.approx(2.0, abs=1 / 60)
        once = next_replay(socket)
        api.ok("replay/seek", position_s=0.2)
        next_replay(socket)
        api.ok("replay/seek", position_s=2.0)
        assert next_replay(socket) == once  # the same place, the same bytes

        assert api.ok("replay/play", speed=2.0)["state"] == "playing"
        last = int.from_bytes(split(once)[-1][8:12], "little")
        for _ in range(60):
            data = next_replay(socket)
            assert data[5] == MSG_REPLAY
            assert int.from_bytes(data[8:12], "little") == last + 1
            last += 1
        held = api.ok("replay/pause")
        assert held["state"] == "paused"
        slow = api.ok("replay/speed", speed=0.5)
        assert (slow["speed"], slow["state"], slow["frame"]) == (0.5, "paused", held["frame"])
        api.refused("replay/speed", 422, "INVALID_MESSAGE", speed=0)
        assert api.ok("replay/seek", step=-1)["frame"] == held["frame"] - 1
        api.refused("replay/seek", 422, "INVALID_MESSAGE")
        api.refused("replay/seek", 422, "INVALID_MESSAGE", step=1, position_s=1.0)
        api.refused("replay/play", 422, "INVALID_MESSAGE", speed=99)
        api.ok("replay/stop")
    assert get(api, "replay")["replay"] is None
    api.refused("replay/pause", 409, "INVALID_STATE")


def test_replay_locks_every_motion_command_but_not_quick_stop(api, recorded):
    preflight = api.ok("sea-state/preflight", **MODERATE)
    api.ok("replay/start", session_id=recorded[0]["id"])
    assert api.status()["replay_lock"] is True
    for path, body in (
        ("motion/arm", {}),
        ("motion/start", {}),
        ("motion/reset", {}),
        ("mode", {"mode": "shadow"}),
        ("awa", {"enabled": True}),
        ("sea-state/apply", {"preflight_id": preflight["preflight_id"]}),
        ("faults/inject", {"paddle_id": 1}),
        ("faults/clear", {}),
        ("recording/start", {}),
    ):
        api.refused(path, 409, "REPLAY_ACTIVE", **body)
    assert api.ok("motion/quick-stop")["state"] == "FAULT"
    api.ok("replay/stop")
    assert api.ok("motion/reset")["state"] == "IDLE"
    assert api.ok("motion/arm")["state"] == "ARMED"
    # And the other way round: no replay while the drives are on.
    api.refused("replay/start", 409, "INVALID_STATE", session_id=recorded[0]["id"])
    assert api.status()["replay_lock"] is False
    api.ok("motion/disarm")
    assert api.client.post("/api/v1/replay/start", json={"session_id": "x"}).status_code == 404
    assert api.status()["replay_lock"] is False


def test_live_telemetry_goes_on_during_replay(api, recorded):
    api.ok("replay/start", session_id=recorded[0]["id"])
    try:
        with api.telemetry() as socket:
            api.ok("replay/play")
            live, begun = [], time.perf_counter()
            while time.perf_counter() - begun < 2.0:
                data = socket.receive().get("bytes")
                if data and data[5] == MSG_TELEMETRY:
                    live.append(int.from_bytes(data[8:12], "little"))
        assert (live[-1] - live[0]) / 2.0 == pytest.approx(60, rel=0.1)
    finally:
        api.ok("replay/stop")


def test_presets_api(api):
    assert get(api, "presets")["presets"] == []
    saved = api.ok("presets", name=" Swell ", sea_state=MODERATE)
    assert saved["name"] == "Swell" and saved["sea_state"]["gamma"] == 3.3
    api.refused("presets", 409, "ALREADY_EXISTS", name="swell", sea_state=MODERATE)
    api.ok("presets", name="swell", sea_state={**MODERATE, "hs_m": 0.1}, overwrite=True)
    loaded = get(api, f"presets/{saved['id']}")
    assert loaded["sea_state"]["hs_m"] == 0.1
    # What comes back is a complete preflight request.
    assert api.ok("sea-state/preflight", **loaded["sea_state"])["accepted"]
    api.refused("presets", 422, "INVALID_MESSAGE", name=" ", sea_state=MODERATE)
    api.refused("presets", 422, "INVALID_MESSAGE", name="x", sea_state={**MODERATE, "tp_s": None})
    assert api.client.delete(f"/api/v1/presets/{saved['id']}").status_code == 200
    assert api.client.get(f"/api/v1/presets/{saved['id']}").status_code == 404


TABLE = {"angle_deg": [-20, 0, 20], "position_counts": [-900000, 0, 1000000]}


def test_calibration_api_checks_tables(api):
    def put(paddle_id, **body):
        return api.client.put(f"/api/v1/calibration/{paddle_id}", json=body)

    assert put(5, **TABLE).json()["result"]["position_counts"][2] == 1000000
    assert put(257, **TABLE).status_code == 422
    assert put(5, angle_deg=[-10, 10], position_counts=[0, 1]).status_code == 422  # too short
    assert put(5, angle_deg=[-20, 0, 20], position_counts=[0, 5, 1]).status_code == 422
    assert [t["paddle_id"] for t in get(api, "calibration")["tables"]] == [5]
    assert len(get(api, "calibration/5")["tables"]) == 1
    assert api.status()["calibrated_paddles"] == 0
    api.ok("mode", mode="shadow")  # already in shadow mode, so nothing is reloaded
    assert api.client.delete("/api/v1/calibration/5").status_code == 200
    assert get(api, "calibration")["tables"] == []


def test_live_mode_needs_a_complete_and_verified_calibration(tmp_path, live_config_path, plc):  # noqa: F811
    def driver(basin, config):
        return TwinCatAdsDriver(basin, config, connect=lambda *a: plc)

    with client_for(tmp_path, live_config_path, live_driver=driver) as client:
        api = Api(client)

        def put(paddle_id, **extra):
            client.put(f"/api/v1/calibration/{paddle_id}", json={**TABLE, **extra})

        put(1)
        assert "verified" in api.refused("mode", 403, "NOT_COMMISSIONED", mode="live")["message"]
        put(1, verified_by="A. Engineer")
        assert (
            "no calibration" in api.refused("mode", 403, "NOT_COMMISSIONED", mode="live")["message"]
        )
        for i in range(2, 257):
            put(i, verified_by="A. Engineer")
        assert api.ok("mode", mode="live")["calibrated_paddles"] == 256
        assert api.ok("mode", mode="shadow")["calibrated_paddles"] == 256


def test_everything_is_still_there_after_a_restart(tmp_path):
    with client_for(tmp_path) as client:
        api = Api(client)
        api.ok("presets", name="Kept", sea_state=MODERATE)
        client.put("/api/v1/calibration/9", json=TABLE)
        api.ok("recording/start", name="Open at shutdown")
        time.sleep(1.2)
    with client_for(tmp_path) as client:
        api = Api(client)
        assert get(api, "presets")["presets"][0]["name"] == "Kept"
        assert api.status()["calibrated_paddles"] == 1
        (row,) = get(api, "sessions")["sessions"]
        assert row["status"] == "complete" and row["frames"] > 50
        assert api.ok("replay/start", session_id=row["id"])["frame_count"] == row["frames"]
