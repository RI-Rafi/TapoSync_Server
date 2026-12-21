"""One authenticated, loopback-only rclone process. No sync or directory purge."""

import json
import os
import secrets
import socket
import subprocess
import time
from contextlib import contextmanager
from pathlib import PurePosixPath
from urllib.parse import quote

import httpx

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


class Cloud:
    def __init__(self, store, provider=None):
        self.provider = provider
        self.s = store
        self.backend = None
        self.state = {"status": "Disconnected"}
        self.refresh = 0
        self.free = None
        self.next_scan = 0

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
        eligible = []
        params = [p, now]
        for cid, cam in cams.items():
            if cfg.destination(cid) != p or cam.mode == "off":
                continue
            eligible.append("(c.cam=? AND c.start>? AND (c.motion>0 OR c.start>?))")
            threshold = now - cam.ordinary_seconds() if cam.mode != "motion" else None
            params.extend((cid, now - cam.days * 86400, threshold))
        if not eligible:
            return 5
        queue = s.rows(
            """SELECT c.*,p.attempt,count(*) OVER () AS waiting FROM clips c LEFT JOIN copies p ON
           p.clip=c.id AND p.provider=? WHERE (local=1 OR buffered=1) AND (p.state IS NULL OR
           (p.state='retry' AND p.retry<=?)) AND ("""
            + " OR ".join(eligible)
            + ") ORDER BY c.buffered DESC,c.start DESC LIMIT 1",
            params,
        )
        self.state["queue"] = queue[0]["waiting"] if queue else 0
        needed = queue[0]["size"] if queue else 0
        can_fit = needed <= (limit.cloud_gb - limit.cloud_reserve) * GB
        if limit.purge and (headroom < needed or now >= self.next_scan):
            # Oldest day first, then oldest clip. Stop as soon as there is
            # enough room so a nearly full account never loses an entire day.
            rows = s.rows(
                """SELECT c.*,p.remote,p.identity,p.size AS remote_size FROM clips c JOIN copies p
                ON p.clip=c.id WHERE p.provider=? AND p.state='ok' AND c.pin=0
                ORDER BY c.start,c.id""",
                (p,),
            )
            for r in rows:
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
                    if (
                        s.settings != cfg
                        or s.cameras()[r["cam"]] != cam
                        or not s.rows(
                            "SELECT 1 FROM clips WHERE id=? AND pin=0", (r["id"],)
                        )
                    ):
                        continue
                    self.backend.remove(r)
                    s.run(
                        "UPDATE copies SET state='expired' WHERE clip=? AND provider=?",
                        (r["id"], p),
                    )
                self.free += r["size"]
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
        if s.settings != cfg or s.cameras()[r["cam"]] != cams[r["cam"]]:
            return 1
        remote = self.path(r)
        # A local copy can be removed after the queue query. Reserve only the
        # chosen clip, without holding the archive lock over a network call.
        with s.guard:
            if r["id"] in s.uploading or not s.rows(
                "SELECT 1 FROM clips WHERE id=? AND path=? AND (local=1 OR buffered=1)",
                (r["id"], r["path"]),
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
            with s.guard, s.mutex, s.db as db:
                db.execute(
                    """INSERT OR REPLACE INTO copies(clip,provider,remote,identity,size,state)
                    VALUES(?,?,?,?,?,'ok')""",
                    (r["id"], p, remote, identity, r["size"]),
                )
                db.execute("UPDATE clips SET buffered=0 WHERE id=?", (r["id"],))
            with s.guard:
                s.pool.drop(r["path"])
                if r["fallback"]:
                    self.release_fallback(r, p)
            self.free -= r["size"]
            s.set("uploaded:" + p, now)
            s.pool.unavailable.discard(p)
            self.state.update(
                status="Connected",
                last=now,
                queue=r["waiting"] - 1,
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
                VALUES(?,?,?,?,'retry',?,?)""",
                (
                    r["id"],
                    p,
                    remote,
                    r["size"],
                    attempt,
                    now + min(900, 5 * 2 ** min(8, attempt)),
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
