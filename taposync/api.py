import asyncio
import datetime as dt
import ipaddress
import json
import os
import queue
import re
import secrets
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Literal

import av
import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from . import vault
from .engine import Engine
from .media import BASE, FFMPEG, finish
from .security import Access, local, machine_only
from .store import Camera, Settings, protect


class CameraInput(Camera):
    user: str = Field(default="", max_length=128)
    password: str = Field(default="", max_length=256)


class CloudInput(BaseModel):
    provider: Literal["drive", "mega"]
    user: str = ""
    password: str = ""
    driveClient: dict | None = Field(default=None, repr=False)


def drive_client(data):
    if data is None:
        return {}
    client_id = data.get("client_id")
    secret = data.get("client_secret")
    if (
        not isinstance(client_id, str)
        or not re.fullmatch(
            r"[A-Za-z0-9_-]{1,220}\.apps\.googleusercontent\.com", client_id
        )
        or not isinstance(secret, str)
        or not re.fullmatch(r"[!-~]{1,512}", secret)
    ):
        raise HTTPException(
            400, "Choose the JSON downloaded for a Google Desktop app client."
        )
    # Do not accept endpoint overrides or other options from the downloaded file.
    return {"client_id": client_id, "client_secret": secret}


def credentials(data):
    def run(*args, stdin=b"", env=None):
        return (
            subprocess.run(
                [str(BASE / "bin" / "rclone.exe"), *args, "--config", ""],
                input=stdin,
                env=env,
                capture_output=True,
                creationflags=subprocess.CREATE_NO_WINDOW,
                timeout=180,
                check=True,
            )
            .stdout.decode()
            .strip()
        )

    if data.provider == "mega":
        if not data.user or not data.password or "\n" in data.password:
            raise ValueError("Account required")
        return {
            "user": data.user,
            "pass": run("obscure", "-", stdin=data.password.encode()),
        }
    client = drive_client(data.driveClient)
    env = os.environ.copy()
    for field in ("client_id", "client_secret"):
        name = "RCLONE_DRIVE_" + field.upper()
        env.pop(name, None)
        if client:
            env[name] = client[field]
    # Keep client credentials out of the command line and global environment.
    raw = run("authorize", "drive", "--drive-scope", "drive.file", env=env)
    token = json.loads(raw[raw.index("{") : raw.rindex("}") + 1])
    if "refresh_token" not in token:
        raise ValueError("No token")
    # Remote reads these fields as per-remote environment variables on every boot.
    return {"scope": "drive.file", "token": json.dumps(token), **client}


def build(engine: Engine, lan_host=""):
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    s = engine.s
    security = Access(s, lan_host)
    security.install(app)
    app.state.security = security

    @app.get("/api/state")
    def state(request: Request):
        now = int(time.time())
        cfg = s.settings
        clouds = {
            p: {**worker.state, "byCamera": {}, "limit": cfg.account(p).cloud_gb}
            for p, worker in engine.clouds.items()
        }
        # Count verified copies even after local rotation or a route change.
        for row in s.rows(
            """SELECT p.provider, c.cam, sum(p.size) AS bytes
               FROM copies p JOIN clips c ON c.id=p.clip
               WHERE p.state='ok' GROUP BY p.provider, c.cam"""
        ):
            clouds[row["provider"]]["byCamera"][row["cam"]] = row["bytes"]
        for cloud in clouds.values():
            cloud["used"] = sum(cloud["byCamera"].values())
        cameras = []
        for cid, cam in s.cameras().items():
            rec = s.rows(
                """SELECT count(*) AS total,coalesce(sum(size),0) AS size,
                coalesce(sum(CASE WHEN start>=? THEN size END),0) AS daily,
                max(id) AS latest,min(start) AS oldest FROM clips WHERE cam=? AND local=1""",
                (now - 86400, cid),
            )[0]
            latest = s.rows(
                "SELECT id FROM clips WHERE cam=? AND local=1 ORDER BY start DESC LIMIT 1",
                (cid,),
            )
            rec["latest"] = latest[0]["id"] if latest else None
            status = (
                "Manual download"
                if cam.source == "direct"
                else ("Starting" if cam.enabled else "Setup required")
            )
            if not cam.enabled and (cam.host or cam.folder) and cam.source != "direct":
                status = "Paused"
            live = engine.state.get(cid, {"status": status})
            auth = bool(
                s.rows("SELECT auth FROM cameras WHERE id=?", (cid,))[0]["auth"]
            )
            cameras.append(
                {
                    **cam.model_dump(),
                    "id": cid,
                    "auth": auth,
                    "automatic": bool(cam.source == "direct" and s.get("auto:" + cid)),
                    "sd_from": s.get("sdfrom:" + cid, "")
                    if cam.source == "direct"
                    else "",
                    **rec,
                    **live,
                    "limit": cam.speed(now),
                }
            )
        return {
            "now": now,
            "started": engine.started,
            "settings": cfg,
            "used": sum(c["size"] for c in cameras),
            "free": s.free_space(),
            "local": local(request),
            "idle": security.idle(),
            "cloud": clouds[cfg.provider]
            if cfg.provider != "none"
            else {"status": "Disconnected"},
            "clouds": clouds,
            "cameras": cameras,
            "linked": [p for p in ("drive", "mega") if s.get("cloud:" + p)],
            "events": s.rows("SELECT * FROM events ORDER BY id DESC LIMIT 80"),
        }

    @app.post("/api/cameras/{cid}")
    def save(request: Request, cid: str, data: CameraInput):
        machine_only(request)
        cameras = s.cameras()
        if cid == "new":
            cid = uuid.uuid4().hex[:12]
        elif cid not in cameras:
            raise HTTPException(404, "Unknown camera")
        auth = None
        if data.user and data.password:
            auth = [data.user, data.password]
        elif data.user or data.password:
            raise HTTPException(400, "Enter both login fields, or leave both blank.")
        if data.host:
            try:
                ip = ipaddress.IPv4Address(data.host)
                if not any(
                    ip in ipaddress.ip_network(n)
                    for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
                ):
                    raise ValueError()
            except ValueError:
                raise HTTPException(400, "Use the camera’s private IPv4 address.")
        if (
            data.source == "live"
            and data.enabled
            and (not data.host or not (auth or (cid in cameras and s.credentials(cid))))
        ):
            raise HTTPException(
                400, "Set the camera IP and its dedicated RTSP account."
            )
        if data.source == "folder" and data.enabled:
            path = Path(data.folder)
            if (
                not path.is_absolute()
                or not path.is_dir()
                or path.resolve().is_relative_to(Path(s.settings.archive).resolve())
            ):
                raise HTTPException(
                    400,
                    "Select an existing export folder outside the recording archive.",
                )
        if data.source == "direct" and data.enabled:
            raise HTTPException(
                409,
                "Enable automatic downloads on the Remote Tapo page.",
            )
        if (
            cid in cameras
            and cameras[cid].host != data.host
            and not auth
            and s.credentials(cid)
        ):
            raise HTTPException(
                400, "Re-enter camera credentials for a changed address."
            )
        with s.cloud_guard:
            s.save(cid, Camera.model_validate(data.model_dump()), auth)
            if data.source != "direct" or (
                cid in cameras and cameras[cid].model != data.model
            ):
                s.run(
                    "DELETE FROM config WHERE k IN (?,?)",
                    ("auto:" + cid, "sdfrom:" + cid),
                )
        if auth and cid in engine.workers:
            engine.workers[cid][0].set()
        s.log("settings", "Camera settings saved.", cid)
        return {"id": cid}

    @app.post("/api/settings")
    def settings(request: Request, data: Settings):
        machine_only(request)
        if any(cid not in s.cameras() for cid in data.routes):
            raise HTTPException(400, "Unknown camera in cloud assignments.")
        if (
            data.reserve >= data.local_gb
            or data.cloud_reserve >= data.cloud_gb
            or any(a.cloud_reserve >= a.cloud_gb for a in data.accounts.values())
        ):
            raise HTTPException(
                400, "Each reserve must be smaller than its storage limit."
            )
        if data.archive != s.settings.archive:
            if (
                engine.workers
                or any(c.enabled for c in s.cameras().values())
                or s.rows("SELECT id FROM clips WHERE local=1 LIMIT 1")
            ):
                raise HTTPException(
                    409,
                    "Set the archive before recording. Moving existing recordings requires an offline migration.",
                )
            try:
                s.claim(Path(data.archive))
            except (ValueError, OSError):
                raise HTTPException(
                    400, "Choose an empty, writable local folder below a drive root."
                )
        with s.cloud_guard:
            s.set("settings", data.model_dump_json())
        s.log("settings", "Storage settings updated.")
        return {"ok": True}

    @app.post("/api/link")
    def link(request: Request, data: CloudInput):
        machine_only(request)
        if s.get("cloud:" + data.provider):
            raise HTTPException(409, "Account already linked. Disconnect it first.")
        try:
            creds = credentials(data)
            from .cloud import Remote

            b = Remote(data.provider, creds)
            try:
                b.call("about", fs=b.fs)
            finally:
                b.close()
        except (OSError, ValueError, subprocess.SubprocessError, httpx.HTTPError):
            if data.provider == "drive":
                raise HTTPException(
                    400,
                    "Google Drive connection failed. Check that Drive API is enabled and your account is allowed by the OAuth audience."
                    if data.driveClient is not None
                    else "Google Drive connection failed. For a 403 sign-in rate limit, cancel and select Personal OAuth client.",
                ) from None
            raise HTTPException(
                400,
                "Could not verify cloud access. Check credentials, authorization and network.",
            )
        s.set("cloud:" + data.provider, protect(json.dumps(creds).encode()))
        s.log("settings", "Cloud account linked.")
        return {"ok": True}

    @app.post("/api/unlink/{provider}")
    def unlink(request: Request, provider: Literal["mega", "drive"]):
        machine_only(request)
        if s.settings.active(provider, s.cameras()) or engine.clouds[provider].backend:
            raise HTTPException(
                409,
                "Unassign all cameras from this account, save and wait for disconnection first.",
            )
        s.run("DELETE FROM config WHERE k=?", ("cloud:" + provider,))
        s.run("DELETE FROM copies WHERE provider=?", (provider,))
        s.log("settings", "Cloud disconnected. Remote recordings left intact.")
        return {"ok": True}

    transfer = engine.transfer
    from .remote import install_remote

    install_remote(app, security, s, transfer, engine)

    @app.post("/api/import/{cid}")
    async def import_event(request: Request, cid: str, start: int):
        cam = s.cameras().get(cid)
        if not cam:
            raise HTTPException(400, "Choose a camera.")
        if start < time.time() - cam.days * 86400 or start > time.time() + 60:
            raise HTTPException(
                400, "Start time must be within the recording retention window."
            )
        size = int(request.headers.get("content-length", "0"))
        if not 0 < size <= 512_000_000:
            raise HTTPException(400, "Choose an MP4 up to 512 MB.")
        if not transfer.acquire(blocking=False):
            raise HTTPException(409, "Another clip is being imported.")
        part = None
        try:
            if s.rows("SELECT id FROM clips WHERE cam=? AND start=?", (cid, start)) or (
                cam.source == "live"
                and cam.enabled
                and start > time.time() - cam.seconds - 30
            ):
                raise HTTPException(
                    409,
                    "A clip already exists or the recorder is still writing that time window.",
                )
            used, free = await run_in_threadpool(s.storage)
            if min(s.settings.local_gb * 10**9 - used, free) < size * 2:
                raise HTTPException(409, "Insufficient recording space.")
            part = s.file(cid + "/inbox/" + secrets.token_hex(12) + ".upload")
            part.parent.mkdir(parents=True, exist_ok=True)
            received = 0
            async with asyncio.timeout(600):
                with part.open("xb") as f:
                    async for chunk in request.stream():
                        received += len(chunk)
                        if received > size:
                            raise HTTPException(400, "Size mismatch.")
                        f.write(chunk)
            if received != size:
                raise HTTPException(400, "Upload interrupted.")
            with av.open(
                str(part), format="mov", options={"protocol_whitelist": "file"}
            ) as media:
                if (
                    not media.streams.video
                    or media.streams.video[0].codec_context.name != "h264"
                ):
                    raise ValueError()
            await run_in_threadpool(finish, s, cid, part, start, cam, True)
            s.log("import", "Imported a Tapo app export.", cid)
            return {"ok": True}
        except (ValueError, av.FFmpegError):
            raise HTTPException(400, "Choose a playable H.264 MP4 export.")
        finally:
            if part:
                part.unlink(missing_ok=True)
            transfer.release()

    @app.get("/api/clips")
    def clips(
        cam: str = "", day: str = "", kind: str = "", before: int = 0, tie: int = 0
    ):
        cond = [
            "(local=1 OR p.state='ok' OR EXISTS(SELECT 1 FROM copies x WHERE x.clip=c.id AND x.state='ok'))"
        ]
        route, params = s.settings.route_sql()
        args = list(params)
        if cam:
            cond.append("cam=?")
            args.append(cam)
        if day:
            try:
                begin = dt.date.fromisoformat(day)
            except ValueError:
                raise HTTPException(400, "Invalid date")
            cond.append("start>=? AND start<?")
            args.extend(
                int(
                    dt.datetime.combine(
                        begin + dt.timedelta(days=n), dt.time()
                    ).timestamp()
                )
                for n in (0, 1)
            )
        if kind == "motion":
            cond.append("motion>0")
        if kind == "pin":
            cond.append("pin=1")
        if before:
            cond.append("(start<? OR (start=? AND c.id<?))")
            args.extend([before, before, tie])
        return s.rows(
            f"""SELECT c.*,p.state as backup,p.provider as backup_provider FROM clips c LEFT JOIN copies p
            ON p.clip=c.id AND {route} WHERE """
            + " AND ".join(cond)
            + " ORDER BY start DESC,c.id DESC LIMIT 96",
            args,
        )

    @app.post("/api/pin/{clip}")
    def pin(clip: int):
        with s.cloud_guard, s.guard:
            s.run("UPDATE clips SET pin=1-pin WHERE id=?", (clip,))
        return {"ok": True}

    conversion = threading.Lock()

    def compatibility(file):
        if file.stat().st_size > 128 * 1024 * 1024:
            raise HTTPException(413, "Use Save clip for larger recordings.")
        if not conversion.acquire(False):
            raise HTTPException(409, "A recording is already being converted.")
        try:
            with vault.budget:
                raw = (
                    vault.open_media(s, file)
                    if file.suffix == ".enc"
                    else file.read_bytes()
                )
            # Fragmented MP4 on stdout avoids any decrypted preview file on disk.
            result = subprocess.run(
                [
                    str(FFMPEG),
                    "-v",
                    "error",
                    "-nostdin",
                    "-threads",
                    "2",
                    "-fflags",
                    "+genpts+discardcorrupt",
                    "-protocol_whitelist",
                    "pipe",
                    "-f",
                    "mov",
                    "-i",
                    "pipe:0",
                    "-map",
                    "0:v:0",
                    "-map",
                    "0:a:0?",
                    "-vf",
                    "scale='min(960,iw)':-2,setsar=1",
                    "-pix_fmt",
                    "yuv420p",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-threads",
                    "2",
                    "-crf",
                    "24",
                    "-maxrate",
                    "1500k",
                    "-bufsize",
                    "3M",
                    "-g",
                    "30",
                    "-c:a",
                    "aac",
                    "-ar",
                    "44100",
                    "-b:a",
                    "96k",
                    "-movflags",
                    "+frag_keyframe+empty_moov+default_base_moof",
                    "-f",
                    "mp4",
                    "pipe:1",
                ],
                input=raw,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=240,
                creationflags=subprocess.CREATE_NO_WINDOW,
                check=True,
            )
            return Response(result.stdout, media_type="video/mp4")
        except (subprocess.SubprocessError, vault.InvalidTag):
            raise HTTPException(
                409, "Unable to prepare compatibility playback."
            ) from None
        finally:
            conversion.release()

    @app.get("/api/live/{cid}")
    def live_view(request: Request, cid: str):
        camera = s.cameras().get(cid)
        if not camera or camera.source != "live":
            raise HTTPException(404, "No local RTSP source.")
        preview = engine.previews.get(cid)
        if not camera.enabled or not preview:
            raise HTTPException(409, "Waiting for an active H.264 recording.")
        viewer = preview.subscribe()
        if not viewer:
            raise HTTPException(503, "Live view is busy. Try again shortly.")
        security.audit(request, "Live view", cid)

        async def chunks():
            checked = last = time.monotonic()
            try:
                while not viewer.done.is_set():
                    now = time.monotonic()
                    if now - last > 15:
                        break
                    if now - checked >= 1:
                        if not await run_in_threadpool(security.authenticate, request):
                            break
                        checked = now
                    try:
                        data = viewer.chunks.get_nowait()
                    except queue.Empty:
                        await asyncio.sleep(0.04)
                        continue
                    last = now
                    yield data
            finally:
                viewer.done.set()

        return StreamingResponse(chunks(), media_type="video/mp4")

    @app.get("/api/media/{clip}/{kind}")
    def media(
        request: Request,
        clip: int,
        kind: Literal["video", "thumb"],
        download: bool = False,
        compatible: bool = False,
    ):
        row = s.rows("SELECT * FROM clips WHERE id=?", (clip,))
        if row:
            file = s.file(row[0]["path"])
            if kind == "thumb":
                file = vault.thumbnail(file)
            if file.is_file():
                if kind == "video":
                    security.playback(request, clip, download)
                    if compatible and not download:
                        return compatibility(file)
                if file.suffix == ".enc":
                    return vault.serve(s, file, request, kind == "video", download)
                return FileResponse(file, filename=file.name if download else None)
        raise HTTPException(404, "No local copy")

    if (BASE / "ui" / "dist").exists():
        app.mount(
            "/", StaticFiles(directory=BASE / "ui" / "dist", html=True), name="ui"
        )
    return app
