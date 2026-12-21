import datetime as dt
import io
import threading
import time

import av
import httpx
import pytest
from fastapi.testclient import TestClient

from taposync import vault
from taposync.api import build
from taposync.buffer import MB, Scratch
from taposync.cloud import Remote
from taposync.engine import Engine
from taposync.media import ffmpeg, finish, publish, remux, segment
from taposync.relay import Clip, Trial, verify
from taposync.store import GB, Store, key_for


class Bucket:
    fs = "test"

    def __init__(self, provider):
        self.provider = provider
        self.free = 10 * GB
        self.objects = {}
        self.reads = []
        self.removed = []
        self.offline = False

    def call(self, *args, **kw):
        return {"free": self.free}

    def upload(self, root, row, path):
        return self.upload_buffer((root / row["path"]).read_bytes(), row, path)

    def upload_buffer(self, data, row, path):
        if self.offline:
            raise TimeoutError()
        self.objects[path] = data
        return "owned"

    def download(self, row, start, end):
        assert row["identity"] == "owned"
        self.reads.append(row["remote"])
        if self.offline:
            raise TimeoutError()
        yield self.objects[row["remote"]][start : None if end is None else end + 1]

    def remove(self, row):
        self.removed.append(row["start"])

    def close(self):
        pass


@pytest.fixture
def system(tmp_path, monkeypatch):
    monkeypatch.setattr("win32api.GetSystemPowerStatus", lambda: {"ACLineStatus": 1})
    monkeypatch.setattr(
        "win32api.GlobalMemoryStatusEx",
        lambda: {"TotalPhys": 8192 * MB, "AvailPhys": 3900 * MB},
    )
    s = Store(tmp_path)
    e = Engine(s)
    cfg = s.settings
    cfg.routes = {"camera-1": "drive", "camera-2": "mega"}
    s.set("settings", cfg.model_dump_json())
    for cid, c in s.cameras().items():
        c.storage_mode = "cloud"
        c.mode = "continuous"
        s.save(cid, c)
    for p, w in e.clouds.items():
        s.set("cloud:" + p, b"mock")
        w.backend = Bucket(p)
    yield e
    s.db.close()


def client(e):
    app = build(e)
    c = TestClient(
        app,
        base_url="http://127.0.0.1",
        client=("127.0.0.1", 1234),
        headers={"x-taposync": "1"},
    )
    assert c.post(
        "/api/setup",
        json={
            "ticket": app.state.security.setup,
            "email": "test@example.test",
            "password": "test only long passphrase",
        },
    ).is_success
    return c


def insert(s, age=90, cam="camera-1", data=b"payload"):
    start = int(time.time()) - age
    rel = key_for(cam, start) + ".mp4"
    out = s.file(rel)
    out.parent.mkdir(exist_ok=True, parents=True)
    publish(s, cam, s.cameras()[cam], rel, out, start, 20, False, True, data)
    return s.rows("select * from clips where path=?", (rel,))[0]


def test_memory_bounds_and_recovery(system, monkeypatch):
    s = system.s
    assert s.pool.snapshot()["min"] == 128
    monkeypatch.setattr(
        "win32api.GlobalMemoryStatusEx",
        lambda: {"TotalPhys": 8192 * MB, "AvailPhys": 4000 * MB},
    )
    assert s.pool.limits()["max"] == 1024
    s.save("third", s.cameras()["camera-2"])
    assert s.pool.limits()["max"] == 1280
    assert s.pool.limits()["min"] == 192
    r = insert(s, cam="camera-2")
    s.run("INSERT INTO sd_saved VALUES(?,?)", ("camera-2", r["start"]))
    assert r["buffered"] and not r["local"]
    reboot = Store(s.home)
    try:
        reboot.pool.recover()
        assert not reboot.rows("select * from sd_saved")
        assert not reboot.rows("select * from clips")
    finally:
        reboot.db.close()


def test_fallback_and_verified_release(system):
    s = system.s
    w = system.clouds["drive"]
    r = insert(s)
    assert s.pool.used == 7 and not s.file(r["path"]).exists()
    w.backend.offline = True
    with pytest.raises(TimeoutError):
        w.tick()
    assert s.pool.used == 0
    assert s.file(r["path"]).read_bytes() == b"payload"
    assert s.rows("select local,buffered,fallback from clips") == [
        dict(local=1, buffered=0, fallback=1)
    ]
    w.backend.offline = False
    s.run("update copies set retry=0")
    w.tick()
    assert not s.file(r["path"]).exists()
    assert s.rows("select local,buffered,fallback from clips") == [
        dict(local=0, buffered=0, fallback=0)
    ]
    assert s.rows("select state from copies")[0]["state"] == "ok"


@pytest.mark.parametrize("encrypted", [False, True])
def test_sd_memory_playback(system, encrypted):
    s = system.s
    cid = "camera-2"
    cfg = s.cameras()[cid]
    if encrypted:
        vault.media_key(s, create=True)
        s.set("encrypt", 1)
    t = Trial(s.home)
    start = int(time.time()) - 45
    t.clips = [Clip(start, start + 6, dt.datetime.fromtimestamp(start))]
    t.base = "test"
    t.pool = s.pool

    class Transport:
        def download_recording(self, base, device, start, end, out, progress):
            assert isinstance(out, Scratch)
            data = ffmpeg(
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=320x180:rate=15",
                "-f",
                "lavfi",
                "-i",
                "sine=sample_rate=8000",
                "-t",
                6,
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-c:a",
                "aac",
                "-f",
                "mpegts",
                "pipe:1",
            )
            return out.write(data)

    t.transport = Transport()
    result = t.download(0, lambda *a: None)
    assert result["ok"] and isinstance(result["path"], Scratch)
    finish(s, cid, result["path"], start, cfg, event=True)
    c = client(system)
    r = c.get("/api/clips").json()[0]
    assert r["buffered"] and not r["local"]
    assert not s.file(r["path"]).exists()
    media = "/api/media/1/video"
    original = c.get(media).content
    with av.open(io.BytesIO(original)) as mp4:
        assert len(list(mp4.decode(video=0))) == 90
    system.clouds["mega"].tick()
    assert s.pool.used == 0 and not s.pool.held
    assert not s.file(r["path"]).exists()
    s.settings.routes[cid] = "drive"
    r = c.get("/api/clips").json()[0]
    assert r["providers"] == "mega" and not r["local"] and not r["buffered"]
    assert c.get("/api/media/1/thumb").content.startswith(b"\xff\xd8")
    assert c.get(media).content == original
    part = c.get(media, headers={"Range": "bytes=12-38"})
    assert part.status_code == 206 and part.content == original[12:39]
    assert c.get(media + "?download=true").content == original
    assert c.get(media + "?compatible=true").content[4:8] == b"ftyp"


@pytest.mark.parametrize("mode", ["ram", "cloud"])
def test_live_pipeline(system, mode):
    s = system.s
    cid = "camera-1"
    cfg = s.cameras()[cid]
    cfg.storage_mode = mode
    s.save(cid, cfg)
    source = s.home / "source.mkv"
    ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=320x180:rate=15",
        "-f",
        "lavfi",
        "-i",
        "sine=sample_rate=8000",
        "-t",
        4,
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-c:a",
        "pcm_alaw",
        source,
    )
    with av.open(str(source)) as m:
        segment(s, cid, cfg, m, threading.Event(), lambda *a, **kw: None)
    assert s.pool.used and not list(s.root().rglob("*.ready"))
    system.finalize_ram()
    w = system.clouds["drive"]
    w.tick()
    assert s.pool.used == 0
    row = s.rows("select * from clips")[0]
    assert bool(row["local"]) == (mode == "ram")
    assert s.file(row["path"]).exists() == (mode == "ram")
    c = client(system)
    with av.open(io.BytesIO(c.get("/api/media/1/video").content)) as m:
        assert m.streams.audio[0].codec_context.name == "aac"
        assert len(list(m.decode(video=0))) == 60
    assert bool(w.backend.reads) == (mode == "cloud")
    if mode == "ram":
        s.file(row["path"]).unlink()
        assert c.get("/api/media/1/video").is_success
        assert w.backend.reads


def test_oldest_first_and_pin(system):
    s = system.s
    w = system.clouds["drive"]
    s.settings.provider = "drive"
    s.settings.purge = True
    for age in (900, 800, 700):
        insert(s, age)
        w.tick()
    s.run("update clips set pin=1 where id=1")
    insert(s, 50)
    w.free = 2 * GB
    w.tick()
    assert w.backend.removed == [
        s.rows("select start from clips where id=2")[0]["start"]
    ]
    w.tick()
    assert len(w.backend.removed) == 1
    assert s.rows("select state from copies where clip=4") == [{"state": "ok"}]


def test_shutdown_spills_and_quota(system):
    s = system.s
    w = system.clouds["drive"]
    w.backend.free = 0
    r = insert(s)
    w.tick()
    assert w.state["status"] == "Quota reached"
    assert not s.pool.used and s.file(r["path"]).is_file()
    r = insert(s, 20)
    assert r["local"] and r["fallback"]
    other = insert(s, 35, cam="camera-2")
    assert other["buffered"]
    system.stop()
    assert not s.pool.used and s.file(r["path"]).is_file()
    assert s.file(other["path"]).is_file()


def test_buffer_spill_and_low_memory(system, monkeypatch):
    s = system.s
    s.pool.limit = 64
    data = Scratch(s.pool, s.home / "test.nut")
    data.write(b"first")
    data.write(bytes(70))
    assert data.disk and not s.pool.used
    data.close()
    assert data.path.read_bytes() == b"first" + bytes(70)
    r = insert(s)
    assert r["buffered"]
    monkeypatch.setattr(
        "win32api.GlobalMemoryStatusEx",
        lambda: {"TotalPhys": 8192 * MB, "AvailPhys": 320 * MB},
    )
    s.pool.maintain()
    assert s.pool.low and not s.pool.used
    assert s.file(r["path"]).is_file()


def test_unverified_and_pinned_copy(system, monkeypatch):
    s = system.s
    w = system.clouds["drive"]
    r = insert(s)
    with monkeypatch.context() as m:
        m.setattr(w.backend, "upload_buffer", lambda *args: "")
        with pytest.raises(ValueError):
            w.tick()
    assert s.file(r["path"]).read_bytes() == b"payload"
    s.run("update clips set pin=1")
    s.run("update copies set retry=0")
    w.tick()
    assert s.file(r["path"]).is_file()
    assert s.rows("select state from copies")[0]["state"] == "ok"


def test_cloud_first_preserves_excluded_footage(system):
    s = system.s
    cfg = s.cameras()["camera-1"]
    cfg.mode = "motion"
    s.save("camera-1", cfg)
    start = int(time.time()) - 20
    rel = key_for("camera-1", start) + ".mp4"
    out = s.file(rel)
    out.parent.mkdir(parents=True)
    publish(s, "camera-1", cfg, rel, out, start, 10, False, False, b"local")
    system.clouds["drive"].tick()
    assert out.read_bytes() == b"local" and not s.pool.used
    assert not s.rows("select * from copies")


def test_low_battery(system, monkeypatch):
    s = system.s
    r = insert(s)
    assert r["buffered"]
    monkeypatch.setattr(
        "win32api.GetSystemPowerStatus",
        lambda: {"ACLineStatus": 0, "BatteryLifePercent": 9},
    )
    s.pool.maintain()
    assert s.pool.snapshot()["battery"] and not s.pool.used
    assert s.file(r["path"]).read_bytes() == b"payload"
    assert not insert(s, 30)["buffered"]


def test_private_sd_audio_and_reordered_video_frames(system):
    s = system.s
    raw = Scratch(s.pool, s.home / "stream.ts")
    dest = Scratch(s.pool, s.home / "movie.mp4")
    raw.write(
        ffmpeg(
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=128x96:rate=10",
            "-t",
            "16",
            "-c:v",
            "libx264",
            "-g",
            "20",
            "-f",
            "mpegts",
            "pipe:1",
        )
    )
    remux(raw, dest, True, seconds=16, private=(bytes([255]) * 16 * 8000, 8000))
    result = verify(dest)
    assert result["frames"] == 160 and abs(result["audio"] - 16) < 0.1
    dest.close()
    raw.close()
    assert not s.pool.used


def test_rclone_buffer_and_private_read(monkeypatch):
    remote = Remote("memory")
    try:
        assert "--drive-use-trash=false" in remote.process.args
        assert "--mega-hard-delete" in remote.process.args
        remote.call("list", fs=remote.fs, remote="")
        data = b"stream" * 900000
        remote.upload_buffer(data, {"size": len(data)}, "test/clip.mp4")
        assert remote.call("list", fs=":memory:taposync", remote="")["list"] == []
        url = str(remote.client.base_url) + "[bucket:]/test/clip.mp4"
        assert httpx.get(url, trust_env=False).status_code == 401
        # The memory provider lacks stable IDs. Simulate a real provider's stat.
        monkeypatch.setattr(
            remote, "stat", lambda _: {"ID": "owned", "Size": len(data)}
        )
        row = dict(remote="test/clip.mp4", size=len(data), identity="owned")
        assert b"".join(remote.download(row, 3, 18)) == data[3:19]
        assert b"".join(remote.download(row)) == data
        row["identity"] = "different"
        with pytest.raises(ValueError):
            next(remote.download(row))
    finally:
        remote.close()
