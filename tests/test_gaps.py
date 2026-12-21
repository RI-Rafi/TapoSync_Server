"""Isolated C225 timeline, storage and recovery tests. No camera credentials."""

import io
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import av
import pytest

from taposync import gaps, vault
from taposync.autosync import recover_sd
from taposync.engine import Engine
from taposync.media import ffmpeg, publish, segment
from taposync.relay import Clip, Notice
from taposync.store import Store, key_for, protect
from taposync.topo_client import TapoCloud

CID = "camera-1"
ZONE = timezone(timedelta(hours=6))


def clip(a, b):
    return Clip(a, b, datetime.fromtimestamp(a, ZONE))


@pytest.fixture
def setup(tmp_path, monkeypatch):
    s = Store(tmp_path)
    cfg = s.cameras()[CID]
    cfg.enabled = True
    cfg.host = "192.168.1.77"
    cfg.schedule = [4000] * 24
    s.save(CID, cfg)
    blob = protect(
        json.dumps(
            dict(
                device="test-c225",
                region="https://example.tplinkcloud.com",
                token="mock",
                model="C225",
                terminal="test-terminal",
            )
        ).encode()
    )
    s.set("gap:" + CID, blob)
    engine = Engine(s)
    engine.state[CID] = dict(status="Recording", last=int(time.time()), connection=1)
    now = int(time.time())
    called = []
    catalog = []
    days = []

    def dates(self, base, device, days):
        assert self.token == "mock" and device["deviceId"] == "test-c225"
        return {
            "timezone": "UTC+06:00",
            "dates": [c.local.strftime("%Y%m%d") for c in catalog],
        }

    def day(self, base, device, date):
        days.append(date)
        return {
            "clips": [
                dict(start=c.start, end=c.end, start_local=c.local.isoformat())
                for c in catalog
                if c.local.strftime("%Y%m%d") == date
            ]
        }

    def fetch(self, base, device, start, end, out, progress):
        assert self.gap_recovery and callable(self.pace)
        called.append((start, end))
        progress(15, "start")
        raw = ffmpeg(
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=160x96:rate=10",
            "-f",
            "lavfi",
            "-i",
            "sine=sample_rate=8000",
            "-t",
            end - start,
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-g",
            "10",
            "-c:a",
            "aac",
            "-f",
            "mpegts",
            "pipe:1",
        )
        if hasattr(out, "write"):
            return out.write(raw)
        return Path(out).write_bytes(raw)

    monkeypatch.setattr(TapoCloud, "recording_dates", dates)
    monkeypatch.setattr(TapoCloud, "recordings_for_day", day)
    monkeypatch.setattr(TapoCloud, "download_recording", fetch)

    def live(start, duration, event=False):
        rel = key_for(CID, start) + ".mp4"
        out = s.file(rel)
        out.parent.mkdir(exist_ok=True, parents=True)
        publish(s, CID, cfg, rel, out, start, duration, False, event, b"live")

    def run():
        engine.state[CID]["last"] = int(time.time())
        gaps.run_once(engine, CID, cfg, blob)

    yield SimpleNamespace(
        s=s,
        cfg=cfg,
        engine=engine,
        blob=blob,
        now=now,
        live=live,
        run=run,
        requests=called,
        catalog=catalog,
        days=days,
    )
    s.db.close()


def pending(s):
    return [
        (r["start"], r["end"]) for r in s.rows("SELECT * FROM sd_gaps ORDER BY start")
    ]


def test_only_intersections_and_limits():
    result = gaps.slices(
        [(100, 800), (820, 870)],
        [clip(810, 845), clip(50, 200), clip(50, 200), clip(105, 790), clip(853, 995)],
        1000,
    )
    assert list(result) == [(100, 200), (200, 500), (500, 790), (820, 845)]
    assert list(gaps.slices([(125, 190)], [clip(100, 200)], 1000, 30)) == [
        (125, 155),
        (155, 185),
        (185, 190),
    ]


def test_unreadable_sections_do_not_block_later_footage(setup, monkeypatch):
    x = setup
    a = x.now - 500
    x.live(a, 30)
    x.live(a + 95, 30)
    x.catalog.append(clip(a, a + 120))
    calls = []

    def unreadable(self, base, device, start, end, out, progress):
        calls.append((start, end))
        raise Notice("Unreadable")

    with monkeypatch.context() as m:
        m.setattr(TapoCloud, "download_recording", unreadable)
        x.run()
    assert calls == [(a + 30, a + 60), (a + 60, a + 90)]
    x.s.run("UPDATE sd_gaps SET retry=retry-70")
    x.run()
    assert x.requests == [(a + 90, a + 95)]
    assert pending(x.s) == calls


def test_real_segment_boundaries_after_reconnect(setup):
    x = setup
    src = x.s.home / "input.mkv"
    ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=160x96:rate=15",
        "-f",
        "lavfi",
        "-i",
        "sine=sample_rate=8000",
        "-t",
        14,
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-g",
        30,
        "-c:a",
        "pcm_alaw",
        src,
    )
    x.cfg.seconds = 10
    x.s.save(CID, x.cfg)
    a = x.now - 300
    for start in (a, a + 19):
        clock = iter([start, start + 10])
        with av.open(str(src)) as media:
            segment(
                x.s,
                CID,
                x.cfg,
                media,
                x.engine.shutdown,
                lambda *a, **kw: None,
                lambda: next(clock),
            )
        x.engine.finalize()
    assert pending(x.s) == [(a + 14, a + 19)]
    x.catalog.append(clip(a, a + 45))
    x.run()
    assert x.requests == [(a + 14, a + 19)]
    assert not pending(x.s)
    assert x.s.get("gapedge:" + CID) == a + 33


@pytest.mark.parametrize("mode", ["local", "ram", "cloud"])
def test_missing_only_and_upload(setup, mode):
    x = setup
    s = x.s
    x.cfg.storage_mode = mode
    x.cfg.mode = "motion"
    s.save(CID, x.cfg)
    a = x.now - 300
    x.live(a, 30)
    x.live(a + 30, 30)
    x.run()
    assert not x.days
    # An earlier manual import is already in the middle of the outage, cloud only.
    x.live(a + 64, 2, event=True)
    s.run("UPDATE clips SET local=0 WHERE start=?", (a + 64,))
    s.run("INSERT INTO copies(clip,provider,state,size) VALUES(3,'mega','ok',4)")
    x.live(a + 70, 30)
    x.catalog.extend([clip(a + 5, a + 75), clip(a + 62, a + 74)])
    assert pending(s) == [(a + 60, a + 64), (a + 66, a + 70)]
    s.settings.routes[CID] = "drive"
    s.set("cloud:drive", b"mock")
    uploads = []

    class Bucket:
        fs = "dummy"
        provider = "drive"

        def call(self, *args, **kwargs):
            return dict(free=20 * 10**9)

        def upload(self, root, row, path):
            return self.upload_buffer((root / row["path"]).read_bytes(), row, path)

        def upload_buffer(self, data, row, path):
            assert path.endswith(".mp4")
            with av.open(io.BytesIO(data)) as video:
                assert video.streams.video[0].codec_context.name == "h264"
                assert video.streams.audio and len(list(video.decode(video=0))) == 40
            uploads.append(row["start"])
            return "verified"

    cloud = x.engine.clouds["drive"]
    cloud.backend = Bucket()
    x.run()
    assert x.requests == [(a + 60, a + 64), (a + 66, a + 70)]
    assert not pending(s), s.rows("select * from events")
    assert x.engine.state[CID]["status"] == "Recording"
    assert s.get("gapedge:" + CID) == a + 100
    for _ in range(3):
        cloud.tick()
    assert sorted(uploads) == [a + 60, a + 66]
    assert not s.pool.held
    assert len(s.rows("select * from clips where recovered>0")) == 2
    x.run()
    assert len(x.requests) == 2
    assert len(s.rows("select * from clips")) == 6


def test_midnight_partial_and_restart(setup):
    x = setup
    a = (
        int(
            datetime.now(ZONE)
            .replace(hour=0, minute=0, second=0, microsecond=0)
            .timestamp()
        )
        - 86400
    )
    x.live(a - 45, 40)
    x.live(a + 5, 30)
    x.catalog.extend([clip(a - 70, a - 2), clip(a, a + 45), clip(a - 90000, a - 89999)])
    reboot = Store(x.s.home)
    try:
        e = Engine(reboot)
        e.state[CID] = dict(status="Recording", last=int(time.time()))
        gaps.run_once(e, CID, x.cfg, x.blob)
        assert x.requests == [(a - 5, a - 2), (a, a + 5)]
        assert len(x.days) == 2
        assert pending(reboot) == [(a - 2, a)]
        x.catalog.append(clip(a - 10, a + 10))
        reboot.run("UPDATE sd_gaps SET retry=0")
        gaps.run_once(e, CID, x.cfg, x.blob)
        assert x.requests[-1] == (a - 2, a)
        assert not pending(reboot)
    finally:
        reboot.db.close()


def test_stopped_or_lost_live_source_and_race(setup, monkeypatch):
    x = setup
    a = x.now - 500
    x.live(a, 30)
    x.live(a + 40, 30)
    x.catalog.append(clip(a, a + 100))
    x.engine.state[CID]["status"] = "Reconnecting"
    x.run()
    assert not x.days
    x.engine.state[CID]["status"] = "Recording"
    x.cfg.schedule = [0] * 24
    x.s.save(CID, x.cfg)
    x.run()
    assert not x.days
    x.cfg.schedule = [1200] * 24
    x.s.save(CID, x.cfg)
    x.s.run("UPDATE sd_gaps SET retry=0")

    def interruption(*args, progress, **kw):
        x.engine.state[CID]["status"] = "Reconnecting"
        progress(25, "stopped")
        pytest.fail("download continued")

    with monkeypatch.context() as m:
        m.setattr(TapoCloud, "download_recording", interruption)
        x.run()
    assert pending(x.s) == [(a + 30, a + 40)]
    x.engine.state[CID]["status"] = "Recording"
    x.s.run("UPDATE sd_gaps SET retry=0")
    orig = TapoCloud.download_recording

    def concurrent(*args, **kw):
        value = orig(*args, **kw)
        x.live(a + 32, 5, event=True)
        return value

    monkeypatch.setattr(TapoCloud, "download_recording", concurrent)
    x.run()
    assert pending(x.s) == [(a + 30, a + 32), (a + 37, a + 40)]
    assert not x.s.rows("SELECT * FROM clips WHERE recovered>0")


def test_reopen_volatile_and_recover_committed(setup):
    x = setup
    a = x.now - 500
    x.live(a, 30)
    x.live(a + 34, 30)
    x.cfg.storage_mode = "cloud"
    x.s.save(CID, x.cfg)
    x.s.settings.routes[CID] = "drive"
    x.s.set("cloud:drive", b"mock")
    x.catalog.append(clip(a, a + 100))
    x.run()
    assert not pending(x.s) and x.s.pool.held
    reboot = Store(x.s.home)
    try:
        reboot.pool.recover()
        assert pending(reboot) == [(a + 30, a + 34)]
        reboot.set("sdwriting:" + CID, json.dumps([a + 30, 4, 4]))
        out = reboot.file(key_for(CID, a + 30) + ".mp4")
        out.write_bytes(b"verified")
        vault.thumbnail(out).write_bytes(b"thumbnail")
        recover_sd(reboot)
        assert not pending(reboot)
        assert reboot.rows("SELECT recovered FROM clips WHERE start=?", (a + 30,)) == [
            {"recovered": 4}
        ]
    finally:
        reboot.db.close()


def test_reject_short_video_and_retry_after_index_updates(setup, monkeypatch):
    x = setup
    a = x.now - 600
    x.live(a, 30)
    x.live(a + 36, 30)
    x.catalog.append(clip(a, a + 90))
    fetch = TapoCloud.download_recording

    def short(self, base, device, start, end, out, progress):
        return fetch(self, base, device, start, end - 1, out, progress)

    with monkeypatch.context() as m:
        m.setattr(TapoCloud, "download_recording", short)
        x.run()
    assert pending(x.s) == [(a + 30, a + 36)]
    assert not x.s.rows("SELECT * FROM clips WHERE recovered>0")
    assert not x.s.file(key_for(CID, a + 30) + ".mp4").exists()
    x.run()
    assert len(x.requests) == 1
    x.s.run("UPDATE sd_gaps SET retry=0")
    x.run()
    assert x.requests[-1] == (a + 30, a + 36)
    assert not pending(x.s)


def test_no_card_footage_and_expired_outage(setup):
    x = setup
    a = x.now - 300
    x.live(a, 30)
    x.live(a + 60, 30)
    x.catalog.append(clip(a - 60, a - 30))
    x.run()
    x.run()
    assert len(x.days) == 1 and not x.requests
    assert pending(x.s) == [(a + 30, a + 60)]
    x.s.run("UPDATE sd_gaps SET start=1,end=10,retry=0")
    x.run()
    assert not x.requests and not pending(x.s)


def test_recovery_does_not_evict_newer_video_or_pending_uploads(setup, monkeypatch):
    x = setup
    a = x.now - 600
    x.live(a, 30)
    x.live(a + 36, 30)
    x.catalog.append(clip(a, a + 60))
    x.s.settings.routes[CID] = "drive"
    monkeypatch.setattr(
        x.s, "free_space", lambda: int(x.s.settings.reserve * 10**9) + 20_000_000
    )
    x.run()
    assert pending(x.s) == [(a + 30, a + 36)]
    rows = x.s.rows("SELECT * FROM clips")
    assert len(rows) == 2 and all(
        r["local"] and x.s.file(r["path"]).exists() for r in rows
    )
    assert not x.s.rows("SELECT * FROM clips WHERE recovered>0")
