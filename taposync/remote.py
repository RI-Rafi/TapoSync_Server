"""Manual SD imports. Each remote login belongs to one local dashboard session."""

import json
import re
import secrets
import tempfile
import threading
import time
from pathlib import Path

from fastapi import HTTPException, Request

from .media import finish
from .relay import MAX_BYTES, MAX_SECONDS, Notice, Trial, explain
from .security import machine_only
from .store import DAY, GB, MediaBusy, key_for, protect, reveal
from .weekly import remember_sd, sd_clip, windows


class Connection:
    def __init__(self):
        self.lock = threading.Lock()
        self.client = Trial(None)
        self.view = {"step": "login"}
        self.progress = None

    def show(self):
        return {**self.view, "progress": self.progress}

    def account(self, method):
        if method:
            self.view = {"step": "mfa", "method": method}
            return
        cameras = [
            {
                "model": str(d.get("deviceModel") or d.get("deviceName") or "Tapo")[
                    :45
                ],
                "alias": str(d.get("alias") or "")[:48],
            }
            for d in self.client.devices
        ]
        self.view = {"step": "devices", "devices": cameras}


def model_code(model):
    match = re.search(r"C\d{3}", model.upper())
    return match.group(0) if match else model.upper()


def check_target(store, cid, clip, model, automatic=False):
    cfg = store.cameras().get(cid)
    if not cfg or cfg.source != "direct" or model_code(cfg.model) != model_code(model):
        raise Notice("Choose a camera configured for Remote Tapo in Cameras.")
    now = time.time()
    if clip.start < now - cfg.days * DAY:
        raise Notice(
            "This clip is older than the destination camera’s retention period."
        )
    if clip.end > now or not 1 <= clip.seconds <= MAX_SECONDS:
        raise Notice("Choose a completed recording up to five minutes long.")
    if list(
        windows(store.weekly.slots(cid), clip.start, clip.end, clip.local.tzinfo)
    ) != [(clip.start, clip.end)]:
        raise Notice("Outside the camera’s download schedule.")
    if store.rows(
        "SELECT id FROM clips WHERE cam=? AND start=?", (cid, clip.start)
    ) or any(
        store.file(key_for(cid, clip.start) + ext).exists()
        for ext in (".mp4", ".mp4.enc")
    ):
        raise Notice("That start time already exists in this archive.")
    if automatic:
        return cfg
    used, free = store.storage()
    settings = store.settings
    if min(settings.local_gb * GB - used, free) - settings.reserve * GB < MAX_BYTES * 4:
        raise Notice(
            "Leave at least 1 GiB available above the storage reserve for this transfer."
        )
    return cfg


def install_remote(app, security, store, transfer, engine):
    def session(request):
        machine_only(request)
        if not security.authenticate(request):
            raise HTTPException(401, "Sign in again.")
        return security.sessions[request.state.sid]

    @app.get("/api/remote")
    def status(request: Request):
        with security.lock:
            conn = session(request).get("remote")
            return conn.show() if conn else {"step": "off"}

    @app.post("/api/remote/enable")
    def enable(request: Request):
        # security.install verifies the local master password before this route.
        with security.lock:
            current = session(request)
            if "remote" not in current:
                current["remote"] = Connection()
            return current["remote"].show()

    def stop_worker(cid):
        worker = engine.workers.get(cid)
        if worker:
            worker[0].set()

    def start_value(mode):
        if mode == "today":
            # Save the time of the decision even when the camera is offline.
            # The worker resolves it once, using the camera's own calendar.
            return int(time.time())
        if mode == "retention":
            return ""
        raise HTTPException(400, "Choose Today onward or Full retention window.")

    @app.post("/api/remote/automatic/{cid}/range")
    def change_range(request: Request, cid: str, data: dict):
        machine_only(request)
        security.confirm(request, data)
        start = start_value(data.get("range"))
        with security.lock, store.mutex:
            cam = store.cameras().get(cid)
            if not cam or cam.source != "direct" or not store.get("auto:" + cid):
                raise HTTPException(409, "Enable automatic downloads first.")
            store.set("sdfrom:" + cid, start)
            stop_worker(cid)
        store.log(
            "settings",
            "Automatic SD downloads start today."
            if start
            else "Automatic SD downloads include the full retention window.",
            cid,
        )
        return {"ok": True}

    @app.post("/api/remote/automatic/{cid}")
    def automatic(request: Request, cid: str, data: dict):
        machine_only(request)
        security.confirm(request, data)
        gap = data.get("gapRecovery") is True
        with store.recovery_guard, security.lock:
            cam = store.cameras().get(cid)
            if not cam or type(data.get("enabled")) is not bool:
                raise HTTPException(400, "Choose a camera and an action.")
            if gap:
                if (
                    cam.source != "live"
                    or model_code(cam.model) != "C225"
                    or (data["enabled"] and not cam.enabled)
                ):
                    raise HTTPException(
                        400, "Select an enabled local RTSP C225 camera."
                    )
            elif cam.source != "direct":
                raise HTTPException(400, "Choose a Remote Tapo camera.")
            current = session(request)
            key = ("gap:" if gap else "auto:") + cid
            if data["enabled"]:
                conn = current.get("remote")
                if not conn or not conn.lock.acquire(False):
                    raise HTTPException(
                        409, "Connect to Tapo and select a camera first."
                    )
                try:
                    i = conn.view.get("camera")
                    if (
                        i is None
                        or data.get("camera") != i
                        or not conn.client.selected
                        or data.get("selection") != conn.view.get("selection")
                    ):
                        raise HTTPException(
                            409,
                            "Select the camera again before enabling automatic downloads.",
                        )
                    if model_code(conn.view["devices"][i]["model"]) != model_code(
                        cam.model
                    ):
                        raise HTTPException(400, "Camera models must match.")
                    t = conn.client
                    saved = {
                        "region": t.base,
                        "token": t.transport.token,
                        "terminal": t.transport.terminal_uuid,
                        "device": t.selected["deviceId"],
                        "model": model_code(cam.model),
                    }
                    with store.mutex, store.db as db:
                        if gap:
                            existing = store.get(key)
                            if (
                                existing
                                and json.loads(reveal(existing))["device"]
                                != saved["device"]
                            ):
                                raise HTTPException(
                                    409,
                                    "A different C225 is already paired. Stop recovery before pairing a replacement.",
                                )
                            if (
                                not existing
                                and engine.state.get(cid, {}).get("status")
                                == "Recording"
                            ):
                                db.execute(
                                    "INSERT OR REPLACE INTO config(k,v) VALUES(?,?)",
                                    ("gapedge:" + cid, int(time.time())),
                                )
                            db.execute("UPDATE sd_gaps SET retry=0 WHERE cam=?", (cid,))
                        elif not store.get(key):
                            start = start_value(data.get("range", "retention"))
                            db.execute(
                                "INSERT OR REPLACE INTO config(k,v) VALUES(?,?)",
                                ("sdfrom:" + cid, start),
                            )
                        db.execute(
                            "INSERT OR REPLACE INTO config(k,v) VALUES(?,?)",
                            (key, protect(json.dumps(saved).encode())),
                        )
                finally:
                    conn.lock.release()
            elif gap:
                from .gaps import forget

                with store.mutex, store.db as db:
                    forget(db, cid)
            else:
                store.run("DELETE FROM config WHERE k IN (?,?)", (key, "sdfrom:" + cid))
            if gap:
                engine.gap_state.pop(cid, None)
                store.log(
                    "settings",
                    "SD gap recovery enabled."
                    if data["enabled"]
                    else "SD gap recovery disabled. Pairing and pending gaps cleared.",
                    cid,
                )
                return {"ok": True}
            stop_worker(cid)
        store.log(
            "settings",
            "Automatic SD downloads enabled."
            if data["enabled"]
            else "Automatic SD downloads disabled. Saved session removed.",
            cid,
        )
        return {"ok": True}

    @app.post("/api/remote/{action}")
    def call(request: Request, action: str, data: dict):
        with security.lock:
            current = session(request)
            conn = current.get("remote")
            if not conn:
                raise HTTPException(409, "Enable Remote Tapo for this session first.")
            t = conn.client
            if action == "cancel":
                t.stop.set()
                return {"ok": True}
            if not conn.lock.acquire(blocking=False):
                raise HTTPException(
                    409, "Wait for the current camera request to finish."
                )
            t.stop.clear()

        def active():
            with security.lock:
                if session(request).get("remote") is not conn or t.stop.is_set():
                    raise Notice("Transfer cancelled.")

        def progress(percent, text):
            active()
            conn.progress = {"percent": percent, "text": text}

        def string(name, limit=128):
            value = data.get(name)
            if not isinstance(value, str) or not value.strip() or len(value) > limit:
                raise Notice("Check the form and try again.")
            return value

        try:
            step = conn.view["step"]
            if action == "disconnect":
                with security.lock:
                    current.pop("remote", None)
                t.reset()
                return {"step": "off"}
            if action == "login" and step == "login":
                method = t.login(
                    string("email", 320),
                    string("password", 1024),
                    1 if data.get("method") == 1 else 2,
                )
                conn.account(method)
            elif action == "verify" and step == "mfa":
                t.confirm(string("code", 32))
                conn.account(None)
            elif action == "dates" and "devices" in conn.view:
                i = data.get("index")
                if type(i) is not int or not 0 <= i < len(t.devices):
                    raise Notice("Choose a camera.")
                conn.view = {"step": "devices", "devices": conn.view["devices"]}
                zone = t.calendar(i)
                conn.view = {
                    **conn.view,
                    "step": "dates",
                    "camera": i,
                    "selection": secrets.token_hex(12),
                    "zone": zone,
                    "dates": t.dates,
                }
            elif action == "day" and "dates" in conn.view:
                day = string("day", 8)
                conn.view = {
                    k: v
                    for k, v in conn.view.items()
                    if k not in ("clips", "day", "batch", "saved")
                }
                conn.view["step"] = "dates"
                t.read_day(day)
                conn.view = {
                    **conn.view,
                    "step": "clips",
                    "batch": secrets.token_hex(12),
                    "day": day,
                    "clips": [
                        {
                            "start": c.start,
                            "time": c.local.strftime("%H:%M:%S"),
                            "duration": c.seconds,
                        }
                        for c in t.clips
                    ],
                }
            elif action == "download" and step == "clips":
                index = data.get("index")
                if (
                    data.get("batch") != conn.view["batch"]
                    or type(index) is not int
                    or not 0 <= index < len(t.clips)
                ):
                    raise Notice(
                        "The list changed. Refresh the date and select the recording again."
                    )
                cid = string("destination")
                original = t.clips[index]
                if (
                    not 0 < original.seconds <= MAX_SECONDS
                    or original.end > time.time()
                ):
                    raise Notice(
                        "Choose a completed recording up to five minutes long."
                    )
                seen = {
                    r["start"]
                    for r in store.rows(
                        "SELECT start FROM clips WHERE cam=? AND start>=? AND start<?",
                        (cid, original.start, original.end),
                    )
                }
                prefixes = {
                    r["start"]: r["end"]
                    for r in store.rows(
                        "SELECT start,end FROM sd_prefix WHERE cam=? AND start=?",
                        (cid, original.start),
                    )
                }
                clip = sd_clip(store.weekly.slots(cid), original, seen, prefixes)
                if not clip:
                    raise Notice(
                        "Already saved or outside the camera’s download schedule."
                    )
                if not transfer.acquire(blocking=False):
                    raise Notice("Another clip is being imported.")
                try:
                    archive = store.root()
                    model = conn.view["devices"][conn.view["camera"]]["model"]
                    cfg = check_target(store, cid, clip, model)
                    conn.view = {k: v for k, v in conn.view.items() if k != "saved"}
                    progress(1, "Contacting camera")
                    with tempfile.TemporaryDirectory(
                        prefix="TapoSync-SD-" + store.installation + "-"
                    ) as directory:
                        t.folder = Path(directory)
                        t.pool = store.pool if cfg.storage_mode != "local" else None
                        t.audio = cfg.audio
                        try:
                            with store.sd_stream(t.selected["deviceId"]):
                                t.clips[index] = clip
                                try:
                                    result = t.download(index, progress)
                                finally:
                                    t.clips[index] = original
                        except MediaBusy:
                            raise Notice(
                                "Camera busy. Close Live view or wait for the current transfer."
                            ) from None
                        if result["video"] != "h264":
                            raise Notice(
                                "The dashboard currently supports H.264 imports only."
                            )
                        progress(99, "Adding to Recordings")
                        if archive != store.root() or cfg != check_target(
                            store, cid, clip, model
                        ):
                            raise Notice(
                                "The archive or camera settings changed. Try again."
                            )
                        active()
                        finish(store, cid, result["path"], clip.start, cfg, event=True)
                        remember_sd(store, cid, clip)
                    row = store.rows(
                        "SELECT id FROM clips WHERE cam=? AND start=?",
                        (cid, clip.start),
                    )[0]
                    conn.view = {
                        **conn.view,
                        "saved": {
                            "id": row["id"],
                            "audio": result["ok"] and cfg.audio,
                            "seconds": result["seconds"],
                            "resolution": result["resolution"],
                            "mbps": round(result["mbps"], 2),
                        },
                    }
                    store.log("import", "Imported a Remote Tapo SD recording.", cid)
                finally:
                    transfer.release()
            else:
                raise Notice("Refresh Remote Tapo and try again.")
            active()
            conn.progress = None
            return conn.show()
        except HTTPException:
            raise
        except Exception as exc:
            message = explain(t.stage, exc)
            if action in ("login", "verify") and (
                action == "login" or t.stage == "cameras"
            ):
                t.reset()
                conn.view = {"step": "login"}
            raise HTTPException(400, message) from None
        finally:
            conn.progress = None
            conn.lock.release()
