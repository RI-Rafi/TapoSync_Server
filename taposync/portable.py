"""Versioned portable configuration. Never copy the SQLite database or its config table."""

import base64
import hashlib
import ipaddress
import json
import os
import re
import sqlite3
import time
import zlib
from contextlib import closing
from typing import Annotated, Literal

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from . import vault
from .store import Camera, Settings, protect, reveal
from .topo_client import validate_region

MAGIC = b"TapoSync-Config-1\0"
LIMIT = 16 * 1024**2
PLAIN_LIMIT = 48 * 1024**2
Provider = Literal["drive", "mega"]
CamId = Annotated[str, Field(pattern=r"^(camera-[12]|[0-9a-f]{12})$")]
Slots = Annotated[str, Field(pattern=r"^[01]{336}$")]
Stamp = Annotated[int, Field(ge=0, lt=2**40)]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Profile(Record):
    name: str = Field(max_length=48)
    slots: Slots


class Rule(Record):
    enabled: bool
    profile: str
    slots: Slots


class Week(Record):
    version: int = Field(ge=0)
    profiles: dict[str, Profile] = Field(max_length=100)
    rules: dict[CamId, Rule]


class RemoteAccess(Record):
    region: str
    token: str
    terminal: str
    device: str
    model: str


class Device(Record):
    camera: Camera
    rtsp: tuple[str, str] | None = None
    auto: RemoteAccess | None = None
    gap: RemoteAccess | None = None
    sdfrom: int | str = ""


class Catalogue(Record):
    clips: list[
        tuple[int, CamId, Stamp, float, str, int, int, int, int, int, str | None]
    ]
    copies: list[tuple[int, Provider, str, str, int]]
    saved: list[tuple[CamId, Stamp]]
    prefixes: list[tuple[CamId, Stamp, Stamp]]
    imported: list[tuple[CamId, str]]


class Snapshot(Record):
    created: Stamp
    namespace: str = Field(pattern=r"^[a-f0-9]{32}$")
    settings: Settings
    cameras: dict[CamId, Device] = Field(min_length=1)
    weekly: Week
    history: list[tuple[CamId, Stamp, Slots]]
    routes: list[tuple[CamId, Provider, Stamp]]
    cutoffs: dict[Provider, Stamp]
    idle: Literal[1, 5, 10, 15, 30, 60]
    encrypt: bool
    media_id: str
    catalogue: Catalogue | None

    def validate_content(self):
        cfg = self.settings
        if (
            cfg.reserve >= cfg.local_gb
            or cfg.cloud_reserve >= cfg.cloud_gb
            or any(a.cloud_reserve >= a.cloud_gb for a in cfg.accounts.values())
            or not cfg.routes.keys() <= self.cameras.keys()
            or not self.weekly.rules.keys() <= self.cameras.keys()
            or not all(re.fullmatch("[a-f0-9]{32}", k) for k in self.weekly.profiles)
            or self.encrypt
            and not self.media_id
        ):
            raise ValueError("Invalid settings")
        for d in self.cameras.values():
            cam = d.camera
            if cam.host and not any(
                ipaddress.IPv4Address(cam.host) in ipaddress.ip_network(n)
                for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
            ):
                raise ValueError("Invalid host")
            if cam.enabled and cam.source == "live" and not (cam.host and d.rtsp):
                raise ValueError("Missing RTSP account")
            for access, source in ((d.auto, "direct"), (d.gap, "live")):
                if access:
                    validate_region(access.region)
                    if cam.source != source:
                        raise ValueError("Camera type mismatch")
            if d.sdfrom and not (
                isinstance(d.sdfrom, int) or re.fullmatch("[0-9]{8}", d.sdfrom)
            ):
                raise ValueError("Invalid SD date")
        if not self.catalogue:
            return
        known = {}
        for (
            ident,
            cam,
            start,
            seconds,
            path,
            size,
            _,
            pin,
            local,
            _,
            _,
        ) in self.catalogue.clips:
            if (
                ident in known
                or cam not in self.cameras
                or size <= 0
                or not 0 < seconds < 86400
                or pin not in (0, 1)
                or local not in (0, 1)
                or not re.fullmatch(
                    cam + r"/[0-9]{4}/[0-9]{2}/[0-9]{2}/[0-9_-]+\.mp4(?:\.enc)?", path
                )
                or path.endswith(".enc")
                and not self.media_id
            ):
                raise ValueError("Invalid clip")
            known[ident] = (f"TapoSync/{self.namespace}/{path}", size)
        for ident, _, remote, identity, size in self.catalogue.copies:
            if not identity or known.get(ident) != (remote, size):
                raise ValueError("Unmanaged cloud file")


def printable(key):
    return "TS1-" + base64.urlsafe_b64encode(key).decode().rstrip("=")


def parse_key(value):
    raw = base64.urlsafe_b64decode(value.strip()[4:] + "=")
    if len(raw) != 32 or printable(raw) != value.strip():
        raise ValueError("Invalid key")
    return raw


def encode(obj):
    return json.dumps(
        obj, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode()


def seal(key, snapshot):
    raw = encode({**snapshot, "created": int(time.time())})
    if len(raw) > PLAIN_LIMIT:
        raise ValueError("Catalogue too large")
    nonce = os.urandom(12)
    data = MAGIC + nonce + AESGCM(key).encrypt(nonce, zlib.compress(raw, 3), MAGIC)
    if len(data) > LIMIT:
        raise ValueError("Backup too large")
    return data


def open_snapshot(key, blob):
    if len(blob) > LIMIT or not blob.startswith(MAGIC):
        raise ValueError("Unknown backup format")
    offset = len(MAGIC)
    compressed = AESGCM(key).decrypt(
        blob[offset : offset + 12], blob[offset + 12 :], MAGIC
    )
    decoder = zlib.decompressobj()
    raw = decoder.decompress(compressed, PLAIN_LIMIT + 1)
    if not decoder.eof or len(raw) > PLAIN_LIMIT or decoder.unused_data:
        raise ValueError("Invalid backup size")
    snap = Snapshot.model_validate_json(raw)
    snap.validate_content()
    return snap


def capture(store, catalogue, *, fingerprint=False):
    # Separate read transaction on the WAL. No recorder locks during export.
    uri = (store.home / "catalog.sqlite").resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("BEGIN")

        def get(k, default=None):
            row = db.execute("SELECT v FROM config WHERE k=?", (k,)).fetchone()
            return row[0] if row else default

        def secret(blob):
            if not blob:
                return None
            if fingerprint:
                return hashlib.sha256(blob).hexdigest()
            return json.loads(reveal(blob))

        devices = {}
        for cid, cfg, auth in db.execute(
            "SELECT id,cfg,auth FROM cameras ORDER BY rowid"
        ):
            devices[cid] = {
                "camera": json.loads(cfg),
                "rtsp": secret(auth),
                "auto": secret(get("auto:" + cid)),
                "gap": secret(get("gap:" + cid)),
                "sdfrom": get("sdfrom:" + cid, ""),
            }
        media = get("archive_key")
        data = {
            "namespace": get("cloud-namespace", get("installation")),
            "settings": json.loads(get("settings")),
            "cameras": devices,
            "weekly": json.loads(
                get("weekly", '{"version":0,"profiles":{},"rules":{}}')
            ),
            "routes": db.execute(
                "SELECT cam,provider,since FROM cloud_routes ORDER BY cam"
            ).fetchall(),
            "cutoffs": {p: get("upload-from:" + p, 0) for p in ("drive", "mega")},
            "encrypt": bool(get("encrypt")),
            "idle": get("idle", 15),
            "media_id": hashlib.sha256(
                media if fingerprint else reveal(media)
            ).hexdigest()
            if media
            else "",
        }
        if fingerprint:
            return hashlib.sha256(encode([data, catalogue])).hexdigest()
        data.update(
            history=db.execute("SELECT cam,since,slots FROM week_history").fetchall(),
            catalogue=None,
        )
        if catalogue:
            data["catalogue"] = {
                "clips": db.execute("""SELECT id,cam,start,seconds,path,size,motion,pin,local,recovered,origin
                    FROM clips c WHERE local=1 OR EXISTS(SELECT 1 FROM copies WHERE clip=c.id AND state='ok')""").fetchall(),
                "copies": db.execute("""SELECT clip,provider,remote,identity,size FROM copies WHERE state='ok'
                    AND EXISTS(SELECT 1 FROM clips WHERE id=clip)""").fetchall(),
                "saved": db.execute("SELECT cam,start FROM sd_saved").fetchall(),
                "prefixes": db.execute(
                    "SELECT cam,start,end FROM sd_prefix"
                ).fetchall(),
                "imported": db.execute("SELECT cam,source FROM imported").fetchall(),
            }
    return data


def media_secret(snap, kit, password):
    # Older media stays protected by the independent Security recovery kit.
    if not snap.media_id:
        return None
    if (
        not kit
        and not snap.encrypt
        and not (
            snap.catalogue and any(r[4].endswith(".enc") for r in snap.catalogue.clips)
        )
    ):
        return None
    if not kit:
        raise HTTPException(
            400, "Select the original Security recovery kit for encrypted recordings."
        )
    raw = base64.b64decode(kit.strip(), validate=True)
    if not raw.startswith(vault.BACKUP) or len(raw) != len(vault.BACKUP) + 76:
        raise ValueError("Invalid kit")
    body = raw[len(vault.BACKUP) :]
    wrapping = Argon2id(
        salt=body[:16], length=32, iterations=3, lanes=2, memory_cost=65536
    ).derive(password.encode())
    key = AESGCM(wrapping).decrypt(body[16:28], body[28:], vault.BACKUP)
    if hashlib.sha256(key).hexdigest() != snap.media_id:
        raise ValueError("Wrong media key")
    return protect(key)


def require_empty(engine):
    s = engine.s
    if (
        engine.workers
        or s.pool.held
        or s.get("archive_key")
        or s.get("restored-at")
        or s.rows("SELECT 1 FROM cameras WHERE auth IS NOT NULL LIMIT 1")
        or s.get("weekly")
        or s.rows("SELECT 1 FROM copies LIMIT 1")
        or s.rows("SELECT 1 FROM clips LIMIT 1")
        or s.rows(
            "SELECT 1 FROM config WHERE k LIKE 'auto:%' OR k LIKE 'gap:%' LIMIT 1"
        )
        or any(c.enabled for c in s.cameras().values())
    ):
        raise HTTPException(
            409,
            "Restore on a fresh recorder before adding camera credentials, schedules, media encryption or recordings.",
        )


def restore(engine, snap, archive, media, match_files):
    s = engine.s
    cfg = snap.settings.model_copy(deep=True)
    cfg.archive = archive
    cfg.purge = False
    for account in cfg.accounts.values():
        account.purge = False
    settings = {
        "settings": cfg.model_dump_json(),
        "weekly": snap.weekly.model_dump_json(),
        "idle": snap.idle,
        "encrypt": int(snap.encrypt),
        "cloud-namespace": snap.namespace,
        "restored-at": int(time.time()),
        **{"upload-from:" + p: v for p, v in snap.cutoffs.items()},
    }
    if media:
        settings["archive_key"] = media
    cams = []
    for cid, d in snap.cameras.items():
        cam = d.camera
        if cam.source == "folder":
            cam.enabled = False
        cams.append(
            (cid, cam.model_dump_json(), protect(encode(d.rtsp)) if d.rtsp else None)
        )
        for prefix, value in (("gap:", d.gap), ("auto:", d.auto)):
            if value:
                settings[prefix + cid] = protect(encode(value.model_dump()))
        if d.auto:
            settings["sdfrom:" + cid] = d.sdfrom
    cat = snap.catalogue
    clips = []
    copies = cat.copies if cat else []
    backed = {row[0] for row in copies}
    require_empty(engine)
    if archive != s.settings.archive:
        raise HTTPException(409, "Archive changed. Preview this backup again.")
    root = s.root().resolve()
    if cat:
        for (
            ident,
            cid,
            start,
            length,
            path,
            size,
            motion,
            pin,
            local,
            recovered,
            source,
        ) in cat.clips:
            present = False
            if match_files and local:
                file = s.file(path)
                present = (
                    file == root / path
                    and file.is_file()
                    and file.stat().st_size == size
                )
            if present or ident in backed:
                clips.append(
                    (
                        ident,
                        cid,
                        start,
                        length,
                        path,
                        size,
                        motion,
                        pin,
                        int(present),
                        recovered,
                        source,
                    )
                )
    with s.recovery_guard, s.cloud_guard, s.guard, s.mutex:
        require_empty(engine)
        if archive != s.settings.archive or s.root().resolve() != root:
            raise HTTPException(409, "Storage changed. Preview again.")
        with s.db as db:
            for table in (
                "cameras",
                "cloud_routes",
                "week_history",
                "sd_saved",
                "imported",
                "sd_gaps",
            ):
                db.execute("DELETE FROM " + table)
            db.execute(
                "DELETE FROM config WHERE k LIKE 'sdfrom:%' OR k LIKE 'gapedge:%'"
            )
            db.executemany("INSERT INTO cameras VALUES(?,?,?)", cams)
            db.executemany(
                "INSERT OR REPLACE INTO config VALUES(?,?)", settings.items()
            )
            db.executemany("INSERT INTO week_history VALUES(?,?,?)", snap.history)
            db.executemany("INSERT INTO cloud_routes VALUES(?,?,?)", snap.routes)
            if cat:
                db.executemany("INSERT INTO sd_saved VALUES(?,?)", cat.saved)
                db.executemany("INSERT INTO sd_prefix VALUES(?,?,?)", cat.prefixes)
                db.executemany("INSERT INTO imported VALUES(?,?)", cat.imported)
                # Assign origin after inserts so history never counts as new activity.
                db.executemany(
                    """INSERT INTO clips(id,cam,start,seconds,path,size,motion,pin,local,recovered)
                    VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (row[:-1] for row in clips),
                )
                db.executemany(
                    """INSERT INTO copies(clip,provider,remote,identity,size,state)
                    VALUES(?,?,?,?,?,'restoring')""",
                    copies,
                )
                db.execute("UPDATE copies SET state='ok' WHERE state='restoring'")
                db.executemany(
                    "UPDATE clips SET origin=? WHERE id=?",
                    ((r[-1], r[0]) for r in clips),
                )
        s.settings = cfg
        s.weekly.data = snap.weekly.model_dump()
        s.engine_choices.clear()
        s.engine_faults.clear()
        s.cloud_namespace = snap.namespace
        s.pool.resize()
    return {
        "clips": len(clips),
        "local": sum(r[8] for r in clips),
        "copies": len(copies),
    }
