import datetime as dt
import io
import json
import threading
import time
from pathlib import Path

import av
import httpx
import pytest
from fastapi.testclient import TestClient

from taposync import vault
from taposync.api import build
from taposync.buffer import MB, Scratch
from taposync.cloud import Cloud, Remote
from taposync.cloud_policy import classify
from taposync.engine import Engine
from taposync.media import ffmpeg, finish, publish, remux, segment
from taposync.relay import Clip, Trial, verify
from taposync.store import GB, Store, key_for


class Bucket:
    fs = "test"

    def __init__(self, provider):
        self.provider = provider
        self.free = 10 * GB
        self.objects = {}
        self.reads = []
        self.removed = []
        self.offline = False

    def call(self, *args, **kw):
        return {"free": self.free}

    def upload(self, root, row, path):
        return self.upload_buffer((root / row["path"]).read_bytes(), row, path)

    def upload_buffer(self, data, row, path):
        if self.offline:
            raise TimeoutError()
        self.objects[path] = data
        return "owned"

    def download(self, row, start, end):
        assert row["identity"] == "owned"
        self.reads.append(row["remote"])
        if self.offline:
            raise TimeoutError()
        yield self.objects[row["remote"]][start : None if end is None else end + 1]

    def remove(self, row):
        self.removed.append(row["start"])

    def close(self):
        pass


@pytest.fixture
def system(tmp_path, monkeypatch):
    monkeypatch.setattr("win32api.GetSystemPowerStatus", lambda: {"ACLineStatus": 1})
    monkeypatch.setattr(
        "win32api.GlobalMemoryStatusEx",
        lambda: {"TotalPhys": 8192 * MB, "AvailPhys": 3900 * MB},
    )
    s = Store(tmp_path)
    e = Engine(s)
    cfg = s.settings
    cfg.routes = {"camera-1": "drive", "camera-2": "mega"}
    s.set("settings", cfg.model_dump_json())
    for cid, c in s.cameras().items():
        c.storage_mode = "cloud"
        c.mode = "continuous"
        s.save(cid, c)
    for p, w in e.clouds.items():
        s.set("cloud:" + p, b"mock")
        w.backend = Bucket(p)
    yield e
    s.db.close()


def client(e):
    app = build(e)
    c = TestClient(
        app,
        base_url="http://127.0.0.1",
        client=("127.0.0.1", 1234),
        headers={"x-taposync": "1"},
    )
    assert c.post(
        "/api/setup",
        json={
            "ticket": app.state.security.setup,
            "email": "test@example.test",
            "password": "test only long passphrase",
        },
    ).is_success
    return c


def insert(s, age=90, cam="camera-1", data=b"payload", *, start=None):
    if start is None:
        start = int(time.time()) - age
    rel = key_for(cam, start) + ".mp4"
    out = s.file(rel)
    out.parent.mkdir(exist_ok=True, parents=True)
    publish(s, cam, s.cameras()[cam], rel, out, start, 20, False, True, data)
    return s.rows("select * from clips where path=?", (rel,))[0]


def save_storage(c, s, **changes):
    return c.post(
        "/api/settings",
        json={
            **s.settings.model_dump(),
            **changes,
            "confirmPassword": "test only long passphrase",
        },
    )


def test_reserves_allow_zero(system):
    s = system.s
    c = client(system)
    accounts = {p: {"cloud_reserve": 0, "cloud_gb": 15} for p in ("drive", "mega")}
    assert save_storage(c, s, reserve=0, cloud_reserve=0, accounts=accounts).is_success
    state = c.get("/api/state").json()
    assert state["settings"]["reserve"] == state["settings"]["cloud_reserve"] == 0
    assert all(worker["reserve"] == 0 for worker in state["clouds"].values())
    for k in ("reserve", "cloud_reserve"):
        assert save_storage(c, s, **{k: -0.1}).status_code == 422
    for value, status in [(-1, 422), (15, 400), (0.25, 200)]:
        accounts["mega"]["cloud_reserve"] = value
        assert save_storage(c, s, accounts=accounts).status_code == status
    assert s.settings.account("mega").cloud_reserve == 0.25


def test_provider_swap_from_now_only(system):
    s = system.s
    c = client(system)
    original = s.settings.routes.copy()
    swapped = {"camera-1": "mega", "camera-2": "drive"}
    saved = {}
    pending = {}
    for cam, p in original.items():
        cfg = s.cameras()[cam]
        cfg.storage_mode = "ram"
        s.save(cam, cfg)
        saved[cam] = insert(s, 600, cam)
        system.clouds[p].tick()
        cfg.storage_mode = "cloud"
        s.save(cam, cfg)
        pending[cam] = insert(s, 300, cam)
        assert pending[cam]["buffered"]
        s.run(
            "INSERT INTO copies(clip,provider,state,retry) VALUES(?,?,'retry',?)",
            (pending[cam]["id"], p, int(time.time()) + 60),
        )
    assert save_storage(c, s, routes=swapped).is_success
    assert not s.rows("SELECT 1 FROM copies WHERE state='retry'")
    assert not s.pool.held
    cutoff = s.upload_from("mega", "camera-1")
    assert cutoff > pending["camera-1"]["start"]
    assert s.upload_from("drive", "camera-2") == cutoff
    assert not s.upload_from("drive") and not s.upload_from("mega")
    assert save_storage(c, s, reserve=0).is_success
    again = Store(s.home)
    try:
        assert again.settings.routes == swapped
        for cam, p in swapped.items():
            assert again.upload_from(p, cam) == cutoff
            assert Cloud(again, p).snapshot()["queue"] == 0
    finally:
        again.db.close()
    for cam, p in swapped.items():
        other = original[cam]
        w = system.clouds[p]
        late = insert(s, cam=cam, start=cutoff - 1)
        assert late["local"] and not late["buffered"] and not late["fallback"]
        assert s.file(pending[cam]["path"]).read_bytes() == b"payload"
        assert s.file(saved[cam]["path"]).exists()
        assert (
            system.clouds[other].path(saved[cam])
            in system.clouds[other].backend.objects
        )
        assert w.snapshot()["queue"] == 0
        current = insert(s, cam=cam, start=cutoff)
        assert w.snapshot()["queue"] == 1
        w.tick()
        assert w.path(current) in w.backend.objects and len(w.backend.objects) == 2
        assert not w.backend.removed


def test_switch_via_pause_and_default_keeps_other_camera_queue(system, monkeypatch):
    s = system.s
    c = client(system)
    held = insert(s, 180, "camera-1")
    other = insert(s, 180, "camera-2")
    with monkeypatch.context() as m:

        def full(*args):
            raise OSError("full")

        m.setattr("taposync.buffer.atomic_write", full)
        assert save_storage(c, s, provider="mega", routes={}).status_code == 409
    assert s.settings.destination("camera-1") == "drive"
    assert held["path"] in s.pool.held
    assert save_storage(c, s, routes={"camera-2": "mega"}).is_success
    assert save_storage(c, s, provider="mega").is_success
    assert s.upload_from("mega", "camera-1") and not s.upload_from("mega", "camera-2")
    assert other["path"] in s.pool.held
    w = system.clouds["mega"]
    assert w.snapshot()["queue"] == 1
    w.tick()
    assert set(w.backend.objects) == {w.path(other)}


@pytest.mark.parametrize(
    "provider,old,new",
    [("drive", "camera-1", "camera-2"), ("mega", "camera-2", "camera-1")],
)
def test_rotate_previous_camera_only_when_needed(system, provider, old, new):
    s = system.s
    c = client(system)
    w = system.clouds[provider]
    pinned = insert(s, 900, old)
    w.tick()
    s.run("UPDATE clips SET pin=1 WHERE id=?", (pinned["id"],))
    prior = insert(s, 600, old)
    w.tick()
    assert save_storage(
        c,
        s,
        routes={"camera-1": "mega", "camera-2": "drive"},
        accounts={provider: {"cloud_gb": 10, "cloud_reserve": 0, "purge": True}},
    ).is_success
    w.free = 0
    w.next_scan = 0
    w.tick()
    assert not w.backend.removed
    latest = insert(s, cam=new, start=s.upload_from(provider, new))
    w.tick()
    assert w.backend.removed == [prior["start"]]
    assert w.snapshot()["queue"] == 1
    w.tick()
    assert w.path(latest) in w.backend.objects and w.snapshot()["queue"] == 0
    assert (
        s.rows("SELECT state FROM copies WHERE clip=?", (pinned["id"],))[0]["state"]
        == "ok"
    )


@pytest.mark.parametrize("fails", [True, False])
def test_switch_during_active_upload(system, monkeypatch, fails):
    s = system.s
    drive, mega = system.clouds["drive"], system.clouds["mega"]
    old = insert(s, age=180)
    send = drive.backend.upload_buffer

    def change_during_upload(*args):
        updated = s.settings.model_copy(
            update={"routes": {"camera-1": "mega", "camera-2": "mega"}}
        )
        s.set("settings", updated.model_dump_json())
        if fails:
            raise TimeoutError()
        return send(*args)

    monkeypatch.setattr(drive.backend, "upload_buffer", change_during_upload)
    if fails:
        with pytest.raises(TimeoutError):
            drive.tick()
        assert not s.rows("SELECT * FROM copies")
    else:
        drive.tick()
        assert s.rows("SELECT provider,state FROM copies") == [
            {"provider": "drive", "state": "ok"}
        ]
    assert s.file(old["path"]).read_bytes() == b"payload"
    assert mega.snapshot()["queue"] == 0 and drive.snapshot()["queue"] == 0
    assert not s.uploading


def test_existing_backup_not_requeued_after_upgrade(system):
    s = system.s
    cfg = s.cameras()["camera-1"]
    cfg.storage_mode = "ram"
    s.save("camera-1", cfg)
    old = insert(s)
    system.clouds["drive"].tick()
    # Simulate a pre-upgrade switch without a recorded timestamp.
    s.settings.routes["camera-1"] = "mega"
    w = system.clouds["mega"]
    assert not s.upload_from("mega", "camera-1")
    assert w.snapshot()["queue"] == 0
    w.tick()
    assert not w.backend.objects and s.file(old["path"]).exists()


def test_clear_preserves_local_and_other_drive(system):
    s = system.s
    drive = system.clouds["drive"]
    original = insert(s, 800)
    drive.tick()
    saved = dict(drive.backend.objects)
    retry = insert(s, 300)
    s.pool.spill(retry["path"])
    s.run(
        "INSERT INTO copies(clip,provider,state,retry) VALUES(?, 'drive','retry',?)",
        (retry["id"], int(time.time()) + 500),
    )
    ram = insert(s, 120)
    other = insert(s, 90, "camera-2")
    c = client(system)
    path = "/api/clear-queue/drive"
    assert c.post(path, json={"confirmPassword": "wrong"}).status_code == 401
    assert c.get("/api/state").json()["clouds"]["drive"]["queue"] == 2
    confirm = {"confirmPassword": "test only long passphrase"}
    assert c.post(path, json=confirm).json()["skipped"] == 2
    assert c.post("/api/clear-queue/other", json=confirm).status_code == 422
    assert s.upload_from("drive") and not s.upload_from("mega")
    assert drive.backend.objects == saved
    assert s.rows("SELECT clip,state FROM copies") == [
        {"clip": original["id"], "state": "ok"}
    ]
    assert other["path"] in s.pool.held
    old_sd = insert(s, 400)
    for r in [ram, retry, old_sd]:
        assert s.file(r["path"]).read_bytes() == b"payload"
        assert s.rows(
            "select local,fallback,buffered from clips where id=?", (r["id"],)
        ) == [{"local": 1, "fallback": 0, "buffered": 0}]
    assert c.get("/api/state").json()["clouds"]["mega"]["queue"] == 1
    worker = Cloud(s, "drive")
    worker.backend = drive.backend
    assert worker.snapshot()["queue"] == 0
    new = insert(s, start=s.upload_from("drive") + 1)
    worker.step()
    assert worker.path(new) in drive.backend.objects
    assert worker.snapshot()["queue"] == 0
    assert worker.snapshot()["today"]["uploads"] == 2


def test_clear_during_upload_and_disk_failure(system, monkeypatch):
    s = system.s
    worker = system.clouds["drive"]
    clip = insert(s)
    with monkeypatch.context() as m:

        def failed(*a):
            raise OSError("disk full")

        m.setattr("taposync.buffer.atomic_write", failed)
        with pytest.raises(OSError):
            worker.clear_queue()
        assert not s.upload_from("drive") and clip["path"] in s.pool.held
    upload = worker.backend.upload_buffer

    def clear_during_transfer(*args):
        assert worker.clear_queue() == 1
        return upload(*args)

    monkeypatch.setattr(worker.backend, "upload_buffer", clear_during_transfer)
    worker.step()
    assert s.file(clip["path"]).read_bytes() == b"payload"
    assert worker.snapshot()["queue"] == 0
    assert worker.snapshot()["today"]["uploads"] == 1


@pytest.mark.parametrize(
    ("provider", "message", "expected"),
    [
        ("drive", "googleapi: Error 403: userRateLimitExceeded", "Rate limited"),
        ("drive", "googleapi: Error 403: storageQuotaExceeded", "Storage full"),
        ("drive", "Error 403: insufficientPermissions", ""),
        ("mega", "MEGA: Rate limit reached", "Rate limited"),
        ("mega", "Request over quota", "Transfer quota"),
        ("mega", "Try again", "Rate limited"),
    ],
)
def test_rclone_rate_signals(provider, message, expected):
    response = httpx.Response(
        500, json={"error": message}, request=httpx.Request("POST", "http://localhost")
    )
    with pytest.raises(httpx.HTTPStatusError) as error:
        response.raise_for_status()
    assert classify(provider, error.value) == (expected, 0)


def test_automatic_backoff_restart_and_daily_statistics(system, monkeypatch):
    s = system.s
    drive = system.clouds["drive"]
    insert(s, 90)
    insert(s, 60)
    insert(s, 60, "camera-2")

    def rejected(*a):
        httpx.Response(
            429,
            headers={"retry-after": "120"},
            request=httpx.Request("POST", "http://localhost"),
        ).raise_for_status()

    with monkeypatch.context() as m:
        m.setattr(drive.backend, "upload_buffer", rejected)
        drive.step()
    status = drive.snapshot()
    assert status["retryAt"] >= int(time.time()) + 120 and status["queue"] == 2
    assert status["status"] == "Rate limited" and status["today"]["failures"] == 1
    system.clouds["mega"].step()
    assert system.clouds["mega"].snapshot()["today"]["uploads"] == 1
    reboot = Cloud(s, "drive")
    reboot.backend = drive.backend
    assert reboot.step() > 0 and not drive.backend.objects
    monkeypatch.setattr(time, "time", lambda: status["retryAt"] + 1)
    reboot.step()
    assert reboot.snapshot()["retryAt"] == 0 and len(drive.backend.objects) == 1
    assert reboot.pace.interval > reboot.pace.base
    assert reboot.step() > 0 and len(drive.backend.objects) == 1
    reboot.pace.next_slot = 0
    reboot.step()
    assert len(drive.backend.objects) == 2
    assert reboot.snapshot()["today"] == {
        "uploads": 2,
        "deletions": 0,
        "bytes": 14,
        "failures": 1,
    }
    s.run("update cloud_daily set day='2001-01-01'")
    assert reboot.snapshot()["today"] == {}
    s.settings.accounts["drive"] = s.settings.account("drive")
    s.settings.accounts["drive"].purge = True
    reboot.pace.next_slot = 0
    reboot.free = 0
    insert(s, 10)
    reboot.step()
    assert reboot.snapshot()["today"] == {
        "uploads": 0,
        "deletions": 1,
        "bytes": 0,
        "failures": 0,
    }


def test_cleanup_alternates_with_uploads_and_obeys_cooldown(system, monkeypatch):
    s = system.s
    worker = system.clouds["drive"]
    s.settings.accounts["drive"] = s.settings.account("drive")
    s.settings.accounts["drive"].purge = True
    for age in (600, 500):
        insert(s, age)
        worker.tick()
    s.run("UPDATE clips SET start=start-604800")
    worker.next_scan = 0
    new = insert(s)
    with monkeypatch.context() as m:

        def limited(*a):
            raise ValueError("googleapi: Error 403: rateLimitExceeded")

        m.setattr(worker.backend, "remove", limited)
        worker.pace.next_slot = 0
        worker.step()
        assert worker.snapshot()["status"] == "Rate limited"
        assert worker.snapshot()["today"]["deletions"] == 0
    worker.step()
    assert not worker.backend.removed
    worker.pace.until = 0
    worker.step()
    assert len(worker.backend.removed) == 1
    worker.pace.next_slot = 0
    worker.step()
    assert worker.path(new) in worker.backend.objects
    assert len(worker.backend.removed) == 1


def test_large_file_does_not_block_other_uploads(system):
    s = system.s
    w = system.clouds["drive"]
    small = insert(s, 100)
    large = insert(s, 60)
    s.run("UPDATE clips SET size=? WHERE id=?", (25 * GB, large["id"]))
    w.step()
    assert w.path(small) in w.backend.objects
    assert w.snapshot()["queue"] == 1


@pytest.mark.parametrize(("p", "cam"), [("drive", "camera-1"), ("mega", "camera-2")])
def test_fresh_ssd_precedes_late_ram_import(system, p, cam):
    s = system.s
    w = system.clouds[p]
    fresh = insert(s, 30, cam)
    s.pool.spill(fresh["path"])
    old = insert(s, 3600, cam)
    assert old["buffered"]
    w.step()
    assert list(w.backend.objects) == [w.path(fresh)]
    assert w.snapshot()["queue"] == 1
    assert old["path"] in s.pool.held


@pytest.mark.parametrize("p", ["drive", "mega"])
def test_probes_back_off_and_learn(system, p):
    s = system.s
    w = system.clouds[p]
    c = w.controller
    assert s.settings.account(p).profile == "balanced"
    c.tune(333)
    base = c.tps
    assert c.snapshot(333)["mode"] == "Recovery"
    for uploads, queue in ((10, 325), (14, 313)):
        s.pool.arrivals[p] += 2
        c.uploads = uploads
        c.sent = uploads * 8_000_000
        c.latency = uploads * 1.5
        c.begin -= 60
        c.tune(queue)
    stats = c.snapshot(313)
    assert stats["uploads"] == 720 and stats["incoming"] == 120
    assert stats["net"] == 600 and 1877 <= stats["eta"] <= 1880
    assert stats["mbps"] == 12.8
    assert c.tps > base and c.parallel == 2
    assert Cloud(s, p).controller.level == 1
    c.begin -= 60
    c.uploads = 12
    c.sent = 96_000_000
    c.latency = 18
    c.tune(301)
    assert c.hold and c.parallel == 1 and c.level == 1
    c.reset()
    assert "eta" not in c.snapshot(300)
    assert c.snapshot(0)["mode"] == "Idle"


@pytest.mark.parametrize(
    ("profile", "workers", "target"),
    [("conservative", 1, 11), ("balanced", 2, 17), ("performance", 2, 20)],
)
def test_profile_safety_and_manual_override(system, profile, workers, target):
    s = system.s
    cfg = s.settings
    policy = cfg.accounts["drive"] = cfg.account("drive")
    policy.profile = profile
    c = system.clouds["drive"].controller
    c.level = 4
    c.tune(600)
    assert c.parallel == workers and c.tps == target
    assert c.snapshot(600)["mode"] == "Emergency"
    s.pool.on_battery = True
    c.tune(600)
    assert c.parallel == 1 and c.reason == "Battery power"
    s.pool.on_battery = False
    s.pool.low = True
    c.tune(600)
    assert c.parallel == 1 and c.reason == "Memory pressure"
    s.pool.low = False
    c.budget.busy = 3
    c.tune(600)
    assert c.parallel == 1 and c.reason == "High CPU"
    c.budget.busy = 0
    policy.adaptive = False
    policy.manual_gap = 5
    c.tune(600)
    assert c.parallel == 1 and c.pace.interval == 5
    policy.adaptive = True
    c.tune(1)
    assert c.parallel == 1 and c.snapshot(1)["mode"] == "Normal"


def test_shared_limits(system, monkeypatch):
    s = system.s
    drive, mega = system.clouds["drive"], system.clouds["mega"]
    budget = drive.budget
    assert budget is mega.budget
    rates = []
    for worker in (drive, mega):
        monkeypatch.setattr(worker.backend, "bandwidth", rates.append, raising=False)
    with budget.reserve(s, "drive", drive.backend, 1) as a:
        with budget.reserve(s, "mega", mega.backend, 2) as b:
            assert a == b == 1
            assert rates == [8750000, 4375000, 4375000]
    with budget.reserve(s, "mega", mega.backend, 2) as b:
        assert b == 2 and rates[-1] == 8750000
        with budget.reserve(s, "drive", drive.backend, 1) as a:
            assert not a
    assert not budget.active and s.pool.wake["drive"].is_set()
    s.settings.upload_workers = 1
    with budget.reserve(s, "drive", drive.backend, 2) as a:
        assert a == 1


def test_pair_confirms_success_separately_from_throttled_clip(system, monkeypatch):
    s = system.s
    w = system.clouds["mega"]
    for age in range(30, 400, 30):
        insert(s, age, "camera-2")
    w.controller.level = 2
    barrier = threading.Barrier(2, timeout=5)
    upload = w.backend.upload_buffer

    def transfer(data, row, path):
        barrier.wait()
        if row["id"] == 2:
            raise ValueError("Rate limit reached")
        return upload(data, row, path)

    monkeypatch.setattr(w.backend, "upload_buffer", transfer)
    w.step()
    stats = w.snapshot()
    assert stats["controller"]["mode"] == "Cooldown" and stats["queue"] == 12
    assert stats["today"]["failures"] == 1 and stats["today"]["uploads"] == 1
    assert not s.uploading and not w.budget.active
    assert s.rows("SELECT clip,state FROM copies ORDER BY clip") == [
        {"clip": 1, "state": "ok"},
        {"clip": 2, "state": "retry"},
    ]
    assert s.rows("SELECT local FROM clips WHERE id=2")[0]["local"]
    assert w.step() > 0 and len(w.backend.objects) == 1


def test_pair_prepares_only_one_extra_clip(system):
    s = system.s
    w = system.clouds["drive"]
    for age in (1000, 900, 800):
        insert(s, age)
        w.tick()
    s.settings.accounts["drive"] = s.settings.account("drive")
    s.settings.accounts["drive"].purge = True
    w.free = 2 * GB + 7
    w.controller.parallel = 2
    insert(s, 90)
    insert(s, 60)
    w.tick()
    assert len(w.backend.removed) == 1
    w.tick()
    assert w.snapshot()["queue"] == 0
    assert w.snapshot()["today"]["uploads"] == 5
    assert len(w.backend.removed) == 1
    assert not w.budget.active


def test_profiles_persist_across_reload(system):
    c = client(system)
    state = c.get("/api/state").json()
    payload = state["settings"]
    assert payload["upload_workers"] == 2 and payload["upload_mbps"] == 70
    payload["confirmPassword"] = "test only long passphrase"
    for p, profile in (("drive", "performance"), ("mega", "conservative")):
        account = state["clouds"][p]["policy"]
        assert account["profile"] == "balanced"
        payload["accounts"][p] = {**account, "profile": profile}
    assert c.post("/api/settings", json=payload).is_success
    again = Store(system.s.home)
    try:
        assert again.settings.account("drive").profile == "performance"
        assert again.settings.account("mega").profile == "conservative"
    finally:
        again.db.close()
    assert (
        c.post("/api/settings", json={**payload, "upload_workers": 3}).status_code
        == 422
    )


def delete_request(*clips):
    return {
        "confirmPassword": "test only long passphrase",
        "clips": [
            dict(
                id=r["id"],
                cam=r["cam"],
                start=r["start"],
                backed=bool(r.get("providers")),
            )
            for r in clips
        ],
    }


@pytest.mark.parametrize("encrypted", [False, True])
def test_delete_local_preserves_both_cloud_copies_and_playback(system, encrypted):
    s = system.s
    c = client(system)
    cid = "camera-1"
    cfg = s.cameras()[cid]
    cfg.storage_mode = "ram"
    s.save(cid, cfg)
    original = b"test recording bytes"
    if encrypted:
        vault.media_key(s, create=True)
    start = int(time.time()) - 240
    rel = key_for(cid, start) + (".mp4.enc" if encrypted else ".mp4")
    file = s.file(rel)
    file.parent.mkdir(parents=True, exist_ok=True)

    def encode(data):
        return vault.encrypt(s, data) if encrypted else data

    publish(s, cid, cfg, rel, file, start, 30, False, False, encode(original))
    vault.thumbnail(file).write_bytes(encode(b"thumbnail"))
    system.clouds["drive"].tick()
    # Legacy catalogs can have verified copies on both providers. A route
    # change now skips this clip, so seed the historical second copy directly.
    mega = system.clouds["mega"]
    row = s.rows("SELECT * FROM clips")[0]
    path = mega.path(row)
    identity = mega.backend.upload(s.root(), row, path)
    s.run(
        """INSERT INTO copies(clip,provider,remote,identity,size,state)
        VALUES(?,'mega',?,?,?,'ok')""",
        (row["id"], path, identity, row["size"]),
    )
    records = s.rows("SELECT * FROM copies")
    assert len(records) == 2
    day = dt.date.fromtimestamp(start).isoformat()
    days = "/api/recording-days?month=" + day[:7]
    assert c.get(days).json()["days"] == {day: 1}
    r = c.get("/api/clips").json()[0]
    assert r["local"] and set(r["providers"].split(",")) == {"drive", "mega"}
    body = delete_request(r)
    assert c.post("/api/delete-local", json=body).json() == {"removed": 1, "skipped": 0}
    assert not file.exists() and s.storage()[0] == 0
    assert s.rows("SELECT * FROM copies") == records
    assert c.get(days).json()["days"] == {day: 1}
    assert not c.get("/api/clips?day=" + day).json()[0]["local"]
    assert c.get("/api/media/1/thumb").content == b"thumbnail"
    for provider in ("drive", "mega"):
        s.settings.routes[cid] = provider
        assert c.get("/api/media/1/video").content == original
        assert system.clouds[provider].backend.reads
        assert not system.clouds[provider].backend.removed
    assert c.post("/api/delete-local", json=body).json()["skipped"] == 1
    assert s.rows("SELECT * FROM copies") == records


def test_recording_time_search_and_next(system):
    s = system.s
    c = client(system)
    base = int(dt.datetime(2024, 2, 29, 18, 30).timestamp())
    for i in range(-4, 100):
        insert(s, start=base + i * 30)
    same = insert(s, start=base, cam="camera-2")
    insert(s, start=base - 86400)
    insert(s, start=base + 86400)
    s.run("UPDATE clips SET local=0 WHERE id=?", (same["id"],))
    s.run(
        "INSERT INTO copies(clip,provider,state) VALUES(?, 'mega','ok')", (same["id"],)
    )
    url = "/api/clips?day=2024-02-29&at=18:30"
    rows = c.get(url).json()
    assert len(rows) == 96
    assert [r["start"] for r in rows[:5]] == [
        base - 60,
        base - 30,
        base,
        base,
        base + 30,
    ]
    assert rows[3]["providers"] == "mega" and rows[3]["wall"] == "2024-02-29T18:30:00"
    assert c.get(url + "&limit=3").json() == rows[:3]
    assert c.get(url + f"&after={base}&tie={rows[2]['id']}").json()[0] == rows[3]
    more = c.get(url + f"&after={rows[-1]['start']}&tie={rows[-1]['id']}").json()
    assert len({r["id"] for r in rows + more}) == 103
    assert more[-1]["start"] == base + 99 * 30
    assert c.get(url + "&cam=camera-2").json() == [rows[3]]
    assert c.get(
        f"/api/clips?cam=camera-1&limit=1&after={base}&tie={rows[2]['id']}"
    ).json() == [rows[4]]
    assert c.get(url.replace("18:30", "23:59")).json() == more[-2:]
    assert c.get(url.replace("18:30", "00:00")).json()[0]["start"] == base - 120
    assert c.get(url.replace("18:30", "24:00")).status_code == 400
    assert c.get("/api/clips?at=12:00").status_code == 400
    assert c.get("/api/clips").json()[0]["start"] == base + 86400


@pytest.mark.parametrize(
    "camera,provider", [("camera-1", "drive"), ("camera-2", "mega")]
)
def test_timeline_normalizes_timestamps_without_changing_media(
    system, camera, provider
):
    c = client(system)
    raw = ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=160x96:rate=15",
        "-f",
        "lavfi",
        "-i",
        "sine=sample_rate=32000",
        "-t",
        2,
        "-c:v",
        "libx264",
        "-profile:v",
        "high",
        "-c:a",
        "aac",
        "-output_ts_offset",
        13,
        "-movflags",
        "frag_keyframe+delay_moov+default_base_moof",
        "-f",
        "mp4",
        "pipe:1",
    )
    with av.open(io.BytesIO(raw)) as src:
        assert src.start_time > 12 * av.time_base
        avcc = src.streams.video[0].codec_context.extradata
        video = [bytes(p) for p in src.demux(video=0) if p.size]
    row = insert(system.s, cam=camera, data=raw)
    endpoint = f"/api/media/{row['id']}/video"
    system.s.pool.spill(row["path"])
    cloud = system.clouds[provider]
    for local in (True, False):
        if not local:
            cloud.tick()
        result = c.get(endpoint + "?timeline=true")
        assert result.status_code == 200
        assert len(cloud.backend.reads) == (0 if local else 1)
        assert (
            result.headers["X-Codecs"] == f"avc1.{avcc[1:4].hex().upper()}, mp4a.40.2"
        )
        with av.open(io.BytesIO(result.content)) as media:
            assert all(s.start_time == 0 for s in media.streams)
            assert [bytes(p) for p in media.demux(video=0) if p.size] == video
        assert c.get(endpoint).content == raw


@pytest.mark.parametrize("encrypted", [False, True])
def test_save_selected_and_continuous_playback(system, tmp_path_factory, encrypted):
    s = system.s
    c = client(system)
    path = tmp_path_factory.mktemp("selected")
    raw = ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=160x96:rate=15",
        "-f",
        "lavfi",
        "-i",
        "sine=sample_rate=16000",
        "-t",
        3,
        "-c:v",
        "libx264",
        "-c:a",
        "aac",
        "-movflags",
        "frag_keyframe+empty_moov+default_base_moof",
        "-f",
        "mp4",
        "pipe:1",
    )
    ts = int(time.time()) - 1000
    if encrypted:
        vault.media_key(s, create=True)
    groups = {}
    for cid, cfg in s.cameras().items():
        cfg.storage_mode = "local" if cid == "camera-1" else "cloud"
        s.save(cid, cfg)
        rel = key_for(cid, ts) + (".mp4.enc" if encrypted else ".mp4")
        out = s.file(rel)
        out.parent.mkdir(parents=True, exist_ok=True)
        publish(
            s,
            cid,
            cfg,
            rel,
            out,
            ts,
            3,
            False,
            True,
            vault.encrypt(s, raw) if encrypted else raw,
        )
        item = s.rows("select * from clips where cam=?", (cid,))[0]
        groups[cid] = [[item["id"], ts]]
        system.clouds[s.settings.destination(cid)].tick()
        res = c.get(f"/api/media/{item['id']}/video?timeline=true")
        assert (
            c.get(
                f"/api/media/{item['id']}/video?timeline=true&start={ts - 1}"
            ).status_code
            == 404
        )
        assert res.status_code == 200 and b"moof" in res.content
        assert "mp4a" in res.headers["X-Codecs"]
        with av.open(io.BytesIO(res.content)) as media:
            assert len(list(media.decode(video=0))) == 45
    assert not system.clouds["drive"].backend.reads
    assert system.clouds["mega"].backend.reads
    catalog = s.rows("select * from clips")
    assert [r["local"] for r in catalog] == [1, 0]
    body = {"folder": str(path), "cameras": groups}
    url = "/api/save-recordings"
    assert c.post(url, json=body).status_code == 401
    body.update(confirmPassword="test only long passphrase")
    assert c.get("/api/recording-folders", params={"path": str(path)}).json()[
        "path"
    ] == str(path)
    for bad in [
        str(s.root()),
        "relative",
        r"\\server\share",
        str(path / ".." / path.name),
    ]:
        assert c.post(url, json={**body, "folder": bad}).status_code == 400

    def transfer():
        result = c.post(url, json=body)
        assert result.is_success
        progress = [json.loads(x) for x in result.iter_lines()]
        assert progress[-1]["done"]
        return Path(progress[0]["folder"]), progress[1:-1]

    dest, status = transfer()
    assert (
        dest.parent == path and len(status) == 2 and not any(r["error"] for r in status)
    )
    assert [p.read_bytes() for p in dest.glob("*/*.mp4")] == [raw, raw]
    assert not system.clouds["drive"].backend.reads
    system.clouds["mega"].backend.offline = True
    new, status = transfer()
    assert dest != new and not status[0]["error"] and status[1]["error"]
    assert len(list(new.glob("*/*.mp4"))) == 1 and not list(new.rglob("*.partial"))
    groups["camera-1"][0][1] -= 1
    new, status = transfer()
    assert all(r["error"] for r in status) and not list(new.rglob("*.mp4"))
    assert s.rows("select * from clips") == catalog


def test_archive_dates_filters_and_local_only_batch(system):
    s = system.s
    c = client(system)
    for cid, cfg in s.cameras().items():
        cfg.storage_mode = "local"
        s.save(cid, cfg)
    base = int(dt.datetime(2024, 2, 29).timestamp())

    def make(offset, cam="camera-1"):
        return insert(s, start=base + offset, cam=cam)

    a, b, d, e = make(-1), make(0), make(600, "camera-2"), make(86400)
    vault.thumbnail(s.file(b["path"])).write_bytes(b"preview")
    thumb = f"/api/media/{b['id']}/thumb"
    assert c.get(thumb).content == b"preview"
    s.run("UPDATE clips SET pin=1 WHERE id=?", (a["id"],))
    s.run("UPDATE clips SET recovered=30 WHERE id=?", (b["id"],))
    s.run(
        "INSERT INTO copies(clip,provider,state) VALUES(?, 'mega','retry')", (d["id"],)
    )
    url = "/api/recording-days?month=2024-02"

    def days(extra=""):
        return c.get(url + extra).json()["days"]

    assert days() == {"2024-02-28": 1, "2024-02-29": 2}
    assert days("&kind=pin") == {"2024-02-28": 1}
    assert days("&kind=recovered") == {"2024-02-29": 1}
    assert days("&cam=camera-2") == {"2024-02-29": 1}
    assert c.get("/api/recording-days?month=2024-13").status_code == 400
    assert c.post("/api/delete-local", json=delete_request(a, b, d)).json() == {
        "removed": 2,
        "skipped": 1,
    }
    assert days() == {"2024-02-28": 1}
    assert c.get(thumb).status_code == 404
    assert days("&cam=camera-2") == {}
    assert c.get("/api/clips?day=2024-02-29").json() == []
    assert c.get("/api/recording-days?month=2024-03").json()["days"] == {
        "2024-03-01": 1
    }
    assert all(s.file(r["path"]).exists() for r in (a, e))
    assert all(not s.file(r["path"]).exists() for r in (b, d))
    assert s.rows("SELECT start FROM sd_saved WHERE cam='camera-2'") == [
        {"start": d["start"]}
    ]


def test_delete_local_protection_and_upload_races(system, monkeypatch):
    s = system.s
    c = client(system)
    row = insert(s)
    url = "/api/delete-local"
    req = delete_request(row)
    assert c.post(url, json={"clips": req["clips"]}).status_code == 401
    assert c.post(url, json=req).json()["skipped"] == 1  # RAM only
    s.pool.spill(row["path"])
    file = s.file(row["path"])
    # Stale selection or a missing cloud backup must not delete the remaining copy.
    for changed in (
        dict(start=row["start"] - 1),
        dict(cam="camera-2"),
        dict(providers="drive"),
    ):
        assert (
            c.post(url, json=delete_request({**row, **changed})).json()["skipped"] == 1
        )
    cloud = system.clouds["drive"]
    upload = cloud.backend.upload

    def attempt(*args):
        assert c.post(url, json=req).json()["skipped"] == 1
        assert file.read_bytes() == b"payload"
        return upload(*args)

    monkeypatch.setattr(cloud.backend, "upload", attempt)
    cloud.tick()
    assert not s.uploading
    assert c.get("/api/media/1/video").content == b"payload"


def test_memory_bounds_and_recovery(system, monkeypatch):
    s = system.s
    assert s.pool.snapshot()["min"] == 128
    monkeypatch.setattr(
        "win32api.GlobalMemoryStatusEx",
        lambda: {"TotalPhys": 8192 * MB, "AvailPhys": 4000 * MB},
    )
    assert s.pool.limits()["max"] == 1024
    s.save("third", s.cameras()["camera-2"])
    assert s.pool.limits()["max"] == 1280
    assert s.pool.limits()["min"] == 192
    r = insert(s, cam="camera-2")
    s.run("INSERT INTO sd_saved VALUES(?,?)", ("camera-2", r["start"]))
    assert r["buffered"] and not r["local"]
    reboot = Store(s.home)
    try:
        reboot.pool.recover()
        assert not reboot.rows("select * from sd_saved")
        assert not reboot.rows("select * from clips")
    finally:
        reboot.db.close()


def test_fallback_and_verified_release(system):
    s = system.s
    w = system.clouds["drive"]
    r = insert(s)
    assert s.pool.used == 7 and not s.file(r["path"]).exists()
    w.backend.offline = True
    with pytest.raises(TimeoutError):
        w.tick()
    assert s.pool.used == 0
    assert s.file(r["path"]).read_bytes() == b"payload"
    assert s.rows("select local,buffered,fallback from clips") == [
        dict(local=1, buffered=0, fallback=1)
    ]
    w.backend.offline = False
    s.run("update copies set retry=0")
    w.tick()
    assert not s.file(r["path"]).exists()
    assert s.rows("select local,buffered,fallback from clips") == [
        dict(local=0, buffered=0, fallback=0)
    ]
    assert s.rows("select state from copies")[0]["state"] == "ok"


@pytest.mark.parametrize("encrypted", [False, True])
def test_sd_memory_playback(system, encrypted):
    s = system.s
    cid = "camera-2"
    cfg = s.cameras()[cid]
    if encrypted:
        vault.media_key(s, create=True)
        s.set("encrypt", 1)
    t = Trial(s.home)
    start = int(time.time()) - 45
    t.clips = [Clip(start, start + 6, dt.datetime.fromtimestamp(start))]
    t.base = "test"
    t.pool = s.pool

    class Transport:
        def download_recording(self, base, device, start, end, out, progress):
            assert isinstance(out, Scratch)
            data = ffmpeg(
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=320x180:rate=15",
                "-f",
                "lavfi",
                "-i",
                "sine=sample_rate=8000",
                "-t",
                6,
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-c:a",
                "aac",
                "-f",
                "mpegts",
                "pipe:1",
            )
            return out.write(data)

    t.transport = Transport()
    result = t.download(0, lambda *a: None)
    assert result["ok"] and isinstance(result["path"], Scratch)
    finish(s, cid, result["path"], start, cfg, event=True)
    c = client(system)
    r = c.get("/api/clips").json()[0]
    assert r["buffered"] and not r["local"]
    assert not s.file(r["path"]).exists()
    media = "/api/media/1/video"
    original = c.get(media).content
    with av.open(io.BytesIO(original)) as mp4:
        assert len(list(mp4.decode(video=0))) == 90
    system.clouds["mega"].tick()
    assert s.pool.used == 0 and not s.pool.held
    assert not s.file(r["path"]).exists()
    s.settings.routes[cid] = "drive"
    r = c.get("/api/clips").json()[0]
    assert r["providers"] == "mega" and not r["local"] and not r["buffered"]
    assert c.get("/api/media/1/thumb").content.startswith(b"\xff\xd8")
    assert c.get(media).content == original
    part = c.get(media, headers={"Range": "bytes=12-38"})
    assert part.status_code == 206 and part.content == original[12:39]
    assert c.get(media + "?download=true").content == original
    assert c.get(media + "?compatible=true").content[4:8] == b"ftyp"


@pytest.mark.parametrize("mode", ["ram", "cloud"])
@pytest.mark.parametrize("writer", ["nut", "fmp4"])
def test_live_pipeline(system, mode, writer):
    s = system.s
    cid = "camera-1"
    cfg = s.cameras()[cid]
    cfg.recording_engine = writer
    cfg.storage_mode = mode
    s.save(cid, cfg)
    source = s.home / "source.mkv"
    ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=320x180:rate=15",
        "-f",
        "lavfi",
        "-i",
        "sine=sample_rate=8000",
        "-t",
        4,
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-c:a",
        "pcm_alaw",
        source,
    )
    with av.open(str(source)) as m:
        segment(s, cid, cfg, m, threading.Event(), lambda *a, **kw: None)
    assert s.pool.used and not list(s.root().rglob("*.ready"))
    system.finalize_ram()
    assert not s.engine_faults
    w = system.clouds["drive"]
    w.tick()
    assert s.pool.used == 0
    row = s.rows("select * from clips")[0]
    assert bool(row["local"]) == (mode == "ram")
    assert s.file(row["path"]).exists() == (mode == "ram")
    c = client(system)
    with av.open(io.BytesIO(c.get("/api/media/1/video").content)) as m:
        assert m.streams.audio[0].codec_context.name == "aac"
        assert len(list(m.decode(video=0))) == 60
    assert bool(w.backend.reads) == (mode == "cloud")
    if mode == "ram":
        s.file(row["path"]).unlink()
        assert c.get("/api/media/1/video").is_success
        assert w.backend.reads


def test_oldest_first_and_pin(system):
    s = system.s
    w = system.clouds["drive"]
    s.settings.provider = "drive"
    s.settings.purge = True
    for age in (900, 800, 700):
        insert(s, age)
        w.tick()
    s.run("update clips set pin=1 where id=1")
    insert(s, 50)
    w.free = 2 * GB
    w.tick()
    assert w.backend.removed == [
        s.rows("select start from clips where id=2")[0]["start"]
    ]
    w.tick()
    assert len(w.backend.removed) == 1
    assert s.rows("select state from copies where clip=4") == [{"state": "ok"}]


def test_shutdown_spills_and_quota(system):
    s = system.s
    w = system.clouds["drive"]
    w.backend.free = 0
    r = insert(s)
    w.tick()
    assert w.state["status"] == "Quota reached"
    assert not s.pool.used and s.file(r["path"]).is_file()
    r = insert(s, 20)
    assert r["local"] and r["fallback"]
    other = insert(s, 35, cam="camera-2")
    assert other["buffered"]
    system.stop()
    assert not s.pool.used and s.file(r["path"]).is_file()
    assert s.file(other["path"]).is_file()


def test_buffer_spill_and_low_memory(system, monkeypatch):
    s = system.s
    s.pool.limit = 64
    data = Scratch(s.pool, s.home / "test.nut")
    data.write(b"first")
    data.write(bytes(70))
    assert data.disk and not s.pool.used
    data.close()
    assert data.path.read_bytes() == b"first" + bytes(70)
    r = insert(s)
    assert r["buffered"]
    monkeypatch.setattr(
        "win32api.GlobalMemoryStatusEx",
        lambda: {"TotalPhys": 8192 * MB, "AvailPhys": 320 * MB},
    )
    s.pool.maintain()
    assert s.pool.low and not s.pool.used
    assert s.file(r["path"]).is_file()


def test_unverified_and_pinned_copy(system, monkeypatch):
    s = system.s
    w = system.clouds["drive"]
    r = insert(s)
    with monkeypatch.context() as m:
        m.setattr(w.backend, "upload_buffer", lambda *args: "")
        with pytest.raises(ValueError):
            w.tick()
    assert s.file(r["path"]).read_bytes() == b"payload"
    s.run("update clips set pin=1")
    s.run("update copies set retry=0")
    w.tick()
    assert s.file(r["path"]).is_file()
    assert s.rows("select state from copies")[0]["state"] == "ok"


def test_cloud_first_preserves_excluded_footage(system):
    s = system.s
    cfg = s.cameras()["camera-1"]
    cfg.mode = "motion"
    s.save("camera-1", cfg)
    start = int(time.time()) - 20
    rel = key_for("camera-1", start) + ".mp4"
    out = s.file(rel)
    out.parent.mkdir(parents=True)
    publish(s, "camera-1", cfg, rel, out, start, 10, False, False, b"local")
    system.clouds["drive"].tick()
    assert out.read_bytes() == b"local" and not s.pool.used
    assert not s.rows("select * from copies")


def test_low_battery(system, monkeypatch):
    s = system.s
    r = insert(s)
    assert r["buffered"]
    monkeypatch.setattr(
        "win32api.GetSystemPowerStatus",
        lambda: {"ACLineStatus": 0, "BatteryLifePercent": 9},
    )
    s.pool.maintain()
    assert s.pool.snapshot()["battery"] and not s.pool.used
    assert s.file(r["path"]).read_bytes() == b"payload"
    assert not insert(s, 30)["buffered"]


def test_private_sd_audio_and_reordered_video_frames(system):
    s = system.s
    raw = Scratch(s.pool, s.home / "stream.ts")
    dest = Scratch(s.pool, s.home / "movie.mp4")
    raw.write(
        ffmpeg(
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=128x96:rate=10",
            "-t",
            "16",
            "-c:v",
            "libx264",
            "-g",
            "20",
            "-f",
            "mpegts",
            "pipe:1",
        )
    )
    remux(raw, dest, True, seconds=16, private=(bytes([255]) * 16 * 8000, 8000))
    result = verify(dest)
    assert result["frames"] == 160 and abs(result["audio"] - 16) < 0.1
    dest.close()
    raw.close()
    assert not s.pool.used


def test_rclone_buffer_and_private_read(monkeypatch):
    remote = Remote("memory")
    try:
        assert "--drive-use-trash=false" in remote.process.args
        assert "--mega-hard-delete" in remote.process.args
        remote.call("list", fs=remote.fs, remote="")
        remote.bandwidth(8750000)
        rates = remote.client.post("core/bwlimit", json={}).json()
        assert rates["bytesPerSecondTx"] == 8750000 and rates["bytesPerSecondRx"] == -1
        data = b"stream" * 900000
        remote.upload_buffer(data, {"size": len(data)}, "test/clip.mp4")
        assert remote.call("list", fs=":memory:taposync", remote="")["list"] == []
        url = str(remote.client.base_url) + "[bucket:]/test/clip.mp4"
        assert httpx.get(url, trust_env=False).status_code == 401
        # The memory provider lacks stable IDs. Simulate a real provider's stat.
        monkeypatch.setattr(
            remote, "stat", lambda _: {"ID": "owned", "Size": len(data)}
        )
        row = dict(remote="test/clip.mp4", size=len(data), identity="owned")
        assert b"".join(remote.download(row, 3, 18)) == data[3:19]
        assert b"".join(remote.download(row)) == data
        row["identity"] = "different"
        with pytest.raises(ValueError):
            next(remote.download(row))
    finally:
        remote.close()
