"""On-demand fragmented MP4 from packets already received by the recorder."""

import queue
import threading

import av


class Viewer:
    def __init__(self):
        self.chunks = queue.Queue(maxsize=64)
        self.done = threading.Event()
        self.output = None
        self.audio = None
        self.decoder = None

    def write(self, data):
        # PyAV writes to memory only. Never wait for a browser on the capture path.
        if not self.done.is_set():
            try:
                self.chunks.put_nowait(bytes(data))
            except queue.Full:
                self.done.set()
        return len(data)

    def start(self, packet, tracks):
        self.origin = packet.dts * packet.time_base
        self.output = av.open(
            self,
            "w",
            format="mp4",
            options={
                "movflags": "empty_moov+default_base_moof+frag_keyframe",
                "frag_duration": "400000",
                "flush_packets": "1",
            },
        )
        self.video = self.output.add_stream_from_template(tracks[0])
        if len(tracks) > 1:
            source = tracks[1].codec_context
            if source.name == "aac" and source.extradata:
                self.audio = self.output.add_stream_from_template(tracks[1])
            elif source.name in ("pcm_alaw", "pcm_mulaw", "aac"):
                # MPEG-TS carries AAC in ADTS frames without MP4 configuration.
                self.decoder = av.CodecContext.create(source.name, "r")
                self.decoder.sample_rate = source.sample_rate
                self.decoder.layout = source.layout
                self.audio = self.output.add_stream("aac", rate=32000, layout="mono")
                self.audio.codec_context.bit_rate = 48000

    def push(self, packet, tracks):
        video = packet.stream == tracks[0]
        if self.output is None:
            if not video or not packet.is_keyframe:
                return
            self.start(packet, tracks)
        offset = round(self.origin / packet.time_base)
        if packet.dts < offset or (not video and not self.audio):
            return
        # The recorder retimestamps and remuxes its own packet after this call.
        copy = av.Packet(bytes(packet))
        copy.time_base = packet.time_base
        copy.pts, copy.dts = packet.pts - offset, packet.dts - offset
        copy.duration = packet.duration
        copy.is_keyframe = packet.is_keyframe
        if not video and self.decoder:
            for frame in self.decoder.decode(copy):
                self.output.mux(self.audio.encode(frame))
        else:
            copy.stream = self.video if video else self.audio
            self.output.mux(copy)

    def close(self):
        self.done.set()
        if self.output:
            try:
                self.output.close()
            except Exception:
                pass  # A failed preview must never close the recording.
            self.output = None


class Preview:
    """One per camera connection. Only its producer touches PyAV objects."""

    def __init__(self):
        self.viewers = ()
        self.lock = threading.Lock()
        self.closed = False

    def subscribe(self):
        with self.lock:
            self.viewers = tuple(
                v for v in self.viewers if not v.done.is_set() or v.output is not None
            )
            if self.closed or len(self.viewers) >= 2:
                return None
            viewer = Viewer()
            self.viewers += (viewer,)
            return viewer

    def push(self, packet, tracks):
        for viewer in self.viewers:
            if not viewer.done.is_set():
                try:
                    viewer.push(packet, tracks)
                except Exception:
                    viewer.done.set()
            if viewer.done.is_set():
                with self.lock:
                    self.viewers = tuple(v for v in self.viewers if v is not viewer)
                viewer.close()

    def close(self):
        with self.lock:
            self.closed = True
            viewers, self.viewers = self.viewers, ()
        for viewer in viewers:
            viewer.close()
