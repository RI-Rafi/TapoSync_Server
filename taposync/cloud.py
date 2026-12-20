"""One authenticated, loopback-only rclone process. No sync or directory purge."""

import json
import os
import secrets
import socket
import subprocess
import time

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
        return meta.get("ID", "")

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
        # Prioritize new evidence during recovery, then work through older clips.
        queue = s.rows(
            """SELECT c.*,p.attempt FROM clips c LEFT JOIN copies p ON
           p.clip=c.id AND p.provider=? WHERE local=1 AND (p.state IS NULL OR
           (p.state='retry' AND p.retry<=?)) ORDER BY c.start DESC""",
            (p, now),
        )
        queue = [
            r
            for r in queue
            if cfg.destination(r["cam"]) == p and cams[r["cam"]].needs_cloud(r, now)
        ]
        self.state["queue"] = len(queue)
        needed = queue[0]["size"] if queue else 0
        if limit.purge and (headroom < needed or now >= self.next_scan):
            # Keep motion events in Hybrid when capacity forces early pruning.
            rows = s.rows(
                """SELECT c.*,p.remote,p.identity FROM clips c JOIN copies p
                ON p.clip=c.id WHERE p.provider=? AND p.state='ok' AND c.pin=0 ORDER BY start""",
                (p,),
            )

            def priority(r):
                cam = cams[r["cam"]]
                expired = not cam.needs_cloud(r, now) and cam.mode != "off"
                ordinary = cam.mode == "hybrid" and not r["motion"]
                return (0 if expired else 1 if ordinary else 2, r["start"])

            candidates = [
                r
                for r in rows
                if cfg.destination(r["cam"]) == p and cams[r["cam"]].mode != "off"
            ]
            candidates.sort(key=priority)
            for r in candidates:
                if priority(r)[0] != 0 and headroom >= needed:
                    break
                if not r["remote"] == self.path(r):
                    raise ValueError("Unmanaged object")
                with s.cloud_guard:
                    if (
                        s.settings != cfg
                        or s.cameras()[r["cam"]] != cams[r["cam"]]
                        or s.rows("SELECT pin FROM clips WHERE id=?", (r["id"],))[0][
                            "pin"
                        ]
                    ):
                        continue
                    self.backend.remove(r)
                    s.run(
                        "UPDATE copies SET state='expired' WHERE clip=? AND provider=?",
                        (r["id"], p),
                    )
                self.free += r["size"]
                return 0.2
            self.next_scan = now + 60
        if not queue:
            return 3
        if headroom < needed:
            self.state["status"] = "Quota reached"
            return 15
        r = queue[0]
        if s.settings != cfg or s.cameras()[r["cam"]] != cams[r["cam"]]:
            return 1
        remote = self.path(r)
        try:
            identity = self.backend.upload(s.root(), r, remote)
            s.run(
                """INSERT OR REPLACE INTO copies(clip,provider,remote,identity,size,state)
                VALUES(?,?,?,?,?,'ok')""",
                (r["id"], p, remote, identity, r["size"]),
            )
            self.free -= r["size"]
            s.set("uploaded:" + p, now)
            self.state.update(status="Connected", last=now)
        except Exception:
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
        return 0.2

    def path(self, row):
        return "TapoSync/" + self.s.installation + "/" + row["path"]
