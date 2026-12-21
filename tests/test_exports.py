"""Stream-copy, local destination and private browser export integration."""

import io
import json
import threading
import time
import zipfile
from contextlib import contextmanager
from pathlib import Path

import av
import pytest
from fastapi.testclient import TestClient

from taposync import tailnet, vault
from taposync.api import build
from taposync.engine import Engine
from taposync.exports import Export
from taposync.media import ffmpeg
from taposync.store import Store, key_for

LOGIN = {"email": "recorder@example.test", "password": "recordings test only"}
CONFIRM = {"confirmPassword": LOGIN["password"]}
SWITCH = "/api/security/tailscale"
APPROVE = "/api/security/export-folder"
REMOTE = "/api/tailnet-export"
SAVE = "/api/save-recordings"
IP = "100.68.2.3"


def client(app, ip="127.0.0.1"):
    return TestClient(
        app,
        base_url="http://127.0.0.1:8765" if ip == "127.0.0.1" else f"https://{IP}:8443",
        client=(ip, 5000),
        headers={"X-TapoSync": "1"},
    )


class Listener:
    started = True
    should_exit = False

    def run(self):
        while not self.should_exit:
            time.sleep(0.01)


def pair(owner, site, ip="100.91.0.1"):
    browser = client(site, ip)
    assert browser.post("/api/login", json=LOGIN).json()["pending"]
    device = next(
        r for r in owner.get("/api/security").json()["devices"] if r["ip"] == ip
    )
    assert owner.post(
        "/api/security/approve", json={**CONFIRM, "device": device["id"]}
    ).is_success
    assert browser.post("/api/login", json=LOGIN).json()["ok"]
    return browser


@pytest.fixture(scope="module")
def footage(tmp_path_factory):
    folder = tmp_path_factory.mktemp("footage")
    for name in ("regular", "different"):
        ffmpeg(
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=160x96:rate=15",
            "-f",
            "lavfi",
            "-i",
            "sine=sample_rate=16000",
            "-t",
            3,
            "-c:v",
            "libx264",
            "-g",
            15,
            "-c:a",
            "aac",
            *(["-an"] if name == "different" else []),
            str(folder / (name + ".mp4")),
        )
    return [
        (folder / (name + ".mp4")).read_bytes() for name in ("regular", "different")
    ]


@pytest.fixture
def setup(tmp_path, monkeypatch, footage):
    s = Store(tmp_path / "profile")
    engine = Engine(s)
    engine.s.pool.battery = False
    app = build(engine)
    owner = client(app)
    access = app.state.security
    assert owner.post("/api/setup", json={**LOGIN, "ticket": access.setup}).is_success
    assert owner.post(SWITCH, json={**CONFIRM, "enabled": True}).is_success
    monkeypatch.setattr(tailnet, "discover", lambda: (IP, ""))
    access.tailnet.check(app, lambda _: (Listener(), b"certificate"))
    phone = pair(owner, access.tailnet.current)
    vault.media_key(s, create=True)
    groups = {}
    for cid in s.cameras():
        for n, delta in enumerate([0, 3, 20, 23] if cid == "camera-1" else [0, 3]):
            t = 1700000000 + delta
            data = footage[int(n == 3)]
            rel = key_for(cid, t) + ".mp4"
            if n == 1:
                data = vault.encrypt(s, data)
                rel += ".enc"
            f = s.file(rel)
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(data)
            i = s.run(
                "INSERT INTO clips(cam,start,seconds,path,size) VALUES(?,?,?,?,?)",
                (cid, t, 3, rel, len(data)),
            )
            groups.setdefault(cid, []).insert(0, [i, t])
    body = {**CONFIRM, "mode": "merge", "index": True, "cameras": groups}
    try:
        yield owner, phone, body, engine
    finally:
        with access.lock:
            site = access.tailnet.disconnect()
        if site:
            site.worker.join(3)
        s.db.close()


def video_packets(data):
    with av.open(io.BytesIO(data)) as src:
        return [bytes(p) for p in src.demux(video=0) if p.size]


def check_output(data, raw, count):
    assert video_packets(data) == video_packets(raw) * count
    with av.open(io.BytesIO(data)) as src:
        assert abs(src.duration / av.time_base - 3 * count) < 0.25
        assert len(list(src.decode(video=0))) == 45 * count
    with av.open(io.BytesIO(data)) as src:
        assert (
            abs(sum(f.samples / f.sample_rate for f in src.decode(audio=0)) - 3 * count)
            < 0.25
        )


def save(owner, body, path):
    result = owner.post(SAVE, json={**body, "folder": str(path)})
    assert result.is_success
    events = [json.loads(x) for x in result.iter_lines()]
    assert events[-1].get("done"), events
    return Path(events[0]["folder"]), events[-1]["files"]


def test_modes_and_last_directory(setup, tmp_path, footage):
    owner, _, body, engine = setup
    with engine.transfer, engine.s.sd_stream("recording"):
        dest, n = save(owner, body, tmp_path)
    assert n == 3
    a, b, c = sorted(dest.glob("*/*.mp4"))
    check_output(a.read_bytes(), footage[0], 3)
    assert video_packets(b.read_bytes()) == video_packets(footage[1])
    check_output(c.read_bytes(), footage[0], 2)
    index = (dest / "Timestamps.txt").read_text(encoding="utf-8-sig")
    assert (
        "00:00:06.000" in index
        and "+14.000s" in index
        and "Track format changed" in index
    )
    assert build(Engine(engine.s)).state.security.s.get("export-folder") == str(
        tmp_path
    )
    dest, n = save(owner, {**body, "mode": "sequences"}, tmp_path)
    assert n == 4 and "New sequence" in (dest / "Timestamps.txt").read_text(
        encoding="utf-8-sig"
    )
    dest, n = save(owner, {**body, "mode": "separate", "index": False}, tmp_path)
    assert n == 6 and not (dest / "Timestamps.txt").exists()
    assert sorted(p.read_bytes() for p in dest.glob("*/*.mp4")) == sorted(
        [footage[0]] * 5 + [footage[1]]
    )
    assert len(engine.s.rows("SELECT * FROM clips WHERE local=1")) == 6


def test_browser_downloads(setup, footage, monkeypatch):
    owner, phone, body, engine = setup
    payload = {**body, "target": "browser"}
    assert owner.post(REMOTE, json=payload).status_code == 403
    assert (
        phone.post(REMOTE, json={**payload, "confirmPassword": "wrong"}).status_code
        == 401
    )
    assert phone.post(REMOTE, json={**payload, "folder": "C:\\"}).status_code == 422
    assert not phone.get("/api/state").json()["exports"]["last"]
    other = pair(owner, owner.app.state.security.tailnet.current, "100.91.0.2")
    ticket = phone.post(REMOTE, json=payload).json()["url"]
    assert other.get(ticket).status_code == 404
    assert owner.get(ticket).status_code == 403
    response = phone.get(ticket)
    assert (
        response.status_code == 200 and response.headers["cache-control"] == "no-store"
    )
    assert "attachment" in response.headers["content-disposition"]
    with zipfile.ZipFile(io.BytesIO(response.content)) as z:
        assert z.testzip() is None
        a, b, c = [n for n in z.namelist() if n.endswith(".mp4")]
        assert "00:00:06.000" in z.read("Timestamps.txt").decode()
        check_output(z.read(a), footage[0], 3)
        assert video_packets(z.read(b)) == video_packets(footage[1])
        check_output(z.read(c), footage[0], 2)
    assert phone.get(ticket).status_code == 404
    one = {
        **payload,
        "index": False,
        "cameras": {"camera-2": [body["cameras"]["camera-2"][0]]},
    }
    ticket = phone.post(REMOTE, json=one).json()["url"]
    response = phone.get(ticket)
    assert response.content == footage[0]
    assert int(response.headers["content-length"]) == len(footage[0])
    with monkeypatch.context() as m:
        m.setattr(
            "taposync.recordings.time",
            type("Clock", (), {"monotonic": lambda: time.monotonic() - 61}),
        )
        ticket = phone.post(REMOTE, json=one).json()["url"]
    assert phone.get(ticket).status_code == 404
    assert not engine.s.get("export-folder")
    ticket = phone.post(REMOTE, json=one).json()["url"]
    assert phone.post("/api/logout", json={}).is_success
    assert phone.post("/api/login", json=LOGIN).json()["ok"]
    assert phone.get(ticket).status_code == 404


def test_low_battery_and_missing_files(setup, tmp_path):
    owner, phone, body, engine = setup
    engine.s.pool.battery = True
    response = owner.post(SAVE, json={**body, "folder": str(tmp_path)})
    assert "critical battery" in response.text
    assert not engine.s.get("export-folder")
    assert not list(tmp_path.rglob("*.partial"))
    payload = {**body, "target": "browser"}
    ticket = phone.post(REMOTE, json=payload).json()["url"]
    with zipfile.ZipFile(io.BytesIO(phone.get(ticket).content)) as z:
        assert b"critical battery" in z.read("INCOMPLETE.txt")
    engine.s.pool.battery = False
    payload.update(index=False, cameras={"camera-1": [[500, 1700000123]]})
    ticket = phone.post(REMOTE, json=payload).json()["url"]
    assert phone.get(ticket).status_code == 409


def test_mix_local_and_cloud(setup, tmp_path, footage, monkeypatch):
    owner, _, body, engine = setup
    s = engine.s
    key = body["cameras"]["camera-2"][0][0]
    row = s.rows("SELECT * FROM clips WHERE id=?", (key,))[0]
    data = s.file(row["path"]).read_bytes()
    s.run("UPDATE clips SET local=0 WHERE id=?", (key,))
    s.run(
        "INSERT INTO copies(clip,provider,size,state) VALUES(?, 'mega', ?, 'ok')",
        (key, len(data)),
    )
    calls = []

    @contextmanager
    def source(item):
        calls.append(item["id"])
        yield iter([data[:1000], data[1000:]])

    monkeypatch.setattr(engine.clouds["mega"], "playback", source)
    folder, _ = save(owner, body, tmp_path)
    assert calls == [key]
    check_output(max(folder.glob("*/*.mp4")).read_bytes(), footage[0], 2)


def test_approved_folder_and_off_switch(setup, tmp_path):
    owner, phone, body, engine = setup
    data = {**body, "target": "approved"}
    dest = tmp_path / "private-folder"
    dest.mkdir()
    save(owner, body, dest)
    permission = {**CONFIRM, "enabled": True, "folder": str(dest)}
    assert phone.post(REMOTE, json=data).status_code == 403
    assert phone.post(APPROVE, json=permission).status_code == 403
    assert owner.post(APPROVE, json=permission).is_success
    assert phone.get("/api/state").json()["exports"] == {
        "last": "",
        "approved": True,
        "tailnet": True,
    }
    result = phone.post(REMOTE, json=data)
    assert str(dest.name) not in result.text
    assert json.loads(result.text.splitlines()[-1])["files"] == 3
    assert len(list(dest.rglob("*.mp4"))) == 6
    save(owner, body, tmp_path)
    assert phone.post(REMOTE, json=data).status_code == 403
    assert owner.post(APPROVE, json={**permission, "folder": str(tmp_path)}).is_success
    ticket = phone.post(REMOTE, json={**data, "target": "browser"}).json()["url"]
    assert owner.post(SWITCH, json={**CONFIRM, "enabled": False}).is_success
    assert phone.get(ticket).status_code == 403
    assert not engine.s.get("export-approved")
    assert owner.get("/api/state").json()["exports"]["last"] == str(tmp_path)


def test_replaced_folder_requires_new_approval(setup, tmp_path):
    owner, phone, body, _ = setup
    dest = tmp_path / "export"
    dest.mkdir()
    save(owner, body, dest)
    permission = {**CONFIRM, "enabled": True, "folder": str(dest)}
    assert owner.post(APPROVE, json=permission).is_success
    dest.rename(tmp_path / "old")
    dest.mkdir()
    response = phone.post(REMOTE, json={**body, "target": "approved"})
    assert response.status_code == 403
    assert not list(dest.iterdir())


def test_cancel_when_disabled(setup, monkeypatch):
    owner, phone, body, _ = setup
    ticket = phone.post(REMOTE, json={**body, "target": "browser"}).json()["url"]
    entered = threading.Event()
    resume = threading.Event()
    original = Export.put

    def wait(self, block):
        entered.set()
        assert resume.wait(8)
        original(self, block)

    monkeypatch.setattr(Export, "put", wait)
    results = []
    thread = threading.Thread(target=lambda: results.append(phone.get(ticket)))
    thread.start()
    assert entered.wait(8)
    assert owner.post(SWITCH, json={**CONFIRM, "enabled": False}).is_success
    resume.set()
    thread.join(8)
    assert results and not results[0].content
