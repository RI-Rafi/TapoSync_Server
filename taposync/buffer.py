"""Bounded recording buffers. No RAM disk, extra service or preallocation."""

import io
import math
import os
import queue
import threading
import time

import win32api

MB = 1024**2


def atomic_write(path, data):
    temp = path.with_suffix(path.suffix + ".writing")
    with temp.open("wb") as out:
        out.write(data)
        out.flush()
        os.fsync(out.fileno())
    temp.replace(path)


class Pool:
    def __init__(self, store):
        self.s = store
        self.lock = threading.Lock()
        self.used = 0
        self.held = {}
        self.unavailable = set()
        self.ready = queue.SimpleQueue()
        self.wake = {p: threading.Event() for p in ("drive", "mega")}
        self.arrivals = dict.fromkeys(self.wake, 0)
        self.stopping = False
        self.resize()

    def limits(self):
        stats = win32api.GlobalMemoryStatusEx()
        available = stats["AvailPhys"] // MB
        count = len(self.s.cameras())
        minimum = min(2048, max(64, count * 64))
        ceiling = min(4096, 1024 + max(0, count - 2) * 256)
        maximum = max(minimum, min(ceiling, (available + self.used // MB) // 96 * 32))
        return dict(
            min=minimum,
            max=maximum,
            available=available,
            total=stats["TotalPhys"] // MB,
            cameras=count,
        )

    def resize(self):
        bounds = self.limits()
        self.limit = (
            min(bounds["max"], max(bounds["min"], self.s.settings.buffer_mb)) * MB
        )
        self.low = bounds["available"] < 512
        try:
            power = win32api.GetSystemPowerStatus()
            self.on_battery = power["ACLineStatus"] == 0
            self.battery = power["ACLineStatus"] == 0 and (
                power["BatteryLifePercent"] <= 10
                or (power["BatteryFlag"] != 255 and bool(power["BatteryFlag"] & 4))
            )
        except win32api.error:
            self.on_battery = False
            self.battery = False

    def snapshot(self):
        bounds = self.limits()
        with self.s.guard:
            pending = len(self.held)
        return dict(
            **bounds,
            used=self.used,
            capacity=self.limit // MB,
            pending=pending,
            low=self.low,
            battery=self.battery,
            fallback=self.s.rows(
                "SELECT count(*) n FROM clips WHERE fallback=1 AND local=1"
            )[0]["n"],
        )

    def claim(self, size):
        with self.lock:
            if (
                self.low
                or self.battery
                or self.stopping
                or self.used + size > self.limit
            ):
                return False
            self.used += size
            return True

    def release(self, size):
        with self.lock:
            self.used -= size

    def hold(self, rel, cid, data):
        # Caller holds the archive guard until the catalog row is committed.
        if self.used + len(data) > self.limit * 0.75 or not self.claim(len(data)):
            return False
        self.held[rel] = (cid, data, time.monotonic())
        return True

    def drop(self, rel):
        item = self.held.pop(rel, None)
        if item:
            self.release(len(item[1]))

    def spill(self, rel):
        with self.s.guard:
            if rel not in self.held:
                return
            cid, data, _ = self.held[rel]
            path = self.s.file(rel)
            atomic_write(path, data)
            fallback = self.s.cameras()[cid].storage_mode == "cloud"
            self.s.run(
                "UPDATE clips SET buffered=0,local=1,fallback=(? AND start>=?) WHERE path=?",
                (
                    int(fallback),
                    self.s.upload_from(self.s.settings.destination(cid), cid),
                    rel,
                ),
            )
            self.drop(rel)

    def maintain(self, failed=None):
        self.resize()
        with self.s.guard:
            if failed:
                self.unavailable.add(failed)
            settings = self.s.settings
            cams = self.s.cameras()
            for rel, (cid, _, when) in list(self.held.items()):
                dest = settings.destination(cid)
                if (
                    self.stopping
                    or self.low
                    or self.battery
                    or self.used > self.limit * 0.75
                    or time.monotonic() - when >= 30
                    or dest == failed
                    or cams[cid].storage_mode != "cloud"
                    or cams[cid].mode == "off"
                    or not self.s.get("cloud:" + dest)
                ):
                    self.spill(rel)

    def recover(self):
        # A crash between file rename and the SQL update leaves a valid SSD copy.
        s = self.s
        for r in s.rows("SELECT * FROM clips WHERE buffered=1"):
            path = s.file(r["path"])
            if path.is_file() and path.stat().st_size == r["size"]:
                s.run(
                    "UPDATE clips SET local=1,buffered=0,fallback=1 WHERE id=?",
                    (r["id"],),
                )
            else:
                # A volatile SD download must remain eligible for rediscovery.
                with s.mutex, s.db as db:
                    db.execute(
                        "DELETE FROM sd_saved WHERE cam=? AND start=?",
                        (r["cam"], r["start"]),
                    )
                    db.execute("UPDATE clips SET buffered=0 WHERE id=?", (r["id"],))
                    if not db.execute(
                        "SELECT 1 FROM copies WHERE clip=? AND state='ok'", (r["id"],)
                    ).fetchone():
                        db.execute("DELETE FROM copies WHERE clip=?", (r["id"],))
                        db.execute("DELETE FROM clips WHERE id=?", (r["id"],))
                        if s.get("gap:" + r["cam"]):
                            from .gaps import enqueue

                            enqueue(
                                db,
                                r["cam"],
                                r["start"],
                                math.ceil(r["start"] + r["seconds"]),
                            )
                        from .vault import thumbnail

                        thumbnail(path).unlink(missing_ok=True)
                s.log(
                    "warning",
                    "Power loss interrupted a RAM upload. Check SD history for a gap.",
                    r["cam"],
                )


class Scratch:
    """Seekable mux/download sink. Roll over to the normal staging path under pressure."""

    def __init__(self, pool, path):
        self.pool = pool
        self.path = path
        self.stream = io.BytesIO()
        self.size = 0
        self.disk = False

    def write(self, data):
        end = self.stream.tell() + len(data)
        extra = max(0, end - self.size)
        if not self.disk and extra and not self.pool.claim(extra):
            self.spill()
        self.size += extra
        return self.stream.write(data)

    def spill(self):
        if not self.disk:
            pos = self.stream.tell()
            file = self.path.open("w+b")
            try:
                file.write(self.stream.getbuffer())
                file.seek(pos)
            except Exception:
                file.close()
                raise
            self.stream.close()
            self.pool.release(self.size)
            self.disk = True
            self.stream = file
        self.stream.flush()

    def read(self, n=-1):
        return self.stream.read(n)

    def read_bytes(self):
        return self.stream.getvalue() if not self.disk else self.path.read_bytes()

    def seek(self, offset, whence=0):
        return self.stream.seek(offset, whence)

    def tell(self):
        return self.stream.tell()

    def seekable(self):
        return True

    def close(self):
        if not self.stream.closed:
            self.stream.close()
            if not self.disk:
                self.pool.release(self.size)

    def __del__(self):
        self.close()
