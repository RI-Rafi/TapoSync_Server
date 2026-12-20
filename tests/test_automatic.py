import json
import time
from types import SimpleNamespace

import av
import pytest
from PIL import Image

from taposync.autosync import PacedSocket, Paused, recover_sd
from taposync.cloud import Cloud
from taposync.media import ffmpeg, finish
from taposync.store import Store, GB, key_for


@pytest.fixture
def db(tmp_path):
    s = Store(tmp_path)
    yield s
    s.db.close()


def test_read_limit_changes_and_zero():
    tick = [0.0]

    def wait(n):
        tick[0] += n

    limit = [80]
    stop = SimpleNamespace(is_set=lambda: False, wait=wait)
    reader = PacedSocket(
        SimpleNamespace(recv=lambda n: b"A" * n),
        lambda: limit[0],
        stop,
        lambda _: None,
        lambda: tick[0],
    )
    assert sum(len(reader.recv(4096)) for _ in range(8)) == 10000
    assert tick[0] == 1
    limit[0] = 160
    assert sum(len(reader.recv(4096)) for _ in range(8)) == 20000
    assert tick[0] == reader.paced_seconds == 2
    limit[0] = 0
    with pytest.raises(Paused):
        reader.recv(1000)
    assert tick[0] == 2


class Bucket:
    fs = "test:"

    def __init__(self, provider):
        self.provider = provider
        self.clips = []
        self.removed = []

    def call(self, *a, **kw):
        return {"free": 100 * GB}

    def upload(self, root, row, path):
        self.clips.append(row["cam"])
        return "test"

    def remove(self, row):
        self.removed.append(row["cam"])


@pytest.mark.parametrize(
    "p,q", [("drive", "mega"), ("mega", "drive"), ("drive", "drive"), ("mega", "mega")]
)
def test_assignments(db, p, q):
    now = int(time.time())
    cfg = db.settings
    cfg.routes = {"camera-1": p, "camera-2": q}
    db.set("settings", cfg.model_dump_json())
    for i in (1, 2):
        cid = "camera-" + str(i)
        db.run(
            "INSERT INTO clips(cam,start,seconds,path,motion,size) VALUES(?,?,30,?,1,1000)",
            (cid, now - i, cid + ".mp4"),
        )
    buckets = {}
    for name in ("drive", "mega"):
        if name not in (p, q):
            continue
        worker = Cloud(db, name)
        worker.backend = buckets[name] = Bucket(name)
        worker.tick()
        worker.tick()
        assert worker.backend.clips == [
            cid for cid, d in cfg.routes.items() if d == name
        ]
    assert db.rows("SELECT count(*) AS n FROM copies WHERE state='ok'")[0]["n"] == 2
    assert db.cleanup()
    # A reassignment never deletes the previously managed object.
    if p != q:
        db.settings.routes["camera-1"] = q
        db.settings.routes["camera-2"] = p
        db.settings.accounts[p] = cfg.account(p)
        db.settings.accounts[p].purge = True
        db.run("UPDATE clips SET start=start-604800")
        worker = Cloud(db, p)
        worker.backend = buckets[p]
        worker.tick()
        assert not worker.backend.removed


def test_distinct_limits(db):
    db.settings.routes = {"camera-1": "drive", "camera-2": "mega"}
    db.settings.accounts["drive"] = db.settings.account("drive")
    db.settings.accounts["drive"].cloud_gb = 2.1
    for i, p in enumerate(("drive", "mega"), 1):
        cid = f"camera-{i}"
        db.run(
            "INSERT INTO clips(cam,start,seconds,path,motion,size) VALUES(?,?,30,?,1,?)",
            (cid, int(time.time()) - 1, cid + ".mp4", GB),
        )
        worker = Cloud(db, p)
        worker.backend = Bucket(p)
        worker.tick()
        assert worker.backend.clips == ([] if p == "drive" else [cid])


@pytest.mark.parametrize(
    "model,seconds,blue",
    [("C210", 7, True), ("Tapo C210", 3, False), ("C225", 7, False)],
)
def test_preview(db, model, seconds, blue):
    source = db.home / "sample.mp4"
    ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "color=red:size=320x180:rate=10",
        "-vf",
        "drawbox=x=0:y=0:w=iw:h=ih:color=blue:t=fill:enable='gte(t,5)'",
        "-t",
        seconds,
        "-c:v",
        "libx264",
        source,
    )
    cfg = db.cameras()["camera-2"]
    cfg.model = model
    finish(db, "camera-2", source, int(time.time()) - 10, cfg, True)
    row = db.rows("SELECT * FROM clips")[0]
    with Image.open(db.file(row["path"]).with_suffix(".jpg")) as thumb:
        r, _, b = thumb.getpixel((10, 10))
        assert (b > r) == blue
    with av.open(str(db.file(row["path"]))) as video:
        assert len(list(video.decode(video=0))) == seconds * 10


def test_recover_publication(db):
    cid = "camera-2"
    start = int(time.time()) - 120
    marker = "sdwriting:" + cid
    db.set(marker, json.dumps([start, 30]))
    out = db.file(key_for(cid, start) + ".mp4.enc")
    out.parent.mkdir(parents=True)
    out.write_bytes(b"synthetic")
    out.with_suffix("").with_suffix(".jpg.enc").write_bytes(b"synthetic")
    recover_sd(db)
    recover_sd(db)
    assert db.rows("SELECT cam,seconds FROM clips") == [{"cam": cid, "seconds": 30}]
    assert not db.get(marker)


def test_metered_relay_uses_real_read_path(db, monkeypatch):
    import socket
    import ssl
    import io
    from unittest.mock import MagicMock
    from taposync.topo_client import TapoCloud

    # Supply synthetic multipart replies to the packaged client's normal reader.
    def part(kind, payload):
        head = f"--device-stream-boundary--\r\nContent-Type: {kind}\r\nContent-Length: {len(payload)}\r\n\r\n"
        return head.encode() + payload + b"\r\n"

    body = (
        b"HTTP/1.1 200 OK\r\n\r\n"
        + part("video/mp2t", b"V" * 30000)
        + part("application/json", b'{"event":"playback_done"}')
    )
    stream = io.BytesIO(body)
    sock = MagicMock()
    sock.__enter__.return_value = sock
    sock.recv.side_effect = stream.read
    monkeypatch.setattr(socket, "create_connection", lambda *args, **kwargs: sock)
    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", lambda *args, **kwargs: sock)
    client = TapoCloud()
    client.services_sync = lambda *a, **k: [{"result": {"user_id": 1}}]
    client.discover_cipc_url = lambda *a: None
    client.post_cipc = lambda *a: {
        "result": {"relayUrl": "https://relay.invalid", "relayToken": "mock"}
    }
    tick = [0.0]

    def wait(n):
        tick[0] += n

    stop = SimpleNamespace(is_set=lambda: False, wait=wait)
    client.pace = lambda sock: PacedSocket(
        sock, lambda: 80, stop, lambda _: None, lambda: tick[0]
    )
    out = db.home / "synthetic.ts"
    assert (
        client.download_recording("offline", {"deviceId": "test"}, 1, 31, str(out))
        == 30000
    )
    assert tick[0] == pytest.approx(len(body) / 10000)
    assert max(c.args[0] for c in sock.recv.call_args_list) <= 1250
    client.close()


def test_today_onward_uses_selection_day_even_after_outage(db, monkeypatch):
    from datetime import datetime, timedelta, timezone
    import threading
    from taposync import autosync
    from taposync.relay import Clip

    cid = "camera-2"
    tz = timezone(timedelta(hours=6))
    midnight = datetime(2026, 5, 2, tzinfo=tz)
    # At selection the UTC date was still May 1. The first successful SD
    # scan takes place after midnight on May 3 in the camera's time zone.
    db.set("sdfrom:" + cid, int(midnight.timestamp()) + 300)
    now = int(midnight.timestamp()) + 86400 + 3600
    monkeypatch.setattr(autosync, "time", SimpleNamespace(time=lambda: now))

    def clip(offset):
        local = midnight + timedelta(seconds=offset)
        start = int(local.timestamp())
        return Clip(start, start + 30, local)

    previous, first, later, new, open_clip = [
        clip(k) for k in (-1, 0, 200, 86500, 89999)
    ]
    queried = []

    class Card:
        dates = ["20260503", "20260502", "20260501"]

        def calendar(self, *args):
            return "UTC+06:00"

        def read_day(self, day):
            queried.append(day)
            self.clips = {
                "20260501": [previous],
                "20260502": [previous, first, later],
                "20260503": [new, open_clip],
            }[day]

    def scan(store):
        return autosync.Sync(
            store,
            cid,
            store.cameras()[cid],
            threading.Event(),
            lambda *a, **kw: None,
            threading.Lock(),
        ).discover(Card())

    assert scan(db) == [new, later, first]
    assert queried == ["20260503", "20260502"]
    assert db.get("sdfrom:" + cid) == "20260502"
    db.run("INSERT INTO sd_saved VALUES(?,?)", (cid, later.start))
    reboot = Store(db.home)
    try:
        assert scan(reboot) == [new, first]
        reboot.set("sdfrom:" + cid, "")
        assert scan(reboot) == [new, first, previous]
    finally:
        reboot.db.close()
