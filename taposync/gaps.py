"""Recover only missing whole seconds between two live recording boundaries."""

import json
import math
import tempfile
import time
from datetime import datetime
from pathlib import Path

from .autosync import PacedSocket, Paused, Reconnect, Sync
from .buffer import Scratch
from .media import finish
from .relay import MAX_SECONDS, Clip, Notice
from .store import DAY, MediaBusy, key_for
from .topo_client import TapoCloud
from .weekly import recovery_windows


def subtract(db, cid, start, end):
    """Subtract [start, end) from the persistent queue in the calling transaction."""
    for r in db.execute(
        "SELECT * FROM sd_gaps WHERE cam=? AND start<? AND end>?", (cid, end, start)
    ).fetchall():
        db.execute("DELETE FROM sd_gaps WHERE cam=? AND start=?", (cid, r["start"]))
        for a, b in ((r["start"], start), (end, r["end"])):
            if b > a:
                db.execute(
                    "INSERT INTO sd_gaps VALUES(?,?,?,?)", (cid, a, b, r["retry"])
                )


def enqueue(db, cid, start, end):
    for a, b in recovery_windows(db, cid, start, end):
        enqueue_window(db, cid, a, b)


def enqueue_window(db, cid, start, end):
    # Combine overlapping work, including volatile copies lost in a server restart.
    for r in db.execute(
        "SELECT * FROM sd_gaps WHERE cam=? AND start<=? AND end>=?", (cid, end, start)
    ).fetchall():
        db.execute("DELETE FROM sd_gaps WHERE cam=? AND start=?", (cid, r["start"]))
        start, end = min(start, r["start"]), max(end, r["end"])
    db.execute("INSERT INTO sd_gaps(cam,start,end) VALUES(?,?,?)", (cid, start, end))
    reconcile(db, cid, start, end)


def reconcile(db, cid, start, end):
    # Include imports, RAM, rotated local files and previous cloud-only recordings.
    # A retained catalog row is evidence of prior capture even during rotation.
    for r in db.execute(
        "SELECT start,seconds FROM clips WHERE cam=? AND start<? AND start+seconds>?",
        (cid, end, start),
    ).fetchall():
        subtract(db, cid, r["start"], math.ceil(r["start"] + r["seconds"]))


def record(db, cid, start, length, live):
    """Advance only on sealed RTSP segments, never on SD imports or a heartbeat."""
    end = math.ceil(start + length)
    if live:
        key = "gapedge:" + cid
        previous = db.execute("SELECT v FROM config WHERE k=?", (key,)).fetchone()
        if previous:
            enqueue(db, cid, previous["v"], start)
            end_edge = max(previous["v"], end)
        else:
            end_edge = end
        db.execute("INSERT OR REPLACE INTO config VALUES(?,?)", (key, end_edge))
    subtract(db, cid, start, end)


def forget(db, cid):
    db.execute("DELETE FROM sd_gaps WHERE cam=?", (cid,))
    db.execute("DELETE FROM config WHERE k IN (?,?)", ("gap:" + cid, "gapedge:" + cid))


def slices(windows, clips, now, chunk=MAX_SECONDS):
    """Intersect with available SD times. Request no pre-roll or overlap."""
    available = sorted((c.start, c.end) for c in clips if c.end <= now - 15)
    for a, b in windows:
        for lo, hi in available:
            if lo >= b:
                break
            if hi <= a:
                continue
            a = max(a, lo)
            while a < min(b, hi):
                end = min(b, hi, a + chunk)
                yield a, end
                a = end


def healthy(engine, cid):
    state = engine.state.get(cid, {})
    return (
        state.get("status") == "Recording" and time.time() - state.get("last", 0) < 10
    )


class Recovery(Sync):
    def __init__(self, engine, cid, cfg, blob):
        super().__init__(
            engine.s, cid, cfg, engine.shutdown, self.report_gap, engine.transfer
        )
        self.engine = engine
        self.blob = blob
        self.root = self.s.root()
        self.session = engine.state[cid].get("connection")

    def report_gap(self, status, **extra):
        self.engine.gap_state[self.cid] = {"status": status, **extra}

    def limit(self):
        # Called by the paced socket as well as at each transfer boundary.
        if (
            not healthy(self.engine, self.cid)
            or self.engine.state[self.cid].get("connection") != self.session
        ):
            raise Paused()
        if (
            time.time() >= self.next_rate_check
            and self.s.get("gap:" + self.cid) != self.blob
        ):
            raise Paused()
        return super().limit()

    def pending(self, start, end):
        with self.s.mutex, self.s.db as db:
            reconcile(db, self.cid, start, end)
            return bool(
                db.execute(
                    "SELECT 1 FROM sd_gaps WHERE cam=? AND start<=? AND end>=?",
                    (self.cid, start, end),
                ).fetchone()
            )

    def download(self, t, zone, start, end):
        self.check()
        if not self.pending(start, end):
            return

        def progress(percent, _):
            self.check()
            self.report_gap(
                "Recovering SD footage", percent=percent, start=start, end=end
            )

        t.clips = [Clip(start, end, datetime.fromtimestamp(start, zone))]
        t.pool = self.s.pool if self.cfg.storage_mode != "local" else None
        t.audio = self.cfg.audio
        with tempfile.TemporaryDirectory(
            prefix="TapoSync-SD-" + self.s.installation + "-"
        ) as folder:
            t.folder = Path(folder)
            with self.s.sd_stream(t.selected["deviceId"]):
                result = t.download(0, progress)
            path = result["path"]
            try:
                if (
                    result["video"] != "h264"
                    or abs(result["seconds"] - (end - start)) > 0.2
                ):
                    raise Notice("Incomplete recovery segment.")
                # Never hold the import lock for a network download or stall RTSP.
                while not self.transfer.acquire(timeout=1):
                    self.check()
                try:
                    self.commit(path, result, start, end)
                finally:
                    self.transfer.release()
            finally:
                if isinstance(path, Scratch):
                    path.close()

    def commit(self, path, result, start, end):
        s, cid = self.s, self.cid
        with s.recovery_guard:
            self.check()
            cfg = s.cameras()[cid]
            if (
                s.get("gap:" + cid) != self.blob
                or cfg.worker_config() != self.cfg.worker_config()
                or self.root != s.root()
                or start < time.time() - cfg.days * DAY
            ):
                raise Paused()
            if not self.pending(start, end):
                return
            if any(
                s.file(key_for(cid, start) + ext).exists()
                for ext in (".mp4", ".mp4.enc", ".nut", ".ready")
            ):
                raise Notice("Recording already in progress.")
            # Leave space for the next live segment. Recovery must not cause
            # disk cleanup to evict queued evidence or take the recorder offline.
            if not s.cleanup(
                incoming=result["size"] * 2 + 32_000_000, recovery_start=start
            ):
                raise Notice("Insufficient space for recovery.")
            s.set("sdwriting:" + cid, json.dumps([start, end - start, end - start]))
            finish(s, cid, path, start, cfg, True, recovered=end - start)
            s.run("DELETE FROM config WHERE k=?", ("sdwriting:" + cid,))
            if cfg.audio and not result["ok"]:
                s.log("warning", "Recovered SD audio was missing or incomplete.", cid)
            s.log(
                "import",
                f"Recovered {end - start}s from SD at {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(start))}.",
                cid,
            )

    def cycle(self, windows):
        self.check()
        self.report_gap("Checking SD coverage")
        t = self.restore(self.blob)
        try:
            t.transport.gap_recovery = True
            t.transport.pace = lambda sock: PacedSocket(
                sock, self.limit, self.stop, lambda _: None
            )
            zone = TapoCloud._parse_camera_timezone(
                t.calendar(0, min(31, self.cfg.days))
            )
            clips = []
            for day in t.dates:
                local = int(
                    datetime.strptime(day, "%Y%m%d").replace(tzinfo=zone).timestamp()
                )
                # The SD index may list a segment crossing midnight only on
                # the date when it began.
                if any(a < local + DAY + MAX_SECONDS and b > local for a, b in windows):
                    self.check()
                    t.read_day(day)
                    clips.extend(t.clips)
            failures = 0
            for start, end in slices(windows, clips, time.time(), self.cfg.seconds):
                try:
                    self.download(t, zone, start, end)
                except Notice:
                    # Isolate a bad slice so it cannot keep the rest of a
                    # long outage behind the same two failing requests.
                    with self.s.mutex, self.s.db as db:
                        if db.execute(
                            "SELECT 1 FROM sd_gaps WHERE cam=? AND start<=? AND end>=?",
                            (self.cid, start, end),
                        ).fetchone():
                            subtract(db, self.cid, start, end)
                            db.execute(
                                "INSERT INTO sd_gaps VALUES(?,?,?,?)",
                                (self.cid, start, end, int(time.time()) + 1800),
                            )
                    self.s.log(
                        "warning",
                        "SD range unavailable, incomplete or low on disk. Will retry.",
                        self.cid,
                    )
                    failures += 1
                    if failures >= 2:
                        return False
            return True
        finally:
            t.transport.token = ""
            t.transport.close()


def run_once(engine, cid, cfg, blob):
    s = engine.s
    now = int(time.time())
    with s.mutex, s.db as db:
        subtract(db, cid, 0, now - min(31, cfg.days) * DAY + 1)
        rows = db.execute(
            "SELECT * FROM sd_gaps WHERE cam=? ORDER BY start", (cid,)
        ).fetchall()
    if not rows:
        engine.gap_state[cid] = {"status": "Monitoring live recording"}
        return
    if not healthy(engine, cid):
        engine.gap_state[cid] = {"status": "Waiting for stable live recording"}
        return
    windows = [
        (r["start"], r["end"])
        for r in rows
        if r["retry"] <= now and r["end"] <= now - 15
    ]
    if not windows:
        return
    job = Recovery(engine, cid, cfg, blob)
    # Allow freshly closed SD segments time to appear. A persistent hole
    # should not trigger a full day of camera index reads every minute.
    delay = 60 if any(b >= now - 300 for _, b in windows) else 900
    try:
        if not job.cycle(windows):
            delay = 60
        job.report_gap(
            "Waiting for SD footage"
            if s.rows("SELECT 1 FROM sd_gaps WHERE cam=? LIMIT 1", (cid,))
            else "Monitoring live recording"
        )
    except MediaBusy:
        delay = 10
        job.report_gap("Waiting for camera")
    except Paused:
        delay = 120 if not healthy(engine, cid) else 10
        job.report_gap(
            "Waiting for stable live recording"
            if delay == 120
            else "Paused by schedule"
        )
    except Exception as exc:
        auth = isinstance(exc, Reconnect) or any(
            code in str(exc)
            for code in ("-20651", "-20677", "-20680", "-20212", "401", "403")
        )
        delay = 900 if auth else 120
        job.report_gap("Renew Tapo access" if auth else "Retrying SD access")
        s.log(
            "warning",
            "SD recovery access interrupted. Check Remote Tapo. Live recording remains independent.",
            cid,
        )
    with s.mutex, s.db as db:
        for a, b in windows:
            db.execute(
                "UPDATE sd_gaps SET retry=? WHERE cam=? AND start>=? AND end<=? AND retry<=?",
                (int(time.time()) + delay, cid, a, b, now),
            )


def run(engine):
    # Separate from the live supervisor and cloud workers. Idle costs no SD requests.
    while not engine.shutdown.wait(5):
        if not engine.ready_for_gaps.is_set():
            continue
        try:
            for cid, cfg in engine.s.cameras().items():
                if cfg.source == "live" and cfg.enabled:
                    blob = engine.s.get("gap:" + cid)
                    if blob:
                        run_once(engine, cid, cfg, blob)
        except Exception as exc:
            if not engine.shutdown.is_set():
                engine.s.log(
                    "warning",
                    f"SD recovery check interrupted ({type(exc).__name__}). Retrying.",
                )
                engine.shutdown.wait(60)
