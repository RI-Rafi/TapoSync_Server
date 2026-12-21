"""On-demand Tapo cloud preview. Relay protocol adapted from filirnd/topo
at the revision pinned in tools/prepare_remote.py (MIT, see TOPO-LICENSE.txt).
"""

import io
import json
import socket
import threading
import time
import uuid
from contextlib import ExitStack, suppress
from fractions import Fraction
from urllib.parse import urlsplit

import av
from fastapi import HTTPException

from .autosync import Reconnect, connect, saved_access
from .preview import Preview
from .topo_client import (
    APP_NAME,
    APP_VERSION,
    TapoCloud,
    _MulawTsExtractor,
    _relay_session_id,
    _send_relay_control,
    error_code,
    result_of,
)

RENEW = "Renew Remote Tapo access on the recorder to watch this camera."


def relay_request(client, saved):
    client.discover_cipc_url(saved["region"])
    player = str(uuid.uuid4())
    reply = client.post_cipc(
        "/v2/relay/request",
        {
            "deviceId": saved["device"],
            "deviceType": "SMART.IPCAMERA",
            "cloudType": 2,
            "playerId": player,
            "rootCaVer": "1",
            "dataTimeoutCount": 0,
            "preConnection": 0,
            "streamType": 0,
            "resolution": "HD",
        },
        player,
    )
    if error_code(reply) in (-20651, -20675, -20677, -20680, -20681):
        raise Reconnect()
    if error_code(reply):
        raise ConnectionError()
    info = result_of(reply)
    url = info["relayUrl"]
    target = urlsplit(url if "://" in url else "https://" + url)
    token = info.get("relayToken") or info.get("sessionToken")
    if (
        target.scheme != "https"
        or not target.hostname
        or target.username is not None
        or not token
        or any(ord(c) <= 32 for c in url)
    ):
        raise ConnectionError()
    path = (
        (target.path or "/")
        + "?"
        + (target.query + "&" if target.query else "")
        + "retryTime=0"
    )
    headers = {
        "Host": target.hostname,
        "User-Agent": f"Client={APP_NAME} Android {APP_VERSION}/1.3",
        "Keep-Relay": "3600",
        "Accept": "*/*",
        "Content-Type": "multipart/mixed;boundary=--client-stream-boundary--",
        "Content-Length": "9223372036854775807",
        "X-token": token,
        "X-Client-Model": saved["model"],
        "X-Client-UUID": player,
        "X-Redirect-Times": "0",
        "X-Pull-Mode": "2",
        "X-Version": "2.0",
        "X-Arrive-Latency": "0",
        "Connection": "Keep-alive",
    }
    if info.get("elbCookie"):
        headers["Cookie"] = info["elbCookie"]
    if any(not value.isprintable() for value in headers.values()):
        raise ConnectionError()
    request = f"POST {path} HTTP/1.1\r\n" + "".join(
        f"{k}: {v}\r\n" for k, v in headers.items()
    )
    return target, (request + "\r\n").encode("ascii")


class Unsupported(Exception):
    pass


def media_parts(sock, request, stop):
    buf = bytearray()
    sock.sendall(request)
    status = TapoCloud._recording_read_line(sock, buf)
    if not status.startswith(b"HTTP/") or status.split()[1] != b"200":
        raise ConnectionError()
    TapoCloud._recording_read_headers(sock, buf)
    _send_relay_control(
        sock,
        {
            "type": "request",
            "seq": 1,
            "params": {
                "method": "get",
                "preview": {
                    "channels": [0],
                    "resolutions": ["HD"],
                    "audio": ["default"],
                },
            },
        },
    )
    sequence, count, session = 2, 0, ""
    heartbeat = time.monotonic() + 20
    while not stop.is_set():
        kind, data, headers = TapoCloud._recording_read_part(
            sock, buf, max_part=4 << 20
        )
        if headers.get("x-if-encrypt") == "1":
            raise Unsupported()
        count += 1
        session = headers.get("x-session-id", session)
        control = "json" in kind.lower()
        if control:
            msg = json.loads(data)
            session = _relay_session_id(msg, session)
            if (
                error_code(msg)
                or (msg.get("params") or {}).get("event_type") == "connection_closed"
            ):
                raise ConnectionError()
        received = headers.get("x-data-sequence")
        if count % 25 == 0 and received and session:
            if not (session.isprintable() and received.isdecimal()):
                raise ConnectionError()
            _send_relay_control(
                sock,
                {"type": "notification", "params": {"event_type": "stream_sequence"}},
                sequence=sequence,
                data_received=received,
                session_id=session,
            )
            sequence += 1
        if time.monotonic() >= heartbeat:
            _send_relay_control(
                sock,
                {"type": "notification", "params": {"event_type": "heartbeat"}},
                sequence=sequence,
            )
            sequence += 1
            heartbeat = time.monotonic() + 20
        if not control and data:
            yield data


class LiveInput:
    """Sequential, bounded MPEG-TS input for PyAV. Never spool a preview."""

    def __init__(self, parts, audio):
        self.parts = parts
        self.pending = memoryview(b"")
        self.extractor = _MulawTsExtractor() if audio else None
        self.samples = bytearray()
        self.unsupported = False

    def read(self, size):
        if not self.pending:
            try:
                self.pending = memoryview(next(self.parts))
            except StopIteration:
                return b""
            except (
                Unsupported,
                EOFError,
                OSError,
                ValueError,
                RuntimeError,
                AttributeError,
                TypeError,
            ) as exc:
                # Don't propagate upstream exceptions through the libav callback.
                self.unsupported = isinstance(exc, Unsupported)
                return b""
        data = bytes(self.pending[:size])
        self.pending = self.pending[size:]
        if self.extractor:
            self.samples.extend(self.extractor.feed(data))
            del self.samples[:-64000]
        return data


def stream(preview, reader, stop):
    with ExitStack() as resources:
        media = resources.enter_context(
            av.open(
                reader,
                format="mpegts",
                options={
                    "probesize": "262144",
                    "analyzeduration": "500000",
                },
            )
        )
        if (
            not media.streams.video
            or media.streams.video[0].codec_context.name != "h264"
        ):
            raise Unsupported()
        tracks = [media.streams.video[0]]
        audio = next(
            (
                s
                for s in media.streams.audio
                if s.codec_context.name in ("aac", "pcm_mulaw", "pcm_alaw")
                and s.codec_context.sample_rate
            ),
            None,
        )
        if reader.extractor and audio:
            tracks.append(audio)
            reader.extractor = None
        # Some Tapo models put 16 kHz G.711 in private PES packets with no
        # usable track metadata. Supply a raw stream template for Viewer.
        private = None
        if reader.extractor and reader.samples:
            raw = resources.enter_context(
                av.open(
                    io.BytesIO(bytes(320)),
                    format="mulaw",
                    options={"sample_rate": "16000"},
                )
            )
            private = raw.streams.audio[0]
            tracks.append(private)
        else:
            reader.extractor = None
        cursor = None
        for packet in media.demux(*([tracks[0]] if private else tracks)):
            if stop.is_set() or not preview.viewers:
                return
            if packet.pts is None or packet.dts is None:
                continue
            preview.push(packet, tracks)
            if private:
                now = round(packet.dts * packet.time_base * 16000)
                if cursor is None or abs(cursor - now) > 16000:
                    cursor = now
                while cursor <= now and len(reader.samples) >= 320:
                    p = av.Packet(bytes(reader.samples[:320]))
                    del reader.samples[:320]
                    p.stream = private
                    p.time_base = Fraction(1, 16000)
                    p.dts = p.pts = cursor
                    p.duration = 320
                    preview.push(p, tracks)
                    cursor += 320


class RemotePreview(Preview):
    """One outbound connection per paired device. Only the worker owns PyAV."""

    def __init__(self, store, cid, blob, audio):
        super().__init__()
        self.store, self.cid, self.blob, self.audio = store, cid, blob, audio
        self.stop = threading.Event()
        self.sock = None
        self.failure = (
            503,
            "Remote live view unavailable. Check camera power and internet. Retrying…",
        )

    def valid(self):
        cam = self.store.cameras().get(self.cid)
        return (
            cam
            and cam.source == "direct"
            and cam.audio == self.audio
            and self.store.get("auto:" + self.cid) == self.blob
        )

    def cancel(self):
        self.stop.set()
        sock = self.sock
        if sock:
            with suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)

    def release(self, viewer):
        with self.store.mutex:
            viewer.done.set()
            if all(v.done.is_set() for v in self.viewers):
                self.cancel()

    def run(self, saved):
        device = saved["device"]
        client = reader = None
        try:
            while device in self.store.sd_active:
                if self.stop.wait(0.1):
                    return
            if self.stop.is_set() or not self.valid():
                return
            client = connect(saved)
            target, request = relay_request(client, saved)
            if self.stop.is_set():
                return
            with (
                socket.create_connection(
                    (target.hostname, target.port or 443), timeout=15
                ) as plain,
                client.verify_context.wrap_socket(
                    plain, server_hostname=target.hostname
                ) as sock,
            ):
                self.sock = sock
                if self.stop.is_set():
                    return
                sock.settimeout(20)
                reader = LiveInput(media_parts(sock, request, self.stop), self.audio)
                stream(self, reader, self.stop)
        except Exception as exc:  # noqa: BLE001 - provider and media errors must stay private
            # Never pass provider URLs, cookies, IDs or exception strings to clients.
            if isinstance(exc, Reconnect) or "discovery rejected: code -206" in str(
                exc
            ):
                self.failure = (424, RENEW)
            elif isinstance(exc, Unsupported) or (reader and reader.unsupported):
                self.failure = (
                    422,
                    "This camera’s video format or additional stream encryption is unsupported. Live view requires H.264.",
                )
        finally:
            self.sock = None
            with self.store.mutex:
                self.store.live_relays.pop(device, None)
            self.close()
            if client:
                client.token = ""
                client.close()


def subscribe(store, cid, audio):
    with store.mutex:
        blob = store.get("auto:" + cid)
        if not blob:
            raise HTTPException(
                404, "Pair this camera in Remote Tapo on the recorder first."
            )
        try:
            saved = saved_access(blob)
        except Reconnect:
            raise HTTPException(424, RENEW) from None
        device = saved["device"]
        relay = store.live_relays.get(device)
        if relay:
            if (
                relay.cid != cid
                or relay.blob != blob
                or relay.audio != audio
                or relay.stop.is_set()
            ):
                raise HTTPException(409, "Waiting for the camera connection…")
            return relay, relay.subscribe()
        relay = RemotePreview(store, cid, blob, audio)
        viewer = relay.subscribe()
        store.live_relays[device] = relay
        try:
            threading.Thread(target=relay.run, args=(saved,), daemon=True).start()
        except RuntimeError:
            store.live_relays.pop(device)
            raise HTTPException(503, "Live view is busy. Try again shortly.") from None
        return relay, viewer
