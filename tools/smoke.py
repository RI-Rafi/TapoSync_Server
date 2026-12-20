"""Packaged Windows test using only disposable files and local requests."""

import os
import secrets
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path

import httpx
import win32crypt

base = Path("dist/TapoSync").resolve()
with tempfile.TemporaryDirectory() as d:
    clip = Path(d) / "sample.mp4"
    subprocess.run(
        [
            str(base / "bin/ffmpeg.exe"),
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x240",
            "-t",
            "2",
            "-c:v",
            "libx264",
            str(clip),
        ],
        check=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    app = subprocess.Popen(
        [str(base / "TapoSync.exe"), "--quiet", "--home", d],
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    try:
        with httpx.Client(
            base_url="http://127.0.0.1:8765",
            headers={"X-TapoSync": "1"},
            timeout=10,
            trust_env=False,
        ) as c:
            for _ in range(15):
                try:
                    state = c.get("/api/access").raise_for_status().json()
                    break
                except httpx.ConnectError:
                    if app.poll() is not None:
                        raise
                    time.sleep(0.5)
            else:
                raise RuntimeError("Recorder never started")
            assert state["setup"]
            assert c.get("/api/state").status_code == 401
            db = sqlite3.connect(Path(d) / "catalog.sqlite")
            secret = db.execute(
                "SELECT v FROM config WHERE k='setup_ticket'"
            ).fetchone()[0]
            db.close()
            ticket = win32crypt.CryptUnprotectData(secret, None, None, None, 1)[
                1
            ].decode()
            password = secrets.token_urlsafe(32)
            c.post(
                "/api/setup",
                json={
                    "email": "test@example.test",
                    "password": password,
                    "ticket": ticket,
                },
            ).raise_for_status()
            c.post(
                "/api/security/encryption",
                json={"enabled": True, "confirmPassword": password},
            ).raise_for_status()
            assert any(
                port["port"] == 8765 and port["loopback"]
                for port in c.get("/api/security").json()["ports"]
            )
            assert c.get("/api/remote").json()["step"] == "off"
            assert (
                c.post("/api/remote/enable", json={"confirmPassword": password})
                .raise_for_status()
                .json()["step"]
                == "login"
            )
            assert c.post("/api/remote/disconnect", json={}).json()["step"] == "off"
            assert (base / "_internal/taposync/certs/tapo-cloud-roots.pem").is_file()
            assert (base / "TOPO-LICENSE.txt").is_file()
            state = c.get("/api/state").raise_for_status().json()
            assert (
                Path(state["settings"]["archive"]).parent.resolve() == Path(d).resolve()
            )
            print(c.get("/").status_code, len(state["cameras"]))
            res = c.post(
                "/api/import/camera-2",
                params={"start": int(time.time()) - 10},
                content=clip.read_bytes(),
            )
            print(res.status_code, res.text)
            res.raise_for_status()
            assert c.get("/api/media/1/thumb").status_code == 200
            assert c.get("/api/media/1/video").status_code == 200
            incoming = Path(d) / "camera"
            incoming.mkdir()
            c.post(
                "/api/cameras/camera-2",
                json={
                    "name": "Test camera",
                    "source": "folder",
                    "enabled": True,
                    "folder": str(incoming),
                    "schedule": [20000] * 24,
                    "confirmPassword": password,
                },
            ).raise_for_status()
            # Simulate lost power. Reopen the same Windows profile in boot-task mode.
            app.terminate()
            app.wait()
            ts = int(time.time()) - 120
            event = incoming / time.strftime(
                "%Y-%m-%d_%H-%M-%S.mp4", time.localtime(ts)
            )
            event.write_bytes(clip.read_bytes())
            os.utime(event, (ts, ts))
            app = subprocess.Popen(
                [str(base / "TapoSync.exe"), "--headless", "--quiet", "--home", d],
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            for _ in range(40):
                if app.poll() is not None:
                    raise RuntimeError("Headless recorder exited")
                try:
                    info = c.get("/api/access").raise_for_status().json()
                    assert not info["setup"] and not info["signed"]
                    break
                except (httpx.ConnectError, httpx.ReadError):
                    time.sleep(0.3)
            else:
                raise RuntimeError("Headless recorder did not start")
            db = sqlite3.connect(Path(d) / "catalog.sqlite")
            try:
                for _ in range(40):
                    row = db.execute(
                        "SELECT id,path FROM clips WHERE start=?", (ts,)
                    ).fetchone()
                    if row:
                        break
                    time.sleep(0.3)
                assert row and row[1].endswith(".mp4.enc")
            finally:
                db.close()
            url = f"/api/media/{row[0]}/video"
            assert c.get(url).status_code == 401
            c.post(
                "/api/login", json={"email": "test@example.test", "password": password}
            ).raise_for_status()
            assert c.get(url).raise_for_status().content[4:8] == b"ftyp"
            ports = c.get("/api/security").raise_for_status().json()["ports"]
            assert ports and all(p["loopback"] for p in ports)
            print(
                "Packaged app passed including encrypted unattended restart and loopback binding"
            )
    finally:
        if app.poll() is None:
            app.terminate()
        app.wait()
