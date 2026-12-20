import io
import threading

import pytest

from taposync.media import *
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
