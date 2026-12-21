"""Isolated account replies, real SD media processing and dashboard security."""

import json
import secrets
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from taposync.api import build
from taposync.engine import Engine
from taposync.media import ffmpeg
from taposync.store import Store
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
