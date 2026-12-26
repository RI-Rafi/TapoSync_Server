import json
import math
import shutil
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

import win32crypt
from pydantic import BaseModel, Field, field_validator

GB = 10**9
DAY = 86400
SCHEDULE = [850] * 6 + [200] * 3 + [150] * 8 + [100] * 6 + [500]


class Camera(BaseModel):
    name: str = Field(min_length=1, max_length=48)
    color: str | None = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")
    storage_mode: Literal["local", "ram", "cloud"] = "local"
    recording_engine: Literal["nut", "fmp4"] = "nut"
    engine_fallback: bool = True
    model: str = Field(default="C225", max_length=24)
    source: Literal["live", "folder", "direct"] = "live"
    enabled: bool = False
    host: str = ""
    stream: Literal["stream1", "stream2"] = "stream1"
    folder: str = ""
    audio: bool = True
    seconds: Literal[10, 30, 60] = 30
    days: int = Field(default=3, ge=1, le=3650)
    mode: Literal["hybrid", "continuous", "motion", "off"] = "hybrid"
    recent: int = Field(default=12, ge=1, le=720)
    sensitivity: int = Field(default=50, ge=1, le=100)
    schedule: list[int] = Field(default=SCHEDULE, min_length=24, max_length=24)
    weekend: list[int] | None = Field(default=None, min_length=24, max_length=24)

    @field_validator("schedule", "weekend")
    @classmethod
    def speeds(cls, v):
        if v and any(x < 0 or x > 100000 for x in v):
            raise ValueError("Invalid bandwidth")
        return v

    def worker_config(self):
        # Schedules are read dynamically. Visual changes must not restart capture.
        return self.model_dump_json(
            exclude={
                "schedule",
                "weekend",
                "color",
                "recording_engine",
                "engine_fallback",
            }
        )

    def speed(self, now):
        t = time.localtime(now)
        return (self.weekend if self.weekend and t.tm_wday >= 5 else self.schedule)[
            t.tm_hour
        ]

    def ordinary_seconds(self):
        if self.mode == "continuous":
            return self.days * DAY
        return self.recent * 3600 if self.mode == "hybrid" else 0

    def needs_cloud(self, clip, now):
        if self.mode == "off":
            return False
        age = now - clip["start"]
        return age < self.days * DAY and (
            bool(clip["motion"])
            or (self.mode != "motion" and age < self.ordinary_seconds())
        )


class AccountLimit(BaseModel):
    profile: Literal["conservative", "balanced", "performance"] = "balanced"
    adaptive: bool = True
    learn: bool = True
    manual_gap: float = Field(default=2, ge=0.5, le=60)
    cloud_gb: float = Field(ge=0.5, le=100000)
    cloud_reserve: float = Field(default=2, ge=0, le=1000)
    purge: bool = False


class Settings(BaseModel):
    routes: dict[str, Literal["drive", "mega", "none"]] = Field(default_factory=dict)
    accounts: dict[Literal["drive", "mega"], AccountLimit] = Field(default_factory=dict)

    def destination(self, cid):
        return self.routes.get(cid, self.provider)

    def account(self, p):
        if p in self.accounts:
            return self.accounts[p]
        if p == self.provider:
            return AccountLimit(
                cloud_gb=self.cloud_gb,
                cloud_reserve=self.cloud_reserve,
                purge=self.purge,
            )
        return AccountLimit(cloud_gb=15 if p == "drive" else 20)

    def active(self, p, cameras):
        return p in ("drive", "mega") and any(
            self.destination(cid) == p and cam.mode != "off"
            for cid, cam in cameras.items()
        )

    def route_sql(self):
        return (
            "p.provider=coalesce((SELECT value FROM json_each(?) WHERE key=c.cam),?)",
            (json.dumps(self.routes), self.provider),
        )

    archive: str
    upload_workers: int = Field(default=2, ge=1, le=2)
    upload_mbps: int = Field(default=70, ge=1, le=1000)
    reduce_on_battery: bool = True
    buffer_mb: int = Field(default=256, ge=32, le=4096)
    local_gb: float = Field(default=55, ge=1, le=100000)
    reserve: float = Field(default=3, ge=0, le=10000)
    provider: Literal["drive", "mega", "none"] = "none"
    cloud_gb: float = Field(default=20, ge=0.5, le=100000)
    cloud_reserve: float = Field(default=2, ge=0, le=1000)
    purge: bool = False


def protect(data):
    return win32crypt.CryptProtectData(data, "TapoSync", None, None, None, 1)


def reveal(data):
    return win32crypt.CryptUnprotectData(data, None, None, None, 1)[1]


def key_for(cid, start):
    return (
        cid + "/" + time.strftime("%Y/%m/%d/%Y-%m-%d_%H-%M-%S", time.localtime(start))
    )


class MediaBusy(Exception):
    """The physical camera's cloud media connection is in use."""


class Store:
    def __init__(self, home):
        self.home = Path(home)
        self.home.mkdir(parents=True, exist_ok=True)
        self.guard = threading.RLock()
        self.uploading = set()
        self.cloud_guard = threading.RLock()
        self.recovery_guard = threading.RLock()
        self.mutex = threading.RLock()
        self.live_relays = {}
        self.sd_active = set()
        self.db = sqlite3.connect(
            self.home / "catalog.sqlite", check_same_thread=False, timeout=20
        )
        self.db.row_factory = sqlite3.Row
        with self.db as db:
            db.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA synchronous=FULL;
            CREATE TABLE IF NOT EXISTS config(k TEXT PRIMARY KEY,v);
            CREATE TABLE IF NOT EXISTS cloud_routes(
              cam TEXT PRIMARY KEY, provider TEXT NOT NULL, since INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS cameras(id TEXT PRIMARY KEY,cfg TEXT,auth BLOB);
            CREATE TABLE IF NOT EXISTS clips(
              id INTEGER PRIMARY KEY,cam TEXT,start INTEGER,seconds REAL,path TEXT UNIQUE,
              size INTEGER,motion INTEGER,pin INTEGER DEFAULT 0,local INTEGER DEFAULT 1,
              UNIQUE(cam,start));
            CREATE INDEX IF NOT EXISTS timeline ON clips(start);
            CREATE TABLE IF NOT EXISTS copies(
              clip INTEGER,provider TEXT,remote TEXT,identity TEXT,size INTEGER,
              state TEXT,attempt INTEGER DEFAULT 0,retry INTEGER DEFAULT 0,
              PRIMARY KEY(clip,provider));
            CREATE TABLE IF NOT EXISTS cloud_daily(
              provider TEXT PRIMARY KEY,day TEXT,uploads INTEGER,bytes INTEGER,
              deletions INTEGER,failures INTEGER);
            CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY,ts INTEGER,cam TEXT,kind TEXT,msg TEXT);
            CREATE TABLE IF NOT EXISTS sd_saved(cam TEXT,start INTEGER,PRIMARY KEY(cam,start));
            CREATE TABLE IF NOT EXISTS sd_prefix(cam TEXT,start INTEGER,end INTEGER,PRIMARY KEY(cam,start));
            CREATE TRIGGER IF NOT EXISTS forget_prefix AFTER DELETE ON sd_saved
              BEGIN DELETE FROM sd_prefix WHERE cam=old.cam AND start=old.start; END;
            CREATE TABLE IF NOT EXISTS week_history(
              cam TEXT,since INTEGER,slots TEXT,PRIMARY KEY(cam,since));
            CREATE TABLE IF NOT EXISTS sd_gaps(
              cam TEXT,start INTEGER,end INTEGER,retry INTEGER DEFAULT 0,
              PRIMARY KEY(cam,start),CHECK(end>start));
            CREATE TABLE IF NOT EXISTS imported(cam TEXT,source TEXT,PRIMARY KEY(cam,source));
            """)
            columns = {r["name"] for r in db.execute("PRAGMA table_info(clips)")}
            for name in ("buffered", "fallback", "recovered"):
                if name not in columns:
                    db.execute(
                        f"ALTER TABLE clips ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0"
                    )
            if "origin" not in columns:
                db.execute("ALTER TABLE clips ADD COLUMN origin TEXT")
                db.execute("""UPDATE clips SET origin=(
                    SELECT json_extract(cfg,'$.source') FROM cameras WHERE cameras.id=clips.cam
                )""")
            # Record successful transitions in the same transaction as the clip.
            # Keep the totals independent of retention and provider rotation.
            db.executescript("""
            CREATE TABLE IF NOT EXISTS activity_daily(
              day TEXT, cam TEXT, source TEXT, sd INTEGER, target TEXT, bytes INTEGER,
              PRIMARY KEY(day,cam,source,sd,target));
            INSERT OR IGNORE INTO config(k,v) VALUES('activity_since',datetime('now','localtime'));
            CREATE TRIGGER IF NOT EXISTS activity_capture AFTER INSERT ON clips
            WHEN NEW.origin IS NOT NULL BEGIN
              INSERT INTO activity_daily VALUES(date('now','localtime'),NEW.cam,NEW.origin,
                NEW.origin='direct' OR NEW.recovered>0,'received',NEW.size)
              ON CONFLICT DO UPDATE SET bytes=bytes+excluded.bytes;
            END;
            CREATE TRIGGER IF NOT EXISTS activity_disk AFTER UPDATE OF local ON clips
            WHEN NEW.local=1 AND OLD.local=0 BEGIN
              INSERT INTO activity_daily VALUES(date('now','localtime'),NEW.cam,NEW.origin,
                NEW.origin='direct' OR NEW.recovered>0,'ssd',NEW.size)
              ON CONFLICT DO UPDATE SET bytes=bytes+excluded.bytes;
            END;
            CREATE TRIGGER IF NOT EXISTS activity_initial_disk AFTER INSERT ON clips
            WHEN NEW.local=1 AND NEW.origin IS NOT NULL BEGIN
              INSERT INTO activity_daily VALUES(date('now','localtime'),NEW.cam,NEW.origin,
                NEW.origin='direct' OR NEW.recovered>0,'ssd',NEW.size)
              ON CONFLICT DO UPDATE SET bytes=bytes+excluded.bytes;
            END;
            CREATE TRIGGER IF NOT EXISTS activity_upload AFTER INSERT ON copies
            WHEN NEW.state='ok' BEGIN
              INSERT INTO activity_daily SELECT date('now','localtime'),cam,origin,
                origin='direct' OR recovered>0,NEW.provider,NEW.size FROM clips WHERE id=NEW.clip
              ON CONFLICT DO UPDATE SET bytes=bytes+excluded.bytes;
            END;
            """)
        if not self.get("installation"):
            self.set("installation", uuid.uuid4().hex)
            archive = self.home / "Recordings"
            self.set(
                "settings",
                Settings(archive=str(archive)).model_dump_json(),
            )
            self.save("camera-1", Camera(name="Camera 1", model="C225"))
            self.save(
                "camera-2", Camera(name="Camera 2", model="C210", source="direct")
            )
            self.claim(archive)
        self.installation = self.get("installation")
        self.cloud_namespace = self.get("cloud-namespace", self.installation)
        # Engine preferences change at a keyframe without closing the RTSP socket.
        self.engine_choices = {}
        self.engine_faults = set()
        self.settings = Settings.model_validate_json(self.get("settings"))
        from .buffer import Pool
        from .weekly import Schedules

        self.pool = Pool(self)
        self.weekly = Schedules(self)

    @contextmanager
    def sd_stream(self, device):
        # Some firmware has one shared live/SD slot, even across profiles.
        with self.mutex:
            if device in self.live_relays or device in self.sd_active:
                raise MediaBusy()
            self.sd_active.add(device)
        try:
            yield
        finally:
            with self.mutex:
                self.sd_active.remove(device)

    def rows(self, sql, params=()):
        with self.mutex:
            return [dict(r) for r in self.db.execute(sql, params)]

    def run(self, sql, params=()):
        with self.mutex, self.db:
            return self.db.execute(sql, params).lastrowid

    def get(self, key, default=None):
        r = self.rows("SELECT v FROM config WHERE k=?", (key,))
        return r[0]["v"] if r else default

    def upload_from(self, provider, cid=None):
        cutoff = self.get("upload-from:" + provider, 0)
        if cid is not None:
            rows = self.rows("SELECT since FROM cloud_routes WHERE cam=?", (cid,))
            if rows:
                cutoff = max(cutoff, rows[0]["since"])
        return cutoff

    def _save_settings(self, val):
        """Keep queue history separate from the editable dashboard settings."""
        new = Settings.model_validate_json(val)
        with self.cloud_guard:
            old = Settings.model_validate_json(self.get("settings"))
            previous = {
                r["cam"]: r["provider"]
                for r in self.rows("SELECT cam,provider FROM cloud_routes")
            }
            changes = {}
            for cid in self.cameras():
                before, after = old.destination(cid), new.destination(cid)
                if before == after:
                    continue
                # No cloud pauses a route. Remember its provider across a pause.
                last = previous.get(cid, "none") if before == "none" else before
                changes[cid] = (
                    last if after == "none" else after,
                    last != "none" and after not in ("none", last),
                )

            # Save volatile footage before cutting off its previous queue. Let
            # capture through between spills. A failed spill aborts the change.
            while True:
                with self.guard:
                    pending = next(
                        (
                            path
                            for path, (cid, _, _) in self.pool.held.items()
                            if cid in changes
                        ),
                        None,
                    )
                    if pending is not None:
                        self.pool.spill(pending)
                        continue
                    cutoff = math.ceil(time.time())
                    with self.mutex, self.db as db:
                        for cid, (provider, switched) in changes.items():
                            db.execute(
                                """INSERT INTO cloud_routes VALUES(?,?,?)
                                ON CONFLICT(cam) DO UPDATE SET provider=excluded.provider,
                                since=max(since,excluded.since)""",
                                (cid, provider, cutoff if switched else 0),
                            )
                            if not switched:
                                continue
                            db.execute(
                                """DELETE FROM copies WHERE state='retry' AND clip IN
                                (SELECT id FROM clips WHERE cam=? AND start<?)""",
                                (cid, cutoff),
                            )
                            db.execute(
                                "UPDATE clips SET fallback=0 WHERE cam=? AND start<? AND fallback=1",
                                (cid, cutoff),
                            )
                        db.execute(
                            "INSERT OR REPLACE INTO config VALUES('settings',?)", (val,)
                        )
                    self.settings = new
                    break
        self.pool.resize()

    def set(self, key, val):
        if key == "settings" and hasattr(self, "pool"):
            return self._save_settings(val)
        self.run("INSERT OR REPLACE INTO config VALUES(?,?)", (key, val))

    def save(self, cid, cfg, auth=None):
        before = self.cameras().get(cid)
        self.run(
            """INSERT INTO cameras VALUES(?,?,?) ON CONFLICT(id)
        DO UPDATE SET cfg=excluded.cfg,auth=coalesce(excluded.auth,cameras.auth)""",
            (
                cid,
                cfg.model_dump_json(),
                protect(json.dumps(auth).encode()) if auth else None,
            ),
        )

        if hasattr(self, "engine_choices"):
            choice = (cfg.recording_engine, cfg.engine_fallback)
            self.engine_choices[cid] = choice
            if not before or (
                before.recording_engine,
                before.engine_fallback,
                before.host,
                before.stream,
                before.enabled,
            ) != (*choice, cfg.host, cfg.stream, cfg.enabled):
                self.engine_faults.discard(cid)

    def cameras(self):
        return {
            r["id"]: Camera.model_validate_json(r["cfg"])
            for r in self.rows("SELECT * FROM cameras ORDER BY rowid")
        }

    def credentials(self, cid):
        val = self.rows("SELECT auth FROM cameras WHERE id=?", (cid,))[0]["auth"]
        return json.loads(reveal(val)) if val else None

    def log(self, kind, msg, cam=""):
        self.run(
            "INSERT INTO events(ts,cam,kind,msg) VALUES(?,?,?,?)",
            (int(time.time()), cam, kind, msg),
        )

    def claim(self, root):
        if (
            not root.is_absolute()
            or root.parent == root
            or str(root).startswith("\\\\")
        ):
            raise ValueError("Choose a dedicated local folder, not the drive root.")
        root.mkdir(parents=True, exist_ok=True)
        token = root / ".taposync"
        if not token.exists() and not any(root.iterdir()):
            token.write_text(self.get("installation"))
        if not token.is_file() or token.read_text() != self.get("installation"):
            raise ValueError("Choose an empty folder or this installation’s archive.")

    def root(self):
        root = Path(self.settings.archive)
        if (root / ".taposync").read_text() != self.installation:
            raise OSError("Recording drive unavailable")
        return root

    def file(self, rel):
        root = self.root().resolve()
        dest = (root / rel).resolve()
        if not dest.is_relative_to(root) or dest == root:
            raise ValueError("Invalid archive path")
        return dest

    def free_space(self):
        try:
            return shutil.disk_usage(self.root()).free
        except OSError:
            return -1

    def storage(self):
        used = self.rows("SELECT coalesce(sum(size),0) AS n FROM clips WHERE local=1")[
            0
        ]["n"]
        return used, self.free_space()

    def delete_local(self, clip, cam, start, backed):
        """Remove just the managed SSD video. A stale selection must fail closed."""
        with self.cloud_guard, self.guard, self.mutex:
            rows = self.rows(
                """SELECT path,size,EXISTS(SELECT 1 FROM copies x
                   WHERE x.clip=c.id AND x.state='ok' AND x.size=c.size) AS backed
                   FROM clips c WHERE id=? AND cam=? AND start=?
                   AND local=1 AND buffered=0 AND pin=0""",
                (clip, cam, start),
            )
            if not rows or clip in self.uploading or (backed and not rows[0]["backed"]):
                return False
            row = rows[0]
            rel = row["path"]
            camera = self.cameras().get(cam)
            if not camera:
                return False
            base = key_for(cam, start)
            if rel not in (base + ".mp4", base + ".mp4.enc"):
                return False
            path = self.file(rel)
            if path != self.root().resolve() / rel:
                return False
            if path.exists() and path.stat().st_size != row["size"]:
                return False
            path.unlink(missing_ok=True)
            with self.db as db:
                db.execute("UPDATE clips SET local=0,fallback=0 WHERE id=?", (clip,))
                # Keep the SD worker from immediately downloading a deleted clip.
                if camera.source == "direct":
                    db.execute(
                        "INSERT OR IGNORE INTO sd_saved VALUES(?,?)", (cam, start)
                    )
            # The supervisor retires thumbnails only after the last copy is gone.
            return True

    def cleanup(self, now=None, incoming=0, *, recovery_start=None):
        now = now or time.time()
        cams = self.cameras()
        with self.guard:
            cfg = self.settings
            used, free = self.storage()
            if free < 0:
                raise OSError("Drive missing")
            target = min(cfg.local_gb * GB, free + used) - cfg.reserve * GB - incoming
            oldest = min(c.days for c in cams.values()) * DAY
            # Before expiry, evict cloud-verified or local-only clips first.
            cutoffs = {p: self.upload_from(p) for p in ("drive", "mega")}
            rows = self.rows(
                """SELECT c.*,coalesce(route.since,0) as since,
                EXISTS(SELECT 1 FROM copies p WHERE p.clip=c.id
                AND p.state IN ('ok','expired')) as backed FROM clips c
                LEFT JOIN cloud_routes route ON route.cam=c.cam
                WHERE local=1 AND pin=0 AND (start<=? OR ?) ORDER BY start""",
                (now - oldest, used > target),
            )
            pending = []
            removed = 0

            def discard(row):
                nonlocal used, removed
                path = self.file(row["path"])
                if not path.name.endswith((".mp4", ".mp4.enc")):
                    raise ValueError("Invalid clip")
                try:
                    path.unlink(missing_ok=True)
                except PermissionError:
                    return
                self.run("UPDATE clips SET local=0 WHERE id=?", (row["id"],))
                used -= row["size"]
                removed += 1

            for row in rows:
                if row["id"] in self.uploading:
                    continue
                if recovery_start is not None and row["start"] >= recovery_start:
                    break
                cam = cams[row["cam"]]
                if used <= target and row["start"] + cam.days * DAY > now:
                    continue
                provider = cfg.destination(row["cam"])
                if (
                    provider != "none"
                    and row["start"] >= max(cutoffs[provider], row["since"])
                    and cam.needs_cloud(row, now)
                    and not row["backed"]
                ):
                    pending.append(row)
                else:
                    discard(row)
            # Prefer continuing capture over losing all future footage in a long WAN outage.
            lost = 0
            for row in pending:
                if used <= target or recovery_start is not None:
                    break
                discard(row)
                lost += 1
            if lost:
                self.log(
                    "warning",
                    f"Disk pressure evicted {lost} pending uploads. Check cloud access.",
                )
            if removed:
                self.log("cleanup", f"Retired {removed} local recordings.")
            return used <= target
