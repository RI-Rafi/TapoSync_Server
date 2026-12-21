import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from taposync.api import build
from taposync.cloud import Cloud, Remote
from taposync.engine import Engine
from taposync.media import ffmpeg, inbox, paced_copy
from taposync.store import DAY, GB, Store, key_for


@pytest.fixture
def s(tmp_path):
    db = Store(tmp_path)
    yield db
    db.db.close()


def add(s, age, motion=0, pin=0, size=1234):
    start = int(time.time()) - age
    rel = key_for("camera-1", start) + ".mp4"
    path = s.file(rel)
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_bytes(b"test")
    return s.run(
        "INSERT INTO clips(cam,start,seconds,path,size,motion,pin) VALUES('camera-1',?,30,?,?,?,?)",
        (start, rel, size, motion, pin),
    )


def test_drive_guard(s):
    root = s.root()
    s.file(".taposync").write_text("another volume")
    with pytest.raises(OSError):
        s.cleanup()
    with pytest.raises(ValueError):
        s.claim(root)


def test_local_cleanup(s):
    add(s, DAY * 4)
    add(s, DAY * 4 + 100, pin=1)
    add(s, DAY * 2, size=26 * GB)
    add(s, DAY, size=27 * GB)
    other = s.file("other.mp4")
    other.write_bytes(b"not managed")
    assert s.cleanup()
    assert [r["local"] for r in s.rows("SELECT local FROM clips ORDER BY id")] == [
        0,
        1,
        0,
        1,
    ]
    assert other.exists()


LOGIN = {"email": "owner@example.test", "password": "local-test-passphrase"}


def initialize(client):
    res = client.post(
        "/api/setup",
        headers={"x-taposync": "1"},
        json={**LOGIN, "ticket": client.app.state.security.setup},
    )
    assert res.status_code == 200, res.text


def test_api(s):
    eng = Engine(s)
    client = TestClient(
        build(eng, "192.168.0.9"),
        base_url="http://127.0.0.1",
        client=("127.0.0.1", 4567),
    )
    initialize(client)
    state = client.get("/api/state").json()
    c = state["cameras"][0]
    assert c["mode"] == "hybrid" and not c["enabled"]
    c.update(
        host="192.168.0.5",
        user="user",
        password="test-private",
        enabled=True,
        confirmPassword=LOGIN["password"],
    )
    assert client.post("/api/cameras/camera-1", json=c).status_code == 403
    client.headers.update({"x-taposync": "1"})
    assert client.post("/api/cameras/camera-1", json=c).status_code == 200
    assert "test-private" not in client.get("/api/state").text
    assert s.credentials("camera-1") == ["user", "test-private"]
    assert b"test-private" not in s.rows("select auth from cameras")[0]["auth"]
    c["schedule"] = [-1] * 24
    assert client.post("/api/cameras/camera-1", json=c).status_code == 422
    remote = TestClient(
        client.app,
        base_url="https://192.168.0.9:8443",
        client=("192.168.0.4", 8000),
        headers={"x-taposync": "1"},
    )
    assert remote.get("/api/state").status_code == 401
    assert remote.post("/api/login", json=LOGIN).json()["pending"]
    item = next(
        d
        for d in client.get("/api/security").json()["devices"]
        if d["status"] == "pending"
    )
    assert (
        client.post(
            "/api/security/approve",
            json={"device": item["id"], "confirmPassword": LOGIN["password"]},
        ).status_code
        == 200
    )
    assert remote.post("/api/login", json=LOGIN).json()["ok"]
    assert remote.get("/api/state").status_code == 200
    assert (
        remote.post(
            "/api/security/password",
            json={
                "confirmPassword": LOGIN["password"],
                "password": "different master phrase",
            },
        ).status_code
        == 403
    )
    assert remote.post("/api/settings", json=state["settings"]).status_code == 403
    assert remote.get("/api/recording-days").status_code == 200
    assert remote.get("/api/recording-folders").status_code == 403
    assert (
        remote.post(
            "/api/save-recordings", json={"confirmPassword": LOGIN["password"]}
        ).status_code
        == 403
    )
    assert (
        remote.post(
            "/api/delete-local",
            json={"clips": [], "confirmPassword": LOGIN["password"]},
        ).status_code
        == 403
    )


def test_4_modes(s):
    cam = s.cameras()["camera-1"]
    for mode, expected in [
        ("hybrid", [True, False, True]),
        ("continuous", [True] * 3),
        ("motion", [False, False, True]),
        ("off", [False] * 3),
    ]:
        cam.mode = mode
        assert [
            cam.needs_cloud({"start": -a, "motion": m}, 0)
            for a, m in [(60, 0), (DAY, 0), (DAY, 1)]
        ] == expected
        assert not cam.needs_cloud({"start": -4 * DAY, "motion": 1}, 0)


class Stub:
    provider = "mega"
    fs = "test"

    def __init__(self):
        self.removed = []
        self.sent = []

    def call(self, *args, **kwargs):
        return {"free": 20 * GB}

    def upload(self, root, row, path):
        self.sent.append(row["id"])
        return "owned"

    def remove(self, row):
        self.removed.append(row["id"])


def test_cloud_outage_and_rotation(s):
    s.settings.provider = "mega"
    s.settings.purge = True
    c = Cloud(s)
    b = Stub()
    c.backend = b
    add(s, 60, motion=1, pin=1)
    add(s, 30)

    def fail(*args):
        raise TimeoutError()

    b.upload = fail
    with pytest.raises(TimeoutError):
        c.tick()
    assert s.rows("select state from copies")[0]["state"] == "retry"
    del b.upload
    s.run("UPDATE copies SET retry=0")
    c.tick()
    c.tick()
    assert b.sent == [2, 1]
    s.run("UPDATE clips SET start=start-?", (DAY,))
    c.next_scan = 0
    c.tick()
    assert b.removed == [2]
    assert s.rows("SELECT local FROM clips WHERE id=2")[0]["local"] == 1
    c.tick()
    assert b.sent == [2, 1]


def test_rclone_local(s):
    out = s.home / "cloud"
    out.mkdir()
    remote = Remote("local")
    try:
        remote.fs = str(out)
        add(s, 30, size=4)
        row = s.rows("SELECT * FROM clips")[0]
        remote.upload(s.root(), row, "test.mp4")
        assert (out / "test.mp4").read_bytes() == b"test"
        with pytest.raises(ValueError):
            remote.remove({"remote": "test.mp4", "identity": "changed", "size": 4})
        assert (out / "test.mp4").is_file()
    finally:
        remote.close()


def test_resumed_read(s):
    p = s.home / "file"
    p.write_bytes(b"abc" * 3000)
    dst = s.home / "part"
    dst.write_bytes(b"abc" * 500)
    stop = threading.Event()

    def callback(*a, **kw):
        stop.set()

    assert not paced_copy(p, dst, lambda: 0, stop, callback)
    assert dst.stat().st_size == 1500
    stop.clear()
    t = time.monotonic()
    assert paced_copy(p, dst, lambda: 200, stop, lambda *a, **kw: None)
    assert time.monotonic() - t >= 0.28
    assert dst.read_bytes() == p.read_bytes()


def test_camera_and_disk_recovery(s):
    start = int(time.time()) - 60
    path = s.file(key_for("camera-1", start) + ".nut")
    path.parent.mkdir(parents=True)
    ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=240x160:rate=15",
        "-t",
        "8",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-g",
        "15",
        path,
    )
    data = path.read_bytes()
    path.write_bytes(data[: len(data) * 3 // 4])
    engine = Engine(s)
    engine.recover()
    engine.finalize()
    assert s.rows("SELECT seconds FROM clips")[0]["seconds"] > 3
    assert not path.exists()


def test_import_replay(s):
    cid = "camera-2"
    cfg = s.cameras()[cid]
    src = s.home / "incoming"
    src.mkdir()
    cfg.source = "folder"
    cfg.folder = str(src)
    cfg.schedule = [20000] * 24
    s.save(cid, cfg)
    now = time.time() - 80
    p = src / (time.strftime("%Y-%m-%d_%H-%M-%S", time.localtime(now)) + ".mp4")
    ffmpeg(
        "-f", "lavfi", "-i", "color=red:size=320x200", "-t", "2", "-c:v", "libx264", p
    )
    import os

    os.utime(p, (now, now))
    for _ in range(2):
        inbox(s, cid, cfg, threading.Event(), lambda *a, **kw: None)
    assert len(s.rows("SELECT * FROM clips")) == 1
    assert s.rows("SELECT motion FROM clips")[0]["motion"] == 1
    assert p.exists()


def test_manual_mp4_and_range(s):
    client = TestClient(
        build(Engine(s)),
        base_url="http://127.0.0.1",
        client=("127.0.0.1", 4567),
        headers={"x-taposync": "1"},
    )
    initialize(client)
    t = int(time.time()) - 45
    p = s.home / "event.mp4"
    ffmpeg(
        "-f", "lavfi", "-i", "color=blue:size=320x200", "-t", "2", "-c:v", "libx264", p
    )
    url = "/api/import/camera-2?start=" + str(t)
    assert client.post(url, content=p.read_bytes()).status_code == 200
    assert client.post(url, content=p.read_bytes()).status_code == 409
    assert (
        client.get("/api/media/1/video", headers={"Range": "bytes=0-39"}).status_code
        == 206
    )
    assert client.get("/api/media/1/thumb").headers["content-type"] == "image/jpeg"
    assert (
        client.post(
            "/api/pin/1", json={"confirmPassword": LOGIN["password"]}
        ).status_code
        == 200
    )
    assert client.get("/api/clips?kind=pin").json()[0]["motion"] == 1


def test_lan_certificate(s):
    from cryptography import x509

    from run import certificate

    ip = "192.168.0.20"
    cert, key = certificate(s.home, ip)
    issued = Path(cert).read_bytes()
    obj = x509.load_pem_x509_certificate(issued)
    assert (
        str(
            obj.extensions.get_extension_for_class(
                x509.SubjectAlternativeName
            ).value.get_values_for_type(x509.IPAddress)[0]
        )
        == ip
    )
    assert Path(key).exists()
    certificate(s.home, ip)
    assert Path(cert).read_bytes() == issued
    with pytest.raises(ValueError):
        certificate(s.home, "8.8.8.8")


def test_offline_heartbeat_and_reboot(s):
    s.set("heartbeat", int(time.time()) - 200)
    e = Engine(s)
    e.start()
    try:
        limit = time.monotonic() + 4
        while time.monotonic() < limit and s.get("heartbeat") < time.time() - 50:
            time.sleep(0.1)
        assert s.get("heartbeat") >= time.time() - 50
        assert s.rows("SELECT id FROM events WHERE msg LIKE 'Recorder was offline%'")
    finally:
        e.stop()


def test_offline_cloud_reserve_and_pin(s):
    s.settings.provider = "mega"
    b = Stub()
    c = Cloud(s)
    c.backend = b
    c.refresh = int(time.time()) + 300
    c.free = GB
    add(s, 70, pin=1)
    c.tick()
    assert c.state["status"] == "Quota reached"
    assert b.removed == [] and b.sent == []
    c.free = 4 * GB
    c.tick()
    assert b.sent == [1]
    s.settings.purge = True
    c.free = GB
    c.tick()
    assert b.removed == []
