"""Use synthetic media and isolated profiles. No camera, account or network."""

import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import av
import pytest
from fastapi.testclient import TestClient

from taposync import gaps, weekly
from taposync.api import build
from taposync.autosync import Sync
from taposync.engine import Engine
from taposync.media import ffmpeg, segment
from taposync.relay import Clip, Trial
from taposync.store import Store

CID = "camera-1"
REMOTE = "camera-2"
NONE = "0" * 336


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path)
    yield s
    s.db.close()


def apply(s, slots, cid=CID, enabled=True):
    s.weekly.change(
        weekly.Change(
            action="apply",
            version=s.weekly.data["version"],
            camera=cid,
            source=s.cameras()[cid].source,
            slots=slots,
            enabled=enabled,
        )
    )


def test_confirm_each_change_and_preserve_applied_profiles(store):
    app = build(Engine(store))
    c = TestClient(
        app,
        base_url="http://127.0.0.1:8765",
        client=("127.0.0.1", 1234),
        headers={"X-TapoSync": "1"},
    )
    url = "/api/schedules"
    assert c.get(url).status_code == 401
    password = "test schedule password"
    assert c.post(
        "/api/setup",
        json={
            "ticket": app.state.security.setup,
            "email": "schedule@example.test",
            "password": password,
        },
    ).is_success
    body = {
        "action": "create",
        "version": 0,
        "name": "Weekends",
        "camera": CID,
        "source": "live",
        "slots": "1" * 48 + "0" * 240 + "1" * 48,
        "enabled": True,
    }
    confirm = {"confirmPassword": password}
    assert c.post(url, json=body).status_code == 401
    assert c.post(url, json={**body, **confirm, "slots": "1" * 335}).status_code == 422
    assert (
        c.post(url, json={**body, **confirm, "host": "example.test"}).status_code == 422
    )
    assert (
        c.post(url, json={**body, **confirm, "name": "record 24X7"}).status_code == 400
    )
    assert c.post(url, json={**body, **confirm}).is_success
    assert c.post(url, json={**body, **confirm}).status_code == 409
    book = c.get(url).json()
    key = book["rules"][CID]["profile"]
    assert book["profiles"][key]["name"] == "Weekends"
    assert store.weekly.slots(REMOTE) == weekly.FULL
    body.update(action="apply", camera=REMOTE, source="direct", version=1, profile=key)
    assert c.post(url, json={**body, "confirmPassword": "wrong"}).status_code == 401
    assert c.post(url, json={**body, **confirm}).is_success
    body.update(action="delete", version=2)
    assert c.post(url, json={**body, **confirm, "profile": "always"}).status_code == 400
    assert c.post(url, json=body).status_code == 401
    assert c.post(url, json={**body, **confirm}).is_success
    body.update(action="apply", version=3, profile="always", slots=weekly.FULL)
    assert c.post(url, json=body).status_code == 401
    assert c.post(url, json={**body, **confirm}).is_success
    restart = Store(store.home)
    try:
        assert restart.weekly.slots(CID) == book["profiles"][key]["slots"]
        assert restart.weekly.slots(REMOTE) == weekly.FULL
        assert restart.weekly.snapshot()["profiles"] == {"always": weekly.ALWAYS}
        assert restart.weekly.snapshot()["rules"][CID]["profile"] == ""
        assert password not in restart.get("weekly")
    finally:
        restart.db.close()


def test_overnight_intervals_and_disable(store):
    sat = int(datetime(2026, 5, 2, 23, 0).timestamp())
    apply(store, "1" + "0" * 334 + "1")
    assert not store.weekly.live(CID, sat + 1799)
    assert store.weekly.live(CID, sat + 1800)
    assert store.weekly.live(CID, sat + 5399)
    assert not store.weekly.live(CID, sat + 5400)
    assert list(weekly.windows(store.weekly.slots(CID), sat, sat + 7200)) == [
        (sat + 1800, sat + 5400)
    ]
    apply(store, NONE, enabled=False)
    assert store.weekly.live(CID, sat)


def test_gap_recovery_ignores_intentional_break_even_after_reset(store, monkeypatch):
    # Saturday 23:30 through Sunday 00:00 is off. Real outage on each side.
    sat = int(datetime(2026, 5, 2, 23, 0).timestamp())
    tick = [sat]
    monkeypatch.setattr(weekly, "time", SimpleNamespace(time=lambda: tick[0]))
    apply(store, "1" * 335 + "0")
    tick[0] = sat + 3605
    apply(store, weekly.FULL)
    restart = Store(store.home)
    try:
        with restart.db as db:
            gaps.record(db, CID, sat + 1760, 30, True)
            gaps.record(db, CID, sat + 3610, 30, True)
            gaps.enqueue(db, CID, sat + 1900, sat + 3000)
        assert restart.rows("SELECT start,end FROM sd_gaps ORDER BY start") == [
            {"start": sat + 1790, "end": sat + 1800},
            {"start": sat + 3600, "end": sat + 3610},
        ]
    finally:
        restart.db.close()


def test_black_week_never_opens_live_or_relay(store, monkeypatch):
    engine = Engine(store)
    apply(store, NONE)
    apply(store, NONE, REMOTE)
    stop = threading.Event()
    monkeypatch.setattr(stop, "wait", lambda *_: stop.set())
    monkeypatch.setattr("taposync.engine.live", lambda *_: pytest.fail("RTSP opened"))
    engine.camera_loop(CID, store.cameras()[CID], stop)
    assert engine.state[CID]["status"] == "Paused by schedule"
    stop.clear()
    job = Sync(
        store,
        REMOTE,
        store.cameras()[REMOTE],
        stop,
        lambda *a, **kw: None,
        engine.transfer,
    )
    monkeypatch.setattr(job, "restore", lambda: pytest.fail("SD request"))
    job.cycle()
    assert not job.queue and not store.rows("SELECT * FROM clips")
    assert not store.rows("SELECT * FROM sd_gaps")


@pytest.mark.parametrize("mode", ["local", "ram", "cloud"])
@pytest.mark.parametrize("writer", ["nut", "fmp4"])
def test_rtsp_stops_mid_segment(store, mode, writer):
    begin = int(datetime(2026, 5, 3, 0, 29, 57).timestamp())
    apply(store, "1" + "0" * 335)
    cfg = store.cameras()[CID]
    cfg.storage_mode = mode
    cfg.recording_engine = writer
    cfg.audio = False
    store.save(CID, cfg)
    video = store.home / "fixture.mkv"
    ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=160x96:rate=10",
        "-t",
        7,
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-g",
        10,
        video,
    )
    clock = iter(begin + i / 10 for i in range(70))
    with av.open(str(video)) as media:
        segment(
            store,
            CID,
            cfg,
            media,
            threading.Event(),
            lambda *a, **kw: None,
            clock=lambda: begin,
            wall=lambda: next(clock),
        )
    Engine(store).finalize()
    result = store.rows("SELECT * FROM clips")
    assert len(result) == 1 and result[0]["start"] == begin
    with av.open(str(store.file(result[0]["path"]))) as saved:
        assert len(list(saved.decode(video=0))) == 30


@pytest.mark.parametrize("suffix", [False, True])
def test_remote_uses_camera_time_and_never_repeats_a_saved_half(store, suffix):
    zone = timezone(timedelta(hours=6))
    # Use yesterday's camera calendar. Transfer time is independent.
    local = (datetime.now(zone) - timedelta(days=1)).replace(
        hour=1, minute=29, second=45, microsecond=0
    )
    start = int(local.timestamp())
    mask = list(NONE)
    mask[weekly.index(local) + int(suffix)] = "1"
    apply(store, "".join(mask), REMOTE)
    c = Clip(start, start + 30, local)
    excluded = Clip(start + 180, start + 210, local + timedelta(seconds=180))
    if suffix:
        excluded = Clip(start - 180, start - 150, local - timedelta(seconds=180))
    card = SimpleNamespace(
        calendar=lambda *_: "UTC+06:00",
        dates=["today"],
        read_day=lambda *_: None,
        clips=[c, excluded],
    )
    job = Sync(
        store,
        REMOTE,
        store.cameras()[REMOTE],
        threading.Event(),
        lambda *a, **kw: None,
        threading.Lock(),
    )
    (part,) = job.discover(card)
    assert (part.start, part.end) == (
        start + 15 * int(suffix),
        start + 15 + 15 * int(suffix),
    )
    requested = []

    def fetch(base, camera, a, b, out, progress):
        requested.append((a, b))
        media = ffmpeg(
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=160x96:rate=10",
            "-t",
            b - a,
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-g",
            10,
            "-f",
            "mpegts",
            "pipe:1",
        )
        with open(out, "wb") as f:
            return f.write(media)

    client = Trial(None)
    client.selected = {"deviceId": "fixture", "deviceModel": "C210"}
    client.transport = SimpleNamespace(download_recording=fetch)
    job.grab(client, part)
    assert requested == [(part.start, part.end)]
    (saved,) = store.rows("SELECT start,seconds FROM clips")
    assert saved["start"] == part.start and saved["seconds"] == pytest.approx(
        15, abs=0.1
    )
    assert not job.discover(card)
    card.clips = [c]
    apply(store, weekly.FULL, REMOTE)
    (other,) = job.discover(card)
    assert other.seconds == part.seconds == 15 and abs(other.start - part.start) == 15
    weekly.remember_sd(store, REMOTE, other)
    assert not job.discover(card)
