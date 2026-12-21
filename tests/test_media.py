import datetime as dt
import hashlib
import io
import threading
import time
from fractions import Fraction
from itertools import pairwise
from types import SimpleNamespace

import av
import pytest

from taposync.engine import Engine
from taposync.media import STAMP, CaptureClock, ffmpeg, finish, segment
from taposync.preview import Preview
from taposync.store import Camera, Store


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path)
    yield s
    s.db.close()


@pytest.mark.parametrize("codec", ["pcm_alaw", "aac"])
def test_capture(store, codec):
    cfg = Camera(name="test", seconds=10)
    f = store.home / "test.mkv"
    ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=320x240:rate=15",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=400:sample_rate=8000",
        "-t",
        "24",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-g",
        "30",
        "-c:a",
        codec,
        f,
    )
    t = iter([time.time() - 24, time.time() - 14, time.time() - 4])
    preview = Preview()
    viewer = preview.subscribe()
    abandoned = preview.subscribe()
    assert preview.subscribe() is None
    abandoned.done.set()
    with av.open(str(f)) as m:
        segment(
            store,
            "camera-1",
            cfg,
            m,
            threading.Event(),
            lambda *a, **k: None,
            lambda: next(t),
            preview=preview,
        )
    # A stalled browser is dropped without delaying or changing the archive.
    assert viewer.done.is_set() and viewer.chunks.full()
    assert not preview.viewers and abandoned.chunks.empty()
    preview.close()
    assert preview.subscribe() is None
    raw = b"".join(viewer.chunks.queue)
    for kind in ("video", "audio"):
        with av.open(io.BytesIO(raw)) as live:
            assert live.streams.video[0].codec_context.name == "h264"
            assert live.streams.audio[0].codec_context.name == "aac"
            assert next(live.decode(**{kind: 0}))
    for p in store.root().rglob("*.ready"):
        finish(
            store,
            "camera-1",
            p,
            int(dt.datetime.strptime(p.stem, STAMP).timestamp()),
            cfg,
        )
    rows = store.rows("select * from clips order by start")
    assert len(rows) == 3
    assert abs(sum(r["seconds"] for r in rows) - 24) < 1
    for r in rows:
        assert store.file(r["path"]).with_suffix(".jpg").exists()
        with av.open(str(store.file(r["path"]))) as m:
            assert m.streams.video[0].codec_context.name == "h264"
            assert m.streams.audio[0].codec_context.name == "aac"
            assert next(m.decode(video=0)).key_frame


def test_capture_clock_handles_missing_dts_duplicate_and_real_pause():
    codec = SimpleNamespace(framerate=15, has_b_frames=False)
    stream = SimpleNamespace(type="video", codec_context=codec)
    clock = CaptureClock(stream)

    def sample(dts, now, offset=0):
        packet = av.Packet(b"test")
        packet.time_base = Fraction(1, 90000)
        if dts is not None:
            packet.dts = dts
            packet.pts = dts + offset
        assert clock.apply(packet, now)
        return packet.dts, packet.pts

    assert not clock.apply(av.Packet(), 0)
    assert sample(None, 0) == (0, 0)  # first RTSP keyframe
    assert sample(6000, 1 / 15) == (6000, 6000)
    assert sample(6000, 2 / 15) == (12000, 12000)
    assert sample(18000, 3 / 15) == (18000, 18000)
    assert sample(None, 4 / 15) == (24000, 24000)
    assert sample(30000, 5 / 15) == (30000, 30000)
    # Both arrival time and the source clock show a two-second interruption.
    assert sample(210000, 2 + 5 / 15) == (210000, 210000)
    assert sample(0, 2 + 6 / 15) == (216000, 216000)
    assert sample(6000, 2 + 7 / 15) == (222000, 222000)
    codec.has_b_frames = True
    clock = CaptureClock(stream)
    assert sample(0, 0, 12000) == (0, 12000)
    assert sample(0, 1 / 15, 18000) == (6000, 24000)


@pytest.mark.parametrize("mode", ["local", "ram", "cloud"])
def test_rtsp_jumps_keep_every_picture_and_audio_across_cuts(store, mode):
    cfg = Camera(name="test", seconds=30, storage_mode=mode)
    store.save("camera-1", cfg)
    source = store.home / "test.mkv"
    ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=160x90:rate=15",
        "-f",
        "lavfi",
        "-i",
        "sine=sample_rate=8000",
        "-t",
        62,
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-g",
        30,
        "-c:a",
        "pcm_alaw",
        "-af",
        "asetnsamples=n=160",
        source,
    )

    class JumpingSource:
        def __init__(self, media):
            self.media = media
            self.streams = media.streams

        def demux(self, *tracks):
            for p in self.media.demux(*tracks):
                if p.dts is not None:
                    t = float(p.dts * p.time_base)
                    # A 67 ms frame interval becomes 425 ms, then the clock
                    # falls back. The underlying H.264 pictures are all present.
                    if 0.4 <= t % 1 < 0.82:
                        p.dts += round(0.358 / p.time_base)
                        p.pts = p.dts
                    if p.stream.type == "video" and t == 0:
                        p.dts = p.pts = None
                yield p

    def pictures(media):
        return [
            (v.time, hashlib.sha256(v.to_image().tobytes()).digest())
            for v in media.decode(video=0)
        ]

    with av.open(str(source)) as src:
        original = pictures(src)
    start = int(time.time()) - 62
    ticks = iter([start, start + 30, start + 60])
    with av.open(str(source)) as src:
        segment(
            store,
            "camera-1",
            cfg,
            JumpingSource(src),
            threading.Event(),
            lambda *a, **kw: None,
            lambda: next(ticks),
        )
    Engine(store).finalize()
    rows = store.rows("SELECT * FROM clips ORDER BY start")
    assert [row["start"] - start for row in rows] == [0, 30, 60]
    assert len(store.rows("SELECT * FROM events WHERE kind='timing'")) == 1
    saved = []
    for row, duration in zip(rows, (30, 30, 2)):
        with av.open(str(store.file(row["path"]))) as out:
            track = out.streams.audio[0]
            assert abs(float(track.duration * track.time_base) - duration) < 0.15
            audio = [
                p.pts * float(p.time_base)
                for p in out.demux(track)
                if p.pts is not None
            ]
            assert max(b - a for a, b in pairwise(audio)) < 0.14
        with av.open(str(store.file(row["path"]))) as out:
            frames = pictures(out)
            assert len(frames) == duration * 15
            assert all(abs(t - i / 15) < 0.003 for i, (t, _) in enumerate(frames))
            saved.extend(h for _, h in frames)
    assert saved == [h for _, h in original]
