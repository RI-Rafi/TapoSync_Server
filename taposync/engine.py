import datetime as dt
import queue
import threading
import time

from .adaptive import UploadBudget
from .cloud import Cloud
from .media import STAMP, finish, inbox, live
from .store import DAY
from .vault import thumbnail


def spawn(fun, *args):
    t = threading.Thread(target=fun, args=args, daemon=True)
    t.start()
    return t


class Engine:
    def __init__(self, store):
        from .backups import Backups

        self.s = store
        budget = UploadBudget()
        self.clouds = {p: Cloud(store, p, budget) for p in ("drive", "mega")}
        self.transfer = threading.Lock()
        self.shutdown = threading.Event()
        self.workers = {}
        self.previews = {}
        self.state = {}
        self.gap_state = {}
        self.ready_for_gaps = threading.Event()
        self.threads = []
        self.started = int(time.time())
        self.errors = {}
        self.backups = Backups(self)

    def start(self):
        from .gaps import run as recover_gaps

        previous = self.s.get("heartbeat")
        if previous and self.started - previous > 15:
            self.s.log(
                "warning",
                f"Recorder was offline for about {self.started - previous} seconds. Check recordings for gaps.",
            )
        self.s.log("system", "TapoSync started. Checking unfinished recordings.")
        self.threads = [
            spawn(self.manage),
            spawn(recover_gaps, self),
            spawn(self.backups.run),
            *(spawn(self.cloud_loop, c) for c in self.clouds.values()),
        ]

    def stop(self):
        self.s.pool.stopping = True
        self.shutdown.set()
        with self.s.mutex:
            for relay in self.s.live_relays.values():
                relay.cancel()
        for wake in self.s.pool.wake.values():
            wake.set()
        for stop, _, _ in list(self.workers.values()):
            stop.set()
        try:
            self.s.pool.maintain()
        except OSError:
            self.s.log(
                "warning", "Unable to flush all RAM recordings to disk. Retrying."
            )
        deadline = time.time() + 15
        for thread in self.threads + [t for _, t, _ in list(self.workers.values())]:
            thread.join(max(0, deadline - time.time()))
        try:
            self.s.pool.maintain()
            self.finalize_ram()
        finally:
            for c in self.clouds.values():
                c.close()

    def camera_loop(self, cid, cfg, stop):
        last = self.s.get("last:" + cid, 0)
        self.state[cid] = {"status": "Connecting", "last": last}
        delay = 2
        offline = None

        def report(status, **kwargs):
            nonlocal last, delay, offline
            self.state[cid] = {**self.state[cid], "status": status, **kwargs}
            if "last" in kwargs:
                if offline is not None:
                    self.s.log(
                        "recovery",
                        f"Source recovered after {int(time.time() - offline)} seconds.",
                        cid,
                    )
                    offline = None
                delay = 2
                if kwargs["last"] - last >= 5:
                    last = kwargs["last"]
                    self.s.set("last:" + cid, last)

        if cfg.source == "direct":
            from .autosync import run

            run(self.s, cid, cfg, stop, report, self.transfer)
            return
        while not self.shutdown.is_set() and not stop.is_set():
            try:
                if cfg.source == "live" and not self.s.weekly.live(cid, time.time()):
                    offline, delay = None, 2
                    report("Paused by schedule", speed=0, retry=0)
                    preview = self.previews.get(cid)
                    if not preview or not any(
                        not v.done.is_set() for v in preview.viewers
                    ):
                        stop.wait(1)
                        continue
                else:
                    self.s.root()
                if cfg.source == "live":
                    self.state[cid]["connection"] = time.monotonic_ns()
                    if self.s.weekly.live(cid, time.time()):
                        report("Connecting", retry=0)
                    live(self.s, cid, cfg, stop, report, self.previews)
                    if not stop.is_set() and self.s.weekly.live(cid, time.time()):
                        raise OSError("Source closed")
                elif cfg.source == "folder":
                    inbox(self.s, cid, cfg, stop, report)
                    stop.wait(15)
                else:
                    report("Manual download")
                    return
            except Exception as e:  # noqa: BLE001 - supervisor logs the fault and retries the worker
                if stop.is_set():
                    break
                if cfg.source == "live" and not self.s.weekly.live(cid, time.time()):
                    # A preview failure during a planned pause is not a recording gap.
                    preview = self.previews.pop(cid, None)
                    if preview:
                        preview.close()
                    stop.wait(1)
                    continue
                if offline is None:
                    offline = time.time()
                    self.s.run(
                        "UPDATE clips SET motion=2 WHERE cam=? AND motion=0 AND start+seconds>=?",
                        (cid, int(offline) - 90),
                    )
                    self.s.log(
                        "warning",
                        f"Source interrupted ({type(e).__name__}). Check power, connection, credentials and disk. Retrying.",
                        cid,
                    )
                report("Reconnecting", retry=int(time.time() + delay), speed=0)
                stop.wait(delay)
                delay = min(delay * 2, 60)

    def recover(self):
        root = self.s.root()
        self.s.pool.recover()
        from .autosync import recover_sd

        try:
            recover_sd(self.s)
        except Exception as exc:
            self.s.log(
                "warning", f"Check interrupted SD import ({type(exc).__name__})."
            )
        for cid in self.s.cameras():
            from .fragments import recover

            for partial in (root / cid).glob("*/*/*/*.frag"):
                if not partial.resolve().is_relative_to(root.resolve()):
                    continue
                try:
                    recover(partial)
                    partial.replace(partial.with_suffix(".fready"))
                    self.s.log("recovery", "Recovered complete MP4 fragments.", cid)
                except ValueError as exc:
                    self.quarantine(partial, cid, exc)
            for partial in (root / cid / "inbox").glob("*.upload"):
                if partial.resolve().is_relative_to(root.resolve()):
                    partial.unlink(missing_ok=True)
                    self.s.log(
                        "warning",
                        "Manual upload interrupted. Import the export again.",
                        cid,
                    )
            for path in (root / cid).glob("*/*/*/*.nut"):
                if path.resolve().is_relative_to(root.resolve()):
                    path.replace(path.with_suffix(".ready"))
                    self.s.log(
                        "recovery",
                        "Recovering the unfinished segment from a previous run.",
                        cid,
                    )

    def finalize_ram(self):
        while True:
            try:
                cid, cfg, start, scratch = self.s.pool.ready.get_nowait()
            except queue.Empty:
                return
            if self.shutdown.is_set():
                scratch.spill()
                scratch.close()
                scratch.path.replace(
                    scratch.path.with_suffix(
                        ".fready" if scratch.path.suffix == ".frag" else ".ready"
                    )
                )
                continue
            try:
                finish(self.s, cid, scratch, start, cfg)
            except Exception as exc:
                self.s.log(
                    "warning",
                    f"Buffer conversion interrupted ({type(exc).__name__}). Check archive.",
                    cid,
                )

    def finalize(self):
        self.finalize_ram()
        cams = self.s.cameras()
        root = self.s.root()
        for cid, cfg in cams.items():
            for path in sorted((root / cid).glob("*/*/*/*.*ready")):
                if path.suffix not in (".ready", ".fready"):
                    continue
                if not path.resolve().is_relative_to(root.resolve()):
                    continue
                try:
                    start = int(dt.datetime.strptime(path.stem, STAMP).timestamp())
                    finish(self.s, cid, path, start, cfg)
                except OSError as exc:
                    if exc.errno in (28, 13, 2):
                        raise
                    self.quarantine(path, cid, exc)
                except Exception as exc:  # noqa: BLE001 - isolate a bad clip without stopping capture
                    if (
                        path.suffix == ".fready"
                        and cfg.engine_fallback
                        and cfg.recording_engine == "fmp4"
                        and cid not in self.s.engine_faults
                    ):
                        self.s.engine_faults.add(cid)
                        self.s.log(
                            "warning",
                            "Direct MP4 validation failed. Using Standard NUT for future clips.",
                            cid,
                        )
                    self.quarantine(path, cid, exc)
                if self.shutdown.is_set():
                    return

    def quarantine(self, path, cid, error):
        if path.exists():
            path.replace(path.with_suffix(".damaged"))
        self.s.log(
            "warning",
            f"Could not recover {path.stem} ({type(error).__name__}). Kept for inspection.",
            cid,
        )

    def manage(self):
        last = 0
        first = True
        while not self.shutdown.is_set():
            try:
                if first:
                    self.recover()
                    first = False
                now = int(time.time())
                cams = self.s.cameras()
                for cid, cfg in cams.items():
                    ident = cfg.worker_config()
                    if cid in self.workers:
                        stop, worker, prev = self.workers[cid]
                        if not worker.is_alive():
                            del self.workers[cid]
                            self.state.pop(cid, None)
                        else:
                            if ident != prev:
                                stop.set()
                            continue
                    if (cfg.enabled and cfg.source != "direct") or (
                        cfg.source == "direct" and self.s.get("auto:" + cid)
                    ):
                        stop = threading.Event()
                        self.workers[cid] = (
                            stop,
                            spawn(self.camera_loop, cid, cfg, stop),
                            ident,
                        )
                if now - last >= 10:
                    self.s.pool.maintain()
                    self.s.set("heartbeat", now)
                    self.s.run(
                        "DELETE FROM activity_daily WHERE day < date('now','localtime','-367 days')"
                    )
                    self.s.run("DELETE FROM sd_saved WHERE start<?", (now - 33 * DAY,))
                    self.s.cleanup(now)
                    self.s.run("DELETE FROM events WHERE ts<?", (now - 60 * DAY,))
                    for r in self.s.rows("""SELECT id,path FROM clips WHERE local=0 AND buffered=0 AND pin=0
                       AND NOT EXISTS (SELECT 1 FROM copies WHERE clip=clips.id AND state='ok') LIMIT 100"""):
                        thumbnail(self.s.file(r["path"])).unlink(missing_ok=True)
                        self.s.run("DELETE FROM copies WHERE clip=?", (r["id"],))
                        self.s.run("DELETE FROM clips WHERE id=?", (r["id"],))
                    last = now
                self.finalize()
                self.ready_for_gaps.set()
            except Exception as e:  # noqa: BLE001 - supervisor logs the fault and retries the worker
                if time.time() - self.errors.get("disk", 0) > 60:
                    self.s.log(
                        "warning",
                        f"Storage or worker unavailable ({type(e).__name__}). Retrying.",
                    )
                    self.errors["disk"] = time.time()
            self.shutdown.wait(1)

    def cloud_loop(self, cloud):
        delay = 5
        wake = self.s.pool.wake[cloud.provider]
        while not self.shutdown.is_set():
            wake.clear()
            try:
                wait = cloud.step()
                if delay > 5:
                    self.s.log("recovery", f"{cloud.provider} cloud worker recovered.")
                delay = 5
            except Exception as e:  # noqa: BLE001 - supervisor logs the fault and retries the worker
                cloud.state["status"] = "Retrying"
                try:
                    self.s.pool.maintain(failed=cloud.provider)
                except OSError:
                    self.s.log(
                        "warning", "SSD fallback unavailable. Check the archive drive."
                    )
                if cloud.backend and cloud.backend.process.poll() is not None:
                    cloud.close()
                if delay == 5:
                    self.s.log(
                        "warning",
                        f"{cloud.provider} cloud unavailable ({type(e).__name__}). Upload queue retained.",
                    )
                wait = delay
                delay = min(delay * 2, 120)
            if delay == 5:
                wake.wait(wait)
            else:
                self.shutdown.wait(wait)
