"""Loopback-only integration check. Requires the optional MediaMTX test binary."""

import io
import secrets
import subprocess
import tempfile
import time
from pathlib import Path

import av
from fastapi.testclient import TestClient

from taposync.api import build
from taposync.engine import Engine
from taposync.media import BASE, FFMPEG
from taposync.store import Camera, Store
from taposync.vault import open_media


def main():
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        conf = folder / "rtsp.yml"
        conf.write_text("""logLevel: error
rtspAddress: 127.0.0.1:18554
rtspTransports: [tcp]
rtmp: false
hls: false
webrtc: false
srt: false
paths:
  stream1:
""")
        server = subprocess.Popen(
            [str(BASE / "bin/localtest/mediamtx.exe"), str(conf)],
            cwd=folder,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        s = Store(folder)
        e = Engine(s)

        def wait_for(test, limit):
            start = time.time()
            while not test():
                if time.time() - start > limit:
                    raise RuntimeError((e.state, s.rows("select * from events")))
                time.sleep(0.3)

        def publish():
            return subprocess.Popen(
                [
                    str(FFMPEG),
                    "-loglevel",
                    "error",
                    "-re",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=size=640x360:rate=15",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=400:sample_rate=8000",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "ultrafast",
                    "-tune",
                    "zerolatency",
                    "-g",
                    "30",
                    "-c:a",
                    "pcm_alaw",
                    "-rtsp_transport",
                    "tcp",
                    "-f",
                    "rtsp",
                    "rtsp://127.0.0.1:18554/stream1",
                ],
                creationflags=subprocess.CREATE_NO_WINDOW,
            )

        p = None
        try:
            time.sleep(1)
            assert server.poll() is None
            p = publish()
            time.sleep(1)
            cid = "camera-1"
            s.save(
                cid,
                Camera(name="Camera 1", seconds=10, host="127.0.0.1:18554", enabled=True),
                ["test", "test"],
            )
            # Enroll, enable encryption, then start a new server without a login.
            initial = build(e)
            with TestClient(
                initial,
                base_url="http://127.0.0.1:8765",
                client=("127.0.0.1", 1234),
                headers={"X-TapoSync": "1"},
            ) as ui:
                password = secrets.token_urlsafe(32)
                ui.post(
                    "/api/setup",
                    json={
                        "ticket": initial.state.security.setup,
                        "email": "test@example.test",
                        "password": password,
                    },
                ).raise_for_status()
                ui.post(
                    "/api/security/encryption",
                    json={"enabled": True, "confirmPassword": password},
                ).raise_for_status()
            s.db.close()
            s = Store(folder)
            e = Engine(s)
            app = build(e)
            assert s.get("owner") and not app.state.security.sessions
            e.start()
            wait_for(lambda: len(s.rows("select * from clips")) > 0, 30)
            print("First clip saved", flush=True)
            p.terminate()
            p.wait()
            wait_for(lambda: e.state[cid]["status"] == "Reconnecting", 20)
            time.sleep(3)
            p = publish()
            wait_for(lambda: e.state[cid]["status"] == "Recording", 35)
            wait_for(
                lambda: len(s.rows("select * from clips where seconds>=9")) >= 2, 30
            )
            for row in s.rows("select * from clips"):
                assert row["path"].endswith(".mp4.enc")
                with av.open(io.BytesIO(open_media(s, s.file(row["path"])))) as media:
                    assert next(media.decode(video=0)).key_frame
                    assert media.streams.audio[0].codec_context.name == "aac"
                print(row["path"], row["seconds"], row["size"])
            assert not app.state.security.sessions
            print(s.rows("select msg from events"))
        finally:
            if p and p.poll() is None:
                p.terminate()
                p.wait()
            e.stop()
            server.terminate()
            server.wait()
            s.db.close()


if __name__ == "__main__":
    main()
