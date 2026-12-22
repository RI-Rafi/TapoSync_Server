"""One authenticated, loopback-only rclone process. No sync or directory purge."""

import json
import math
import os
import secrets
import socket
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import PurePosixPath
from urllib.parse import quote

import httpx

from .cloud_policy import TPS, Pace, record
from .media import BASE
from .store import GB, reveal


class Remote:
    def __init__(self, provider, credentials=None):
        self.provider = provider
        self.fs = "bucket:"
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        password = secrets.token_hex(32)
        env = os.environ.copy()
        env.update(
            {
                "RCLONE_RC_USER": "taposync",
                "RCLONE_RC_PASS": password,
                "RCLONE_CONFIG_BUCKET_TYPE": provider,
            }
        )
        for k, v in (credentials or {}).items():
            env["RCLONE_CONFIG_BUCKET_" + k.upper()] = v
        self.process = subprocess.Popen(
            [
                str(BASE / "bin" / "rclone.exe"),
                "rcd",
                "--rc-serve",
                "--rc-addr",
                f"127.0.0.1:{port}",
                "--config",
                "",
                "--drive-use-trash=false",
                "--mega-hard-delete",
                "--immutable",
                "--tpslimit",
                str(TPS.get(provider, 0)),
                "--tpslimit-burst",
                "1",
                "--timeout",
                "40s",
                "--contimeout",
                "10s",
                "--low-level-retries",
                "2",
                "--retries",
                "1",
            ],
            env=env,
            creationflags=subprocess.CREATE_NO_WINDOW,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.client = httpx.Client(
            base_url=f"http://127.0.0.1:{port}/",
            auth=("taposync", password),
            timeout=120,
            trust_env=False,
        )

    def close(self):
        self.client.close()
        if self.process.poll() is None:
            self.process.terminate()
        self.process.wait(timeout=5)

    def call(self, op, **data):
        for i in range(40):
            try:
                response = self.client.post("operations/" + op, json=data)
                response.raise_for_status()
                return response.json()
            except httpx.ConnectError:
                if self.process.poll() is not None or i == 39:
                    raise
                time.sleep(0.1)

    def stat(self, remote):
        return self.call(
            "stat", fs=self.fs, remote=remote, opt={"filesOnly": True}
        ).get("item")

    def upload_buffer(self, data, row, remote):
        # A private in-process rclone memory object gives both backends an exact
        # size and seekable source. In particular, MEGA need not spool stdin.
        staging = ":memory:taposync"
        name = secrets.token_hex(16)
        try:
            result = self.client.post(
                "operations/uploadfile",
                params={"fs": staging, "remote": ""},
                files={"file": (name, data, "application/octet-stream")},
            )
            result.raise_for_status()
            return self.upload(staging, {**row, "path": name}, remote)
        finally:
            try:
                self.call("deletefile", fs=staging, remote=name)
            except Exception:
                # Even if the staging object couldn't be released, closing
                # this isolated worker releases all its process memory.
                self.close()

    def upload(self, root, row, remote):
        self.call(
            "copyfile",
            srcFs=str(root),
            srcRemote=row["path"],
            dstFs=self.fs,
            dstRemote=remote,
        )
        meta = self.stat(remote)
        if not meta or meta["Size"] != row["size"]:
            raise ValueError("Upload size mismatch")
        if self.provider in ("drive", "mega") and not meta.get("ID"):
            raise ValueError("Missing provider object ID")
        return meta.get("ID", "")

    def download(self, row, offset=0, end=None):
        meta = self.stat(row["remote"])
        if (
            not meta
            or not row["identity"]
            or meta.get("ID") != row["identity"]
            or meta["Size"] != row["size"]
        ):
            raise ValueError("Cloud recording unavailable or changed")
        path = "/[" + self.fs + "]/" + quote(row["remote"], safe="/")
        headers = {} if end is None else {"Range": f"bytes={offset}-{end}"}
        expected = row["size"] if end is None else end - offset + 1
        with self.client.stream("GET", path, headers=headers) as response:
            response.raise_for_status()
            if headers and response.status_code != 206:
                raise ValueError("Expected a partial download")
            size = 0
            for chunk in response.iter_bytes(128 * 1024):
                size += len(chunk)
                if size > expected:
                    raise ValueError("Unexpected cloud size")
                yield chunk
            if size != expected:
                raise ValueError("Incomplete download")

    def remove(self, row):
        meta = self.stat(row["remote"])
        if meta is not None:
            if (
                not row["identity"]
                or meta.get("ID") != row["identity"]
                or meta["Size"] != row["size"]
            ):
                raise ValueError("Remote object changed")
            self.call("deletefile", fs=self.fs, remote=row["remote"])
            if self.stat(row["remote"]) is not None:
                raise ValueError("Cloud deletion not confirmed")
        return meta is not None


class Cloud:
    def __init__(self, store, provider=None):
        self.provider = provider
        self.s = store
        self.backend = None
        self.state = {"status": "Disconnected"}
        self.refresh = 0
        self.free = None
        self.next_scan = 0
        self.prefer_upload = False
        self.queue_lock = threading.Lock()
        self.pace = Pace(store, provider) if provider else None

    def pending(self, p, cfg, cams, now, *, count=False, before=None):
        """Use the same eligibility predicate for scheduling and dashboard counts."""
        eligible = []
        params = [p, self.s.upload_from(p)]
        for cid, cam in cams.items():
            if cfg.destination(cid) != p or cam.mode == "off":
                continue
            eligible.append("(c.cam=? AND c.start>? AND (c.motion>0 OR c.start>?))")
            threshold = now - cam.ordinary_seconds() if cam.mode != "motion" else None
            params.extend((cid, now - cam.days * 86400, threshold))
        if not eligible:
            return 0 if count else []
        query = (
            """ FROM clips c LEFT JOIN copies p ON p.clip=c.id AND p.provider=?
            WHERE c.start>=? AND (c.local=1 OR c.buffered=1)
            AND (p.state IS NULL OR p.state='retry') AND ("""
            + " OR ".join(eligible)
            + ")"
        )
        if before is not None:
            query += " AND c.start<?"
            params.append(before)
        if count:
            return self.s.rows("SELECT count(*) AS n" + query, params)[0]["n"]
        limit = cfg.account(p)
        capacity = (limit.cloud_gb - limit.cloud_reserve) * GB
        return self.s.rows(
            "SELECT c.*,p.attempt"
            + query
            + " AND (p.retry IS NULL OR p.retry<=?) ORDER BY c.size>?,c.buffered DESC,c.start DESC LIMIT 1",
            (*params, now, capacity),
        )

    def rotation_candidates(self, p):
        # Usually the first clip suffices. Avoid loading the entire archive
        # for every deletion, and never hold the database mutex over I/O.
        start, clip = -1, 0
        while True:
            rows = self.s.rows(
                """SELECT c.*,p.remote,p.identity,p.size AS remote_size FROM clips c JOIN copies p
                ON p.clip=c.id WHERE p.provider=? AND p.state='ok' AND c.pin=0
                AND (c.start,c.id)>(?,?) ORDER BY c.start,c.id LIMIT 64""",
                (p, start, clip),
            )
            yield from rows
            if len(rows) < 64:
                return
            start, clip = rows[-1]["start"], rows[-1]["id"]

    def snapshot(self):
        p, s = self.provider, self.s
        totals = s.rows(
            "SELECT uploads,bytes,deletions,failures FROM cloud_daily WHERE provider=? AND day=?",
            (p, time.strftime("%Y-%m-%d")),
        )
        now = int(time.time())
        snapshot = {
            **self.state,
            "today": totals[0] if totals else {},
            "queue": self.pending(p, s.settings, s.cameras(), now, count=True),
            "uploadFrom": s.upload_from(p),
            "interval": round(self.pace.interval, 1),
            "retryAt": self.pace.until if self.pace.until > now else 0,
        }
        if snapshot["retryAt"]:
            snapshot["status"] = self.pace.reason
        return snapshot

    def clear_queue(self):
        """Skip older footage for this provider, even across restart and late SD imports."""
        s, p = self.s, self.provider
        with s.cloud_guard, self.queue_lock:
            cutoff = math.ceil(time.time())
            cfg, cams = s.settings, s.cameras()
            # Persist RAM-only clips before making the cutoff durable. Release
            # the archive guard between spills so capture can continue.
            while True:
                with s.guard:
                    paths = s.rows(
                        "SELECT cam,path FROM clips WHERE buffered=1 AND start<?",
                        (cutoff,),
                    )
                    pending = [
                        r["path"] for r in paths if cfg.destination(r["cam"]) == p
                    ]
                    if not pending:
                        skipped = self._commit_cutoff(cfg, cams, cutoff)
                        break
                    if pending[0] not in s.pool.held:
                        raise OSError("Buffer unavailable")
                    s.pool.spill(pending[0])
        s.pool.wake[p].set()
        s.log(
            "settings",
            f"{p} · Skipped {skipped} queued uploads. Local retention still applies.",
        )
        return skipped

    def _commit_cutoff(self, cfg, cams, cutoff):
        # Caller holds the archive guard from the last buffer check through commit.
        s, p = self.s, self.provider
        with s.mutex, s.db as db:
            skipped = self.pending(
                p, cfg, cams, int(time.time()), count=True, before=cutoff
            )
            db.execute(
                "INSERT OR REPLACE INTO config VALUES(?,?)",
                ("upload-from:" + p, cutoff),
            )
            db.execute(
                """DELETE FROM copies WHERE provider=? AND state='retry'
                AND clip IN (SELECT id FROM clips WHERE start<?)""",
                (p, cutoff),
            )
            for cid in cams:
                if cfg.destination(cid) == p:
                    db.execute(
                        """UPDATE clips SET fallback=0 WHERE cam=? AND start<? AND fallback=1
                        AND NOT EXISTS(SELECT 1 FROM copies WHERE provider=? AND clip=clips.id AND state='ok')""",
                        (cid, cutoff, p),
                    )
        return skipped

    def step(self):
        """The worker loop may wake early for new clips or a queue reset."""
        delay = self.pace.delay()
        if delay > 0 and self.s.settings.active(self.provider, self.s.cameras()):
            return min(delay, 5)
        try:
            return self.tick()
        except Exception as exc:
            if not self.pace.failed(exc):
                raise
            self.refresh = 0
            self.state["status"] = self.pace.reason
            self.s.pool.maintain(failed=self.provider)
            return 5

    def close(self):
        if self.backend:
            self.backend.close()
            self.backend = None

    @contextmanager
    def playback(self, row, offset=0, end=None):
        """Use the original provider even after a routing change."""
        if (
            self.path(row) != row["remote"]
            or ".." in PurePosixPath(row["path"]).parts
            or "\\" in row["path"]
            or row["path"].startswith("/")
        ):
            raise ValueError("Invalid cloud path")
        backend = self.backend
        temporary = backend is None
        if temporary:
            credentials = self.s.get("cloud:" + self.provider)
            if not credentials:
                raise ValueError("Account disconnected")
            backend = Remote(self.provider, json.loads(reveal(credentials)))
        try:
            yield backend.download(row, offset, end)
        finally:
            if temporary:
                backend.close()

    def tick(self):
        s = self.s
        cfg = s.settings
        cams = s.cameras()
        p = self.provider or cfg.provider
        if self.provider and not cfg.active(p, cams):
            p = "none"
        now = int(time.time())
        if self.backend and self.backend.provider != p:
            self.close()
        if p == "none":
            self.state = {"status": "Disconnected"}
            return 5
        if not self.backend:
            token = s.get("cloud:" + p)
            if not token:
                self.state = {"status": "Setup required"}
                return 10
            self.backend = Remote(p, json.loads(reveal(token)))
            self.refresh = 0
        if self.refresh <= now:
            about = self.backend.call("about", fs=self.backend.fs)
            self.free = about.get("free")
            if self.free is None:
                raise ValueError("Cannot check quota")
            self.refresh = now + 60
        limit = cfg.account(p)
        used = s.rows(
            "SELECT coalesce(sum(size),0) AS n FROM copies WHERE provider=? AND state='ok'",
            (p,),
        )[0]["n"]
        headroom = min(limit.cloud_gb * GB - used, self.free) - limit.cloud_reserve * GB
        self.state = {
            "status": "Connected",
            "used": used,
            "free": self.free,
            "last": s.get("uploaded:" + p, 0),
        }
        # Keep only one candidate in Python even after a long outage.
        cutoff = s.upload_from(p)
        queue = self.pending(p, cfg, cams, now)
        needed = queue[0]["size"] if queue else 0
        can_fit = needed <= (limit.cloud_gb - limit.cloud_reserve) * GB
        # Alternate catch-up uploads with expiration cleanup when space allows.
        prioritize = self.prefer_upload and queue and headroom >= needed
        if (
            limit.purge
            and not prioritize
            and (headroom < needed or now >= self.next_scan)
        ):
            # Oldest day first, then oldest clip. Stop as soon as there is
            # enough room so a nearly full account never loses an entire day.
            for r in self.rotation_candidates(p):
                cam = cams[r["cam"]]
                if cfg.destination(r["cam"]) != p or cam.mode == "off":
                    continue
                expired = not cam.needs_cloud(r, now)
                if not expired and (
                    not can_fit
                    or headroom >= needed
                    or not queue
                    or r["start"] >= queue[0]["start"]
                ):
                    continue
                if (
                    r["remote"] != self.path(r)
                    or r["size"] != r["remote_size"]
                    or not r["identity"]
                    or not r["path"].startswith(r["cam"] + "/")
                    or ".." in PurePosixPath(r["path"]).parts
                    or "\\" in r["path"]
                    or not r["path"].endswith((".mp4", ".mp4.enc"))
                ):
                    raise ValueError("Unmanaged object")
                with s.cloud_guard:
                    if s.upload_from(p) != cutoff or s.settings != cfg:
                        return 0.2
                    if (
                        s.settings.destination(r["cam"]) != p
                        or s.cameras()[r["cam"]] != cam
                        or not s.rows(
                            "SELECT 1 FROM clips WHERE id=? AND pin=0", (r["id"],)
                        )
                    ):
                        continue
                    removed = self.backend.remove(r)
                    with s.mutex, s.db as db:
                        db.execute(
                            "UPDATE copies SET state='expired' WHERE clip=? AND provider=?",
                            (r["id"], p),
                        )
                        if removed is not False:
                            record(db, p, deletions=1)
                if self.pace:
                    self.pace.success()
                if removed is not False:
                    self.free += r["size"]
                else:
                    self.refresh = 0
                self.prefer_upload = True
                self.refresh = min(self.refresh, now + 5)
                self.next_scan = 0
                return 0.2
            self.next_scan = now + 60
        if not queue:
            s.pool.unavailable.discard(p)
            with s.guard:
                for row in s.rows(
                    """SELECT c.* FROM clips c JOIN copies x ON c.id=x.clip
                    WHERE x.provider=? AND x.state='ok' AND c.fallback=1 AND c.pin=0 LIMIT 8""",
                    (p,),
                ):
                    self.release_fallback(row, p)
            return 3
        if headroom < needed:
            s.pool.maintain(failed=p)
            self.state["status"] = "Quota reached"
            return 15
        r = queue[0]
        self.prefer_upload = False
        if s.settings != cfg or s.cameras()[r["cam"]] != cams[r["cam"]]:
            return 1
        remote = self.path(r)
        # A local copy can be removed after the queue query. Reserve only the
        # chosen clip, without holding the archive lock over a network call.
        with self.queue_lock, s.guard:
            if (
                r["start"] < s.upload_from(p)
                or r["id"] in s.uploading
                or not s.rows(
                    "SELECT 1 FROM clips WHERE id=? AND path=? AND (local=1 OR buffered=1)",
                    (r["id"], r["path"]),
                )
            ):
                return 0.2
            s.uploading.add(r["id"])
        try:
            with s.guard:
                item = s.pool.held.get(r["path"])
            if item:
                try:
                    identity = self.backend.upload_buffer(item[1], r, remote)
                finally:
                    del item
            else:
                identity = self.backend.upload(s.root(), r, remote)
            if not identity:
                raise ValueError("Missing cloud identity")
            # Commit proof of the cloud copy before freeing any fallback.
            with self.queue_lock, s.guard, s.mutex, s.db as db:
                db.execute(
                    """INSERT OR REPLACE INTO copies(clip,provider,remote,identity,size,state)
                    VALUES(?,?,?,?,?,'ok')""",
                    (r["id"], p, remote, identity, r["size"]),
                )
                db.execute("UPDATE clips SET buffered=0 WHERE id=?", (r["id"],))
                record(db, p, uploads=1, size=r["size"])
            with s.guard:
                s.pool.drop(r["path"])
                if r["fallback"]:
                    self.release_fallback(r, p)
            self.free -= r["size"]
            if self.pace:
                self.pace.success()
            s.set("uploaded:" + p, now)
            s.pool.unavailable.discard(p)
            self.state.update(
                status="Connected",
                last=now,
                used=used + r["size"],
                free=self.free,
            )
        except Exception:
            self.refresh = 0
            s.pool.spill(r["path"])
            if s.rows(
                "SELECT 1 FROM copies WHERE clip=? AND provider=? AND state='ok'",
                (r["id"], p),
            ):
                raise
            attempt = (r["attempt"] or 0) + 1
            s.run(
                """INSERT OR REPLACE INTO copies(clip,provider,remote,size,state,attempt,retry)
                SELECT ?,?,?,?, 'retry',?,? WHERE ?>=coalesce((SELECT v FROM config WHERE k=?),0)""",
                (
                    r["id"],
                    p,
                    remote,
                    r["size"],
                    attempt,
                    now + min(900, 5 * 2 ** min(8, attempt)),
                    r["start"],
                    "upload-from:" + p,
                ),
            )
            raise
        finally:
            with s.guard:
                s.uploading.discard(r["id"])
        return 0.2

    def release_fallback(self, row, p):
        s = self.s
        # Never remove a pre-existing archive copy or a protected clip.
        if (
            s.settings.destination(row["cam"]) != p
            or s.cameras()[row["cam"]].storage_mode != "cloud"
        ):
            return
        current = s.rows(
            """SELECT local FROM clips WHERE id=? AND pin=0 AND fallback=1
            AND EXISTS(SELECT 1 FROM copies WHERE clip=? AND provider=? AND state='ok')""",
            (row["id"], row["id"], p),
        )
        if not current:
            return
        if current[0]["local"]:
            path = s.file(row["path"])
            if path.is_file() and path.stat().st_size != row["size"]:
                return
            try:
                path.unlink(missing_ok=True)
            except PermissionError:
                # Windows can keep a local playback handle open. Retry when idle.
                return
        s.run("UPDATE clips SET local=0,fallback=0 WHERE id=?", (row["id"],))

    def path(self, row):
        return "TapoSync/" + self.s.installation + "/" + row["path"]
