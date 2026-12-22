"""Weekly schedules. Index by day (Sunday first), then half-hour within day."""

import json
import time
import uuid
from datetime import datetime
from typing import Literal

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

FULL = "1" * 336
ALWAYS = {"name": "Record 24x7", "slots": FULL}
DEFAULT = {"enabled": False, "slots": FULL, "profile": "always"}


def index(local):
    return ((local.weekday() + 1) % 7) * 48 + local.hour * 2 + local.minute // 30


def windows(slots, start, end, zone=None):
    """Coalesce adjacent allowed half-hours, including across local midnight."""
    if start >= end:
        return
    if slots == FULL:
        yield start, end
        return
    begin = None
    while start < end:
        local = datetime.fromtimestamp(start, zone)
        if slots[index(local)] == "1":
            if begin is None:
                begin = start
        elif begin is not None:
            yield begin, start
            begin = None
        start += 1800 - (local.minute % 30 * 60 + local.second)
    if begin is not None:
        yield begin, end


def recovery_windows(db, cid, start, end):
    """Consult the rules in force during the outage, even after a later reset."""
    if start >= end:
        return
    previous = db.execute(
        "SELECT slots FROM week_history WHERE cam=? AND since<=? ORDER BY since DESC LIMIT 1",
        (cid, start),
    ).fetchone()
    slots = previous["slots"] if previous else FULL
    for change in db.execute(
        "SELECT since,slots FROM week_history WHERE cam=? AND since>? AND since<? ORDER BY since",
        (cid, start, end),
    ).fetchall():
        yield from windows(slots, start, change["since"])
        start, slots = change["since"], change["slots"]
    yield from windows(slots, start, end)


def sd_clip(slots, clip, seen, prefixes):
    """Request only enabled camera-local footage, never the full crossing clip.

    A supported SD clip is at most five minutes long, so it can cross at most
    one half-hour boundary. Remember a saved prefix when widening a schedule.
    """
    from .relay import MAX_SECONDS, Clip

    if not 0 < clip.seconds <= MAX_SECONDS:
        return None
    start, end = clip.start, clip.end
    if start in seen:
        start = prefixes.get(start, end)
        if start >= end:
            return None
    pivot = clip.start + 1800 - (clip.local.minute % 30 * 60 + clip.local.second)
    if pivot < end and pivot in seen:
        end = pivot
    zone = clip.local.tzinfo
    for a, b in windows(slots, start, end, zone):
        if a == clip.start and b == clip.end:
            return clip
        return Clip(a, b, datetime.fromtimestamp(a, zone), prefix=b < clip.end)
    return None


def remember_sd(store, cid, clip):
    with store.mutex, store.db as db:
        db.execute("INSERT OR IGNORE INTO sd_saved VALUES(?,?)", (cid, clip.start))
        if clip.prefix:
            db.execute(
                "INSERT OR REPLACE INTO sd_prefix VALUES(?,?,?)",
                (cid, clip.start, clip.end),
            )


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: int = Field(ge=0)
    action: Literal["apply", "create", "delete"]
    camera: str = Field(max_length=64)
    source: Literal["live", "direct"]
    enabled: bool
    slots: str = Field(pattern=r"^[01]{336}$")
    profile: str = Field(default="", max_length=32)
    name: str = Field(default="", max_length=48)
    confirmPassword: str = Field(default="", repr=False, max_length=256)


class Schedules:
    def __init__(self, store):
        self.store = store
        self.data = json.loads(
            store.get("weekly", '{"version":0,"profiles":{},"rules":{}}')
        )

    def slots(self, cid):
        rule = self.data["rules"].get(cid)
        return rule["slots"] if rule and rule["enabled"] else FULL

    def live(self, cid, now):
        slots = self.slots(cid)
        return slots == FULL or slots[index(datetime.fromtimestamp(now))] == "1"

    def snapshot(self):
        data = self.data
        return {**data, "profiles": {"always": ALWAYS, **data["profiles"]}}

    def change(self, change):
        s = self.store
        cid = change.camera
        # Copy on write. Capture threads never wait for SQLite or password hashing.
        with s.mutex:
            camera = s.cameras().get(cid)
            if not camera or camera.source != change.source:
                raise HTTPException(409, "Camera changed. Reload the schedule.")
            if change.version != self.data["version"]:
                raise HTTPException(
                    409, "Schedules changed elsewhere. Reload the schedule."
                )
            profiles = self.data["profiles"].copy()
            rules = self.data["rules"].copy()
            key = change.profile
            if change.action == "delete":
                if key not in profiles:
                    raise HTTPException(
                        400, "Choose a saved profile. Record 24x7 is permanent."
                    )
                del profiles[key]
                for other, rule in rules.items():
                    if rule["profile"] == key:
                        rules[other] = {**rule, "profile": ""}
            else:
                if change.action == "create":
                    name = change.name.strip()
                    if (
                        not name
                        or not name.isprintable()
                        or any(
                            p["name"].casefold() == name.casefold()
                            for p in (ALWAYS, *profiles.values())
                        )
                    ):
                        raise HTTPException(
                            400, "Use a unique, non-empty profile name."
                        )
                    if len(profiles) >= 100:
                        raise HTTPException(
                            400, "Delete an unused profile first (100 saved)."
                        )
                    key = uuid.uuid4().hex
                    profiles[key] = {"name": name, "slots": change.slots}
                elif (
                    key
                    and self.snapshot()["profiles"].get(key, {}).get("slots")
                    != change.slots
                ):
                    raise HTTPException(400, "Profile does not match these times.")
                rules[cid] = {
                    "enabled": change.enabled,
                    "profile": key,
                    "slots": change.slots,
                }
            data = {"version": change.version + 1, "profiles": profiles, "rules": rules}
            rule = rules.get(cid, DEFAULT)
            slots = rule["slots"] if rule["enabled"] else FULL
            with s.db as db:
                if self.slots(cid) != slots:
                    db.execute(
                        "INSERT OR REPLACE INTO week_history VALUES(?,?,?)",
                        (cid, int(time.time()), slots),
                    )
                db.execute(
                    "INSERT OR REPLACE INTO config VALUES('weekly',?)",
                    (json.dumps(data),),
                )
            self.data = data
        s.log(
            "settings",
            "Schedule profile deleted."
            if change.action == "delete"
            else "Weekly schedule saved."
            if rule["enabled"]
            else "Weekly scheduling disabled.",
            cid,
        )


def install(app, engine, security):
    book = engine.s.weekly

    @app.get("/api/schedules")
    def schedules():
        return book.snapshot()

    @app.post("/api/schedules")
    def update(request: Request, data: Change):
        # A narrow exception to local-only administration. The existing session
        # and browser approval checks also apply to every confirmation.
        security.confirm(request, {"confirmPassword": data.confirmPassword})
        before = book.slots(data.camera)
        book.change(data)
        if data.source == "direct" and before != book.slots(data.camera):
            worker = engine.workers.get(data.camera)
            if worker:
                worker[0].set()
        security.audit(request, "Schedule " + data.action, data.camera)
        return {"ok": True}
