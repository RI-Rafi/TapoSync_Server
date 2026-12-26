"""Portable backups with disposable profiles and in-memory providers."""

import base64
import json
import os
import time

import pytest
from fastapi.testclient import TestClient

from taposync import portable, vault
from taposync.api import build
from taposync.backups import FOLDER, Preferences
from taposync.engine import Engine
from taposync.store import Store, key_for, protect, reveal


class Bucket:
    fs = "fake"
    offline = False
    corrupt = False

    def __init__(self):
        self.files = {}
        self.reads = 0

    def upload_buffer(self, data, row, path):
        if self.offline:
            raise TimeoutError()
        assert len(data) == row["size"] and path.startswith(FOLDER + "/")
        self.files[path] = data
        return "ok"

    def stat(self, path):
        if path in self.files:
            return {
                "Name": path.split("/")[-1],
                "ID": "ok",
                "Size": len(self.files[path]),
            }

    def call(self, op, **args):
        assert op == "list" and args["remote"] == FOLDER
        return {"list": [self.stat(k) for k in self.files]}

    def download(self, row, start=0, end=None):
        self.reads += 1
        yield b"broken" if self.corrupt else self.files[row["remote"]]

    def remove(self, row):
        assert row["identity"] == "ok" and row["remote"].startswith(FOLDER + "/")
        del self.files[row["remote"]]


@pytest.fixture
def engine(tmp_path):
    e = Engine(Store(tmp_path / "source"))
    for p, worker in e.clouds.items():
        worker.backend = Bucket()
        e.s.set("cloud:" + p, protect(b'{"token":"never-copy"}'))
    yield e
    e.s.db.close()


def dashboard(e, password):
    app = build(e)
    c = TestClient(
        app,
        base_url="http://127.0.0.1",
        client=("127.0.0.1", 1000),
        headers={"X-TapoSync": "1"},
    )
    assert c.post(
        "/api/setup",
        json={
            "email": "private@example.test",
            "password": password,
            "ticket": app.state.security.setup,
        },
    ).is_success

    def send(op, **data):
        return c.post(
            "/api/system-backup/" + op, json={"confirmPassword": password, **data}
        )

    return c, send


def configure(e):
    s = e.s
    s.set("backup-key", protect(os.urandom(32)))
    s.set(
        "backup-prefs",
        Preferences(enabled=True, destination="both", keep=3).model_dump_json(),
    )
    return e.backups


def test_schedule_rotation_and_failure(engine, monkeypatch):
    b = configure(engine)
    drive, mega = [w.backend for w in engine.clouds.values()]
    mega.offline = True
    start = int(time.time())
    now = start
    monkeypatch.setattr(time, "time", lambda: now)
    b.tick()
    assert len(drive.files) == 1 and not mega.files and b.state("mega")["error"]
    mega.offline = False
    now += 301
    b.tick()
    assert len(mega.files) == len(drive.files) == 1
    now += 6 * 3600
    b.tick()
    assert drive.reads == 1
    now += 86400
    b.tick()
    assert drive.reads == 2 and len(drive.files) == 1
    engine.s.set("idle", 30)
    b.tick()
    now += 59
    b.tick()
    assert len(drive.files) == 1
    now += 1
    b.tick()
    assert len(drive.files) == 2
    engine.s.run("INSERT INTO sd_saved VALUES('camera-1',?)", (now,))
    now += 21601
    b.tick()
    assert len(drive.files) == 3
    previous = dict(drive.files)
    drive.corrupt = True
    engine.s.set("backup-request", 1)
    b.tick()
    assert (
        previous.items() <= drive.files.items()
        and len(b.state("drive")["versions"]) == 3
    )
    assert b.state("drive")["error"] and not b.state("mega")["error"]
    drive.corrupt = False
    engine.s.set("backup-request", 1)
    b.tick()
    assert len(b.state("drive")["versions"]) == 3 and len(mega.files) == 3
    assert len(previous.keys() & drive.files.keys()) == 2


def test_encrypted_transfer_and_guards(tmp_path, engine):
    s = engine.s
    c, send = dashboard(engine, "original sign in password")
    assert c.get("/api/system-backup").json()["ready"] is False
    assert send("key", confirmPassword="bad password").status_code == 401
    key = send("key").json()["key"]
    assert key == send("key").json()["key"]
    cam = s.cameras()["camera-1"]
    cam.host = "192.168.1.15"
    cam.enabled = True
    cam.name = "Test camera"
    s.save("camera-1", cam, ["lens", "sample camera secret"])
    token = {
        "token": "demo-token",
        "terminal": "demo",
        "device": "sample",
        "model": "C210",
        "region": "https://test.tplinkcloud.com",
    }
    s.set("auto:camera-2", protect(json.dumps(token).encode()))
    s.set("sdfrom:camera-2", "20261201")
    cfg = s.settings.model_copy(deep=True)
    cfg.routes = {"camera-1": "drive", "camera-2": "mega"}
    cfg.purge = True
    s.set("settings", cfg.model_dump_json())
    s.set("idle", 30)
    s.set(
        "weekly",
        json.dumps(
            {
                "version": 2,
                "rules": {
                    "camera-1": {"enabled": True, "profile": "", "slots": "0" * 336}
                },
                "profiles": {},
            }
        ),
    )
    when = int(time.time()) - 300
    path = key_for("camera-1", when) + ".mp4"
    s.run(
        "INSERT INTO clips(id,cam,path,start,seconds,motion,size,pin,local) VALUES(7,'camera-1',?,?,30,1,4,1,0)",
        (path, when),
    )
    remote = "TapoSync/" + s.installation + "/" + path
    s.run(
        "INSERT INTO copies(clip,provider,remote,identity,size,state) VALUES(7,'drive',?,'ok',4,'ok')",
        (remote,),
    )
    s.run("INSERT INTO sd_saved VALUES('camera-2',?)", (when,))
    s.run("INSERT INTO copies(clip,provider,state) VALUES(7,'mega','retry')")
    assert send("settings", prefs={"destination": "both", "enabled": True}).is_success
    engine.backups.tick()
    assert not engine.backups.state("drive").get("error")
    blob = send("download").content
    assert b"sample camera secret" not in blob
    raw = portable.encode(portable.capture(s, True))
    for forbidden in (
        b"private@example.test",
        b"never-copy",
        b"original sign in",
        b"retry",
        b"phc",
        b"setup_ticket",
        b"backup-key",
    ):
        assert forbidden not in raw
    assert b"sample camera secret" in raw
    target = Engine(Store(tmp_path / "destination"))
    t = target.s
    try:
        new, post = dashboard(target, "brand new password")
        owner = t.get("owner")
        archive = t.settings.archive
        t.set("cloud:drive", protect(b'{"new":"account"}'))
        bucket = engine.clouds["drive"].backend
        target.clouds["drive"].backend = bucket

        def local(data):
            return base64.b64encode(data).decode()

        assert (
            post(
                "preview", file=local(blob), key=portable.printable(os.urandom(32))
            ).status_code
            == 400
        )
        assert (
            post(
                "preview", file=local(blob[:-1] + bytes([blob[-1] ^ 1])), key=key
            ).status_code
            == 400
        )
        assert post("preview", file=local(blob), key=key).is_success
        file = post("list", provider="drive").json()["files"][0]
        preview = post("preview", provider="drive", key=key, **file).json()
        assert "sample camera secret" not in json.dumps(preview)
        assert preview["copies"] == 1
        assert post("restore", key=key, ticket="bad", retired=True).status_code == 409
        result = post("restore", key=key, ticket=preview["ticket"], retired=True)
        assert result.json() == {"clips": 1, "local": 0, "copies": 1}
        assert t.settings.archive == archive and not t.settings.purge
        assert t.credentials("camera-1") == ["lens", "sample camera secret"]
        assert json.loads(reveal(t.get("auto:camera-2"))) == token
        assert t.get("owner") == owner and t.get("idle") == 30
        assert json.loads(reveal(t.get("cloud:drive"))) == {"new": "account"}
        assert not t.get("cloud:mega") and not t.get("tailscale")
        assert not t.weekly.live("camera-1", when)
        assert t.rows("SELECT * FROM sd_saved")[0]["start"] == when
        assert not t.rows("SELECT * FROM activity_daily")
        assert t.rows("SELECT pin FROM clips")[0]["pin"]
        assert len(t.rows("SELECT * FROM copies")) == 1
        assert new.get("/api/clips").json()[0]["providers"] == "drive"
        bucket.files[remote] = b"demo"
        row = t.rows("SELECT * FROM clips JOIN copies ON clips.id=copies.clip")[0]
        with target.clouds["drive"].playback(row) as blocks:
            assert b"".join(blocks) == b"demo"
        assert post("preview", file=local(blob), key=key).status_code == 409
        again = Store(t.home)
        assert again.cloud_namespace == s.installation and again.root() == t.root()
        again.db.close()
    finally:
        t.db.close()


def test_media_separate_and_no_catalogue(engine):
    s = engine.s
    original = vault.media_key(s, True)
    s.set("encrypt", 1)
    key = os.urandom(32)
    raw = portable.capture(s, False)
    assert original not in portable.encode(raw)
    snap = portable.open_snapshot(key, portable.seal(key, raw))
    assert snap.catalogue is None
    kit = vault.recovery_kit(s, "old export password")
    assert reveal(portable.media_secret(snap, kit, "old export password")) == original
    with pytest.raises(vault.InvalidTag):
        portable.media_secret(snap, kit, "wrong password")


def test_nonlocal_rejected(engine):
    app = build(engine, "192.168.1.1")
    c = TestClient(app, base_url="https://192.168.1.1", client=("192.168.1.99", 1234))
    assert c.get("/api/system-backup").status_code == 403
    assert c.post("/api/system-backup/key", json={}).status_code == 403


def test_restore_matches_local_only_with_consent_and_rolls_back(engine, tmp_path):
    s = engine.s
    start = int(time.time()) - 30
    rel = key_for("camera-1", start) + ".mp4"
    s.run(
        "INSERT INTO clips(cam,path,start,seconds,motion,size,pin,local) VALUES('camera-1',?,?,30,1,4,1,1)",
        (rel, start),
    )
    snapshot = portable.capture(s, True)
    key = os.urandom(32)
    snapshot["catalogue"]["copies"] = [
        (1, "drive", "TapoSync/System Backups/other.tsb", "id", 4)
    ]
    with pytest.raises(ValueError, match="Unmanaged"):
        portable.open_snapshot(key, portable.seal(key, snapshot))
    snapshot["catalogue"]["copies"] = []
    snap = portable.open_snapshot(key, portable.seal(key, snapshot))
    for match in (False, True):
        e = Engine(Store(tmp_path / str(match)))
        target = e.s
        try:
            file = target.file(rel)
            file.parent.mkdir(parents=True)
            file.write_bytes(b"test")
            before = target.get("settings")
            target.run(
                "CREATE TRIGGER fail_restore BEFORE INSERT ON cameras BEGIN SELECT RAISE(ABORT,'failed'); END"
            )
            with pytest.raises(portable.sqlite3.IntegrityError):
                portable.restore(e, snap, target.settings.archive, None, match)
            assert target.get("settings") == before and not target.get("restored-at")
            assert len(target.cameras()) == 2
            target.run("DROP TRIGGER fail_restore")
            result = portable.restore(e, snap, target.settings.archive, None, match)
            assert result["local"] == result["clips"] == int(match)
            assert file.read_bytes() == b"test"
        finally:
            target.db.close()


def test_automatic_restarts_without_dashboard(engine):
    b = configure(engine)
    b.tick()
    drive = engine.clouds["drive"].backend
    assert len(drive.files) == 1
    restarted = Store(engine.s.home)
    try:
        e = Engine(restarted)
        for p, cloud in e.clouds.items():
            cloud.backend = engine.clouds[p].backend
        e.backups.tick()
        assert len(drive.files) == 1
        e.s.set("backup-request", 1)
        e.backups.tick()
        assert len(drive.files) == 2
        assert not e.s.get("backup-request")
    finally:
        restarted.db.close()
