"""Local-only backup control, cloud transport and automatic verification."""

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from contextlib import contextmanager
from functools import cached_property
from typing import Literal

from fastapi import HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, ValidationError

from .cloud import Remote
from .portable import (
    LIMIT,
    capture,
    encode,
    media_secret,
    open_snapshot,
    parse_key,
    printable,
    require_empty,
    restore,
    seal,
)
from .security import machine_only
from .store import DAY, protect, reveal

FOLDER = "TapoSync/System Backups"
NAME = re.compile(r"[0-9]{8}-[0-9]{6}Z-[a-f0-9]{12}-[a-f0-9]{16}\.tsb")
PROVIDERS = ("drive", "mega")


class Preferences(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    destination: Literal["drive", "mega", "both"] = "drive"
    enabled: bool = False
    catalogue: bool = True
    keep: Literal[3, 5, 10] = 5

    def targets(self):
        return PROVIDERS if self.destination == "both" else (self.destination,)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def filename(store):
    return (
        time.strftime("%Y%m%d-%H%M%SZ", time.gmtime())
        + "-"
        + store.installation[:12]
        + "-"
        + secrets.token_hex(8)
        + ".tsb"
    )


def read_remote(remote, row):
    if not 0 < row["size"] <= LIMIT:
        raise ValueError("Invalid size")
    return b"".join(remote.download(row))


def inspect_remote(remote, name, expected):
    if not NAME.fullmatch(name):
        raise ValueError("Invalid backup file")
    path = FOLDER + "/" + name
    meta = remote.stat(path)
    if not meta or not expected or meta.get("ID") != expected:
        raise ValueError("Backup changed")
    return {"remote": path, "size": meta["Size"], "identity": expected}


class Export:
    """Compress and validate at most once, even when sending to both drives."""

    def __init__(self, store, catalogue):
        self.data = capture(store, catalogue)
        self.key = reveal(store.get("backup-key"))
        check_key = hmac.digest(
            self.key, b"TapoSync configuration fingerprint", "sha256"
        )
        self.content = hmac.digest(check_key, encode(self.data), "sha256").hex()

    @cached_property
    def blob(self):
        data = seal(self.key, self.data)
        open_snapshot(self.key, data)
        return data


class Backups:
    def __init__(self, engine):
        self.engine = engine
        self.s = engine.s
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.since = None
        self.fingerprint = None
        self.preview = None
        self.retry = {}
        self.busy = False

    def prefs(self):
        return Preferences.model_validate_json(self.s.get("backup-prefs", "{}"))

    def state(self, p):
        return json.loads(self.s.get("backup-state:" + p, '{"versions":[]}'))

    def status(self):
        states = {}
        for p in PROVIDERS:
            st = self.state(p)
            versions = st["versions"]
            states[p] = {
                "last": versions[0]["created"] if versions else None,
                "verified": st.get("verified"),
                "error": st.get("error"),
                "count": len(versions),
            }
        return {
            "prefs": self.prefs().model_dump(),
            "ready": bool(self.s.get("backup-key")),
            "media": bool(self.s.get("archive_key")),
            "providers": states,
            "busy": self.busy,
            "requested": bool(self.s.get("backup-request")),
            "pending": self.since is not None,
        }

    @contextmanager
    def remote(self, p):
        if p not in PROVIDERS:
            raise ValueError("Unknown destination")
        token = self.s.get("cloud:" + p)
        if not token:
            raise HTTPException(409, "Connect the account under Cloud backup first.")
        worker = self.engine.clouds[p]
        if worker.pace.until > time.time():
            raise HTTPException(429, "Provider cooldown in progress. Try again later.")
        backend = worker.backend
        if backend is not None:
            yield backend
        else:
            # A backup-only destination need not be assigned to any camera.
            temporary = Remote(p, json.loads(reveal(token)))
            try:
                temporary.call("about", fs=temporary.fs)
                temporary.bandwidth(self.s.settings.upload_mbps * 125000)
                yield temporary
            finally:
                temporary.close()

    def save_state(self, p, st):
        self.s.set("backup-state:" + p, encode(st).decode())

    def rotate(self, remote, st, keep):
        # Only retire this installation's recorded, verified object IDs.
        while len(st["versions"]) > keep:
            item = st["versions"][-1]
            if (
                not NAME.fullmatch(item["name"])
                or item["name"].split("-")[2] != self.s.installation[:12]
            ):
                raise ValueError("Unmanaged backup")
            remote.remove(
                {
                    "remote": FOLDER + "/" + item["name"],
                    "identity": item["identity"],
                    "size": item["size"],
                }
            )
            st["versions"].pop()

    def put(self, p, st, opts, export, mark, now, manual):
        content = export.content
        same = st["versions"] and st.get("content") == content
        with self.remote(p) as remote:
            if same and not manual:
                last = st["versions"][0]
                if (
                    now - st.get("verified", 0) >= DAY
                    or st.get("error")
                    or len(st["versions"]) > opts.keep
                ):
                    try:
                        row = inspect_remote(remote, last["name"], last["identity"])
                        if digest(read_remote(remote, row)) != last["digest"]:
                            same = False
                        else:
                            st["verified"] = now
                    except ValueError:
                        same = False
            if not same or manual:
                name = filename(self.s)
                blob = export.blob
                path = FOLDER + "/" + name
                identity = remote.upload_buffer(blob, {"size": len(blob)}, path)
                row = {"remote": path, "identity": identity, "size": len(blob)}
                if not identity or read_remote(remote, row) != blob:
                    raise ValueError("Verification failed")
                st["versions"].insert(
                    0,
                    {
                        "name": name,
                        "identity": identity,
                        "size": len(blob),
                        "digest": digest(blob),
                        "created": now,
                    },
                )
                st.update(content=content, verified=now)
            st.update(mark=mark, checked=now, error="")
            self.save_state(p, st)
            self.rotate(remote, st, opts.keep)
            self.save_state(p, st)

    def tick(self):
        opts = self.prefs()
        requested = self.s.get("backup-request")
        if not (opts.enabled or requested):
            return
        now = int(time.time())
        mark = capture(self.s, opts.catalogue, fingerprint=True)
        if self.fingerprint != mark:
            self.fingerprint = mark
            self.since = now
        export = None
        deferred = False
        for p in opts.targets():
            st = self.state(p)
            token = self.s.get("cloud:" + p)
            account = digest(token) if token else None
            if account and st.get("account") != account:
                st = {"versions": [], "account": account}
            changed = st.get("mark") != mark
            if (
                not requested
                and changed
                and st["versions"]
                and self.since
                and now - self.since < 60
            ):
                deferred = True
                continue
            if not (
                requested
                or changed
                or st.get("error")
                or not token
                or len(st["versions"]) > opts.keep
                or now - st.get("verified", 0) >= DAY
                or (opts.catalogue and now - st.get("checked", 0) >= 6 * 3600)
            ):
                continue
            if self.retry.get(p, 0) > now and not requested:
                continue
            if self.engine.shutdown.is_set():
                return
            if (
                self.s.uploading
                and not requested
                and now - (self.since or st.get("checked", 0) + 6 * 3600) < 120
            ):
                deferred = True
                continue
            self.busy = True
            try:
                if not token:
                    raise HTTPException(409, "Connect this account under Cloud backup.")
                if export is None:
                    export = Export(self.s, opts.catalogue)
                self.put(
                    p,
                    st,
                    opts,
                    export,
                    mark,
                    now,
                    bool(requested),
                )
                self.retry.pop(p, None)
            except Exception as exc:  # noqa: BLE001 - isolate each provider and never log secrets
                message = (
                    exc.detail
                    if isinstance(exc, HTTPException)
                    else "Backup or verification failed. Check access, space and connection."
                )
                if message != st.get("error"):
                    self.s.log("warning", p + " system backup. " + message)
                st["error"] = message
                self.save_state(p, st)
                self.retry[p] = now + 300
        if requested:
            self.s.set("backup-request", 0)
        if not deferred:
            self.since = None

    def run(self):
        while not self.engine.shutdown.is_set():
            self.wake.clear()
            try:
                with self.lock:
                    try:
                        self.tick()
                    finally:
                        self.busy = False
                        if self.preview and self.preview[0] < time.monotonic():
                            self.preview = None
            except Exception as exc:  # noqa: BLE001 - keep the background worker available
                self.s.log(
                    "warning", f"System backup unavailable ({type(exc).__name__})."
                )
            for _ in range(15):
                if self.engine.shutdown.is_set() or self.wake.wait(1):
                    break

    def fetch(self, data):
        if data.get("file"):
            return base64.b64decode(data["file"], validate=True)
        with self.remote(data["provider"]) as remote:
            return read_remote(
                remote, inspect_remote(remote, data["name"], data["identity"])
            )

    def action(self, op, data, request, security):
        s = self.s
        saved = s.get("backup-key")
        if op == "key":
            if not saved:
                saved = protect(os.urandom(32))
                s.set("backup-key", saved)
            return {"key": printable(reveal(saved))}
        if op == "list":
            with self.remote(data["provider"]) as remote:
                result = remote.call(
                    "list", fs=remote.fs, remote=FOLDER, opt={"filesOnly": True}
                )
                rows = [
                    {"name": f["Name"], "size": f["Size"], "identity": f["ID"]}
                    for f in result["list"]
                    if NAME.fullmatch(f["Name"])
                    and f.get("ID")
                    and 0 < f["Size"] <= LIMIT
                ]
                return {"files": sorted(rows, key=lambda r: r["name"], reverse=True)}
        if op == "preview":
            require_empty(self.engine)
            blob = self.fetch(data)
            key = parse_key(data["key"])
            snap = open_snapshot(key, blob)
            ticket = secrets.token_hex(24)
            self.preview = (
                time.monotonic() + 600,
                request.state.sid,
                ticket,
                blob,
                s.settings.archive,
            )
            cat = snap.catalogue
            return {
                "ticket": ticket,
                "created": snap.created,
                "cameras": [
                    {
                        "name": d.camera.name,
                        "host": d.camera.host,
                        "source": d.camera.source,
                        "automatic": bool(d.auto or d.gap),
                    }
                    for d in snap.cameras.values()
                ],
                "profiles": len(snap.weekly.profiles),
                "archive": snap.settings.archive,
                "target": s.settings.archive,
                "providers": sorted({r[1] for r in cat.copies}) if cat else [],
                "copies": len(cat.copies) if cat else 0,
                "clips": len(cat.clips) if cat else 0,
                "kit": bool(
                    snap.encrypt
                    or cat
                    and any(r[4].endswith(".enc") for r in cat.clips)
                ),
                "ram": snap.settings.buffer_mb,
                "disk": snap.settings.local_gb,
                "free": s.free_space(),
            }
        if op == "restore":
            if security.lan or security.tailnet.enabled:
                raise HTTPException(409, "Disable LAN and Tailscale before restoring.")
            if (
                not self.preview
                or self.preview[0] < time.monotonic()
                or self.preview[1:3] != (request.state.sid, data.get("ticket"))
            ):
                raise HTTPException(409, "Preview the backup again.")
            if data.get("retired") is not True:
                raise HTTPException(
                    409, "Stop the original recorder before transferring its cameras."
                )
            _, _, _, blob, archive = self.preview
            snap = open_snapshot(parse_key(data["key"]), blob)
            media = media_secret(snap, data.get("kit", ""), data.get("kitPassword", ""))
            result = restore(
                self.engine, snap, archive, media, data.get("matchFiles") is True
            )
            self.preview = None
            return result
        if not saved:
            raise HTTPException(409, "Save your recovery key first.")
        if op == "settings":
            opts = Preferences.model_validate(data["prefs"])
            s.set("backup-prefs", opts.model_dump_json())
            self.retry.clear()
        elif op == "now":
            s.set("backup-request", 1)
        elif op == "download":
            blob = Export(s, self.prefs().catalogue).blob
            return Response(
                blob,
                media_type="application/octet-stream",
                headers={
                    "Content-Disposition": 'attachment; filename="' + filename(s) + '"'
                },
            )
        else:
            raise HTTPException(404, "Unknown backup command.")
        self.wake.set()
        return {"ok": True}

    def install(self, app, security):
        @app.get("/api/system-backup")
        def status(request: Request):
            machine_only(request)
            return self.status()

        @app.post("/api/system-backup/{op}")
        def control(request: Request, op: str, data: dict):
            machine_only(request)
            security.confirm(request, data)
            if not self.lock.acquire(blocking=False):
                raise HTTPException(409, "Backup busy. Try again shortly.")
            try:
                result = self.action(op, data, request, security)
                security.audit(request, "System backup", op)
                return result
            except HTTPException:
                raise
            except (ValueError, ValidationError, KeyError, TypeError):
                raise HTTPException(
                    400, "Check the recovery key, backup format and selected file."
                ) from None
            except Exception:  # noqa: BLE001 - do not expose provider or decryption details
                if op in ("preview", "restore"):
                    raise HTTPException(
                        400,
                        "Could not verify the backup. Check the recovery key, file and any media recovery kit.",
                    ) from None
                raise HTTPException(
                    503,
                    "Backup unavailable. Check your account, connection and backup folder.",
                ) from None
            finally:
                self.lock.release()
