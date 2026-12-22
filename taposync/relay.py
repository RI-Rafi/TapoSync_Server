"""Read-only Tapo SD recording access and media validation."""

from __future__ import annotations

import io
import re
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import av

from .buffer import Scratch
from .media import FFMPEG, remux
from .topo_client import TapoCloud, _extract_mulaw_audio, error_code

MAX_SECONDS = 300
MAX_BYTES = 256 * 1024**2
av.logging.set_level(av.logging.PANIC)


class Notice(Exception):
    """Only locally authored messages may be displayed."""


def explain(stage, exc):
    if isinstance(exc, Notice):
        return str(exc)
    m = re.search(r"\bcode[= :]+(-?\d{1,8})\b", str(exc))
    num = f" (code {m[1]})" if m else ""
    hint = {
        "login": "Check the TP-Link ID and chosen verification method. Use the same account as the Tapo app.",
        "mfa": "Check the verification code. Start over if it has expired.",
        "cameras": "Sign in again if your session expired.",
        "dates": "Check camera power, the SD card and remote playback in the Tapo app.",
        "day": "Try another date or reconnect the camera.",
        "download": "Close Tapo live view and playback, check power and internet, then retry.",
        "media": "The video could not be converted or fully decoded. Try another completed recording.",
    }.get(stage, "Try again.")
    if isinstance(exc, OSError) and getattr(exc, "winerror", None) in (5, 112):
        hint = "Check free space and write permission in the local output folder."
    return "Operation failed" + num + ". " + hint


@dataclass(frozen=True)
class Clip:
    start: int
    end: int
    local: datetime
    prefix: bool = False

    @property
    def seconds(self):
        return self.end - self.start

    @property
    def name(self):
        return self.local.strftime("%Y-%m-%d_%H-%M-%S.mp4")


def parse_clips(day):
    found = {}
    for row in day.get("clips", []):
        start, end = int(row["start"]), int(row["end"])
        local = datetime.fromisoformat(row["start_local"])
        if end > start and local.tzinfo and int(local.timestamp()) == start:
            found[start, end] = Clip(start, end, local)
    return [found[k] for k in sorted(found, reverse=True)]


def verify(path):
    """Decode the entire output; count samples rather than trusting container duration."""
    with av.open(
        path if isinstance(path, Scratch) else str(path),
        format="mov",
        options={"protocol_whitelist": "file"},
    ) as media:
        streams = media.streams
        if not streams.video:
            raise Notice("No video stream. No recording was kept.")
        video = streams.video[0]
        count = 0
        first = last = None
        audio = 0
        for frame in media.decode():
            if frame.is_corrupt:
                raise Notice("Corrupt media frame. No recording was kept.")
            if isinstance(frame, av.VideoFrame):
                if frame.time is None:
                    raise Notice("Missing video timestamps. Try a different clip.")
                if first is None:
                    first = frame.time
                if last is not None and (frame.time < last or frame.time - last > 2):
                    raise Notice(
                        "The video timeline has a gap. Incomplete clip discarded."
                    )
                last = frame.time
                count += 1
            elif isinstance(frame, av.AudioFrame):
                audio += frame.samples / frame.sample_rate
        if not count:
            raise Notice("No decodable video. Try a different clip.")
        seconds = (last - first) + 1 / float(video.average_rate or 25)
        return dict(
            frames=count,
            seconds=round(seconds, 2),
            audio=round(audio, 2),
            video=video.codec_context.name,
            resolution=f"{video.codec_context.width} × {video.codec_context.height}",
        )


def package(raw, clip, temp, progress):
    target = temp / "check.mp4"
    pcm = temp / "track.mulaw"
    seconds = clip.seconds
    progress(84, "Checking audio format")
    with av.open(
        str(raw), format="mpegts", options={"protocol_whitelist": "file"}
    ) as src:
        if not src.streams.video:
            raise Notice("No video found in the relay response.")
        # Anchor the output interval to the picture. AAC priming packets
        # sometimes precede the first picture by one or two video frames.
        video = src.streams.video[0]
        shift = 0.0
        if video.start_time is not None and src.start_time is not None:
            shift = (
                float(video.start_time * video.time_base)
                - src.start_time / av.time_base
            )
            if not 0 <= shift <= 2:
                raise Notice(
                    "The audio and video start times differ. Try another recording."
                )
        native = next(
            (
                s.index
                for s in src.streams.audio
                if s.codec_context
                and s.codec_context.name
                in ("aac", "aac_latm", "pcm_alaw", "pcm_mulaw", "opus", "ac3")
            ),
            None,
        )
    args = [
        str(FFMPEG),
        "-hide_banner",
        "-nostdin",
        "-v",
        "error",
        "-protocol_whitelist",
        "file",
        "-f",
        "mpegts",
        "-itsoffset",
        f"{-shift:.6f}",
        "-i",
        str(raw),
    ]
    track = f"0:{native}" if native is not None else None
    if native is None:
        # Topo supports the relay's private G.711 mu-law audio track.
        samples = _extract_mulaw_audio(raw, pcm)
        if samples:
            rate = min((8000, 16000), key=lambda hz: abs(samples / hz - seconds))
            if abs(samples / rate - seconds) <= max(2, seconds * 0.08):
                args += ["-f", "mulaw", "-ar", str(rate), "-ac", "1", "-i", str(pcm)]
                track = "1:a:0"
    args += ["-t", str(seconds), "-map", "0:v:0", "-c:v", "copy"]
    if track:
        args += ["-map", track, "-c:a", "aac", "-b:a", "64k"]
    else:
        args += ["-an"]
    progress(88, "Copying video into MP4")
    subprocess.run(
        [*args, "-map_metadata", "-1", "-movflags", "+faststart", str(target)],
        check=True,
        timeout=180,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    return verify_package(target, seconds, progress)


def verify_package(target, seconds, progress):
    progress(93, "Decoding all frames and checking duration")
    result = verify(target)
    margin = min(3, max(0.45, seconds * 0.1))
    if abs(result["seconds"] - seconds) > margin:
        raise Notice(
            f"Received {result['seconds']:.1f} of {seconds} seconds. Incomplete clip discarded. Close Tapo playback and retry."
        )
    result["ok"] = result["audio"] > 0 and abs(result["audio"] - seconds) <= margin
    result["size"] = (
        target.size if isinstance(target, Scratch) else target.stat().st_size
    )
    return target, result


class Trial:
    pool = None
    audio = True

    def __init__(self, folder, factory=TapoCloud):
        self.factory = factory
        self.folder = folder
        self.transport = None
        self.stage = "login"
        self.stop = threading.Event()
        self.reset()

    def reset(self):
        if self.transport:
            self.transport.token = ""
            self.transport.close()
        self.transport = None
        self.base = ""
        self.pending = None
        self.devices = []
        self.selected = None
        self.dates = []
        self.clips = []
        self.stop.clear()
        self.stage = "login"

    def login(self, email, password, method):
        self.reset()
        if not email.strip() or not password:
            raise Notice(
                "Enter the TP-Link ID email and password used by your Tapo app."
            )
        self.transport = self.factory()
        self.base, result = self.transport.login(email.strip(), password)
        process = result.get("MFAProcessId")
        if process:
            methods = [
                int(x)
                for x in result.get("supportedMFATypes") or [2]
                if str(x) in ("1", "2")
            ]
            if not methods:
                raise Notice(
                    "This verification method is unsupported. Keep MFA enabled."
                )
            chosen = method if method in methods else methods[0]
            self.transport.request_mfa(self.base, email.strip(), password, chosen)
            self.pending = (email.strip(), str(process), chosen)
            return chosen
        self.authorize(result)
        return None

    def confirm(self, code):
        self.stage = "mfa"
        if not self.pending or not code.strip():
            raise Notice("Enter the code from the selected verification method.")
        email, process, method = self.pending
        result = self.transport.verify_mfa(
            self.base, email, code.strip(), process, method
        )
        self.authorize(result)

    def authorize(self, result):
        if not result.get("token"):
            raise RuntimeError(f"login failed code {error_code(result)}")
        self.pending = None
        self.transport.token = str(result["token"])
        self.stage = "cameras"
        self.devices = [
            d for d in self.transport.list_cameras(self.base) if d.get("deviceId")
        ]

    def calendar(self, index, days=7):
        self.stage = "dates"
        self.selected = self.devices[index]
        self.clips = []
        self.dates = []
        data = self.transport.recording_dates(self.base, self.selected, days=days)
        self.dates = sorted(
            {d for d in data.get("dates", []) if re.fullmatch(r"\d{8}", d)},
            reverse=True,
        )
        return str(data.get("timezone") or "Camera time")

    def read_day(self, day):
        self.stage = "day"
        self.clips = []
        if day not in self.dates:
            raise Notice("Choose a date from the SD card.")
        self.clips = parse_clips(
            self.transport.recordings_for_day(self.base, self.selected, day)
        )

    def download(self, index, report):
        self.stage = "download"
        clip = self.clips[index]
        if clip.end > time.time():
            raise Notice("This recording is still open. Select a completed recording.")
        if not 1 <= clip.seconds <= MAX_SECONDS:
            raise Notice("Choose a recording of five minutes or less per download.")
        self.folder.mkdir(parents=True, exist_ok=True)
        dest = self.folder / clip.name
        if dest.exists():
            raise Notice(
                "That timestamp already exists. Open Recordings or choose a different recording."
            )
        if shutil.disk_usage(self.folder).free < 1024**3:
            raise Notice("At least 1 GB of free space is required for temporary files.")
        with tempfile.TemporaryDirectory(prefix=".pending-", dir=self.folder) as d:
            temp = Path(d)
            raw = temp / "stream.ts"
            sink = Scratch(self.pool, raw) if self.pool else None
            tick = time.monotonic()
            last = -1

            def progress(n, message):
                nonlocal last
                if self.stop.is_set():
                    raise Notice("Download stopped. No new clip was kept.")
                if (
                    sink.size if sink else raw.stat().st_size if raw.exists() else 0
                ) > MAX_BYTES:
                    raise Notice("The transfer exceeded 256 MB and was stopped.")
                if n != last:
                    report(n, message)
                    last = n

            progress(4, "Requesting playback")
            try:
                received = self.transport.download_recording(
                    self.base,
                    self.selected,
                    clip.start,
                    clip.end,
                    sink if sink else str(raw),
                    progress=progress,
                )
            except Exception:
                if sink:
                    sink.close()
                raise
            elapsed = time.monotonic() - tick
            if sink and received and sink.size == received and not sink.disk:
                self.stage = "media"
                target = Scratch(self.pool, dest)
                try:
                    progress(84, "Checking audio format")
                    private = None
                    if self.audio:
                        sink.seek(0)
                        with av.open(sink, format="mpegts") as media:
                            native = any(
                                a.codec_context
                                and a.codec_context.name
                                in (
                                    "aac",
                                    "aac_latm",
                                    "pcm_alaw",
                                    "pcm_mulaw",
                                    "opus",
                                    "ac3",
                                )
                                for a in media.streams.audio
                            )
                        if not native:
                            pcm = io.BytesIO()
                            pcm.write_bytes = pcm.write
                            samples = _extract_mulaw_audio(sink, pcm)
                            rate = min(
                                (8000, 16000),
                                key=lambda hz: abs(samples / hz - clip.seconds),
                            )
                            if samples and abs(samples / rate - clip.seconds) <= max(
                                2, clip.seconds * 0.08
                            ):
                                private = (pcm.getvalue(), rate)
                    progress(88, "Copying video into MP4")
                    remux(
                        sink, target, self.audio, seconds=clip.seconds, private=private
                    )
                    _, result = verify_package(target, clip.seconds, progress)
                except (av.FFmpegError, ValueError, Notice):
                    target.close()
                    dest.unlink(missing_ok=True)
                    sink.spill()
                except Exception:
                    target.close()
                    sink.close()
                    raise
                else:
                    sink.close()
                    if target.disk:
                        target.close()
                    progress(99, "Saving verified video")
                    result.update(
                        path=dest if target.disk else target,
                        requested=clip.seconds,
                        mbps=received * 8 / max(elapsed, 0.001) / 1e6,
                    )
                    return result
            if sink:
                sink.close()
            if not received or not raw.exists() or raw.stat().st_size != received:
                raise Notice(
                    "Incomplete relay response. Try again after closing playback on other devices."
                )
            self.stage = "media"
            staged, result = package(raw, clip, temp, progress)
            progress(99, "Saving verified video")
            # Windows rename only succeeds when the destination does not exist.
            staged.rename(dest)
            result.update(
                path=dest,
                requested=clip.seconds,
                mbps=received * 8 / max(elapsed, 0.001) / 1e6,
            )
            return result
