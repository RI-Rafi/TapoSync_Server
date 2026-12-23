import datetime as dt
import hashlib
import io
import os
import re
import subprocess
import sys
import time
from contextlib import nullcontext
from pathlib import Path
from urllib.parse import quote

import av
from PIL import ImageChops

from .buffer import Scratch, atomic_write
from . import fragments
from .store import DAY, key_for
from .vault import encrypt, seal, thumbnail

BASE = (
    Path(sys.executable).parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parents[1]
)
FFMPEG = BASE / "bin" / "ffmpeg.exe"
STAMP = "%Y-%m-%d_%H-%M-%S"
av.logging.set_level(av.logging.PANIC)


def ffmpeg(*args, timeout=120):
    result = subprocess.run(
        [
            str(FFMPEG),
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            *map(str, args),
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
        creationflags=subprocess.CREATE_NO_WINDOW,
        timeout=timeout,
    )
    if result.returncode:
        raise ValueError("FFmpeg could not process the video")
    return result.stdout


def analyse(path, thumb, sensitivity, delayed=False, event=False):
    # Decode twice per second at most for the comparison. A global exposure
    # transition is treated as motion, favouring evidence retention.
    prev = None
    motion = event
    with av.open(
        path if isinstance(path, Scratch) else str(path),
        options={
            "protocol_whitelist": "file",
            "format_whitelist": "nut,mov,matroska,webm,mpegts",
        },
    ) as media:
        video = media.streams.video[0]
        video.codec_context.thread_count = 2
        # AAC padding can extend a file past the last frame of video.
        length = (
            float(video.duration * video.time_base)
            if video.duration and video.time_base
            else (media.duration or 0) / av.time_base
        )
        next_frame = -1
        preview = None
        origin = None
        ready = False
        for frame in media.decode(video):
            if origin is None:
                origin = frame.time or 0
            t = (frame.time or 0) - origin
            if not ready:
                preview = frame
                ready = not delayed or t >= 5
            if motion and ready:
                break
            if t < next_frame or motion:
                continue
            next_frame = t + 0.5
            small = frame.reformat(width=96, height=54, format="gray").to_image()
            if prev is not None:
                diff = ImageChops.difference(prev, small).histogram()
                if sum(diff[20:]) > 96 * 54 * (
                    0.001 + 0.04 * (100 - sensitivity) / 100
                ):
                    motion = True
                    if ready:
                        break
            prev = small
        if preview is None or length <= 0:
            raise ValueError("No playable frames")
        preview.reformat(
            width=480,
            height=max(2, int(480 * preview.height / preview.width)),
            format="rgb24",
        ).to_image().save(thumb, "JPEG", quality=78)
    return length, motion


def remux(raw, target, audio, *, seconds=None, private=None):
    """Copy encoded video into seekable MP4. Handle G.711 in memory."""
    raw.seek(0)
    with (
        av.open(
            raw,
            options={
                "format_whitelist": "nut,mov,matroska,webm,mpegts",
                "protocol_whitelist": "file",
            },
        ) as src,
        av.open(
            target,
            mode="w",
            format="mp4",
            options={
                "movflags": "frag_keyframe+delay_moov+default_base_moof",
                "frag_duration": "2000000",
            },
        ) as dst,
    ):
        video = src.streams.video[0]
        picture = dst.add_stream_from_template(video)
        sound = (
            next(
                (
                    a
                    for a in src.streams.audio
                    if a.codec_context
                    and a.codec_context.name
                    in ("aac", "aac_latm", "pcm_alaw", "pcm_mulaw", "opus", "ac3")
                ),
                None,
            )
            if audio
            else None
        )
        tracks = [video] + ([sound] if sound else [])
        copy_audio = sound and sound.codec_context.name == "aac" and not seconds
        encoder = None
        extra = None
        if copy_audio:
            output_audio = dst.add_stream_from_template(sound)
        elif sound or private:
            encoder = dst.add_stream(
                "aac",
                rate=32000,
                layout="mono"
                if not sound or sound.codec_context.channels == 1
                else "stereo",
            )
            encoder.codec_context.bit_rate = 64000
            if private:
                pcm, rate = private
                extra = av.open(
                    io.BytesIO(pcm), format="mulaw", options={"sample_rate": str(rate)}
                )
        origin = None
        audio_frames = iter(extra.decode(audio=0)) if extra else iter(())
        next_audio = next(audio_frames, None)
        try:
            for packet in src.demux(*tracks):
                if packet.dts is None or packet.pts is None:
                    continue
                if origin is None:
                    if packet.stream != video:
                        continue
                    origin = packet.dts * packet.time_base
                    # B frames can put the first display time after decode time.
                    # Trim relay padding relative to the first displayed frame.
                    cutoff = (
                        packet.pts * packet.time_base + seconds if seconds else None
                    )
                if cutoff is not None and packet.pts * packet.time_base >= cutoff:
                    continue
                offset = round(origin / packet.time_base)
                packet.dts -= offset
                packet.pts -= offset
                if packet.dts < 0:
                    continue
                if packet.stream == video:
                    while (
                        next_audio is not None
                        and (next_audio.time or 0) <= packet.dts * packet.time_base
                    ):
                        if next_audio.time is None or next_audio.time < seconds:
                            dst.mux(encoder.encode(next_audio))
                        next_audio = next(audio_frames, None)
                    packet.stream = picture
                    dst.mux(packet)
                elif copy_audio:
                    packet.stream = output_audio
                    dst.mux(packet)
                elif encoder:
                    for frame in packet.decode():
                        dst.mux(encoder.encode(frame))
            while next_audio is not None and (next_audio.time or 0) < seconds:
                dst.mux(encoder.encode(next_audio))
                next_audio = next(audio_frames, None)
            if encoder:
                dst.mux(encoder.encode(None))
        finally:
            if extra:
                extra.close()
    target.seek(0)


def finish(store, cid, path, start, cfg, event=False, *, recovered=0):
    if not isinstance(path, Scratch) and path.suffix == ".fready":
        path = fragments.reopen(store.pool, path)
    if isinstance(path, Scratch):
        try:
            return finish_buffer(store, cid, path, start, cfg, event, recovered)
        except Exception:
            if path.path.suffix in (".nut", ".frag") and not path.stream.closed:
                path.spill()
                path.close()
                path.path.replace(
                    path.path.with_suffix(
                        ".ready" if path.path.suffix == ".nut" else ".fready"
                    )
                )
            raise
        finally:
            path.close()
    return finish_disk(store, cid, path, start, cfg, event, recovered)


def finish_buffer(store, cid, raw, start, cfg, event, recovered):
    encrypted = bool(store.get("encrypt"))
    rel = key_for(cid, start) + (".mp4.enc" if encrypted else ".mp4")
    out = store.file(rel)
    out.parent.mkdir(exist_ok=True, parents=True)
    thumb = thumbnail(out)
    # Remote Tapo already produced and fully decoded a verified MP4.
    if raw.path.suffix in (".frag", ".fready") or (
        raw.path.suffix == ".mp4" and (cfg.source == "direct" or recovered)
    ):
        target = raw
    else:
        target = Scratch(store.pool, out.with_suffix(".mux"))
        try:
            remux(raw, target, cfg.audio)
        except Exception:  # noqa: BLE001 - preserve the capture for the disk muxer on any failure
            target.close()
            target.path.unlink(missing_ok=True)
            raw.spill()
            raw.close()
            return finish_disk(store, cid, raw.path, start, cfg, event, recovered)
    try:
        target.seek(0)
        jpeg = io.BytesIO()
        length, motion = analyse(
            target,
            jpeg,
            cfg.sensitivity,
            bool(re.search(r"\bC210\b", cfg.model, re.IGNORECASE)),
            event,
        )
        image = jpeg.getvalue()
        atomic_write(thumb, encrypt(store, image) if encrypted else image)
        if target.disk or (
            encrypted and store.pool.used + 2 * target.size > store.pool.limit
        ):
            target.spill()
            target.close()
            if encrypted:
                seal(store, target.path, out)
                target.path.unlink(missing_ok=True)
            else:
                with target.path.open("rb+") as f:
                    os.fsync(f.fileno())
                target.path.replace(out)
            data = None
        else:
            data = target.read_bytes()
            target.close()
            if encrypted:
                data = encrypt(store, data)
        publish(
            store,
            cid,
            cfg,
            rel,
            out,
            start,
            length,
            motion,
            event,
            data,
            recovered,
            imported=raw.path.suffix == ".upload",
        )
    finally:
        target.close()
    if raw.disk:
        raw.close()
        raw.path.unlink(missing_ok=True)


def finish_disk(store, cid, path, start, cfg, event=False, recovered=0):
    encrypted = bool(store.get("encrypt"))
    rel = key_for(cid, start) + (".mp4.enc" if encrypted else ".mp4")
    out = store.file(rel)
    thumb = thumbnail(out)
    preview = thumb.with_suffix(".preview") if encrypted else thumb
    tmp = out.with_suffix(".writing")
    out.parent.mkdir(exist_ok=True, parents=True)
    if encrypted or not out.exists():
        with av.open(
            str(path),
            options={
                "protocol_whitelist": "file",
                "format_whitelist": "nut,mov,matroska,webm,mpegts",
            },
        ) as media:
            if not media.streams.video:
                raise ValueError("Missing video")
            if cfg.audio and not media.streams.audio:
                store.log("warning", "Source has no audio track.", cid)
            aac = (
                media.streams.audio
                and media.streams.audio[0].codec_context.name == "aac"
            )
        audio = (
            ["-map", "0:a:0?", "-c:a", "copy" if aac else "aac"]
            if cfg.audio
            else ["-an"]
        )
        ffmpeg(
            "-fflags",
            "+genpts+discardcorrupt",
            "-protocol_whitelist",
            "file",
            "-format_whitelist",
            "nut,mov,matroska,webm,mpegts",
            "-i",
            path,
            "-map",
            "0:v:0",
            "-c:v",
            "copy",
            *audio,
            "-movflags",
            "+faststart",
            "-f",
            "mp4",
            tmp,
            timeout=600,
        )
        with tmp.open("rb+") as fp:
            os.fsync(fp.fileno())
        if not encrypted:
            tmp.replace(out)
    try:
        length, motion = analyse(
            tmp if encrypted else out,
            preview,
            cfg.sensitivity,
            bool(re.search(r"\bC210\b", cfg.model, re.IGNORECASE)),
            event,
        )
        if encrypted:
            seal(store, preview, thumb)
            seal(store, tmp, out)
    finally:
        if encrypted:
            tmp.unlink(missing_ok=True)
            preview.unlink(missing_ok=True)
    publish(
        store,
        cid,
        cfg,
        rel,
        out,
        start,
        length,
        motion,
        event,
        recovered=recovered,
        imported=path.suffix == ".upload",
    )
    path.unlink(missing_ok=True)


def publish(
    store,
    cid,
    cfg,
    rel,
    out,
    start,
    length,
    motion,
    event,
    data=None,
    recovered=0,
    *,
    imported=False,
):
    live_segment = cfg.source == "live" and not event and not recovered
    # Conservatively treat footage around a camera disconnect as an event.
    if not event and store.rows(
        "SELECT id FROM events WHERE kind IN ('warning','recovery') AND cam=? AND ts BETWEEN ? AND ? LIMIT 1",
        (cid, start - 90, start + length + 90),
    ):
        event = True
    with store.guard, store.mutex, store.db as db:
        if db.execute(
            "SELECT 1 FROM clips WHERE cam=? AND start=?", (cid, start)
        ).fetchone():
            return
        p = store.settings.destination(cid)
        eligible = (
            p != "none"
            and start >= store.upload_from(p, cid)
            and cfg.needs_cloud(
                {"start": start, "motion": motion or event}, time.time()
            )
        )
        fallback = cfg.storage_mode == "cloud" and eligible
        buffered = False
        if data is not None:
            if fallback and p not in store.pool.unavailable and store.get("cloud:" + p):
                buffered = store.pool.hold(rel, cid, data)
            if not buffered:
                atomic_write(out, data)
        size = len(data) if data is not None else out.stat().st_size
        db.execute(
            """INSERT INTO clips(cam,start,seconds,path,size,motion,local,buffered,fallback,recovered,origin)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                cid,
                start,
                recovered or length,
                rel,
                size,
                2 if recovered else int(motion or event),
                int(not buffered),
                int(buffered),
                int(fallback),
                recovered,
                "import" if imported else cfg.source,
            ),
        )
        if cfg.source == "live" and store.get("gap:" + cid):
            from .gaps import record

            record(db, cid, start, recovered or length, live_segment)
        # Recovered video is eligible for upload without promoting neighbours.
        if not recovered and (motion or event):
            # Keep both sides of the event, also when finalization is out of order.
            db.execute(
                """UPDATE clips SET motion=2 WHERE cam=? AND motion=0
               AND start+seconds>=? AND start<=?""",
                (cid, start - 2, start + length + 2),
            )
        elif not recovered and store.rows(
            """SELECT id FROM clips WHERE cam=? AND motion=1
             AND start+seconds>=? AND start<=? LIMIT 1""",
            (cid, start - 2, start + length + 2),
        ):
            db.execute(
                "UPDATE clips SET motion=2 WHERE cam=? AND start=?", (cid, start)
            )
    if eligible:
        with store.pool.lock:
            store.pool.arrivals[p] += 1
        store.pool.wake[p].set()


class CaptureClock:
    """Keep one continuous decode clock per RTSP track, across file boundaries."""

    def __init__(self, stream):
        codec = stream.codec_context
        self.reordered = stream.type == "video" and codec.has_b_frames
        self.period = self.bytes_per_second = 0
        if stream.type == "video":
            rate = codec.framerate or stream.guessed_rate
            if rate and 1 <= rate <= 120:
                self.period = 1 / float(rate)
        elif codec.sample_rate:
            if codec.name in ("pcm_alaw", "pcm_mulaw"):
                self.bytes_per_second = codec.sample_rate * codec.channels
            elif codec.frame_size:
                self.period = codec.frame_size / codec.sample_rate
        self.raw = self.fixed = self.arrival = None
        self.step = 0
        self.corrections = 0

    def apply(self, packet, now):
        # A demuxer flush packet has no payload. A real packet can lack a
        # timestamp. Never infer presentation order from DTS for B frames.
        if not packet.size or not packet.time_base:
            return False
        dts, pts = packet.dts, packet.pts
        if self.reordered and (dts is None or pts is None):
            return False
        raw = dts if dts is not None else pts
        offset = pts - dts if pts is not None and dts is not None else 0
        unit = float(packet.time_base)
        seconds = (
            packet.size / self.bytes_per_second
            if self.bytes_per_second
            else self.period
        )
        step = seconds / unit if seconds else max(0, packet.duration or 0)
        if self.fixed is None:
            # FFmpeg can emit the very first RTSP IDR without either timestamp.
            # It is still the start of a usable GOP, unlike an empty flush packet.
            fixed = raw if raw is not None else 0
        else:
            delta = raw - self.raw if raw is not None and self.raw is not None else None
            expected = self.step or step
            # A clock adjustment can leap forward and then retreat by the
            # same amount. Fix both edges before any muxer sees the packet.
            # Arrival time only corroborates gaps, never drives normal cadence.
            elapsed = now - self.arrival
            jump = (
                expected
                and delta is not None
                and abs(delta - expected) > max(1, expected * 0.45)
            )
            real_gap = (
                delta is not None
                and delta > expected
                and abs(delta * unit - elapsed) <= min(0.1, 0.2 * delta * unit)
            )
            if delta is None or delta <= 0 or (jump and not real_gap):
                delta = max(1, expected)
                self.corrections += 1
            fixed = self.fixed + delta
            # When the camera returns to its original clock, remove rounding
            # drift from the estimated intervals (e.g. 66/67 ms at 15 fps).
            if (
                raw is not None
                and abs(raw - fixed) <= min(expected * 0.2, 0.006 / unit)
                and raw > round(self.fixed)
            ):
                fixed = raw
        self.raw, self.fixed, self.arrival, self.step = raw, fixed, now, step
        packet.dts = round(fixed)
        packet.pts = packet.dts + offset
        if seconds:
            packet.duration = max(1, round(fixed + step) - packet.dts)
        return True


def segment(
    store, cid, cfg, media, stop, report, clock=time.time, preview=None, wall=time.time
):
    video = media.streams.video[0]
    tracks = [video] + (list(media.streams.audio[:1]) if cfg.audio else [])
    output = None
    current = None
    scratch = None
    clocks = {s.index: CaptureClock(s) for s in tracks}
    next_notice = 0
    video_count = 0
    start = 0
    first = None
    lastbeat = 0
    lastvideo = time.monotonic()

    def fallback(error):
        if not allow_fallback:
            raise error
        if cid not in store.engine_faults:
            store.engine_faults.add(cid)
            store.log(
                "warning",
                "Direct MP4 unavailable. Continuing with Standard NUT until restart or engine change.",
                cid,
            )
        report("Recording", active_engine="nut")

    def close(broken=False):
        nonlocal output, scratch
        if output is not None:
            old, output = output, None
            direct = isinstance(old, fragments.Direct)
            try:
                old.close()
            except (av.FFmpegError, ValueError, RuntimeError, OverflowError) as exc:
                if not direct:
                    raise
                broken = True
                if allow_fallback:
                    fallback(exc)
            if scratch:
                if (
                    not broken
                    and not scratch.disk
                    and not stop.is_set()
                    and not store.pool.stopping
                ):
                    store.pool.ready.put((cid, cfg, start, scratch))
                    scratch = None
                    return
                scratch.spill()
                scratch.close()
                scratch = None
            if current.exists():
                if direct and broken:
                    try:
                        fragments.recover(current)
                    except ValueError:
                        current.replace(current.with_suffix(".damaged"))
                        store.log(
                            "warning",
                            "Interrupted MP4 has no complete fragment. Kept for inspection.",
                            cid,
                        )
                        return
                current.replace(current.with_suffix(".fready" if direct else ".ready"))

    try:
        for p in media.demux(*tracks):
            # Off-schedule video is only sent to active preview subscribers.
            if stop.is_set():
                break
            if not store.weekly.live(cid, wall()):
                if output is not None:
                    report("Paused by schedule", speed=0, retry=0)
                close()
                if not preview or not any(not v.done.is_set() for v in preview.viewers):
                    break
                first = None
                if p.stream in tracks and clocks[p.stream.index].apply(
                    p, time.monotonic()
                ):
                    preview.push(p, tracks)
                lastvideo = time.monotonic()
                continue
            now_mono = time.monotonic()
            if p.stream not in tracks or not clocks[p.stream.index].apply(p, now_mono):
                continue
            is_video = p.stream == video
            pts = float(p.dts * p.time_base)
            if is_video:
                lastvideo = now_mono
            elif now_mono - lastvideo > 15:
                raise OSError("Video stalled")
            if preview and preview.viewers:
                preview.push(p, tracks)
            if (
                is_video
                and p.is_keyframe
                and (output is None or pts - first >= cfg.seconds - 0.05)
            ):
                close()
                if first is not None:
                    repairs = sum(c.corrections for c in clocks.values())
                    if repairs and now_mono >= next_notice:
                        store.log(
                            "timing",
                            f"Corrected {repairs} RTSP timestamp jumps. Saved {video_count} video frames in {pts - first:.1f}s.",
                            cid,
                        )
                        next_notice = now_mono + 900
                    for c in clocks.values():
                        c.corrections = 0
                video_count = 0
                if not store.cleanup(incoming=16_000_000):
                    raise OSError("Archive full")
                now = int(clock())
                start = (
                    max(now, start + 1)
                    if first is None
                    else max(start + 1, round(start + pts - first))
                )
                if abs(start - now) > 4:
                    start = now
                if not store.weekly.live(cid, start):
                    start = now
                current = store.file(key_for(cid, start) + ".nut")
                while (
                    current.exists()
                    or current.with_suffix(".jpg").exists()
                    or current.with_suffix(".jpg.enc").exists()
                    or current.with_suffix(".mp4").exists()
                    or current.with_suffix(".mp4.enc").exists()
                    or current.with_suffix(".ready").exists()
                    or current.with_suffix(".frag").exists()
                    or current.with_suffix(".fready").exists()
                    or current.with_suffix(".damaged").exists()
                ):
                    start += 1
                    current = store.file(key_for(cid, start) + ".nut")
                if not store.weekly.live(cid, start):
                    break
                current.parent.mkdir(exist_ok=True, parents=True)
                choice, allow_fallback = store.engine_choices.get(
                    cid, (cfg.recording_engine, cfg.engine_fallback)
                )
                if choice == "fmp4" and not (
                    allow_fallback and cid in store.engine_faults
                ):
                    current = current.with_suffix(".frag")
                    scratch = Scratch(store.pool, current)
                    if cfg.storage_mode == "local":
                        scratch.spill()
                    try:
                        output = fragments.Direct(scratch, tracks)
                    except (
                        av.FFmpegError,
                        ValueError,
                        RuntimeError,
                        OverflowError,
                    ) as exc:
                        scratch.close()
                        scratch = None
                        current.unlink(missing_ok=True)
                        fallback(exc)
                        current = current.with_suffix(".nut")
                if output is None:
                    if cfg.storage_mode != "local":
                        scratch = Scratch(store.pool, current)
                    output = av.open(
                        scratch if scratch is not None else str(current),
                        "w",
                        format="nut",
                        options={"flush_packets": "1"},
                    )
                    streams = {
                        s.index: output.add_stream_from_template(s) for s in tracks
                    }
                report(
                    "Recording",
                    active_engine="fmp4"
                    if isinstance(output, fragments.Direct)
                    else "nut",
                )
                first = pts
            if output is None or pts < first:
                continue
            if is_video and pts - first > cfg.seconds + 30:
                raise ValueError("Keyframes missing")
            idx = p.stream.index
            offset = round(first / float(p.time_base))
            p.dts -= offset
            p.pts -= offset
            if isinstance(output, fragments.Direct):
                try:
                    output.mux(p)
                except (av.FFmpegError, ValueError, RuntimeError, OverflowError) as exc:
                    close(broken=True)
                    fallback(exc)
                    continue
            else:
                p.stream = streams[idx]
                output.mux(p)
            if is_video:
                video_count += 1
            if is_video and time.monotonic() - lastbeat > 3:
                report("Recording", last=int(time.time()))
                lastbeat = time.monotonic()
    finally:
        close()


def live(store, cid, cfg, stop, report, previews):
    from .preview import Preview

    user, password = store.credentials(cid)
    url = "rtsp://{}:{}@{}/{}".format(
        quote(user, safe=""), quote(password, safe=""), cfg.host, cfg.stream
    )
    with av.open(url, options={"rtsp_transport": "tcp"}, timeout=(12, 12)) as media:
        preview = previews.get(cid) or Preview()
        if media.streams.video[0].codec_context.name == "h264":
            previews[cid] = preview
        try:
            segment(store, cid, cfg, media, stop, report, preview=preview)
        finally:
            previews.pop(cid, None)
            preview.close()


def timestamp(src):
    match = re.search(
        r"(20\d\d)[_ -]?(\d\d)[_ -]?(\d\d)[_ T-]?(\d\d)[_.-]?(\d\d)[_.-]?(\d\d)",
        src.stem,
    )
    if match:
        return int(dt.datetime(*map(int, match.groups())).timestamp())
    with av.open(
        str(src),
        options={
            "protocol_whitelist": "file",
            "format_whitelist": "mov,matroska,webm,mpegts",
        },
    ) as media:
        created = media.metadata.get("creation_time")
        if created:
            return int(dt.datetime.fromisoformat(created).timestamp())
    raise ValueError("Timestamp missing")


def paced_copy(src, part, speed, stop, report, sink=None):
    # A shared folder may be on a network. Read in paced blocks and keep
    # durable progress across restarts. Only this copy is rate limited.
    size = src.stat().st_size
    offset = part.stat().st_size if part.exists() else 0
    if offset > size:
        part.unlink()
        offset = 0
    with (
        src.open("rb", buffering=0) as inp,
        nullcontext(sink) if sink else part.open("ab", buffering=0) as dest,
    ):
        inp.seek(offset)
        while offset < size:
            if stop.is_set():
                return False
            rate = speed()
            if not rate:
                report("Paused", speed=0, remaining=size - offset)
                if stop.wait(1):
                    return False
                continue
            tic = time.monotonic()
            block = inp.read(max(1, min(131072, int(rate * 125 / 4))))
            if not block:
                raise OSError("Source changed")
            dest.write(block)
            offset += len(block)
            stop.wait(max(0, len(block) / (rate * 125) - (time.monotonic() - tic)))
            report(
                "Importing",
                speed=round(len(block) * 8 / 1000 / max(0.001, time.monotonic() - tic)),
                remaining=size - offset,
            )
        if not sink:
            os.fsync(dest.fileno())
    return True


def inbox(store, cid, cfg, stop, report):
    folder = Path(cfg.folder)
    if not folder.is_dir():
        raise OSError("Export folder unavailable")
    known = {
        r["source"]
        for r in store.rows("SELECT source FROM imported WHERE cam=?", (cid,))
    }
    files = []
    for src in folder.iterdir():
        if (
            src.suffix.lower() not in (".mp4", ".mkv", ".ts", ".mov")
            or not src.is_file()
        ):
            continue
        stat = src.stat()
        fid = hashlib.sha256(
            f"{src.name}:{stat.st_size}:{stat.st_mtime_ns}".encode()
        ).hexdigest()
        if fid not in known and time.time() - stat.st_mtime > 15:
            files.append((src, stat, fid))
    report("Idle", queue=len(files), speed=0, last=int(time.time()))
    for index, (src, stat, fid) in enumerate(sorted(files)):
        if stop.is_set():
            return
        try:
            start = timestamp(src)
            if start > time.time() + 300 or start < time.time() - cfg.days * DAY:
                raise ValueError("Outside retention")
            if not store.cleanup(incoming=stat.st_size * 2):
                raise OSError("Storage full")
            report("Importing", queue=len(files) - index)
            part = store.file(cid + "/inbox/" + fid + ".part")
            part.parent.mkdir(exist_ok=True, parents=True)

            def speed():
                return store.cameras()[cid].speed(time.time())

            sink = (
                Scratch(store.pool, part)
                if cfg.storage_mode != "local" and not part.exists()
                else None
            )
            if not paced_copy(src, part, speed, stop, report, sink):
                if sink:
                    sink.close()
                return
            if src.stat().st_mtime_ns != stat.st_mtime_ns:
                if sink:
                    sink.close()
                part.unlink(missing_ok=True)
                continue
            if not store.rows(
                "SELECT id FROM clips WHERE cam=? AND start=?", (cid, start)
            ):
                finish(store, cid, sink or part, start, cfg, event=True)
            else:
                if sink:
                    sink.close()
                part.unlink(missing_ok=True)
            store.run("INSERT OR IGNORE INTO imported VALUES(?,?)", (cid, fid))
            report(
                "Idle",
                queue=len(files) - index - 1,
                speed=0,
                remaining=0,
                last=int(time.time()),
            )
        except (ValueError, av.FFmpegError):
            store.run("INSERT OR IGNORE INTO imported VALUES(?,?)", (cid, fid))
            report("Check exports", speed=0)
            store.log(
                "warning",
                "Export skipped. Check start timestamp, format and retention window.",
                cid,
            )
