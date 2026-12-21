import json
import os
import secrets
import subprocess
import time
from types import SimpleNamespace

import pytest
from cryptography.exceptions import InvalidTag
from fastapi.testclient import TestClient

from taposync.api import build
from taposync.cloud import Cloud, Remote
from taposync.engine import Engine
from taposync.media import ffmpeg
from taposync.preview import Viewer
from taposync.security import private
from taposync.store import Store, reveal
from tools.Recover import restore

LOGIN = {"email": "owner@example.test", "password": "a testing passphrase only"}
CONFIRM = {"confirmPassword": LOGIN["password"]}
NEW = "a different testing passphrase"


def client(app, ip="127.0.0.1"):
    url = "http://127.0.0.1:8765" if ip == "127.0.0.1" else "https://192.168.0.12:8443"
    return TestClient(app, base_url=url, client=(ip, 1111), headers={"x-taposync": "1"})


def enroll(c):
    result = c.post("/api/setup", json=dict(LOGIN, ticket=c.app.state.security.setup))
    assert result.status_code == 200, result.text


@pytest.fixture
def host(tmp_path):
    s = Store(tmp_path)
    app = build(Engine(s), "192.168.0.12")
    yield client(app), s
    s.db.close()


def test_setup_session_and_origin(host):
    c, s = host
    assert c.get("/api/access").json()["setup"]
    assert c.post("/api/setup", json=LOGIN).status_code == 403
    assert c.post("/api/login", json={"email": "a" * 32768}).status_code == 413
    for url in (
        "state",
        "clips",
        "recording-days",
        "security",
        "media/1/thumb",
        "media/1/video",
        "live/camera-1",
    ):
        assert c.get("/api/" + url).status_code == 401
    assert (
        c.post(
            "/api/setup", headers={"Origin": "https://outside.invalid"}, json=LOGIN
        ).status_code
        == 403
    )
    assert (
        client(c.app, "192.168.0.4").post("/api/setup", json=LOGIN).status_code == 403
    )
    enroll(c)
    assert c.get("/api/live/camera-1").status_code == 409
    assert c.get("/api/live/camera-2").status_code == 404
    assert c.post("/api/setup", json=LOGIN).status_code == 409
    assert LOGIN["password"] not in s.get("owner")
    assert "$argon2id$" in s.get("owner")
    assert not s.get("setup_ticket")
    assert c.get("/api/state").status_code == 200
    assert c.post("/api/settings", json=s.settings.model_dump()).status_code == 401
    assert c.post("/api/logout", json={}).is_success
    assert c.get("/api/state").status_code == 401
    assert c.post("/api/login", json={"password": LOGIN["password"]}).status_code == 401
    assert c.post("/api/login", json=LOGIN).is_success
    assert c.post(
        "/api/security/password", json={**CONFIRM, "password": NEW}
    ).is_success
    assert c.get("/api/state").status_code == 401
    assert c.post("/api/login", json=LOGIN).status_code == 401
    assert c.post("/api/login", json={**LOGIN, "password": NEW}).is_success


def test_live_session_revocation(tmp_path):
    s = Store(tmp_path)
    try:
        engine = Engine(s)
        c = client(build(engine))
        enroll(c)
        cam = s.cameras()["camera-1"]
        cam.enabled = True
        s.save("camera-1", cam)
        viewer = Viewer()

        def subscribe():
            viewer.write(b"sample")
            # Revoke after admission. The live response must terminate on its own.
            c.app.state.security.sessions.clear()
            return viewer

        engine.previews["camera-1"] = SimpleNamespace(subscribe=subscribe)
        start = time.monotonic()
        response = c.get("/api/live/camera-1")
        assert response.content == b"sample" and viewer.done.is_set()
        assert time.monotonic() - start < 5
        assert response.headers["cache-control"] == "no-store"
        assert c.get("/api/live/camera-1").status_code == 401
    finally:
        s.db.close()


def test_storage_by_camera(host):
    c, s = host
    enroll(c)
    camera = c.get("/api/state").json()["cameras"][1]
    original = s.cameras()["camera-2"].worker_config()
    url = "/api/cameras/camera-2"
    assert c.post(url, json={**camera, **CONFIRM, "color": "red"}).status_code == 422
    assert c.post(url, json={**camera, **CONFIRM, "color": "#ae723F"}).is_success
    assert s.cameras()["camera-2"].color == "#ae723F"
    assert s.cameras()["camera-2"].worker_config() == original
    for clip, cam, size, local in [(1, 1, 300, 1), (2, 2, 100, 1), (3, 2, 50, 0)]:
        s.run(
            "INSERT INTO clips(id,cam,size,local) VALUES(?,?,?,?)",
            (clip, f"camera-{cam}", size, local),
        )
    for row in [
        (1, "mega", 310, "ok"),
        (1, "drive", 300, "expired"),
        (2, "drive", 105, "ok"),
        (2, "mega", 100, "retry"),
        (3, "drive", 55, "ok"),
        (3, "mega", 60, "ok"),
    ]:
        s.run("INSERT INTO copies(clip,provider,size,state) VALUES(?,?,?,?)", row)
    data = c.get("/api/state").json()
    assert data["used"] == 400
    assert [cam["size"] for cam in data["cameras"]] == [300, 100]
    assert data["cameras"][1]["color"] == "#ae723F"
    drive, mega = data["clouds"]["drive"], data["clouds"]["mega"]
    assert drive["limit"] == 15 and mega["limit"] == 20
    assert drive["used"] == 160 and drive["byCamera"] == {"camera-2": 160}
    assert mega["used"] == 370
    assert mega["byCamera"] == {"camera-1": 310, "camera-2": 60}


def test_personal_drive_signin_and_restart(host, monkeypatch):
    c, s = host
    enroll(c)
    client_id = "123456789-test.apps.googleusercontent.com"
    secret = secrets.token_urlsafe(32)
    refresh = secrets.token_urlsafe(32)
    payload = {
        "provider": "drive",
        "driveClient": {
            "client_id": client_id,
            "client_secret": secret,
            "token_url": "ignored",
        },
    }
    commands = []
    remotes = []

    def authorize(cmd, **kwargs):
        commands.append(cmd)
        assert cmd[1:5] == ["authorize", "drive", "--drive-scope", "drive.file"]
        assert secret not in str(cmd)
        assert kwargs["env"]["RCLONE_DRIVE_CLIENT_ID"] == client_id
        assert kwargs["env"]["RCLONE_DRIVE_CLIENT_SECRET"] == secret
        return SimpleNamespace(stdout=json.dumps({"refresh_token": refresh}).encode())

    def start(cmd, **kwargs):
        assert secret not in str(cmd) and refresh not in str(cmd)
        env = kwargs["env"]
        assert env["RCLONE_CONFIG_BUCKET_CLIENT_ID"] == client_id
        assert env["RCLONE_CONFIG_BUCKET_CLIENT_SECRET"] == secret
        assert env["RCLONE_CONFIG_BUCKET_SCOPE"] == "drive.file"
        assert json.loads(env["RCLONE_CONFIG_BUCKET_TOKEN"])["refresh_token"] == refresh
        assert "RCLONE_CONFIG_BUCKET_TOKEN_URL" not in env
        remotes.append(cmd)
        return SimpleNamespace(poll=lambda: 0, wait=lambda **kw: 0)

    monkeypatch.setattr(subprocess, "run", authorize)
    monkeypatch.setattr(subprocess, "Popen", start)
    monkeypatch.setattr(Remote, "call", lambda *a, **kw: {"free": 10**10})
    assert c.post("/api/link", json=payload).status_code == 401
    assert not commands
    result = c.post("/api/link", json={**payload, **CONFIRM})
    assert result.is_success
    blob = s.get("cloud:drive")
    assert secret.encode() not in blob and refresh.encode() not in blob
    assert json.loads(reveal(blob))["client_id"] == client_id
    for text in (
        result.text,
        c.get("/api/state").text,
        str(s.rows("SELECT * FROM audit")),
    ):
        assert secret not in text and refresh not in text and client_id not in text
    assert c.post(
        "/api/settings",
        json={**s.settings.model_dump(), "provider": "drive", **CONFIRM},
    ).is_success
    reboot = Store(s.home)
    worker = Cloud(reboot)
    try:
        worker.tick()
        assert worker.state["status"] == "Connected"
        assert len(commands) == 1 and len(remotes) == 2
    finally:
        worker.close()
        reboot.db.close()


def test_bad_drive_client_does_not_launch_browser(host, monkeypatch):
    c, s = host
    enroll(c)
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **kw: pytest.fail("Unexpected authorization")
    )
    for wrong in [
        {},
        {"client_id": "web.invalid", "client_secret": "dummy"},
        {
            "client_id": "demo.apps.googleusercontent.com",
            "client_secret": "a\nb",
        },
    ]:
        res = c.post(
            "/api/link", json={**CONFIRM, "provider": "drive", "driveClient": wrong}
        )
        assert res.status_code == 400 and "Desktop" in res.text
    assert not s.get("cloud:drive")


def test_legacy_drive_client_still_supported(monkeypatch):
    from taposync.api import CloudInput, credentials

    def shared(cmd, **kwargs):
        assert "RCLONE_DRIVE_CLIENT_ID" not in kwargs["env"]
        assert "RCLONE_DRIVE_CLIENT_SECRET" not in kwargs["env"]
        return SimpleNamespace(
            stdout=json.dumps({"refresh_token": secrets.token_urlsafe()}).encode()
        )

    monkeypatch.setattr(subprocess, "run", shared)
    assert set(credentials(CloudInput(provider="drive"))) == {"scope", "token"}


def test_timeout_no_refresh_from_polling(host):
    c, _ = host
    enroll(c)
    assert c.post("/api/security/idle", json={**CONFIRM, "minutes": 1}).is_success
    session = next(iter(c.app.state.security.sessions.values()))
    session["last"] -= 58
    before = session["last"]
    assert c.get("/api/state").is_success
    assert session["last"] == before
    session["last"] -= 3
    assert c.get("/api/security").status_code == 401
    assert c.post("/api/activity", json={}).status_code == 401


def test_lockout_survives_relaunch(host):
    c, s = host
    enroll(c)
    for _ in range(5):
        assert (
            c.post("/api/login", json={**LOGIN, "password": "wrong"}).status_code == 401
        )
    other = client(build(Engine(s)))
    assert other.post("/api/login", json=LOGIN).status_code == 429
    assert len(s.rows("select * from audit where action='Failed authentication'")) == 5


def test_selected_browser_and_ip(host):
    c, s = host
    enroll(c)
    assert not any(
        private(ip) for ip in ("0.0.0.0", "127.0.0.1", "169.254.1.1", "8.8.8.8")
    )
    assert client(c.app, "203.0.113.15").get("/api/access").status_code == 403
    remote = client(c.app, "192.168.0.5")
    assert remote.post("/api/login", json=LOGIN).json()["pending"]
    assert remote.get("/api/state").status_code == 401
    row = s.rows("select * from browsers where status='pending'")[0]
    action = {**CONFIRM, "device": row["id"]}
    assert c.post("/api/security/approve", json=action).is_success
    assert remote.post("/api/login", json=LOGIN).json()["ok"]
    assert remote.get("/api/remote").status_code == 403
    assert remote.post("/api/remote/enable", json=CONFIRM).status_code == 403
    assert remote.post("/api/remote/login", json={}).status_code == 403
    assert c.post("/api/security/select", json=action).is_success
    change = {**CONFIRM, "password": NEW}
    assert c.post("/api/security/password", json=change).status_code == 403
    wrong = client(c.app, "192.168.0.6")
    wrong.cookies.update(remote.cookies)
    assert wrong.post("/api/security/password", json=change).status_code == 401
    assert remote.post("/api/security/password", json=change).is_success
    assert c.get("/api/state").status_code == 401
    for browser in [remote, c]:
        assert browser.post("/api/login", json={**LOGIN, "password": NEW}).json()["ok"]
    assert c.post(
        "/api/security/revoke", json={**action, "confirmPassword": NEW}
    ).is_success
    assert remote.get("/api/state").status_code == 401
    assert remote.post("/api/login", json={**LOGIN, "password": NEW}).json()["revoked"]
    assert c.get("/api/security").json()["canChange"]


def test_unattended_encrypted_capture(tmp_path):
    home = tmp_path / "host"
    folder = tmp_path / "camera"
    folder.mkdir()
    s = Store(home)
    c = client(build(Engine(s)))
    enroll(c)
    cfg = s.cameras()["camera-2"]
    cfg.source = "folder"
    cfg.folder = str(folder)
    cfg.enabled = True
    cfg.schedule = [20000] * 24
    s.save("camera-2", cfg)
    assert c.post(
        "/api/security/encryption", json={**CONFIRM, "enabled": True}
    ).is_success
    kit = c.post("/api/security/export", json=CONFIRM).json()["kit"]
    s.db.close()

    # Simulate a cold start with a newly arrived event and no browser.
    t = time.time() - 50
    clip = folder / time.strftime("%Y-%m-%d_%H-%M-%S.mp4", time.localtime(t))
    ffmpeg(
        "-f", "lavfi", "-i", "testsrc2=size=320x240", "-t", "2", "-c:v", "libx264", clip
    )
    os.utime(clip, (t, t))
    s = Store(home)
    e = Engine(s)
    c = client(build(e))
    e.start()
    try:
        until = time.monotonic() + 12
        while time.monotonic() < until and not s.rows("select id from clips"):
            time.sleep(0.15)
        row = s.rows("select * from clips")[0]
        assert c.get("/api/media/1/video").status_code == 401
        assert not list(s.root().rglob("*.mp4")) and not list(s.root().rglob("*.jpg"))
        assert row["path"].endswith(".mp4.enc")
        encrypted = s.file(row["path"]).read_bytes()
        assert c.post("/api/login", json=LOGIN).is_success
        data = c.get("/api/media/1/video").content
        assert data[4:8] == b"ftyp"
        assert c.get("/api/media/1/thumb").content[:2] == b"\xff\xd8"
        assert (
            c.get("/api/media/1/video", headers={"Range": "bytes=7-25"}).content
            == data[7:26]
        )
        assert c.get("/api/media/1/video?download=true").content == data
        assert restore(kit, LOGIN["password"], encrypted) == data
        with pytest.raises(InvalidTag):
            restore(kit, NEW, encrypted)
        assert {"Download", "Playback"} <= {
            x["action"] for x in c.get("/api/security").json()["audit"]
        }
        assert c.post(
            "/api/security/password", json={**CONFIRM, "password": NEW}
        ).is_success
        assert c.post("/api/login", json={**LOGIN, "password": NEW}).is_success
        assert c.get("/api/media/1/video").content == data
        s.file(row["path"]).write_bytes(encrypted[:-1])
        assert c.get("/api/media/1/video").status_code == 409
    finally:
        e.stop()
        s.db.close()
