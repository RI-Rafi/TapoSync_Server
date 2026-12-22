"""Independent, adaptive limits for automatic uploads and cloud rotation."""

import json
import math
import re
import secrets
import time
from email.utils import parsedate_to_datetime

import httpx

# These are recorder safety budgets, not advertised account entitlements.
# A single mutation can cost several provider HTTP requests, including listing,
# metadata checks, chunk uploads, and verification.
TPS = {"drive": 8, "mega": 4}
CEILING = {"drive": 20, "mega": 10}
INTERVAL = {"drive": 1.0, "mega": 2.0}
RATE = "Rate limited"
TRANSFER = "Transfer quota"
STORAGE = "Storage full"


def retry_seconds(value):
    if not value:
        return 0
    try:
        if value.isdecimal():
            return int(value)
        return max(0, math.ceil(parsedate_to_datetime(value).timestamp() - time.time()))
    except (ValueError, TypeError, OverflowError, OSError):
        return 0


def classify(provider, exc):
    """Inspect rclone's wrapped error locally. Never persist response bodies."""
    code, retry = 0, 0
    message = str(exc)
    if isinstance(exc, httpx.HTTPStatusError):
        response = exc.response
        code = response.status_code
        retry = retry_seconds(response.headers.get("retry-after"))
        try:
            body = response.json()
            message = str(body.get("error", "")) if isinstance(body, dict) else ""
        except ValueError:
            message = response.text[:4096]
    msg = message.lower()
    compact = re.sub("[^a-z0-9]", "", msg)
    if "storagequotaexceeded" in compact or "storage quota has been exceeded" in msg:
        return STORAGE, retry
    if (
        code == 429
        or any(
            key in compact
            for key in (
                "ratelimit",
                "toomanyrequests",
                "resourceexhausted",
                "dailylimitexceeded",
            )
        )
        or re.search(r"\b429\b", msg)
        or (retry and code in (403, 503))
    ):
        return RATE, retry
    if provider == "mega":
        if any(
            key in compact
            for key in (
                "eoverquota",
                "egoingoverquota",
                "requestoverquota",
                "notenoughquota",
                "transferquota",
                "bandwidthquota",
            )
        ):
            # EOVERQUOTA alone is ambiguous. Only a fresh free-space check
            # may trigger storage rotation, never the transfer error itself.
            return TRANSFER, retry
        if any(
            key in compact
            for key in (
                "apieagain",
                "tryagain",
                "toomanyconnections",
                "etempunavail",
                "toomanyconcurrentipaddresses",
                "retriesexceeded",
            )
        ):
            return RATE, retry
    return "", 0


def record(db, provider, *, uploads=0, size=0, deletions=0, failures=0):
    # Roll over in recorder time. Success counters share the catalog transaction.
    db.execute(
        """INSERT INTO cloud_daily VALUES(?,?,?,?,?,?)
        ON CONFLICT(provider) DO UPDATE SET
        day=excluded.day,
        uploads=excluded.uploads+CASE WHEN day=excluded.day THEN uploads ELSE 0 END,
        bytes=excluded.bytes+CASE WHEN day=excluded.day THEN bytes ELSE 0 END,
        deletions=excluded.deletions+CASE WHEN day=excluded.day THEN deletions ELSE 0 END,
        failures=excluded.failures+CASE WHEN day=excluded.day THEN failures ELSE 0 END""",
        (provider, time.strftime("%Y-%m-%d"), uploads, size, deletions, failures),
    )


class Pace:
    def __init__(self, store, provider):
        self.s = store
        self.provider = provider
        self.key = "cloud-backoff:" + provider
        saved = json.loads(store.get(self.key, "{}"))
        self.until = saved.get("until", 0)
        self.reason = saved.get("reason", "")
        self.strikes = saved.get("strikes", 0)
        self.base = INTERVAL[provider]
        self.interval = saved.get("interval", self.base)
        self.next_slot = 0

    def delay(self):
        # Recordings can wake the idle worker, but cannot override the limit.
        return max(0, self.until - time.time(), self.next_slot - time.monotonic())

    def target(self, seconds):
        # Do not erase a provider-requested slowdown when the queue grows.
        if self.interval <= self.base and not self.strikes:
            self.interval = seconds
        self.base = seconds
        self.interval = max(seconds, self.interval)

    def success(self):
        if self.strikes:
            self.reason = ""
            self.strikes = self.until = 0
            self.s.run("DELETE FROM config WHERE k=?", (self.key,))
            self.s.log(
                "recovery", f"{self.provider} transfers resumed at reduced speed."
            )
        self.next_slot = time.monotonic() + self.interval
        self.interval = max(self.base, self.interval * 0.95)

    def failed(self, exc):
        with self.s.mutex, self.s.db as db:
            record(db, self.provider, failures=1)
        reason, retry = classify(self.provider, exc)
        if not reason:
            return False
        self.strikes = min(8, self.strikes + 1)
        self.reason = reason
        self.interval = max(self.base, min(12, self.interval * 2))
        initial = {RATE: 30, TRANSFER: 300, STORAGE: 60}[reason]
        delay = max(
            retry, min(3600, initial * 2 ** (self.strikes - 1))
        ) + secrets.randbelow(6)
        self.until = math.ceil(time.time()) + delay
        self.s.set(
            self.key,
            json.dumps(
                {
                    "reason": reason,
                    "strikes": self.strikes,
                    "until": self.until,
                    "interval": self.interval,
                }
            ),
        )
        self.s.log(
            "warning",
            f"{self.provider} · {reason}. Retrying in {delay}s. Queue retained.",
        )
        return True
