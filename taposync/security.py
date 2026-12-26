"""Dashboard authentication is independent of the unattended capture workers."""

import hashlib
import ipaddress
import json
import os
import re
import secrets
import threading
import time

import psutil
from cryptography.exceptions import InvalidKey
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from .store import protect, reveal
from .tailnet import SCOPE, Tailnet, tail_address

PRIVATE = tuple(
    ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)
COOKIE = "taposync_session"
DEVICE = "taposync_browser"
PUBLIC = {"/api/access", "/api/setup", "/api/login"}


def private(addr):
    try:
        ip = ipaddress.IPv4Address(addr)
        return any(ip in net for net in PRIVATE)
    except ValueError:
        return False


def local(request):
    return (
        request.client.host == "127.0.0.1"
        and request.url.hostname == "127.0.0.1"
        and request.url.scheme == "http"
    )


def machine_only(request):
    if not local(request):
        raise HTTPException(403, "Use the dashboard on the recorder laptop.")


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def token():
    return secrets.token_urlsafe(32)


def hasher(salt):
    return Argon2id(salt=salt, length=32, iterations=3, lanes=2, memory_cost=65536)


def new_password(password):
    if (
        not isinstance(password, str)
        or not 15 <= len(password) <= 256
        or len(password.strip()) < 15
    ):
        raise HTTPException(400, "Use 15–256 characters for your master password.")
    return hasher(os.urandom(16)).derive_phc_encoded(password.encode())


def listeners():
    """List only this recorder and its children. No probes or external requests."""
    items = []
    root = psutil.Process()
    for proc in [root, *root.children(recursive=True)]:
        try:
            for c in proc.net_connections(kind="inet"):
                if c.status != psutil.CONN_LISTEN:
                    continue
                addr, port = c.laddr[:2]
                items.append(
                    {
                        "app": "Dashboard" if proc.pid == root.pid else proc.name(),
                        "address": addr,
                        "port": port,
                        "loopback": ipaddress.ip_address(addr).is_loopback,
                    }
                )
        except psutil.NoSuchProcess:
            continue
        except psutil.AccessDenied:
            return None
    return items


def ticket(store):
    if store.get("owner"):
        return ""
    with store.mutex:
        if not store.get("setup_ticket"):
            store.set("setup_ticket", protect(token().encode()))
        return reveal(store.get("setup_ticket")).decode()


class Access:
    def __init__(self, s, lan):
        self.s = s
        self.lan = lan
        if lan and not private(lan):
            raise ValueError("LAN requires a specific RFC 1918 address")
        self.lock = threading.RLock()
        self.sessions = {}
        self.tailnet = Tailnet(self)
        self.played = {}
        self.rate_lock = threading.Lock()
        self.setup = ticket(s)
        s.run("DELETE FROM config WHERE k='pair'")
        s.run("""CREATE TABLE IF NOT EXISTS browsers(
                id TEXT PRIMARY KEY,secret TEXT UNIQUE,name TEXT,ip TEXT,status TEXT,seen INTEGER)""")
        s.run("""CREATE TABLE IF NOT EXISTS audit(
                id INTEGER PRIMARY KEY,ts INTEGER,ip TEXT,browser TEXT,action TEXT,detail TEXT)""")
        s.run("CREATE INDEX IF NOT EXISTS time_audit ON audit(ts)")
        s.run("DELETE FROM audit WHERE ts<?", (int(time.time()) - 90 * 86400,))

    def audit(self, r, action, detail=""):
        name = getattr(r.state, "name", "")
        self.s.run(
            "INSERT INTO audit(ts,ip,browser,action,detail) VALUES(?,?,?,?,?)",
            (int(time.time()), r.client.host, name, action, detail),
        )

    def playback(self, r, clip, download):
        now = time.monotonic()
        key = (r.state.sid, clip)
        if download or key not in self.played or self.played[key] < now - 30:
            self.audit(r, "Download" if download else "Playback", f"Clip {clip}")
        if len(self.played) > 1024:
            self.played.clear()
        self.played[key] = now

    def verify(self, r, password, email=None):
        # One expensive password check at a time. Throttle failures across restarts.
        if not self.rate_lock.acquire(timeout=2):
            raise HTTPException(429, "Wait a moment before trying again.")
        try:
            now = int(time.time())
            fails = self.s.rows(
                """SELECT count(*) AS total,sum(ip=?) AS here FROM audit
              WHERE action='Failed authentication' AND ts>?""",
                (r.client.host, now - 300),
            )[0]
            if (fails["here"] or 0) >= 5 or (fails["total"] >= 30 and not local(r)):
                raise HTTPException(
                    429, "Too many failed attempts. Wait five minutes and try again."
                )
            data = self.s.get("owner")
            if not data:
                raise HTTPException(403, "Complete setup on the recorder first.")
            owner = json.loads(data)
            valid = False
            if isinstance(password, str) and 0 < len(password) <= 256:
                try:
                    Argon2id.verify_phc_encoded(password.encode(), owner["phc"])
                    valid = email is None or (
                        isinstance(email, str)
                        and email.strip().casefold() == owner["email"]
                    )
                except InvalidKey:
                    pass
            if not valid:
                self.audit(r, "Failed authentication")
                raise HTTPException(401, "Email or master password is incorrect.")
        finally:
            self.rate_lock.release()

    def authenticate(self, r):
        sid = digest(r.cookies.get(COOKIE, ""))
        with self.lock:
            obj = self.sessions.get(sid)
            if (
                not obj
                or obj["ip"] != r.client.host
                or obj["browser"] != digest(r.cookies.get(DEVICE, ""))
            ):
                return False
            r.state.sid = sid
            r.state.device = obj["id"]
            r.state.name = obj["name"]
            now = time.monotonic()
            if obj["last"] + self.idle() * 60 <= now or obj["start"] + 43200 <= now:
                del self.sessions[sid]
                self.audit(r, "Session expired")
                return False
            return True

    def idle(self):
        return int(self.s.get("idle", 15))

    def device(self, r, data):
        if SCOPE in r.scope and not self.tailnet.accepts(r):
            raise HTTPException(403, "Tailscale access stopped.")
        raw = r.cookies.get(DEVICE, "")
        rows = self.s.rows(
            "SELECT * FROM browsers WHERE secret=? AND ip=?",
            (digest(raw), r.client.host),
        )
        if rows:
            d = rows[0]
        else:
            raw = token()
            name = str(data.get("name", "")).strip()[:48] or (
                "Recorder browser"
                if local(r)
                else "Tailscale browser"
                if SCOPE in r.scope
                else "LAN browser"
            )
            d = {
                "id": secrets.token_hex(12),
                "name": name,
                "status": "approved" if local(r) else "pending",
            }
            self.s.run(
                "INSERT INTO browsers VALUES(?,?,?,?,?,?)",
                (
                    d["id"],
                    digest(raw),
                    name,
                    r.client.host,
                    d["status"],
                    int(time.time()),
                ),
            )
            r.state.name = name
            self.audit(
                r,
                "Device registered" if local(r) else "Device approval requested",
                d["id"][-6:],
            )
        r.state.name = d["name"]
        is_lan = not local(r)
        if d["status"] != "approved":
            response = JSONResponse(
                {
                    "pending": True,
                    "code": d["id"][-6:],
                    "revoked": d["status"] == "revoked",
                }
            )
        else:
            self.s.run(
                "UPDATE browsers SET seen=? WHERE id=?", (int(time.time()), d["id"])
            )
            self.sessions.pop(digest(r.cookies.get(COOKIE, "")), None)
            value = token()
            now = time.monotonic()
            self.sessions[digest(value)] = {
                "ip": r.client.host,
                "id": d["id"],
                "name": d["name"],
                "browser": digest(raw),
                "last": now,
                "start": now,
            }
            response = JSONResponse({"ok": True})
            response.set_cookie(
                COOKIE,
                value,
                path="/api",
                secure=is_lan,
                httponly=True,
                samesite="strict",
            )
            self.audit(r, "Signed in")
        response.set_cookie(
            DEVICE,
            raw,
            path="/api",
            secure=is_lan,
            httponly=True,
            samesite="strict",
            max_age=31536000,
        )
        return response

    def owner_device(self, r):
        chosen = self.s.get("change_device")
        return r.state.device == chosen if chosen else local(r)

    def confirm(self, r, data):
        with self.lock:
            if not self.authenticate(r):
                raise HTTPException(401, "Sign in again.")
            self.verify(r, data.get("confirmPassword"))

    def install(self, app):
        s = self.s

        @app.middleware("http")
        async def guard(r: Request, call_next):
            here = local(r)
            if SCOPE in r.scope:
                if not self.tailnet.accepts(r):
                    return JSONResponse(
                        {"detail": "Unrecognized Tailscale connection."}, 403
                    )
            elif not here and not (
                self.lan
                and r.url.scheme == "https"
                and r.url.hostname == self.lan
                and private(r.client.host)
            ):
                return JSONResponse({"detail": "Unrecognized host or network."}, 403)
            path = r.url.path
            if path.startswith("/api/"):
                if path.startswith("/api/system-backup") and (
                    not here or SCOPE in r.scope
                ):
                    return JSONResponse({"detail": "Use the recorder laptop."}, 403)
                if SCOPE not in r.scope and (
                    path == "/api/tailnet-export"
                    or path.startswith("/api/recording-download/")
                ):
                    return JSONResponse({"detail": "Tailscale access required."}, 403)
                origin = r.headers.get("origin")
                if (origin and origin != str(r.base_url).rstrip("/")) or r.headers.get(
                    "sec-fetch-site", "same-origin"
                ) not in ("same-origin", "none"):
                    return JSONResponse({"detail": "Cross-origin request denied."}, 403)
                if r.method != "GET" and r.headers.get("x-taposync") != "1":
                    return JSONResponse({"detail": "Missing request header."}, 403)
                if path not in PUBLIC and not self.authenticate(r):
                    return JSONResponse({"detail": "Sign in again."}, 401)
                if r.method == "POST" and not path.startswith("/api/import/"):
                    if not r.headers.get("content-type", "").startswith(
                        "application/json"
                    ):
                        return JSONResponse({"detail": "Expected JSON."}, 415)
                    size = r.headers.get("content-length", "")
                    if "transfer-encoding" in r.headers or not size.isdecimal():
                        return JSONResponse({"detail": "Content length required."}, 411)
                    limit = (
                        23 * 1024**2 if path == "/api/system-backup/preview" else 32768
                    )
                    if (
                        len(size) > len(str(limit))
                        or int(size) > limit
                        or len(await r.body()) > limit
                    ):
                        return JSONResponse({"detail": "Request too large."}, 413)
                if path.startswith(
                    ("/api/cameras/", "/api/unlink/", "/api/pin/", "/api/clear-queue/")
                ) or path in (
                    "/api/link",
                    "/api/settings",
                    "/api/remote/enable",
                    "/api/delete-local",
                    "/api/save-recordings",
                ):
                    try:
                        if not path.startswith("/api/pin/"):
                            machine_only(r)
                        data = await r.json()
                        if not isinstance(data, dict):
                            return JSONResponse({"detail": "Invalid data."}, 400)
                        await run_in_threadpool(self.confirm, r, data)
                    except ValueError:
                        return JSONResponse({"detail": "Invalid data."}, 400)
                    except HTTPException as exc:
                        return JSONResponse({"detail": exc.detail}, exc.status_code)
            response = await call_next(r)
            response.headers["Cache-Control"] = "no-store"
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; media-src 'self' blob:; frame-ancestors 'none'; object-src 'none'; base-uri 'none'; form-action 'self'"
            )
            response.headers["Referrer-Policy"] = "no-referrer"
            response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
            if (
                r.method == "POST"
                and 200 <= response.status_code < 300
                and path.startswith(
                    (
                        "/api/cameras/",
                        "/api/settings",
                        "/api/link",
                        "/api/unlink/",
                        "/api/pin/",
                        "/api/delete-local",
                        "/api/import/",
                    )
                )
            ):
                self.audit(r, "Change saved", path[5:])
            return response

        @app.get("/api/access")
        def access(request: Request):
            return {
                "setup": not bool(s.get("owner")),
                "local": local(request),
                "signed": self.authenticate(request),
            }

        @app.post("/api/setup")
        def setup(request: Request, data: dict):
            machine_only(request)
            with self.lock:
                if s.get("owner"):
                    raise HTTPException(409, "A login already exists.")
                if not self.setup or not secrets.compare_digest(
                    str(data.get("ticket", "")).encode(), self.setup.encode()
                ):
                    raise HTTPException(
                        403,
                        "Open the dashboard from the recorder tray icon to finish setup.",
                    )
                email = str(data.get("email", "")).strip().casefold()
                if len(email) > 254 or not re.fullmatch(
                    r"[^@\s]+@[^@\s]+\.[^@\s]+", email
                ):
                    raise HTTPException(400, "Enter a valid email.")
                phc = new_password(data.get("password"))
                s.set("owner", json.dumps({"email": email, "phc": phc}))
                self.setup = ""
                s.run("DELETE FROM config WHERE k='setup_ticket'")
                self.audit(request, "Master login created")
                return self.device(request, data)

        @app.post("/api/login")
        def login(request: Request, data: dict):
            with self.lock:
                self.verify(request, data.get("password"), data.get("email") or "")
                return self.device(request, data)

        @app.post("/api/activity")
        def activity(request: Request):
            with self.lock:
                if self.authenticate(request):
                    self.sessions[request.state.sid]["last"] = time.monotonic()
            return {"ok": True}

        @app.post("/api/logout")
        def logout(request: Request):
            with self.lock:
                self.sessions.pop(request.state.sid, None)
            self.audit(request, "Signed out")
            res = JSONResponse({"ok": True})
            res.delete_cookie(COOKIE, path="/api")
            return res

        @app.get("/api/security")
        def status(request: Request):
            here = local(request)
            devices = s.rows(
                "SELECT id,name,ip,status,seen FROM browsers ORDER BY seen DESC"
            )
            selected = s.get("change_device", "")
            for device in devices:
                device["tailscale"] = tail_address(device["ip"])
            return {
                "email": json.loads(s.get("owner"))["email"],
                "idle": self.idle(),
                "encrypted": bool(s.get("encrypt")),
                "hasKey": bool(s.get("archive_key")),
                "current": request.state.device,
                "local": here,
                "ip": request.client.host,
                "canChange": self.owner_device(request),
                "selected": selected,
                "trusted": next(
                    (d["ip"] for d in devices if d["id"] == selected), "127.0.0.1"
                ),
                "devices": devices if here else [],
                "lan": self.lan,
                "tailscale": self.tailnet.status() if here else None,
                "exportFolder": s.get("export-folder", "") if here else "",
                "folderApproved": bool(here and s.get("export-approved")),
                "ports": listeners() if here else [],
                "audit": s.rows("SELECT * FROM audit ORDER BY id DESC LIMIT 120")
                if here
                else [],
            }

        @app.get("/api/security/tailscale-certificate")
        def tailscale_certificate(request: Request):
            machine_only(request)
            with self.lock:
                site = self.tailnet.current
                if not site or not site.ready():
                    raise HTTPException(409, "Tailscale HTTPS is not listening.")
                return Response(
                    site.cert,
                    media_type="application/pkix-cert",
                    headers={
                        "Content-Disposition": 'attachment; filename="TapoSync-Tailscale.cer"'
                    },
                )

        @app.post("/api/security/{action}")
        def manage(action: str, request: Request, data: dict):
            with self.lock:
                if action != "password":
                    machine_only(request)
                elif not self.owner_device(request):
                    raise HTTPException(
                        403, "Only the selected laptop may change the password."
                    )
                self.confirm(request, data)
                if action == "password":
                    owner = json.loads(s.get("owner"))
                    if data.get("password") == data.get("confirmPassword"):
                        raise HTTPException(400, "Choose a different password.")
                    owner["phc"] = new_password(data.get("password"))
                    s.set("owner", json.dumps(owner))
                    self.sessions.clear()
                    self.audit(request, "Password changed. All sessions closed.")
                elif action == "export-folder" and isinstance(
                    data.get("enabled"), bool
                ):
                    from .recordings import approve_folder

                    approve_folder(self, data)
                    self.audit(
                        request,
                        "Tailscale export folder approved"
                        if data["enabled"]
                        else "Tailscale export folder revoked",
                    )
                elif action == "tailscale" and isinstance(data.get("enabled"), bool):
                    self.tailnet.configure(data["enabled"])
                    if not data["enabled"]:
                        s.set("export-approved", "")
                    self.audit(
                        request,
                        "Tailscale access enabled"
                        if data["enabled"]
                        else "Tailscale access disabled",
                    )
                elif action == "idle" and data.get("minutes") in [1, 5, 10, 15, 30, 60]:
                    s.set("idle", int(data["minutes"]))
                    self.audit(request, "Lock timer updated")
                elif action in ("approve", "revoke", "select"):
                    did = data.get("device", "")
                    if action == "select" and not did:
                        s.set("change_device", "")
                        self.audit(request, "Password changes restricted to recorder")
                        return {"ok": True}
                    rows = s.rows("SELECT * FROM browsers WHERE id=?", (did,))
                    if not rows:
                        raise HTTPException(404, "Unknown device.")
                    d = rows[0]
                    if action == "select":
                        if d["status"] != "approved" or not private(d["ip"]):
                            raise HTTPException(400, "Select an approved LAN device.")
                        s.set("change_device", did)
                    else:
                        if did == request.state.device:
                            raise HTTPException(400, "Use Lock for this browser.")
                        new = "approved" if action == "approve" else "revoked"
                        s.run("UPDATE browsers SET status=? WHERE id=?", (new, did))
                        if new == "revoked":
                            if s.get("change_device") == did:
                                s.set("change_device", "")
                            for k in list(self.sessions):
                                if self.sessions[k]["id"] == did:
                                    del self.sessions[k]
                    self.audit(
                        request,
                        {
                            "select": "Password laptop selected",
                            "approve": "Device approved",
                            "revoke": "Device revoked",
                        }[action],
                        d["name"] + " · " + d["ip"],
                    )
                elif action == "encryption" and isinstance(data.get("enabled"), bool):
                    from .vault import media_key

                    if data["enabled"]:
                        media_key(s, create=True)
                    s.set("encrypt", int(data["enabled"]))
                    self.audit(
                        request,
                        "Recording encryption enabled"
                        if data["enabled"]
                        else "Recording encryption disabled",
                    )
                elif action == "export" and s.get("archive_key"):
                    from .vault import recovery_kit

                    self.audit(request, "Recovery key backup created")
                    return {"kit": recovery_kit(s, data["confirmPassword"])}
                else:
                    raise HTTPException(400, "Unknown setting.")
                return {"ok": True}
