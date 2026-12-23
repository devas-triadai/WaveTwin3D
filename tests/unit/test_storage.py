"""Unit tests for backend/storage: SQLite, HDF5 sessions, recorder and replay."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import netCDF4
import numpy as np
import pytest
from drivers import DriverError, Kinematics, VirtualDriver
from drivers.base import PaddleKinematics
from physics import load_basin
from physics.basin import DEFAULT_CONFIG_PATH
from storage import (
    Database,
    NotFoundError,
    ReplayPlayer,
    SessionInfo,
    SessionLibrary,
    SessionReader,
    SessionRecorder,
    SessionWriter,
    StorageError,
)
from telemetry import (
    MSG_REPLAY,
    MSG_REPLAY_RESET,
    MSG_TELEMETRY,
    Client,
    FrameEncoder,
    Hub,
    frame_dtype,
)

CONFIG = json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
N = CONFIG["paddle_count"]
SEA = {"spectrum": "regular", "hs_m": 0.15, "tp_s": 2.5, "duration_s": 60.0}
STATUS = {
    "state": "IDLE",
    "mode": "shadow",
    "reason": "none",
    "simulated": True,
    "sea_state": SEA,
}
CRC = 0xDEADBEEF


def make_frames(count, seed=0):
    """Frames with every field set, including values that a masked read would lose."""
    rng = np.random.default_rng(seed)
    encoder = FrameEncoder(N, CRC)
    frames = []
    for i in range(count):
        torque = rng.normal(0, 50, N).astype("f4")
        torque[0], torque[1], torque[2] = np.nan, -np.inf, netCDF4.default_fillvals["f4"]
        flags = rng.integers(0, 2**32, N, dtype=np.uint32)
        flags[0] = netCDF4.default_fillvals["u4"]
        frames.append(
            encoder.encode(
                {
                    "dc_time_ns": 2**60 + i * 16_666_667,
                    "wave_time_s": i / 60,
                    "system_state": i % 8,
                    "mode": i % 2,
                    "system_flags": 0x4F,
                    "envelope": rng.random(),
                    "sync_jitter_us": rng.random(),
                    "cycle_exec_us": rng.random(),
                    "wkc_error_count": i,
                    "drives_operational": 256,
                    "paddles_faulted": i % 5,
                    "vessel_motion": rng.random(6),
                    "vessel_source": 1,
                },
                {
                    "actual_angle": rng.normal(0, 0.1, N),
                    "target_angle": rng.normal(0, 0.1, N),
                    "torque_load": torque,
                    "awa_force": rng.normal(0, 100, N),
                    "fault_flags": flags,
                },
            )
        )
    return frames


FRAMES = make_frames(150)


def info(session_id="abc", **changes):
    values = {
        "id": session_id,
        "name": "Test",
        "notes": "",
        "started_at": "2026-01-02T03:04:05.000Z",
        "mode": "shadow",
        "simulated": True,
        "config": CONFIG,
        "config_crc32": CRC,
    }
    return SessionInfo(**(values | changes))


def write(path, frames=FRAMES, close=True, **changes):
    writer = SessionWriter(path, info(**changes))
    for i in range(0, len(frames), 60):
        writer.append(frames[i : i + 60])
    if close:
        writer.close()
    else:
        writer.abandon()
    return path


@pytest.fixture
def database(tmp_path):
    db = Database(tmp_path / "db" / "test.sqlite3")
    yield db
    db.close()


@pytest.fixture
def library(database, tmp_path):
    lib = SessionLibrary(database, tmp_path / "recordings")
    yield lib
    lib.close()


# --- SQLite ----------------------------------------------------------------


def test_presets_survive_a_restart(tmp_path):
    first = Database(tmp_path / "a.sqlite3")
    saved = first.save_preset("Storm  été", SEA, "note")
    first.close()
    second = Database(tmp_path / "a.sqlite3")
    assert second.presets() == [saved]
    assert second.preset(saved.id).sea_state == SEA
    second.close()


def test_preset_names_are_unique_and_overwriting_is_explicit(database):
    first = database.save_preset("Storm", SEA)
    with pytest.raises(StorageError) as caught:
        database.save_preset("STORM", {**SEA, "hs_m": 0.2})
    assert caught.value.code == "ALREADY_EXISTS"
    assert database.preset(first.id).sea_state["hs_m"] == 0.15
    second = database.save_preset("STORM", {**SEA, "hs_m": 0.2}, overwrite=True)
    assert (second.id, second.name, second.sea_state["hs_m"]) == (first.id, "STORM", 0.2)
    assert second.created_at == first.created_at
    database.delete_preset(first.id)
    assert database.presets() == []
    for missing in (database.preset, database.delete_preset):
        with pytest.raises(NotFoundError):
            missing(first.id)


def test_names_are_data_not_sql(database):
    name = "x'); DROP TABLE presets; --"
    database.save_preset(name, SEA)
    assert [p.name for p in database.presets()] == [name]


def test_a_newer_database_is_refused_and_not_changed(tmp_path):
    path = tmp_path / "new.sqlite3"
    raw = sqlite3.connect(path)
    raw.execute("PRAGMA user_version = 99")
    raw.close()
    with pytest.raises(StorageError, match="newer"):
        Database(path)
    raw = sqlite3.connect(path)
    assert raw.execute("SELECT count(*) FROM sqlite_master").fetchone() == (0,)
    raw.close()


def test_calibration_keeps_history_and_one_active_table(database):
    angles, counts = [-20.0, 0.0, 20.0], [-900, 0, 1000]
    old = database.save_calibration(7, angles, counts)
    new = database.save_calibration(7, angles, [-901, 0, 1001], verified_by="A. Engineer")
    database.save_calibration(3, angles, counts)
    assert [t.paddle_id for t in database.calibration()] == [3, 7]
    assert database.calibration()[1] == new
    assert database.calibration_history(7) == [new, old]
    database.remove_calibration(7)
    assert [t.paddle_id for t in database.calibration()] == [3]
    assert len(database.calibration_history(7)) == 2
    with pytest.raises(NotFoundError):
        database.remove_calibration(7)


def test_database_can_be_used_from_many_threads(database):
    def work(k):
        for i in range(10):
            database.save_preset(f"p{k}-{i}", SEA)

    threads = [threading.Thread(target=work, args=(k,)) for k in range(5)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(database.presets()) == 50


# --- Per-paddle kinematics -------------------------------------------------


def rod_table(scale=1.0, sign=1, points=9):
    """Counts of a crank linkage: not linear, and not symmetric."""
    angle = np.linspace(-20, 20, points)
    counts = sign * scale * 1e6 * (np.sin(np.radians(angle) * 1.5 + 0.2) - np.sin(0.2))
    return {
        "type": "table",
        "angle_deg": angle.tolist(),
        "position_counts": np.rint(counts).astype(int).tolist(),
    }


def test_paddle_kinematics_match_each_paddles_own_table():
    limit = np.radians(15)
    singles = [
        Kinematics(rod_table(), limit),
        Kinematics(rod_table(1.3, -1, 17), limit),
        Kinematics(CONFIG["ethercat"]["kinematics"], limit),
        Kinematics(rod_table(0.7, 1, 2), limit),
    ]
    together = PaddleKinematics(singles)
    rng = np.random.default_rng(1)
    for _ in range(200):
        angle, rate = rng.uniform(-0.4, 0.4, 4), rng.uniform(-1, 1, 4)
        counts = np.array(
            [k.to_counts(angle[i : i + 1])[0] for i, k in enumerate(singles)], dtype=np.int32
        )
        assert np.abs(together.to_counts(angle) - counts).max() <= 1
        want = [k.to_angle(counts[i : i + 1])[0] for i, k in enumerate(singles)]
        np.testing.assert_allclose(together.to_angle(counts), want, atol=1e-12)
        inside = np.clip(angle, -0.3, 0.3)
        want = [
            k.rate_to_counts(inside[i : i + 1], rate[i : i + 1])[0] for i, k in enumerate(singles)
        ]
        np.testing.assert_array_equal(together.rate_to_counts(inside, rate), want)


def test_driver_uses_a_paddles_table_and_only_before_the_first_exchange():
    basin = load_basin()
    driver = VirtualDriver(basin, CONFIG)
    plain = driver.kinematics.to_counts(np.full(N, 0.1))
    driver.calibrate({42: rod_table()})
    counts = driver.kinematics.to_counts(np.full(N, 0.1))
    assert np.flatnonzero(np.abs(counts - plain) > 1).tolist() == [41]
    assert driver.calibrated == {42}
    feedback = driver.exchange(np.zeros(N), np.zeros(N))
    assert np.abs(feedback.angle).max() < 1e-5
    with pytest.raises(DriverError):
        driver.calibrate({1: rod_table()})


# --- HDF5 sessions ---------------------------------------------------------


def test_every_recorded_byte_comes_back(tmp_path):
    reader = SessionReader(write(tmp_path / "a.h5"))
    assert reader.complete and reader.frame_count == 150
    assert reader.frames(0, 150, MSG_TELEMETRY) == FRAMES
    # Replayed frames differ in the message type alone.
    for replayed, frame in zip(reader.frames(55, 65), FRAMES[55:65], strict=True):
        assert replayed[5] == MSG_REPLAY
        assert replayed[:5] + bytes([MSG_TELEMETRY]) + replayed[6:] == frame
    assert reader.info == info()
    assert reader.duration_s == pytest.approx(149 / 60)
    reader.close()


def test_the_file_is_plain_hdf5_with_named_channels(tmp_path):
    path = write(tmp_path / "a.h5")
    assert path.read_bytes()[:8] == b"\x89HDF\r\n\x1a\n"
    with netCDF4.Dataset(path) as file:
        for name in ("target_angle", "actual_angle", "torque_load", "fault_flags", "awa_force"):
            assert file[name].shape == (150, 256)
        assert file["actual_angle"].units == "rad"


def test_reads_are_the_same_in_any_order(tmp_path):
    reader = SessionReader(write(tmp_path / "a.h5"))
    for i in np.random.default_rng(3).permutation(150)[:60]:
        assert reader.frames(i, i + 1, MSG_TELEMETRY) == [FRAMES[i]]
    reader.close()


def test_lost_frames_leave_a_gap_in_time(tmp_path):
    reader = SessionReader(write(tmp_path / "a.h5", FRAMES[:30] + FRAMES[90:]))
    assert reader.frame_count == 90
    assert reader.duration_s == pytest.approx(149 / 60)
    assert reader.index_at(29 / 60) == reader.index_at(1.0) == 29
    assert reader.index_at(1.5) == 30
    assert (reader.index_at(-1), reader.index_at(1e9)) == (0, 89)
    reader.close()


def test_an_existing_recording_is_never_overwritten(tmp_path):
    path = write(tmp_path / "a.h5")
    before = path.read_bytes()
    with pytest.raises(OSError):
        SessionWriter(path, info())
    assert path.read_bytes() == before


@pytest.mark.parametrize("content", [b"", b"not hdf5" * 100, None])
def test_unusable_files_are_reported(tmp_path, content):
    path = tmp_path / "bad.h5"
    if content is None:
        netCDF4.Dataset(path, "w").close()  # HDF5, but not one of ours
    else:
        path.write_bytes(content)
    with pytest.raises(StorageError) as caught:
        SessionReader(path)
    assert caught.value.code == "UNREADABLE"


_CRASH = """
import os, sys
from pathlib import Path
sys.path[:0] = [sys.argv[1], sys.argv[2]]
from test_storage import CONFIG, CRC, FRAMES, STATUS
from storage import Database, SessionLibrary
import time
folder = Path(sys.argv[3])
library = SessionLibrary(Database(folder / "db.sqlite3"), folder)
library.start(CONFIG, CRC, STATUS, "crashed")
for frame in FRAMES:
    library.put_frame(frame)
while library.recording["frames"] < 120:
    time.sleep(0.01)
os._exit(1)
"""


def test_a_killed_process_loses_at_most_one_second(tmp_path):
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [sys.executable, "-c", _CRASH, root / "backend", root / "tests" / "unit", tmp_path],
        timeout=60,
    )
    assert result.returncode == 1
    database = Database(tmp_path / "db.sqlite3")
    library = SessionLibrary(database, tmp_path)
    (row,) = library.sessions()["sessions"]
    assert (row["status"], row["name"], row["frames"]) == ("interrupted", "crashed", 120)
    reader = library.open(row["id"])
    assert reader.frames(0, 120, MSG_TELEMETRY) == FRAMES[:120]
    reader.close()
    database.close()


# --- Recorder and library --------------------------------------------------


def test_library_records_and_indexes_a_session(library):
    library.start(CONFIG, CRC, {**STATUS, "sea_state": None}, "Run 1", "calm")
    with pytest.raises(StorageError):
        library.start(CONFIG, CRC, STATUS)
    for i, frame in enumerate(FRAMES):
        if i == 70:
            library.put_event("sea_state", {"sea_state": SEA})
        library.put_frame(frame)
    row = library.stop()
    assert (row.status, row.frames, row.dropped_frames) == ("complete", 150, 0)
    assert (row.name, row.notes, row.sea_state) == ("Run 1", "calm", SEA)
    assert library.recording is None
    reader = library.open(row.id)
    loaded = [e for e in reader.events if e["type"] == "sea_state"]
    assert [e["time_s"] for e in loaded] == [0.0, pytest.approx(70 / 60)]
    reader.close()
    with pytest.raises(StorageError):
        library.stop()


def test_a_slow_disk_drops_frames_but_never_blocks(tmp_path, monkeypatch):
    release = threading.Event()
    append = SessionWriter.append

    def slow(self, frames):
        release.wait(20)
        append(self, frames)

    monkeypatch.setattr(SessionWriter, "append", slow)
    recorder = SessionRecorder(tmp_path / "a.h5", info(), max_queued=50)
    begun = time.perf_counter()
    for frame in FRAMES:
        recorder.put_frame(frame)
    assert time.perf_counter() - begun < 0.5
    assert recorder.dropped_frames >= 30
    release.set()
    recorder.stop()
    reader = SessionReader(tmp_path / "a.h5")
    assert reader.frame_count == 150 - recorder.dropped_frames
    assert reader.dropped_frames == recorder.dropped_frames
    reader.close()


def test_a_disk_error_ends_the_recording_and_is_reported(library, monkeypatch):
    def broken(self, frames):
        raise OSError("no space left on device")

    changes = []
    library._on_change = changes.append
    library.start(CONFIG, CRC, STATUS)
    monkeypatch.setattr(SessionWriter, "append", broken)
    for frame in FRAMES:
        library.put_frame(frame)
    deadline = time.monotonic() + 10
    while library.recording is not None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert library.recording is None and changes[-1] is None
    assert library.sessions()["sessions"][0]["status"] == "failed"


def test_files_from_another_pc_are_indexed(library):
    path = write(library.folder / "copied.h5", session_id="other", name="From site")
    (library.folder / "junk.h5").write_bytes(b"junk")
    listing = library.sessions()
    assert [(s["id"], s["name"], s["status"]) for s in listing["sessions"]] == [
        ("other", "From site", "complete")
    ]
    assert [p["file"] for p in listing["problems"]] == ["junk.h5"]
    (library.folder / "again.h5").write_bytes(path.read_bytes())
    assert len(library.sessions()["sessions"]) == 1
    (library.folder / "again.h5").unlink()

    path.unlink()
    assert library.sessions()["sessions"][0]["status"] == "missing"
    with pytest.raises(NotFoundError):
        library.open("other")


# --- Replay player ---------------------------------------------------------


class Watcher:
    """One client, with everything that it was sent."""

    def __init__(self):
        self.hub, self.statuses = Hub(), []
        self.client = self.hub.add()
        self.player = ReplayPlayer(self.hub, self.statuses.append)
        self.size = frame_dtype(N).itemsize

    def take(self):
        """Replayed frames as recorded, and the message type of each message."""
        frames, kinds = [], []
        while self.client.replay:
            data = self.client.replay.popleft()
            kinds.append(data[5])
            for i in range(0, len(data), self.size):
                frames.append(data[i : i + 5] + b"\x01" + data[i + 6 : i + self.size])
        return frames, kinds

    async def finish(self):
        while self.player.status()["state"] == "playing":
            await asyncio.sleep(0.01)


@pytest.fixture
def session(tmp_path):
    return write(tmp_path / "a.h5")


@pytest.mark.asyncio
@pytest.mark.parametrize("speed", [1.0, 4.0])
async def test_playback_sends_every_frame_once_and_in_order(session, speed):
    watch = Watcher()
    await watch.player.open(SessionReader(session))
    assert watch.player.status()["state"] == "paused"
    begun = time.perf_counter()
    await watch.player.play(speed)
    await watch.finish()
    assert time.perf_counter() - begun == pytest.approx(149 / 60 / speed, abs=0.3)
    frames, kinds = watch.take()
    assert frames == FRAMES
    assert kinds == [MSG_REPLAY_RESET] + [MSG_REPLAY] * 149
    assert watch.statuses[-1]["frame"] == 149 and watch.statuses[-1]["state"] == "paused"
    # Playing again from the end starts over.
    await watch.player.play(8.0)
    await watch.finish()
    assert watch.take()[0] == FRAMES
    await watch.player.close()
    assert watch.player.status() is None and watch.statuses[-1] is None


@pytest.mark.asyncio
async def test_seeking_always_shows_the_same_past_and_present(session):
    watch = Watcher()
    await watch.player.open(SessionReader(session), position_s=1.0)
    assert watch.take()[0] == FRAMES[:61]
    await watch.player.seek(position_s=2.0)
    await watch.player.seek(position_s=0.5)
    frames, kinds = watch.take()  # the first seek was overtaken before it was sent
    assert frames == FRAMES[:31] and kinds == [MSG_REPLAY_RESET]
    await watch.player.seek(step=1)
    assert watch.take()[0] == FRAMES[:32]
    await watch.player.seek(step=-1000)
    assert watch.take()[0] == FRAMES[:1]
    await watch.player.close()


@pytest.mark.asyncio
async def test_pause_holds_and_seek_keeps_playing(session):
    watch = Watcher()
    await watch.player.open(SessionReader(session))
    await watch.player.play()
    await asyncio.sleep(0.3)
    await watch.player.pause()
    held = watch.player.status()["frame"]
    assert 5 < held < 40
    await asyncio.sleep(0.1)
    assert watch.player.status()["frame"] == held
    assert watch.take()[0] == FRAMES[: held + 1]
    await watch.player.play()
    await watch.player.seek(position_s=2.0)
    assert watch.player.status()["state"] == "playing"
    await watch.finish()
    assert watch.take()[0] == FRAMES
    with pytest.raises(ValueError):
        await watch.player.play(100)
    await watch.player.close()
    with pytest.raises(StorageError):
        await watch.player.pause()


@pytest.mark.asyncio
async def test_replay_never_replaces_the_live_frame():
    client = Client()
    client.put_replay(b"replay")
    client.put_frame(b"live")
    assert [await client.get(), await client.get()] == [b"live", b"replay"]
