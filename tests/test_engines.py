"""Synthetic recording, recovery and isolated update checks. No real server required."""

import io
import json
import shutil
import subprocess
import threading
import time
from pathlib import Path

import av
import pytest
from fastapi.testclient import TestClient

from taposync import fragments, updates, vault, weekly
from taposync.api import build
from taposync.engine import Engine
from taposync.media import ffmpeg, segment
from taposync.preview import Preview
from taposync.store import Store

CID = "camera-1"


@pytest.fixture
def system(tmp_path):
    s = Store(tmp_path)
    cfg = s.cameras()[CID]
    assert cfg.recording_engine == "nut" and cfg.engine_fallback
    cfg.recording_engine = "fmp4"
    cfg.enabled = True
    s.save(CID, cfg)
    yield Engine(s)
    s.db.close()


@pytest.fixture
def sample(system):
    path = system.s.home / "stream.mkv"
    ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=160x96:rate=10",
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
        "-g",
        10,
        "-c:a",
        "aac",
        path,
    )
    return path


def capture(system, sample, preview=None):
    cfg = system.s.cameras()[CID]
    with av.open(str(sample)) as media:
        segment(
            system.s,
            CID,
            cfg,
            media,
            threading.Event(),
            lambda *a, **kw: None,
            preview=preview,
        )


def test_partial_fragment_restart(system, sample):
    s = system.s
    capture(system, sample)
    assert not list(s.root().rglob("*.nut")) and not s.engine_faults
    stage = next(s.root().rglob("*.fready"))
    data = stage.read_bytes()
    assert data.count(b"moof") >= 5
    partial = stage.rename(stage.with_suffix(".frag"))
    partial.write_bytes(data[:-100])
    system.recover()
    system.finalize()
    [row] = s.rows("SELECT * FROM clips")
    result = s.file(row["path"]).read_bytes()
    assert data.startswith(result) and len(result) < len(data)
    with av.open(io.BytesIO(result)) as media:
        assert 40 <= len(list(media.decode(video=0))) < 60
    assert not partial.exists()
    system.recover()
    system.finalize()
    assert len(s.rows("SELECT * FROM clips")) == 1


def test_encrypted_direct(system, sample):
    s = system.s
    vault.media_key(s, create=True)
    s.set("encrypt", 1)
    capture(system, sample)
    system.finalize()
    [row] = s.rows("SELECT * FROM clips")
    assert row["path"].endswith(".mp4.enc")
    with av.open(io.BytesIO(vault.open_media(s, s.file(row["path"])))) as video:
        assert len(list(video.decode(video=0))) == 60
    assert not list(s.root().rglob("*.fready"))


def test_fallback(system, sample, monkeypatch):
    def reject(*args):
        raise ValueError("unsupported")

    monkeypatch.setattr(fragments.Direct, "__init__", reject)
    capture(system, sample)
    s = system.s
    assert list(s.root().rglob("*.ready"))
    assert s.engine_faults == {CID} and s.cameras()[CID].recording_engine == "fmp4"
    system.finalize()
    assert len(s.rows("SELECT * FROM clips")) == 1
    cfg = s.cameras()[CID]
    cfg.engine_fallback = False
    s.save(CID, cfg)
    with pytest.raises(ValueError, match="unsupported"):
        capture(system, sample)


def test_paused_preview(system, sample):
    s = system.s
    s.weekly.change(
        weekly.Change(
            action="apply",
            camera=CID,
            source="live",
            slots="0" * 336,
            enabled=True,
            version=0,
        )
    )
    preview = Preview()
    viewer = preview.subscribe()
    capture(system, sample, preview)
    preview.close()
    raw = b"".join(viewer.chunks.queue)
    with av.open(io.BytesIO(raw)) as media:
        assert next(media.decode(video=0))
    system.finalize()
    assert not s.rows("SELECT * FROM clips") and not s.rows(
        "SELECT * FROM activity_daily"
    )
    assert not list(s.root().rglob("*.fready"))


def test_switch_without_reconnect(system, sample):
    s = system.s
    cfg = s.cameras()[CID]
    cfg.recording_engine = "nut"
    cfg.seconds = 10
    s.save(CID, cfg)
    selected = []

    def report(status, **kwargs):
        if "active_engine" in kwargs:
            selected.append(kwargs["active_engine"])
            if len(selected) == 1:
                s.save(CID, cfg.model_copy(update={"recording_engine": "fmp4"}))

    source = sample.with_suffix(".mp4")
    ffmpeg("-stream_loop", 1, "-i", sample, "-c", "copy", source)
    with av.open(str(source)) as media:
        segment(s, CID, cfg, media, threading.Event(), report)
    assert selected == ["nut", "fmp4"]
    system.finalize()
    rows = s.rows("SELECT * FROM clips")
    assert len(rows) == 2
    frames = 0
    for row in rows:
        with av.open(str(s.file(row["path"]))) as video:
            frames += len(list(video.decode(video=0)))
    assert frames == 120


def test_paused_preview_endpoint(system, sample, monkeypatch):
    s = system.s
    s.weekly.change(
        weekly.Change(
            action="apply",
            camera=CID,
            source="live",
            slots="0" * 336,
            enabled=True,
            version=0,
        )
    )
    c = client(system)
    stop = threading.Event()

    def stream(store, cid, cfg, stop, report, previews):
        preview = previews[cid]
        capture(system, sample, preview)
        deadline = time.monotonic() + 4
        while (
            any(not v.chunks.empty() for v in preview.viewers)
            and time.monotonic() < deadline
        ):
            time.sleep(0.01)
        preview.close()
        stop.set()

    monkeypatch.setattr("taposync.engine.live", stream)
    worker = threading.Thread(
        target=system.camera_loop, args=(CID, s.cameras()[CID], stop)
    )
    worker.start()
    try:
        result = c.get("/api/live/" + CID)
        assert result.is_success and b"moof" in result.content
        assert not s.rows("SELECT * FROM clips")
    finally:
        stop.set()
        worker.join(5)
    assert not worker.is_alive()


def client(system):
    app = build(system)
    c = TestClient(
        app,
        base_url="http://127.0.0.1",
        client=("127.0.0.1", 1234),
        headers={"X-TapoSync": "1"},
    )
    assert c.get("/api/updates").status_code == 401
    assert c.post(
        "/api/setup",
        json={
            "ticket": app.state.security.setup,
            "email": "test@example.test",
            "password": "test password example",
        },
    ).is_success
    return c


def test_settings_and_update_guard(system, monkeypatch):
    c = client(system)
    body = {"recording_engine": "nut", "engine_fallback": True}
    endpoint = "/api/cameras/camera-1/engine"
    assert c.post(endpoint, json=body).status_code == 401
    auth = {"confirmPassword": "test password example"}
    before = system.s.cameras()[CID].worker_config()
    assert c.post(endpoint, json={**body, **auth}).is_success
    after = system.s.cameras()[CID]
    assert after.recording_engine == "nut" and after.worker_config() == before
    assert (
        c.post("/api/cameras/camera-2/engine", json={**body, **auth}).status_code == 400
    )
    monkeypatch.setattr(
        updates,
        "check",
        lambda: {
            "current": "a" * 40,
            "latest": "b" * 40,
            "available": True,
            "automatic": True,
        },
    )
    assert c.get("/api/updates").json()["available"]
    assert c.post("/api/updates", json={"revision": "b" * 40}).status_code == 401
    assert (
        c.post("/api/updates", json={**auth, "revision": "c" * 40}).status_code == 409
    )


def test_activity_after_rotation(system):
    s = system.s
    c = client(system)
    for i, source in enumerate(("live", "direct", "direct")):
        cid = "camera-1" if not i else "camera-2"
        clip = s.run(
            "INSERT INTO clips(cam,start,size,origin,local) VALUES(?,?,?,?,?)",
            (cid, i, 200, source, int(i != 2)),
        )
        if i == 2:
            s.run("UPDATE clips SET local=1 WHERE id=?", (clip,))
        s.run(
            "INSERT OR REPLACE INTO copies(clip,provider,size,state) VALUES(?,?,200,'ok')",
            (clip, "mega" if i else "drive"),
        )
    s.run("DELETE FROM clips")
    s.run("DELETE FROM copies")
    for window in ("1", "7", "14", "30", "6m", "1y"):
        first, second = c.get("/api/storage-activity?period=" + window).json()["rows"]
        assert first["drive"] == first["ssd"] == first["captured"] == 200
        assert (
            second["mega"]
            == second["sd_cloud"]
            == second["downloaded"]
            == second["ssd"]
            == 400
        )
    assert c.get("/api/storage-activity?period=other").status_code == 422


@pytest.mark.skipif(not shutil.which("git"), reason="Requires Git checkout")
def test_update_script(tmp_path, monkeypatch):
    # Substitute a disposable local remote and stub package. Never run Install.ps1.
    git = shutil.which("git")
    repo = tmp_path / "origin"
    root = tmp_path / "local clone"

    def run(cwd, *args):
        return subprocess.check_output(
            [git, *args], cwd=cwd, text=True, creationflags=subprocess.CREATE_NO_WINDOW
        ).strip()

    repo.mkdir()
    run(repo, "init", "-b", "main")
    (repo / "tools").mkdir()
    stub = repo / "tools" / "package.ps1"
    stub.write_text(
        "param([switch]$Install)\nif ($Install) { Set-Content -Path success.txt -Value done }"
    )

    def commit():
        run(repo, "add", "tools/package.ps1")
        run(
            repo,
            "-c",
            "user.email=test@example.test",
            "-c",
            "user.name=Test",
            "commit",
            "-m",
            "fixture",
        )
        return run(repo, "rev-parse", "HEAD")

    before = commit()
    run(tmp_path, "clone", repo.as_uri(), str(root))
    stub.write_text(stub.read_text() + "\n# test")
    target = commit()
    script = tmp_path / "Update.ps1"
    script.write_text(
        (Path(__file__).parents[1] / "tools" / "Update.ps1")
        .read_text()
        .replace(updates.REPO, repo.as_uri())
    )
    (tmp_path / "update.json").write_text(
        json.dumps({"root": str(root), "git": git, "commit": before})
    )
    monkeypatch.setattr(updates, "BASE", tmp_path)
    monkeypatch.setattr(updates, "REPO", repo.as_uri())
    monkeypatch.setattr(
        updates,
        "build_info",
        lambda: json.loads((tmp_path / "update.json").read_text()),
    )
    assert updates.check() == {
        "current": before,
        "latest": target,
        "available": True,
        "automatic": True,
    }
    command = [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "RemoteSigned",
        "-File",
        str(script),
        "-Target",
    ]
    assert (
        subprocess.run(
            [*command, "a" * 40],
            check=False,
            capture_output=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        ).returncode
        != 0
    )
    assert run(root, "rev-parse", "HEAD") == before
    subprocess.run(
        [*command, target], check=True, creationflags=subprocess.CREATE_NO_WINDOW
    )
    assert (root / "success.txt").is_file() and run(root, "rev-parse", "HEAD") == target
