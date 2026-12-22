"""Small rolling samples and shared upload admission for the recorder."""

import threading
import time
from collections import deque
from contextlib import contextmanager

import psutil

from .cloud_policy import CEILING, INTERVAL, TPS
from .store import GB

# Maximum probe level, threshold for a second upload, and normal gap multiplier.
PROFILES = {
    "conservative": (1, None, 1.5),
    "balanced": (3, 2, 1.0),
    "performance": (4, 1, 0.75),
}
MIN_GAP = {"drive": 0.2, "mega": 0.5}


def mode(count, pressure=False):
    if count == 0:
        return "Idle"
    if pressure or count > 500:
        return "Emergency"
    if count > 100:
        return "Recovery"
    if count > 10:
        return "Catch-up"
    return "Normal"


class UploadBudget:
    """One shared concurrency and outbound bandwidth budget across accounts."""

    def __init__(self):
        self.lock = threading.Lock()
        self.active = {}
        self.waiting = {}
        self.next_check = 0
        self.busy = 0
        self.pressure = False

    def resources(self, store):
        now = time.monotonic()
        if now >= self.next_check:
            self.next_check = now + 5
            self.busy = (
                min(3, self.busy + 1)
                if psutil.cpu_percent() >= 80
                else max(0, self.busy - 1)
            )
            used, free = store.storage()
            cfg = store.settings
            self.pressure = (
                free >= 0
                and min(cfg.local_gb * GB - used, free) < (cfg.reserve + 1) * GB
            )
        pool = store.pool
        if pool.low or pool.used > 0.75 * pool.limit:
            return "Memory pressure"
        if pool.battery or (pool.on_battery and store.settings.reduce_on_battery):
            return "Battery power"
        if self.busy >= 2:
            return "High CPU"
        return ""

    def pair_available(self, store):
        with self.lock:
            return (
                store.settings.upload_workers == 2
                and not self.active
                and not self.waiting
                and not self.resources(store)
            )

    @contextmanager
    def reserve(self, store, p, remote, wanted):
        # Reserve before starting I/O. Never hold a catalog or capture lock
        # while setting the local Rclone limits or waiting for transfers.
        with self.lock:
            maximum = 1 if self.resources(store) else store.settings.upload_workers
            available = maximum - sum(n for n, _ in self.active.values())
            now = time.monotonic()
            self.waiting = {k: t for k, t in self.waiting.items() if now - t < 3}
            other_waiting = self.waiting.keys() - {p}
            if other_waiting:
                wanted = 1
                if maximum == 1 and next(iter(self.waiting)) != p:
                    wanted = 0
            granted = max(0, min(available, wanted))
            if granted:
                self.waiting.pop(p, None)
                # A provider uses a single rclone process for all its copies.
                # Reduce any existing sender before allowing another to start.
                share = store.settings.upload_mbps * 125000 // (len(self.active) + 1)
                for _, client in self.active.values():
                    if hasattr(client, "bandwidth"):
                        client.bandwidth(share)
                if hasattr(remote, "bandwidth"):
                    remote.bandwidth(share)
                self.active[p] = (granted, remote)
            else:
                self.waiting[p] = now
        try:
            yield granted
        finally:
            if granted:
                with self.lock:
                    del self.active[p]
                    for provider in self.waiting:
                        store.pool.wake[provider].set()


class Controller:
    """Tune at most once a minute. Queue thresholds also bound learned speeds."""

    def __init__(self, store, provider, pace, budget):
        self.s, self.p, self.pace, self.budget = store, provider, pace, budget
        self.key = "cloud-learning:" + provider
        self.level = max(0, min(4, int(store.get(self.key, 0))))
        self.parallel = 1
        self.tps = TPS[provider]
        self.reason = ""
        self.hold = 0
        self.samples = deque(maxlen=5)
        self.reset()

    def reset(self):
        self.samples.clear()
        self.last_speed = self.last_latency = self.last_bytes = 0
        self.last_probe = False
        self.begin = time.monotonic()
        self.incoming = self.s.pool.arrivals[self.p]
        self.uploads = self.deletes = self.sent = self.errors = 0
        self.latency = 0
        self.initial = None

    def remember(self, policy, level):
        level = min(PROFILES[policy.profile][0], max(0, level))
        self.level = level
        if policy.learn and self.s.get(self.key, 0) != level:
            self.s.set(self.key, level)

    def failure(self):
        self.errors += 1
        policy = self.s.settings.account(self.p)
        if policy.adaptive:
            self.remember(policy, self.level // 2)
        self.parallel = 1
        self.hold = 2
        self.last_probe = False

    def sample(self, now, count, policy, busy):
        elapsed = now - self.begin
        arrivals = self.s.pool.arrivals[self.p]
        incoming = max(0, arrivals - self.incoming)
        # A removal by retention or a change in eligibility isn't an upload.
        drained = min(self.initial - count, self.uploads - incoming)
        self.samples.append(
            (elapsed, incoming, self.uploads, self.deletes, self.sent, drained)
        )
        latency = self.latency / max(1, self.uploads)
        speed = self.uploads / elapsed
        byte_rate = self.sent / elapsed
        if (
            policy.adaptive
            and not busy
            and not self.errors
            and count > 10
            and self.uploads
        ):
            # A run of longer SD videos can lower files/sec without lowering
            # throughput. Compare bytes as well as completion counts.
            slower = (
                self.last_latency
                and latency > 1.6 * self.last_latency
                and byte_rate <= self.last_bytes
            )
            stalled = (
                self.last_probe
                and speed <= self.last_speed * 1.02
                and byte_rate <= self.last_bytes * 1.02
            )
            self.last_probe = False
            if slower or stalled:
                self.remember(policy, self.level - 1)
                self.hold = 2
            elif self.hold:
                self.hold -= 1
            elif (
                count > 100
                or drained <= 0
                or count > drained * 3
                or self.budget.pressure
            ):
                # A successful trial is saved only after observing its result.
                self.remember(policy, self.level)
                previous = self.level
                self.level = min(self.level + 1, PROFILES[policy.profile][0])
                self.last_probe = previous < self.level
            else:
                self.remember(policy, self.level)
            self.last_speed, self.last_latency, self.last_bytes = (
                speed,
                latency,
                byte_rate,
            )
        else:
            self.last_probe = False
            self.last_speed = self.last_latency = self.last_bytes = 0
            if count and self.hold and not self.errors:
                self.hold -= 1
        self.initial = count
        self.incoming = arrivals
        self.begin = now
        self.uploads = self.deletes = self.sent = self.errors = 0
        self.latency = 0

    def tune(self, count):
        now = time.monotonic()
        policy = self.s.settings.account(self.p)
        with self.budget.lock:
            self.reason = self.budget.resources(self.s)
            pressure = self.budget.pressure
            if not count:
                self.budget.waiting.pop(self.p, None)
        if self.initial is None:
            self.initial = count
        if not policy.learn and self.s.get(self.key) is not None:
            self.s.run("DELETE FROM config WHERE k=?", (self.key,))
            self.level = 0
        if now - self.begin >= 60:
            self.sample(now, count, policy, self.reason)
        cap, second, multiplier = PROFILES[policy.profile]
        state = mode(count, pressure)
        bound = {"Idle": 0, "Normal": 0, "Catch-up": 2, "Recovery": 3, "Emergency": 4}[
            state
        ]
        level = min(cap, bound, self.level)
        if self.reason or self.hold or self.pace.strikes or not policy.adaptive:
            level = 0
        self.parallel = (
            2
            if second
            and level >= second
            and count >= 2
            and self.s.settings.upload_workers == 2
            else 1
        )
        self.tps = round(TPS[self.p] + (CEILING[self.p] - TPS[self.p]) * level / 4)
        gap = max(MIN_GAP[self.p], INTERVAL[self.p] * multiplier * (0.65**level))
        if not policy.adaptive:
            gap = policy.manual_gap
        if self.reason or self.hold or self.pace.strikes:
            gap = max(gap, INTERVAL[self.p] * (2 if self.reason else 1))
        self.pace.target(gap)

    def snapshot(self, count):
        policy = self.s.settings.account(self.p)
        samples = tuple(self.samples)
        cooling = self.pace.until > time.time()
        with self.budget.lock:
            active = self.budget.active.get(self.p, (0, None))[0]
            pressure = self.budget.pressure
        info = {
            "profile": policy.profile,
            "mode": "Cooldown" if cooling else mode(count, pressure),
            "health": self.pace.reason
            if cooling
            else self.reason or ("Recovering" if self.hold else "Healthy"),
            "workers": active,
            "slots": min(self.parallel, self.s.settings.upload_workers),
            "target": self.tps,
            "adaptive": policy.adaptive,
        }
        if samples:
            seconds, incoming, uploads, deletes, sent, drained = map(
                sum, zip(*samples, strict=True)
            )
            info.update(
                incoming=round(incoming * 3600 / seconds),
                uploads=round(uploads * 3600 / seconds),
                deletes=round(deletes * 3600 / seconds),
                net=round(drained * 3600 / seconds),
                mbps=round(sent * 8 / seconds / 1e6, 2),
                eta=round(count * seconds / drained)
                if count and drained > 0 and not cooling
                else None,
            )
        return info
