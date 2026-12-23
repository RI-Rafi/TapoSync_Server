"""Recorder-owned, read-only SD worker. No browser session or password required."""

import json
import re
import tempfile
import time
from datetime import datetime
from pathlib import Path

from .media import finish
from .relay import MAX_SECONDS, Notice, Trial
from .remote import check_target
from .store import DAY, MediaBusy, key_for, reveal
from .topo_client import TapoCloud, validate_region
from .vault import thumbnail
from .weekly import remember_sd, sd_clip


class Paused(Exception):
    pass


class Reconnect(Exception):
    pass


def saved_access(blob):
    try:
        saved = json.loads(reveal(blob))
        validate_region(saved["region"])
        return saved
    except Exception:  # noqa: BLE001 - treat unreadable Windows credentials as expired
        raise Reconnect() from None


def connect(saved):
    client = TapoCloud()
    client.token = saved["token"]
    client.terminal_uuid = saved["terminal"]
    return client


class PacedSocket:
    """Bound application reads, including multipart framing. Never bank idle credit."""

    def __init__(self, sock, limit, stop, report, clock=time.monotonic):
        self.sock, self.limit, self.stop, self.report, self.clock = (
            sock,
            limit,
            stop,
            report,
            clock,
        )
        self.paced_seconds = 0
        self.since = clock()
        self.count = 0

    def __getattr__(self, name):
        return getattr(self.sock, name)

    def recv(self, n):
        rate = self.limit() * 125
        if self.stop.is_set() or rate <= 0:
            raise Paused()
        started = self.clock()
        buf = self.sock.recv(min(n, max(1, int(rate / 8)), 16384))
        # Count time that the sender took to deliver data towards the limit.
        before = self.clock()
        delay = started + len(buf) / rate - before
        if delay > 0:
            if self.stop.wait(delay):
                raise Paused()
            self.paced_seconds += self.clock() - before
        self.count += len(buf)
        now = self.clock()
        if now - self.since >= 1:
            self.report(round(self.count * 8 / 1000 / (now - self.since)))
            self.since, self.count = now, 0
        return buf


class Sync:
    def __init__(self, s, cid, cfg, stop, report, transfer):
        self.s, self.cid, self.cfg = s, cid, cfg
        self.stop, self.report, self.transfer = stop, report, transfer
        self.next_rate_check = 0
        self.cooldown = {}
        self.next_history = 0
        self.last = s.get("sdlast:" + cid, 0)
        self.speed = 0
        self.queue = 0

    def status(self, text, **extra):
        self.report(text, speed=self.speed, queue=self.queue, last=self.last, **extra)

    def limit(self):
        now = time.time()
        if now >= self.next_rate_check:
            self.rate = self.s.cameras()[self.cid].speed(now)
            self.next_rate_check = now + 1
        return self.rate

    def check(self):
        if self.stop.is_set() or not self.limit():
            raise Paused()

    def restore(self, blob=None):
        if blob is None:
            blob = self.s.get("auto:" + self.cid)
        if not blob:
            raise Paused()
        saved = saved_access(blob)
        t = Trial(None)
        t.stop = self.stop
        t.base = saved["region"]
        t.transport = connect(saved)
        t.devices = [{"deviceId": saved["device"], "deviceModel": saved["model"]}]
        return t

    def seen(self, start):
        return bool(
            self.s.rows(
                "SELECT 1 FROM sd_saved WHERE cam=? AND start=? UNION ALL SELECT 1 FROM clips WHERE cam=? AND start=? LIMIT 1",
                (self.cid, start, self.cid, start),
            )
        )

    def discover(self, t):
        self.check()
        now = time.time()
        zone = t.calendar(0, min(31, self.cfg.days))
        key = "sdfrom:" + self.cid
        first = self.s.get(key, "")
        if isinstance(first, int):
            # Freeze the start date. Deriving it from the current clock on every
            # scan would skip eligible footage after an overnight outage.
            local_day = datetime.fromtimestamp(
                first, TapoCloud._parse_camera_timezone(zone)
            ).strftime("%Y%m%d")
            with self.s.mutex:
                if self.s.get(key) != first:
                    raise Paused()
                self.s.set(key, local_day)
            first = local_day
        history = now >= self.next_history
        found = {}
        slots = self.s.weekly.slots(self.cid)
        prefixes = {
            r["start"]: r["end"]
            for r in self.s.rows(
                "SELECT start,end FROM sd_prefix WHERE cam=?", (self.cid,)
            )
        }
        seen = {
            r["start"]
            for r in self.s.rows(
                "SELECT start FROM sd_saved WHERE cam=? UNION SELECT start FROM clips WHERE cam=? AND start>?",
                (self.cid, self.cid, now - self.cfg.days * DAY),
            )
        }
        for day in t.dates if history else t.dates[:1]:
            self.check()
            if first and day < first:
                continue
            t.read_day(day)
            for c in t.clips:
                if (
                    now - self.cfg.days * DAY <= c.start
                    and (not first or c.local.strftime("%Y%m%d") >= first)
                    and c.end <= now - 15
                    and 0 < c.seconds <= MAX_SECONDS
                ):
                    part = sd_clip(slots, c, seen, prefixes)
                    if part and self.cooldown.get(part.start, 0) <= now:
                        found[part.start] = part
        if history:
            self.next_history = now + 900
        self.cooldown = {k: v for k, v in self.cooldown.items() if v > now}
        return [found[k] for k in sorted(found, reverse=True)]

    def grab(self, t, clip):
        self.check()
        if self.seen(clip.start):
            return

        def rate(kbps):
            self.speed = kbps
            self.status("Downloading")

        def progress(percent, _):
            self.check()
            self.status(
                "Downloading" if percent < 84 else "Checking recording", percent=percent
            )

        device = t.selected["deviceId"]

        def available_rate():
            # A paced clip can take many minutes. Yield at the next read, before
            # verification/publication. The event stays eligible for a full retry.
            if device in self.s.live_relays:
                raise MediaBusy()
            return self.limit()

        t.transport.pace = lambda sock: PacedSocket(
            sock, available_rate, self.stop, rate
        )
        model = t.selected["deviceModel"]
        cfg = check_target(self.s, self.cid, clip, model, automatic=True)
        root = self.s.root()
        # Only serialize final publication. A slow remote link must not block imports.
        with tempfile.TemporaryDirectory(
            prefix="TapoSync-SD-" + self.s.installation + "-"
        ) as tmp:
            t.folder = Path(tmp)
            t.pool = self.s.pool if cfg.storage_mode != "local" else None
            t.audio = cfg.audio
            t.clips = [clip]
            with self.s.sd_stream(device):
                result = t.download(0, progress)
            if result["video"] != "h264":
                raise Notice("Unsupported recording format.")
            while not self.transfer.acquire(timeout=1):
                self.check()
            try:
                self.check()
                if self.seen(clip.start):
                    return
                latest = check_target(self.s, self.cid, clip, model, automatic=True)
                if (
                    root != self.s.root()
                    or cfg.worker_config() != latest.worker_config()
                ):
                    raise Paused()
                if not self.s.cleanup(incoming=result["size"] + 1024**2):
                    raise Notice("Archive full.")
                self.check()
                self.s.set(
                    "sdwriting:" + self.cid, json.dumps([clip.start, result["seconds"]])
                )
                finish(self.s, self.cid, result["path"], clip.start, latest, event=True)
                self.s.run("DELETE FROM config WHERE k=?", ("sdwriting:" + self.cid,))
                remember_sd(self.s, self.cid, clip)
                self.last = int(time.time())
                self.s.set("sdlast:" + self.cid, self.last)
                if cfg.audio and not result["ok"]:
                    self.s.log(
                        "warning", "SD clip audio was missing or incomplete.", self.cid
                    )
                self.s.log("import", "Automatic SD recording saved.", self.cid)
            finally:
                self.transfer.release()

    def cycle(self):
        self.speed = 0
        self.check()
        if "1" not in self.s.weekly.slots(self.cid):
            self.queue = 0
            self.status("Paused by schedule")
            return
        self.s.root()
        self.status("Checking SD card")
        t = self.restore()
        try:
            if t.devices[0]["deviceId"] in self.s.live_relays:
                raise MediaBusy()
            clips = self.discover(t)
            self.queue = len(clips)
            started = time.monotonic()
            for clip in clips:
                try:
                    self.grab(t, clip)
                except Notice:
                    # Do not let one corrupt or unavailable event starve subsequent ones.
                    self.cooldown[clip.start] = time.time() + 600
                    self.s.log(
                        "warning",
                        "SD clip unavailable or insufficient space. Will retry.",
                        self.cid,
                    )
                    if len(self.cooldown) >= 3:
                        raise
                self.queue -= 1
                self.speed = 0
                if self.stop.is_set():
                    break
                if self.queue and time.monotonic() - started >= 60:
                    self.next_history = 0
                    return
                if self.queue <= 0:
                    break
            self.status("Waiting to retry" if self.cooldown else "Waiting for events")
        finally:
            t.transport.token = ""
            t.transport.close()


def run(s, cid, cfg, stop, report, transfer):
    job = Sync(s, cid, cfg, stop, report, transfer)
    delay = 5
    while not stop.is_set():
        try:
            job.cycle()
            if delay > 5:
                s.log("recovery", "Remote SD access restored.", cid)
            delay = 5
            wait = 2 if job.queue else 60
        except MediaBusy:
            job.speed = 0
            job.next_history = 0
            job.status("Waiting for camera")
            wait = 5
        except Paused:
            job.speed = 0
            job.next_history = 0
            job.status("Paused by schedule")
            wait = 5
        except Exception as exc:
            # Only local messages go to logs. Relay exceptions may include URLs.
            auth = isinstance(exc, Reconnect) or re.search(
                r"HTTP (401|403)\b|code[ =]+(-20651|-20675|-20677|-20680|-20681)\b",
                str(exc),
            )
            if delay == 5:
                s.log(
                    "warning",
                    "Remote SD access interrupted. Check power and sign-in. Retrying.",
                    cid,
                )
            job.speed = 0
            wait = 900 if auth else delay
            delay = min(300, delay * 2)
            job.next_history = 0
            job.status(
                "Reconnect Tapo" if auth else "Retrying SD access",
                retry=int(time.time() + wait),
            )
        stop.wait(wait)


def recover_sd(store):
    # The ordered marker is written only after verification and duplicate checks.
    # The final file is atomically renamed by finish before its catalog commit.
    for cid in store.cameras():
        key = "sdwriting:" + cid
        marker = store.get(key)
        if not marker:
            continue
        start, seconds, *extra = json.loads(marker)
        recovered = extra[0] if extra else 0
        base = key_for(cid, start)
        if not store.rows("SELECT 1 FROM clips WHERE cam=? AND start=?", (cid, start)):
            for ext in (".mp4", ".mp4.enc"):
                video = store.file(base + ext)
                if not video.is_file():
                    continue
                if not thumbnail(video).is_file():
                    video.rename(
                        video.with_name(
                            video.name + ".interrupted-" + str(time.time_ns())
                        )
                    )
                    continue
                store.run(
                    "INSERT OR IGNORE INTO clips(cam,start,seconds,path,size,motion,recovered,origin) VALUES(?,?,?,?,?,?,?,?)",
                    (
                        cid,
                        start,
                        seconds,
                        base + ext,
                        video.stat().st_size,
                        2 if recovered else 1,
                        recovered,
                        "live" if recovered else "direct",
                    ),
                )
                if recovered:
                    from .gaps import subtract

                    with store.mutex, store.db as db:
                        subtract(db, cid, start, start + recovered)
                else:
                    store.run(
                        "INSERT OR IGNORE INTO sd_saved VALUES(?,?)", (cid, start)
                    )
                store.log("recovery", "Recovered the last verified SD download.", cid)
        for ext in (
            ".writing",
            ".mp4.writing",
            ".preview",
            ".mp4.sealing",
            ".jpg.sealing",
        ):
            store.file(base + ext).unlink(missing_ok=True)
        store.run("DELETE FROM config WHERE k=?", (key,))
    temp = Path(tempfile.gettempdir()).resolve()
    for folder in temp.glob("TapoSync-SD-" + store.installation + "-*"):
        if folder.is_symlink() or folder.is_junction() or not folder.is_dir():
            continue
        for part in folder.glob(".pending-*"):
            if part.is_symlink() or part.is_junction() or not part.is_dir():
                continue
            for name in ("check.mp4", "track.mulaw", "stream.ts"):
                (part / name).unlink(missing_ok=True)
            if not any(part.iterdir()):
                part.rmdir()
        for staged in folder.glob("????-??-??_??-??-??.mp4"):
            staged.unlink(missing_ok=True)
        if not any(folder.iterdir()):
            folder.rmdir()
