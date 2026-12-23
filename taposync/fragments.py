"""Stream-copy RTSP video into independently recoverable MP4 fragments."""

import os
import time

import av

from .buffer import Scratch


class Direct:
    def __init__(self, sink, tracks):
        self.sink = sink
        self.sync = time.monotonic()
        self.encoder = None
        self.streams = {}
        if tracks[0].codec_context.name != "h264":
            raise ValueError("Use the standard writer for this video codec")
        if len(tracks) > 1 and tracks[1].codec_context.name not in (
            "aac",
            "pcm_alaw",
            "pcm_mulaw",
        ):
            raise ValueError("Use the standard writer for this audio codec")
        self.output = av.open(
            sink,
            "w",
            format="mp4",
            options={
                "movflags": "frag_keyframe+delay_moov+default_base_moof+skip_trailer",
                "frag_duration": "1000000",
                "flush_packets": "1",
            },
        )
        try:
            for track in tracks:
                if track.type == "audio" and track.codec_context.name != "aac":
                    self.encoder = self.output.add_stream(
                        "aac",
                        rate=32000,
                        layout="mono"
                        if track.codec_context.channels == 1
                        else "stereo",
                    )
                    self.encoder.codec_context.bit_rate = 64000
                else:
                    self.streams[track.index] = self.output.add_stream_from_template(
                        track
                    )
        except Exception:
            self.output.close()
            raise

    def mux(self, packet):
        if self.encoder and packet.stream.type == "audio":
            for frame in packet.decode():
                self.output.mux(self.encoder.encode(frame))
        else:
            packet.stream = self.streams[packet.stream.index]
            self.output.mux(packet)
        if self.sink.disk and time.monotonic() - self.sync >= 3:
            self.flush()

    def flush(self):
        if self.sink.disk:
            self.sink.stream.flush()
            os.fsync(self.sink.stream.fileno())
            self.sync = time.monotonic()

    def close(self):
        try:
            if self.encoder:
                self.output.mux(self.encoder.encode(None))
        finally:
            self.output.close()
            self.flush()


def recover(path):
    """Only retain complete moof/mdat pairs from our interrupted writer."""
    with path.open("r+b") as f:
        length = os.fstat(f.fileno()).st_size
        end = 0
        initialized = pending = False
        while f.tell() + 8 <= length:
            pos = f.tell()
            size = int.from_bytes(f.read(4), "big")
            kind = f.read(4)
            if size == 1:
                size = int.from_bytes(f.read(8), "big")
            if size < f.tell() - pos or size > length - pos:
                break
            if kind == b"moov":
                initialized = True
            elif kind == b"moof" and initialized and not pending:
                pending = True
            elif kind == b"mdat" and pending:
                end = pos + size
                pending = False
            elif kind != b"ftyp":
                break
            f.seek(pos + size)
        if not end:
            raise ValueError("No complete MP4 fragment")
        if end < length:
            f.truncate(end)
            os.fsync(f.fileno())


def reopen(pool, path):
    sink = Scratch(pool, path)
    sink.stream = path.open("rb+")
    sink.disk = True
    sink.size = os.fstat(sink.stream.fileno()).st_size
    return sink
