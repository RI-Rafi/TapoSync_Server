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
from contextlib import nullcontext
from pathlib import Path
from typing import Literal

import av
import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from . import recordings, updates, vault, weekly
from .buffer import Scratch
from .engine import Engine
from .media import BASE, FFMPEG, finish
from .security import Access, local, machine_only
from .store import Camera, Settings, protect


class LocalClip(BaseModel):
    id: int = Field(strict=True, gt=0, lt=2**63)
    cam: str
    start: int = Field(strict=True, gt=0, lt=2**63)
    backed: bool = Field(strict=True)


class DeleteLocal(BaseModel):
    clips: list[LocalClip] = Field(min_length=1, max_length=96)


class CameraInput(Camera):
    user: str = Field(default="", max_length=128)
    password: str = Field(default="", max_length=256)


class WriterChoice(BaseModel):
    recording_engine: Literal["nut", "fmp4"]
    engine_fallback: bool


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
    recordings.install(app, engine, security)
    weekly.install(app, engine, security)
    updates.install(app, security)
    engine.backups.install(app, security)

    @app.get("/api/storage-activity")
    def storage_activity(period: Literal["1", "7", "14", "30", "6m", "1y"] = "30"):
        today = dt.date.today()
        if period in ("6m", "1y"):
            import calendar

            year, month = divmod(
                today.year * 12 + today.month - 1 - (6 if period == "6m" else 12), 12
            )
            start = dt.date(
                year, month + 1, min(today.day, calendar.monthrange(year, month + 1)[1])
            ) + dt.timedelta(days=1)
        else:
            start = today - dt.timedelta(days=int(period) - 1)
        return {
            "since": s.get("activity_since"),
            "start": start,
            "end": today,
            "rows": s.rows(
                """SELECT cam,source,
                SUM(CASE WHEN target='received' AND sd=0 THEN bytes ELSE 0 END) captured,
                SUM(CASE WHEN target='received' AND sd=1 THEN bytes ELSE 0 END) downloaded,
                SUM(CASE WHEN target='ssd' THEN bytes ELSE 0 END) ssd,
                SUM(CASE WHEN target='drive' THEN bytes ELSE 0 END) drive,
                SUM(CASE WHEN target='mega' THEN bytes ELSE 0 END) mega,
                SUM(CASE WHEN target IN ('drive','mega') AND sd=1 THEN bytes ELSE 0 END) sd_cloud
                FROM activity_daily WHERE day BETWEEN ? AND ? GROUP BY cam,source ORDER BY cam,source""",
                (start.isoformat(), today.isoformat()),
            ),
        }

    @app.get("/api/state")
    def state(request: Request):
        now = int(time.time())
        cfg = s.settings
        clouds = {
            p: {
                **worker.snapshot(),
                "policy": cfg.account(p),
                "byCamera": {},
                "limit": cfg.account(p).cloud_gb,
                "reserve": cfg.account(p).cloud_reserve,
            }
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
        routes = {
            r["cam"]: r["since"]
            for r in s.rows("SELECT cam,since FROM cloud_routes WHERE since>0")
        }
        for cid, cam in s.cameras().items():
            rec = s.rows(
                """SELECT count(*) AS total,coalesce(sum(size),0) AS size,
                coalesce(sum(CASE WHEN start>=? THEN size END),0) AS daily,
                max(id) AS latest,min(start) AS oldest FROM clips WHERE cam=? AND local=1""",
                (now - 86400, cid),
            )[0]
            latest = s.rows(
                """SELECT id FROM clips WHERE cam=? AND (local=1 OR buffered=1 OR
                EXISTS(SELECT 1 FROM copies WHERE clip=clips.id AND state='ok'))
                ORDER BY start DESC LIMIT 1""",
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
                    "engine_warning": cid in s.engine_faults,
                    "route_since": routes.get(cid, 0),
                    "limit": cam.speed(now),
                }
            )
            if cam.source == "live" and s.get("gap:" + cid):
                pending = s.rows(
                    "SELECT count(*) AS count,coalesce(sum(end-start),0) AS seconds,min(start) AS oldest FROM sd_gaps WHERE cam=?",
                    (cid,),
                )[0]
                cameras[-1]["recovery"] = {
                    **engine.gap_state.get(
                        cid, {"status": "Monitoring live recording"}
                    ),
                    **pending,
                }
        return {
            "now": now,
            "recorderTime": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now)),
            "exports": recordings.options(s, security, request),
            "started": engine.started,
            "settings": cfg,
            "buffer": s.pool.snapshot(),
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

    @app.post("/api/cameras/{cid}/engine")
    def writer(request: Request, cid: str, data: WriterChoice):
        machine_only(request)
        with s.recovery_guard, s.cloud_guard:
            cfg = s.cameras().get(cid)
            if not cfg or cfg.source != "live":
                raise HTTPException(400, "Select a Local RTSP camera.")
            s.save(cid, cfg.model_copy(update=data.model_dump()))
            s.log("settings", "Recording engine preferences saved.", cid)
        return {"ok": True}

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
        with s.recovery_guard, s.cloud_guard:
            s.save(cid, Camera.model_validate(data.model_dump()), auth)
            if cid in cameras and s.get("gap:" + cid):
                from .gaps import forget

                old = cameras[cid]
                with s.mutex, s.db as db:
                    if (
                        data.source != "live"
                        or old.host != data.host
                        or old.model != data.model
                    ):
                        forget(db, cid)
                        engine.gap_state.pop(cid, None)
                    elif not data.enabled or not old.enabled:
                        db.execute("DELETE FROM config WHERE k=?", ("gapedge:" + cid,))
            s.pool.resize()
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
        bounds = s.pool.limits()
        if (
            data.buffer_mb != s.settings.buffer_mb
            and not bounds["min"] <= data.buffer_mb <= bounds["max"]
        ):
            raise HTTPException(
                400, "RAM availability changed. Review the buffer size in Storage."
            )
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
                or s.rows("SELECT id FROM clips WHERE local=1 OR buffered=1 LIMIT 1")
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
        try:
            s.set("settings", data.model_dump_json())
        except OSError:
            raise HTTPException(
                409,
                "Could not save pending RAM footage. Check local storage and retry the change.",
            ) from None
        for wake in s.pool.wake.values():
            wake.set()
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

    @app.post("/api/clear-queue/{provider}")
    def clear_queue(request: Request, provider: Literal["mega", "drive"]):
        machine_only(request)
        try:
            skipped = engine.clouds[provider].clear_queue()
        except OSError:
            raise HTTPException(
                409,
                "Could not save pending RAM clips to disk. Check storage and retry.",
            ) from None
        security.audit(request, "Cleared upload queue", f"{provider} · {skipped} clips")
        return {"ok": True, "skipped": skipped}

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
        sink = None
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
            if cam.storage_mode != "local":
                sink = Scratch(s.pool, part)
            received = 0
            async with asyncio.timeout(600):
                with nullcontext(sink) if sink else part.open("xb") as f:
                    async for chunk in request.stream():
                        received += len(chunk)
                        if received > size:
                            raise HTTPException(400, "Size mismatch.")
                        f.write(chunk)
            if received != size:
                raise HTTPException(400, "Upload interrupted.")
            if sink:
                sink.seek(0)
            with av.open(
                sink or str(part), format="mov", options={"protocol_whitelist": "file"}
            ) as media:
                if (
                    not media.streams.video
                    or media.streams.video[0].codec_context.name != "h264"
                ):
                    raise ValueError()
            await run_in_threadpool(finish, s, cid, sink or part, start, cam, True)
            s.log("import", "Imported a Tapo app export.", cid)
            return {"ok": True}
        except (ValueError, av.FFmpegError):
            raise HTTPException(400, "Choose a playable H.264 MP4 export.")
        finally:
            if sink:
                sink.close()
            if part:
                part.unlink(missing_ok=True)
            transfer.release()

    available = """(c.local=1 OR c.buffered=1 OR EXISTS(
        SELECT 1 FROM copies x WHERE x.clip=c.id AND x.state='ok'))"""

    def archive_filter(cam, kind, day="", month=""):
        cond = [available]
        args = []
        if cam:
            cond.append("cam=?")
            args.append(cam)
        if day or month:
            try:
                begin = dt.date.fromisoformat(day or month + "-01")
                end = (
                    (begin + dt.timedelta(days=31)).replace(day=1)
                    if month
                    else begin + dt.timedelta(days=1)
                )
                args.extend(
                    int(dt.datetime.combine(d, dt.time()).timestamp())
                    for d in (begin, end)
                )
            except (ValueError, OverflowError, OSError):
                raise HTTPException(400, "Invalid date")
            cond.append("start>=? AND start<?")
        if kind == "motion":
            cond.append("motion>0")
        if kind == "recovered":
            cond.append("recovered>0")
        if kind == "pin":
            cond.append("pin=1")
        return cond, args

    @app.get("/api/recording-days")
    def recording_days(cam: str = "", kind: str = "", month: str = ""):
        today = dt.date.today().isoformat()
        month = month or today[:7]
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}", month):
            raise HTTPException(400, "Invalid month")
        cond, args = archive_filter(cam, kind, month=month)
        rows = s.rows(
            """SELECT date(start,'unixepoch','localtime') AS day,count(*) AS total
               FROM clips c WHERE """
            + " AND ".join(cond)
            + " GROUP BY day",
            args,
        )
        return {
            "month": month,
            "today": today,
            "days": {r["day"]: r["total"] for r in rows},
        }

    @app.get("/api/clips")
    def clips(
        cam: str = "",
        day: str = "",
        kind: str = "",
        before: int = 0,
        tie: int = 0,
        at: str = "",
        after: int = 0,
        limit: int = 96,
    ):
        if (
            not 1 <= limit <= 96
            or (before and (at or after))
            or not all(0 <= value < 2**63 for value in (before, after, tie))
        ):
            raise HTTPException(400, "Invalid recording cursor.")
        route, params = s.settings.route_sql()
        cond, args = archive_filter(cam, kind, day=day)
        query = f"""SELECT c.*,p.state as backup,p.provider as backup_provider,
            (SELECT group_concat(provider) FROM copies x WHERE x.clip=c.id AND x.state='ok') AS providers
            FROM clips c LEFT JOIN copies p
            ON p.clip=c.id AND {route} WHERE """ + " AND ".join(cond)

        def page(extra, values, forward, count):
            order = "ASC" if forward else "DESC"
            return s.rows(
                query + extra + f" ORDER BY c.start {order},c.id {order} LIMIT ?",
                [*params, *args, *values, count],
            )

        if at:
            if not day or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", at):
                raise HTTPException(400, "Choose a date and time in HH:MM format.")
            pivot = int(
                dt.datetime.combine(
                    dt.date.fromisoformat(day), dt.time.fromisoformat(at)
                ).timestamp()
            )
        if after:
            rows = page(" AND (c.start,c.id)>(?,?)", [after, tie], True, limit)
        elif at:
            # Both halves use the same filters and the server's calendar day.
            rows = page(" AND c.start<?", [pivot], False, min(2, limit))[::-1]
            rows += page(" AND c.start>=?", [pivot], True, limit - len(rows))
        elif before:
            rows = page(" AND (c.start,c.id)<(?,?)", [before, tie], False, limit)
        else:
            rows = page("", [], False, limit)
        for row in rows:
            row["wall"] = time.strftime(
                "%Y-%m-%dT%H:%M:%S", time.localtime(row["start"])
            )
        return rows

    @app.post("/api/delete-local")
    def delete_local(request: Request, data: DeleteLocal):
        machine_only(request)
        removed = 0
        for item in data.clips:
            try:
                removed += s.delete_local(item.id, item.cam, item.start, item.backed)
            except (OSError, ValueError):
                # Open files and offline volumes must retain their catalog entry.
                continue
        skipped = len(data.clips) - removed
        s.log(
            "storage",
            f"Deleted {removed} local videos. Skipped {skipped}. Cloud copies unchanged.",
        )
        return {"removed": removed, "skipped": skipped}

    @app.post("/api/pin/{clip}")
    def pin(clip: int):
        with s.cloud_guard, s.guard:
            pending = s.rows(
                "SELECT path FROM clips WHERE id=? AND buffered=1", (clip,)
            )
            if pending:
                s.pool.spill(pending[0]["path"])
            s.run("UPDATE clips SET pin=1-pin, fallback=0 WHERE id=?", (clip,))
        return {"ok": True}

    conversion = threading.Lock()

    def compatibility(file, data=None):
        if (len(data) if data is not None else file.stat().st_size) > 128 * 1024 * 1024:
            raise HTTPException(413, "Use Save clip for larger recordings.")
        if not conversion.acquire(False):
            raise HTTPException(409, "A recording is already being converted.")
        try:
            with vault.budget:
                raw = (
                    data
                    if data is not None
                    else vault.open_media(s, file)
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
    async def live_view(request: Request, cid: str):
        camera = (await run_in_threadpool(s.cameras)).get(cid)
        if not camera or camera.source not in ("live", "direct"):
            raise HTTPException(404, "Live view unavailable.")
        remote = camera.source == "direct"
        if remote:
            from .remote_live import subscribe

            preview, viewer = await run_in_threadpool(subscribe, s, cid, camera.audio)
        else:
            preview = engine.previews.get(cid)
            if camera.enabled and not preview and not s.weekly.live(cid, time.time()):
                from .preview import Preview

                preview = engine.previews.setdefault(cid, Preview())
            if not camera.enabled or not preview:
                raise HTTPException(409, "Waiting for an active H.264 recording.")
            viewer = preview.subscribe()
        if not viewer:
            raise HTTPException(503, "Live view is busy. Try again shortly.")

        def release():
            if remote:
                preview.release(viewer)
            else:
                viewer.done.set()

        def authorized():
            return security.authenticate(request) and (not remote or preview.valid())

        try:
            await run_in_threadpool(security.audit, request, "Live view", cid)
            if remote:
                # Keep HTTP errors actionable until a media stream exists.
                started = checked = time.monotonic()
                while viewer.chunks.empty():
                    if viewer.done.is_set():
                        raise HTTPException(*preview.failure)
                    now = time.monotonic()
                    if now - started > 35:
                        raise HTTPException(
                            409, "Waiting for the camera or an SD transfer. Retrying…"
                        )
                    if await request.is_disconnected():
                        raise HTTPException(499, "Viewer disconnected.")
                    if now - checked >= 1:
                        if not await run_in_threadpool(authorized):
                            raise HTTPException(403, "Live access ended.")
                        checked = now
                    await asyncio.sleep(0.08)
                if not await run_in_threadpool(authorized):
                    raise HTTPException(403, "Live access ended.")
        except BaseException:
            release()
            raise

        async def chunks():
            checked = last = time.monotonic()
            try:
                while not viewer.done.is_set():
                    now = time.monotonic()
                    if now - last > 15:
                        break
                    if now - checked >= 1:
                        if not await run_in_threadpool(authorized):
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
                release()

        return StreamingResponse(chunks(), media_type="video/mp4")

    @app.get("/api/media/{clip}/{kind}")
    def media(
        request: Request,
        clip: int,
        kind: Literal["video", "thumb"],
        download: bool = False,
        compatible: bool = False,
        timeline: bool = False,
        cam: str = "",
        start: int | None = None,
    ):
        rows = s.rows("SELECT * FROM clips c WHERE id=? AND " + available, (clip,))
        if not rows:
            raise HTTPException(404, "Recording unavailable.")
        row = rows[0]
        if (cam and cam != row["cam"]) or (start is not None and start != row["start"]):
            raise HTTPException(404, "Recording changed. Refresh Recordings.")
        name = Path(row["path"])
        if kind == "video":
            security.playback(request, clip, download)
            if timeline and not download and not compatible:
                if row["size"] > 48 * 1024**2:
                    raise HTTPException(
                        413, "Use the standard player for larger clips."
                    )
                with recordings.playback_budget:
                    return recordings.fragment(recordings.read_clip(engine, row))
        try:
            file = s.file(row["path"])
            if kind == "thumb":
                file = vault.thumbnail(file)
            if (kind == "thumb" or row["local"]) and file.is_file():
                if kind == "video" and compatible and not download:
                    return compatibility(file)
                if file.suffix == ".enc":
                    return vault.serve(s, file, request, kind == "video", download)
                return FileResponse(file, filename=file.name if download else None)
        except OSError:
            pass
        if kind == "thumb":
            raise HTTPException(404, "Thumbnail unavailable.")

        def respond(raw):
            try:
                if name.suffix == ".enc":
                    raw = vault.decrypt(s, raw)
            except vault.InvalidTag:
                raise HTTPException(409, "Recording failed its integrity check.")
            if compatible and not download:
                return compatibility(name, raw)
            return vault.serve_bytes(
                raw, name.name.removesuffix(".enc"), request, True, download
            )

        with s.guard:
            pending = s.pool.held.get(row["path"])
        if pending:
            return respond(pending[1])
        backups = list(recordings.backups(engine, row))
        for worker, item in backups:
            try:
                if name.suffix == ".enc" or (compatible and not download):
                    if compatible and not download and row["size"] > 128 * 1024**2:
                        raise HTTPException(413, "Use Save clip for larger recordings.")
                    with vault.budget, worker.playback(item) as chunks:
                        raw = b"".join(chunks)
                    return respond(raw)
                region = vault.byte_range(row["size"], name.name, request, download)
                if isinstance(region, Response):
                    return region
                start, end, status, headers = region
                headers["Content-Length"] = str(end - start + 1)

                def stream(
                    worker=worker, item=item, start=start, end=end, status=status
                ):
                    with worker.playback(
                        item, start, end if status == 206 else None
                    ) as chunks:
                        yield from chunks

                chunks = stream()
                head = next(chunks)

                async def send(head=head, chunks=chunks):
                    from starlette.concurrency import iterate_in_threadpool

                    try:
                        yield head
                        async for block in iterate_in_threadpool(chunks):
                            yield block
                    finally:
                        await run_in_threadpool(chunks.close)

                return StreamingResponse(
                    send(), status_code=status, headers=headers, media_type="video/mp4"
                )
            except (
                OSError,
                ValueError,
                httpx.HTTPError,
                StopIteration,
                subprocess.SubprocessError,
            ):
                continue
        if backups:
            raise HTTPException(
                503, "Cloud copy unavailable. Check account access and connectivity."
            )
        raise HTTPException(404, "Recording unavailable.")

    if (BASE / "ui" / "dist").exists():
        app.mount(
            "/", StaticFiles(directory=BASE / "ui" / "dist", html=True), name="ui"
        )
    return app
