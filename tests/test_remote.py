"""Isolated account replies, real SD media processing and dashboard security."""

import io
import json
import secrets
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import av
import pytest
from fastapi.testclient import TestClient

from taposync.api import build
from taposync.engine import Engine
from taposync.media import ffmpeg
from taposync.store import MediaBusy, Store
from taposync.topo_client import TapoCloud, validate_region


@pytest.fixture
def dashboard(tmp_path, monkeypatch):
    s = Store(tmp_path)
    engine = Engine(s)
    app = build(engine)
    app.state.test_engine = engine
    c = TestClient(
        app,
        base_url="http://127.0.0.1:8765",
        client=("127.0.0.1", 1234),
        headers={"X-TapoSync": "1"},
    )
    master = secrets.token_urlsafe(32)
    login = {"email": "owner@example.invalid", "password": master}
    assert c.get("/api/remote").status_code == 401
    assert c.post(
        "/api/setup", json={**login, "ticket": app.state.security.setup}
    ).is_success
    assert c.get("/api/remote").json() == {"step": "off"}
    assert c.post("/api/remote/login", json={}).status_code == 409
    assert c.post("/api/remote/enable", json={}).status_code == 401
    assert (
        c.post("/api/remote/enable", json={"confirmPassword": master}).json()["step"]
        == "login"
    )
    start = int(time.time()) - 360
    day = datetime.fromtimestamp(start, timezone.utc).strftime("%Y%m%d")
    alias = secrets.token_hex(14)

    def fake_post(self, base, endpoint, data, *, token):
        if endpoint.endswith("login"):
            return {"result": {"MFAProcessId": alias, "supportedMFATypes": [2]}}
        if "getEmail" in endpoint:
            return {"result": {}}
        if "getDeviceList" in endpoint:
            assert token and self.token == alias
            return {
                "result": {"deviceList": [{"deviceModel": "C210", "deviceId": alias}]}
            }
        return {"result": {"token": alias}}

    def calls(self, base, device, requests, **kwargs):
        assert device["deviceId"] == alias
        replies = {
            "getTimezone": {"system": {"basic": {"timezone": "UTC+00:00"}}},
            "getSdCardStatus": {"harddisk_manage": {"status": "ok"}},
            "searchDateWithVideo": {
                "playback": {"search_results": [{"a": {"date": day}}]}
            },
            "getUserID": {"user_id": 7},
            "searchVideoOfDay": {
                "playback": {
                    "search_video_results": [
                        {"a": {"startTime": start, "endTime": start + 3}}
                    ]
                }
            },
        }
        return [{"result": replies[q["method"]]} for q in requests]

    monkeypatch.setattr(TapoCloud, "post", fake_post)
    monkeypatch.setattr(TapoCloud, "services_sync", calls)
    monkeypatch.setattr(
        TapoCloud,
        "download_recording",
        lambda *_a, **_kw: pytest.fail("Unexpected download"),
    )

    def post(action, **data):
        response = c.post("/api/remote/" + action, json=data)
        assert alias not in response.text
        return response

    assert (
        post("login", email="camera@example.invalid", password=alias).json()["step"]
        == "mfa"
    )
    assert post("verify", code="000000").json()["devices"][0]["model"] == "C210"
    assert post("dates", index=0).json()["dates"] == [day]
    batch = post("day", day=day).json()["batch"]
    info = {"batch": batch, "index": 0, "destination": "camera-2"}
    yield s, c, login, post, info
    assert alias not in json.dumps(s.rows("SELECT * FROM events"), default=str)
    assert alias not in json.dumps(s.rows("SELECT * FROM config"), default=str)
    s.db.close()


def test_session_isolation(dashboard):
    s, c, login, post, info = dashboard
    assert post("download", **{**info, "index": -1}).status_code == 400
    assert post("download", **{**info, "destination": "camera-1"}).status_code == 400
    assert post("download", **{**info, "batch": "stale"}).status_code == 400
    assert c.post("/api/logout", json={}).is_success
    assert c.get("/api/remote").status_code == 401
    assert c.post("/api/login", json=login).is_success
    assert c.get("/api/remote").json()["step"] == "off"
    assert post("download", **info).status_code == 409


def test_manual_download_respects_excluded_times(dashboard):
    s, c, login, post, info = dashboard
    assert c.post(
        "/api/schedules",
        json={
            "action": "apply",
            "camera": "camera-2",
            "source": "direct",
            "slots": "0" * 336,
            "enabled": True,
            "version": 0,
            "confirmPassword": login["password"],
        },
    ).is_success
    response = post("download", **info)
    assert response.status_code == 400 and "schedule" in response.text
    assert not s.rows("SELECT * FROM clips")


def test_interruption(dashboard, monkeypatch):
    s, c, login, post, info = dashboard

    def drop(*args, **kw):
        raise ConnectionError("private relay information")

    monkeypatch.setattr(TapoCloud, "download_recording", drop)
    response = post("download", **info)
    assert response.status_code == 400 and "private relay" not in response.text
    assert s.rows("SELECT * FROM clips") == []
    assert c.get("/api/remote").json()["progress"] is None
    assert post("disconnect").json() == {"step": "off"}


@pytest.mark.parametrize("encrypted", [True, False])
def test_remote_import(dashboard, monkeypatch, encrypted):
    s, c, login, post, info = dashboard
    if encrypted:
        assert c.post(
            "/api/security/encryption",
            json={"enabled": True, "confirmPassword": login["password"]},
        ).is_success

    def download(self, base, device, start, end, out, progress):
        progress(25, "Reading test stream")
        ffmpeg(
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x240:rate=15",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=8000",
            "-t",
            "3",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-c:a",
            "aac",
            "-f",
            "mpegts",
            out,
        )
        return Path(out).stat().st_size

    monkeypatch.setattr(TapoCloud, "download_recording", download)
    response = post("download", **info)
    assert response.is_success, response.text
    saved = response.json()["saved"]
    assert saved["audio"] and saved["seconds"] == 3
    row = s.rows("SELECT * FROM clips")[0]
    assert row["cam"] == "camera-2" and row["motion"] == 1
    assert row["path"].endswith(".enc") == encrypted
    assert c.get(f"/api/media/{saved['id']}/thumb").content.startswith(b"\xff\xd8")
    assert c.get(f"/api/media/{saved['id']}/video").content[4:8] == b"ftyp"
    assert post("download", **info).status_code == 400


def pair_live(dashboard):
    s, c, login, post, _ = dashboard
    assert c.get("/api/live/camera-2").status_code == 404
    selection = c.get("/api/remote").json()["selection"]
    assert post(
        "automatic/camera-2",
        enabled=True,
        camera=0,
        selection=selection,
        confirmPassword=login["password"],
    ).is_success
    return s, c


def live_ts():
    return ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=160x96:rate=15",
        "-f",
        "lavfi",
        "-i",
        "sine=sample_rate=16000",
        "-t",
        4,
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-g",
        15,
        "-c:a",
        "aac",
        "-f",
        "mpegts",
        "pipe:1",
    )


def test_live_relay(dashboard, monkeypatch):
    from taposync import remote_live

    s, c = pair_live(dashboard)
    camera = s.cameras()["camera-2"]
    camera.schedule = [0] * 24
    s.save("camera-2", camera)
    sent = []
    ts = live_ts()
    parts = [b'{"params":{"session_id":"preview"}}'] + [
        ts[i : i + 3937] for i in range(0, len(ts), 3937)
    ]
    body = io.BytesIO(
        b"HTTP/1.1 200 OK\r\n\r\n"
        + b"".join(
            b"----device-stream-boundary--\r\nContent-Type: "
            + (b"video/mp2t" if i else b"application/json")
            + f"\r\nX-Data-Sequence: {i + 1}\r\nContent-Length: {len(data)}\r\n\r\n".encode()
            + data
            + b"\r\n"
            for i, data in enumerate(parts)
        )
    )

    class Relay:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def wrap_socket(self, plain, server_hostname):
            assert server_hostname == "relay.example.invalid"
            return self

        def settimeout(self, seconds):
            assert seconds > 0

        def sendall(self, data):
            sent.append(data)

        def recv(self, size):
            data = body.read(min(size, 1103))
            if not data:
                # Hold the stream open until the dashboard session is revoked.
                time.sleep(0.3)
                c.app.state.security.sessions.clear()
                closed.wait(4)
            return data

        def shutdown(self, how):
            closed.set()

    def request(self, path, data, player):
        assert self.token == data["deviceId"]
        assert data["streamType"] == 0 and player == data["playerId"]
        assert path == "/v2/relay/request" and data["resolution"] == "HD"
        self.verify_context = Relay()
        return {
            "result": {
                "relayUrl": "https://relay.example.invalid/path?q=x",
                "relayToken": "test-ticket",
            }
        }

    closed = threading.Event()
    monkeypatch.setattr(TapoCloud, "discover_cipc_url", lambda *a: None)
    monkeypatch.setattr(TapoCloud, "post_cipc", request)
    monkeypatch.setattr(
        remote_live.socket, "create_connection", lambda *a, **kw: Relay()
    )
    response = c.get("/api/live/camera-2")
    assert (
        response.status_code == 200 and response.headers["cache-control"] == "no-store"
    )
    assert closed.wait(1)
    assert b"test-ticket" not in response.content and b"X-token: test-ticket" in sent[0]
    assert b'"preview"' in sent[1]
    assert b"X-Data-Received: 25" in sent[2] and b"X-Session-Id: preview" in sent[2]
    for kind in ("audio", "video"):
        with av.open(io.BytesIO(response.content)) as movie:
            assert len(list(movie.decode(**{kind: 0}))) > 25
    assert not s.rows("SELECT * FROM clips")
    assert c.get("/api/live/camera-2").status_code == 401


def test_shared_live_slot(dashboard, monkeypatch):
    from taposync.autosync import Sync, saved_access
    from taposync.remote_live import subscribe

    s, _ = pair_live(dashboard)
    cid = "camera-2"
    saved = saved_access(s.get("auto:" + cid))
    device = saved["device"]
    cfg = s.cameras()[cid]
    sync = Sync(s, cid, cfg, threading.Event(), lambda *a, **kw: None, threading.Lock())

    def download(client, *args, **kwargs):
        relay, v1 = subscribe(s, cid, True)
        shared, v2 = subscribe(s, cid, True)
        assert shared is relay and v1 and v2
        assert subscribe(s, cid, True)[1] is None
        with s.sd_stream("other-camera"), pytest.raises(MediaBusy), s.sd_stream(device):
            pytest.fail("overlap")
        relay.release(v1)
        assert not relay.stop.is_set()
        try:
            return client.pace(None).recv(100)
        finally:
            relay.release(v2)
            assert relay.stop.is_set()

    monkeypatch.setattr(TapoCloud, "download_recording", download)
    with pytest.raises(MediaBusy):
        sync.cycle()
    for _ in range(100):
        if not s.live_relays:
            break
        time.sleep(0.01)
    assert not s.live_relays and not s.sd_active and not sync.cooldown
    assert not s.rows("SELECT * FROM sd_saved")

    def resume(client, base, target, start, end, out, progress):
        assert device in s.sd_active
        data = ffmpeg(
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=160x96:rate=15",
            "-t",
            3,
            "-c:v",
            "libx264",
            "-f",
            "mpegts",
            "pipe:1",
        )
        return Path(out).write_bytes(data)

    monkeypatch.setattr(TapoCloud, "download_recording", resume)
    sync.cycle()
    sync.cycle()
    assert len(s.rows("SELECT * FROM sd_saved")) == 1
    assert len(s.rows("SELECT * FROM clips")) == 1


@pytest.mark.parametrize("allow", [True, False])
def test_live_private_audio(allow):
    from taposync.preview import Preview
    from taposync.remote_live import LiveInput, stream

    video = ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=160x96:rate=15",
        "-t",
        4,
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-g",
        15,
        "-f",
        "mpegts",
        "pipe:1",
    )
    # A private audio PID with 170 bytes of G.711 and a five-byte PES timestamp.
    sound = (
        b"\x47\x41\xf0\x10\x00\x00\x01\xc0\x00\xb2\x80\x80\x05\x21\x00\x01\x00\x01"
        + bytes([200]) * 170
    )
    packets = (
        video[i : i + 188] + (sound if i % 376 == 0 else b"")
        for i in range(0, len(video), 188)
    )
    preview = Preview()
    viewer = preview.subscribe()
    try:
        stream(preview, LiveInput(packets, allow), threading.Event())
        with av.open(io.BytesIO(b"".join(viewer.chunks.queue))) as movie:
            assert len(movie.streams.audio) == int(allow)
            assert (
                sum(1 for _ in movie.decode(**{"audio" if allow else "video": 0})) > 25
            )
    finally:
        preview.close()


def test_live_expired_access(dashboard, monkeypatch):
    _, c = pair_live(dashboard)
    monkeypatch.setattr(TapoCloud, "discover_cipc_url", lambda *a: None)
    monkeypatch.setattr(
        TapoCloud, "post_cipc", lambda *a: {"error_code": -20651, "message": "secret"}
    )
    response = c.get("/api/live/camera-2")
    assert response.status_code == 424 and "Renew" in response.text
    assert "secret" not in response.text


def test_login_region():
    validate_region("https://example.tplinkcloud.com")
    for bad in (
        "https://tplinkcloud.com.example.invalid",
        "http://example.tplinkcloud.com",
    ):
        with pytest.raises(RuntimeError):
            validate_region(bad)


@pytest.mark.parametrize("mode", ["local", "ram"])
def test_automatic_after_restart(dashboard, monkeypatch, mode):
    from taposync.autosync import Sync
    from taposync.store import reveal

    s, c, login, post, info = dashboard
    camera = s.cameras()["camera-2"]
    camera.storage_mode = mode
    s.save("camera-2", camera)
    selected = c.get("/api/remote").json()
    command = dict(enabled=True, camera=0, selection=selected["selection"])
    assert post("automatic/camera-2", **command).status_code == 401
    command["confirmPassword"] = login["password"]
    assert post("automatic/camera-2", **command).is_success
    assert c.get("/api/state").json()["cameras"][1]["automatic"]
    assert c.post("/api/logout", json={}).is_success
    attempts = []

    def download(self, base, device, start, end, out, progress):
        assert self.token == device["deviceId"] and callable(self.pace)
        attempts.append(start)
        if len(attempts) == 1:
            raise ConnectionError("outage")
        data = ffmpeg(
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x240:rate=15",
            "-f",
            "lavfi",
            "-i",
            "sine=sample_rate=8000",
            "-t",
            3,
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            "-f",
            "mpegts",
            "pipe:1" if mode == "ram" else out,
        )
        if mode == "ram":
            return out.write(data)
        return Path(out).stat().st_size

    monkeypatch.setattr(TapoCloud, "download_recording", download)
    for i in range(3):
        db = Store(s.home)
        try:
            blob = db.get("auto:camera-2")
            creds = json.loads(reveal(blob))
            assert set(creds) == {"region", "token", "terminal", "device", "model"}
            assert creds["token"].encode() not in blob
            cfg = db.cameras()["camera-2"]
            task = Sync(
                db,
                "camera-2",
                cfg,
                threading.Event(),
                lambda *a, **kw: None,
                threading.Lock(),
            )
            if i == 0:
                with pytest.raises(ConnectionError):
                    task.cycle()
                assert not db.rows("SELECT id FROM clips")
            else:
                task.cycle()
        finally:
            db.db.close()
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert len(s.rows("SELECT id FROM clips")) == 1
    assert c.post("/api/login", json=login).is_success
    assert post(
        "automatic/camera-2", enabled=False, confirmPassword=login["password"]
    ).is_success
    assert not s.get("auto:camera-2")


def test_recovery_pairing_never_restarts_live_worker(dashboard):
    s, c, login, post, _ = dashboard
    cfg = s.cameras()["camera-1"]
    cfg.host = "192.168.1.99"
    cfg.enabled = True
    s.save("camera-1", cfg, ["test", "test-only"])
    live_stop = threading.Event()
    c.app.state.test_engine.workers["camera-1"] = (live_stop, None, cfg.worker_config())
    selected = c.get("/api/remote").json()
    command = dict(
        enabled=True, gapRecovery=True, camera=0, selection=selected["selection"]
    )
    url = "automatic/camera-1"
    assert post(url, **command).status_code == 401
    command["confirmPassword"] = login["password"]
    assert post(url, **command).status_code == 400  # mismatched C210
    session = next(iter(c.app.state.security.sessions.values()))
    conn = session["remote"]
    conn.view["devices"][0]["model"] = "C225"
    conn.client.selected["deviceModel"] = "C225"
    assert post(url, **{**command, "selection": "stale"}).status_code == 409
    assert post(url, **command).is_success
    assert s.get("gap:camera-1") and not s.get("auto:camera-1")
    assert s.cameras()["camera-1"].worker_config() == cfg.worker_config()
    first = s.get("gap:camera-1")
    s.run("insert into sd_gaps(cam,start,end) values('camera-1',100,140)")
    conn.client.selected["deviceId"] = "replacement"
    assert post(url, **command).status_code == 409
    assert first == s.get("gap:camera-1")
    assert post("disconnect").is_success
    data = c.get("/api/state").json()["cameras"][0]
    assert data["recovery"]["seconds"] == 40 and data["source"] == "live"
    assert post(
        url, enabled=False, gapRecovery=True, confirmPassword=login["password"]
    ).is_success
    assert not s.get("gap:camera-1") and not s.rows("SELECT * FROM sd_gaps")
    assert s.cameras()["camera-1"].enabled
    assert not live_stop.is_set()


@pytest.mark.parametrize("initial", ["today", "retention"])
def test_automatic_range_change_and_renewal(dashboard, initial):
    s, c, login, post, info = dashboard
    selected = c.get("/api/remote").json()
    confirm = {"confirmPassword": login["password"]}
    command = dict(enabled=True, camera=0, selection=selected["selection"], **confirm)
    endpoint = "automatic/camera-2"
    assert post(endpoint, range=initial, **command).is_success
    assert bool(c.get("/api/state").json()["cameras"][1]["sd_from"]) == (
        initial == "today"
    )
    s.set("sdfrom:camera-2", "20260502")
    assert post(endpoint, **command).is_success
    assert s.get("sdfrom:camera-2") == "20260502"
    token = s.get("auto:camera-2")
    assert post("disconnect").is_success
    assert post(endpoint + "/range", range="today").status_code == 401
    assert post(endpoint + "/range", range="unknown", **confirm).status_code == 400
    assert post(endpoint + "/range", range="retention", **confirm).is_success
    assert not s.get("sdfrom:camera-2")
    assert post(endpoint + "/range", range="today", **confirm).is_success
    assert abs(s.get("sdfrom:camera-2") - time.time()) < 10
    assert s.get("auto:camera-2") == token
    assert post(endpoint, enabled=False, **confirm).is_success
    assert s.get("sdfrom:camera-2") is None
