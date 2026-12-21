"""One low-priority worker for file exports and streamed, uncompressed ZIPs."""

import json
import os
import queue
import re
import shutil
import tempfile
import threading
import time
import zipfile
from contextlib import closing, contextmanager, suppress
from fractions import Fraction
from itertools import groupby
from pathlib import Path

import av
import win32api
import win32process
from fastapi import HTTPException
from fastapi.responses import Response, StreamingResponse
from starlette.concurrency import run_in_threadpool

from .recordings import copy_clip, destination, identity, local_folder
from .store import GB

MB = 1024**2
BLOCK = 128 * 1024
GAP = 2  # Tolerance for integer clip starts and keyframe cuts


class Stopped(Exception):
    pass


class Failed(Exception):
    """Only fixed, non-sensitive messages from this class reach the dashboard."""


def wall(start):
    return time.strftime("%Y-%m-%d_%H-%M-%S", time.localtime(start))


def offset(seconds):
    ms = round(seconds * 1000)
    return (
        f"{ms // 3600000:02}:{ms // 60000 % 60:02}:{ms // 1000 % 60:02}.{ms % 1000:03}"
    )


def signature(tracks):
    # Compare actual decoder configuration including SPS/PPS, not just resolution.
    return tuple(
        (
            t.type,
            t.time_base,
            c.name,
            c.extradata,
            (c.width, c.height, t.sample_aspect_ratio)
            if t.type == "video"
            else (c.sample_rate, c.layout.name),
        )
        for t in tracks
        for c in [t.codec_context]
    )


class Join:
    def __init__(self, output, tracks):
        self.streams = [output.add_stream_from_template(t) for t in tracks]
        self.output = output
        self.last = [None] * len(tracks)
        self.duration = Fraction()

    def append(self, src, tracks, check):
        video = tracks[0]
        start = self.duration
        delta = start - (video.start_time or 0) * video.time_base
        indices = {t.index: i for i, t in enumerate(tracks)}
        first = True
        for packet in src.demux(*tracks):
            if not packet.size:
                continue
            if packet.is_corrupt or packet.pts is None or packet.dts is None:
                raise Failed(
                    "Damaged packet or missing timestamps. Save separate clips instead."
                )
            i = indices[packet.stream.index]
            unit = packet.time_base
            if i == 0:
                check()
                if first and not packet.is_keyframe:
                    raise Failed(
                        "Missing initial keyframe. Save separate clips instead."
                    )
                first = False
                length = (
                    packet.duration * unit
                    if packet.duration
                    else 1 / (video.average_rate or 25)
                )
                self.duration = max(self.duration, packet.pts * unit + delta + length)
            elif start and packet.pts + packet.duration <= (tracks[i].start_time or 0):
                # Do not insert hidden AAC pre-roll between segments.
                continue
            shift = round(delta / unit)
            previous = self.last[i]
            if previous is not None:
                # Preserve PTS-DTS offsets, including reordered H.264 frames.
                shift = max(shift, previous + 1 - packet.dts)
            packet.dts += shift
            packet.pts += shift
            self.last[i] = packet.dts
            packet.stream = self.streams[i]
            self.output.mux(packet)
        if first or self.duration <= start:
            raise Failed("No usable video in one of the recordings.")
        return start


class Pipe:
    """Non-seekable output for native browser downloads."""

    def __init__(self, job):
        self.job = job

    def write(self, block):
        for pos in range(0, len(block), BLOCK):
            self.job.put(bytes(block[pos : pos + BLOCK]))
        return len(block)

    def flush(self):
        pass


class Export:
    def __init__(self, engine, security, request, items, mode, index, root, approval):
        self.engine, self.s, self.access = engine, engine.s, security
        self.request = request
        self.items, self.mode, self.index = items, mode, index
        self.root, self.approval = root, approval
        self.remote = root is None or approval is not None
        self.batch = destination(root) if root else None
        self.archive = None
        self.single = root is None and len(items) == 1 and not index
        self.out = queue.Queue(maxsize=4)
        self.cancel = threading.Event()
        self.finished = threading.Event()
        self.single_ready = threading.Event()
        self.single_size = 0
        self.next_read = 0
        self.checked = 0
        self.count = self.processed = self.files = 0
        self.names = set()
        self.lines = [
            "TapoSync recording index · recorder local time",
            "Output\tOffset\tOriginal start\tCamera\tSource clip\tInterval from previous clip",
        ]
        self.issues = []

    def authorized(self):
        return (
            not self.engine.shutdown.is_set()
            and not self.cancel.is_set()
            and (not self.remote or self.access.tailnet.accepts(self.request))
        )

    def check(self, force=False):
        if not self.authorized():
            raise Stopped()
        now = time.monotonic()
        if force or now - self.checked >= 0.5:
            if not self.access.authenticate(self.request):
                raise Stopped()
            if self.approval and self.s.get("export-approved") != self.approval:
                raise Stopped()
            self.checked = now

    def put(self, block):
        while True:
            self.check()
            try:
                self.out.put(block, timeout=0.2)
                return
            except queue.Full:
                continue

    def report(self, **details):
        if self.batch:
            self.put((json.dumps(details) + "\n").encode())

    def reserve(self, path, size):
        reserve = (
            self.s.settings.reserve * GB
            if path.anchor.lower() == Path(self.s.settings.archive).anchor.lower()
            else 0
        )
        if shutil.disk_usage(path).free < size + reserve + 4 * MB:
            raise Failed("Insufficient space after the recorder's storage reserve.")

    @contextmanager
    def source(self, row):
        # Read plain local video directly. Only one downloaded or decrypted
        # clip at a time, with temporary disk spill for unusually large inputs.
        self.check(True)
        size = row["size"]
        if self.batch:
            self.reserve(self.batch, size)
        required = 3 * size if row["path"].endswith(".enc") else min(size, 32 * MB)
        if (
            win32api.GlobalMemoryStatusEx()["AvailPhys"] < 512 * MB + required
            or self.s.pool.battery
        ):
            raise Failed(
                "Low memory or critical battery. Retry when resources recover."
            )
        if row["local"] and not row["path"].endswith(".enc"):
            try:
                f = self.s.file(row["path"]).open("rb")
            except (OSError, ValueError):
                f = None
            if f:
                with f:
                    if os.fstat(f.fileno()).st_size == size:
                        yield f
                        return
        if size > 32 * MB:
            self.reserve(Path(tempfile.gettempdir()), size)
        with tempfile.SpooledTemporaryFile(max_size=32 * MB) as tmp:
            copy_clip(self.engine, row, tmp, self.check)
            tmp.seek(0)
            yield tmp

    @contextmanager
    def target(self, name, merged=False):
        self.check(True)
        if self.archive is not None:
            with self.archive.open(name, "w", force_zip64=True) as output:
                yield output
            return
        if self.single:
            yield Pipe(self)
            return
        if self.approval and identity(local_folder(str(self.root))) != self.approval:
            raise Stopped()
        dest = self.batch / name
        local_folder(str(self.batch))
        dest.parent.mkdir(exist_ok=True)
        local_folder(str(dest.parent))
        fd, tmp = tempfile.mkstemp(dir=dest.parent, suffix=".partial")
        try:
            with os.fdopen(fd, "wb") as output:
                yield output
                output.flush()
                os.fsync(output.fileno())
            if merged:
                with av.open(
                    tmp, format="mov", options={"protocol_whitelist": "file"}
                ) as verify:
                    if not verify.streams.video or not verify.duration:
                        raise Failed("Could not verify merged video.")
            self.check(True)
            Path(tmp).rename(dest)
        finally:
            Path(tmp).unlink(missing_ok=True)

    def result(self, row, error=""):
        if error:
            self.issues.append(f"{row['cam']} · {wall(row['start'])} · {error}")
        else:
            self.count += 1
        self.report(id=row["id"], cam=row["cam"], start=row["start"], error=error)

    def inputs(self, group):
        for pos, (cam, i, t) in enumerate(group):
            self.check(True)
            # Pace successive clips without delaying the last file or taking
            # capture locks. Cloud and disk wait time count toward this limit.
            while time.monotonic() < self.next_read:
                self.check()
                self.cancel.wait(min(0.2, self.next_read - time.monotonic()))
            rows = self.s.rows(
                "SELECT * FROM clips WHERE id=? AND cam=? AND start=?", (i, cam, t)
            )
            if not rows:
                self.result(
                    {"id": i, "cam": cam, "start": t}, "Recording no longer available."
                )
                continue
            row = rows[0]
            row["pos"] = pos
            self.next_read = time.monotonic() + row["size"] / (12 * MB)
            try:
                with self.source(row) as file:
                    if self.mode == "separate" or self.single:
                        yield row, file, None
                    else:
                        with av.open(
                            file,
                            mode="r",
                            format="mov",
                            options={"protocol_whitelist": "pipe"},
                        ) as src:
                            if not src.streams.video:
                                raise ValueError()
                            tracks = [src.streams.video[0], *src.streams.audio]
                            yield row, src, tracks
            except (HTTPException, OSError, ValueError, av.FFmpegError):
                self.result(row, "Recording unavailable, damaged or incomplete.")
            self.processed += 1
            if self.mode != "separate":
                self.report(processed=self.processed)

    def entry(self, name, row, at, previous, reason=""):
        if not self.index:
            return
        if previous:
            gap = row["start"] - previous["start"] - previous["seconds"]
            reason += f" {gap:+.3f}s"
        self.lines.append(
            "\t".join(
                [
                    name,
                    offset(at),
                    time.strftime("%Y-%m-%d %H:%M:%S %z", time.localtime(row["start"])),
                    row["cam"],
                    Path(row["path"]).name.removesuffix(".enc"),
                    reason.strip(),
                ]
            )
        )

    def camera(self, folder, group):
        previous = None
        with closing(self.inputs(group)) as inputs:
            item = next(inputs, None)
            reason = "First clip"
            while item:
                row, src, tracks = item
                name = f"{folder}/{wall(row['start'])}.mp4"
                if name in self.names:
                    name = f"{name[:-4]}-{row['id']}.mp4"
                self.names.add(name)
                if not tracks:
                    if self.single:
                        self.single_size = src.seek(0, os.SEEK_END)
                        src.seek(0)
                        self.single_ready.set()
                    with self.target(name) as output:
                        while block := src.read(BLOCK):
                            self.check()
                            output.write(block)
                    self.entry(name, row, 0, previous, "Separate")
                    previous = row
                    self.result(row)
                    self.files += 1
                    item = next(inputs, None)
                    continue
                group_signature = signature(tracks)
                completed = []
                flags = (
                    {
                        "movflags": "frag_keyframe+delay_moov+default_base_moof+skip_trailer",
                        "frag_duration": "2000000",
                    }
                    if self.archive
                    else {}
                )
                with (
                    self.target(name, merged=True) as output,
                    av.open(output, "w", format="mp4", options=flags) as movie,
                ):
                    join = Join(movie, tracks)
                    while item:
                        row, src, tracks = item
                        if signature(tracks) != group_signature:
                            reason = "Track format changed"
                            break
                        if (
                            completed
                            and self.mode == "sequences"
                            and (
                                row["pos"] != previous["pos"] + 1
                                or abs(
                                    row["start"]
                                    - previous["start"]
                                    - previous["seconds"]
                                )
                                > GAP
                            )
                        ):
                            reason = "New sequence"
                            break
                        at = join.append(src, tracks, self.check)
                        self.entry(name, row, at, previous, reason)
                        reason = ""
                        completed.append(row)
                        previous = row
                        item = next(inputs, None)
                self.files += 1
                for row in completed:
                    self.result(row)

    def export(self):
        cameras = self.s.cameras()
        for cam, group in groupby(self.items, key=lambda x: x[0]):
            label = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", cameras[cam].name).strip(" .")
            folder = f"{list(cameras).index(cam) + 1:02} - {label or 'Camera'}"
            self.camera(folder, group)
        if self.single and not self.count:
            raise Failed("Recording unavailable.")
        if self.index and self.count:
            with self.target("Timestamps.txt") as file:
                file.write(
                    ("\r\n".join(self.lines + self.issues) + "\r\n").encode("utf-8-sig")
                )
        if self.archive and self.issues:
            self.archive.writestr(
                "Unavailable.txt", "\r\n".join(self.issues).encode("utf-8-sig")
            )

    def run(self, busy):
        try:
            with suppress(win32api.error):
                win32process.SetThreadPriority(
                    win32api.GetCurrentThread(),
                    win32process.THREAD_PRIORITY_BELOW_NORMAL,
                )
            if self.batch:
                self.report(folder=self.batch.name if self.remote else str(self.batch))
                self.export()
                if self.count and not self.remote:
                    with self.access.lock:
                        if self.s.get("export-folder") != str(self.root):
                            self.s.set("export-approved", "")
                            self.s.set("export-folder", str(self.root))
                self.report(done=True, files=self.files)
            elif self.single:
                self.export()
            else:
                with zipfile.ZipFile(
                    Pipe(self), "w", compression=zipfile.ZIP_STORED, allowZip64=True
                ) as archive:
                    self.archive = archive
                    try:
                        self.export()
                    except Stopped:
                        raise
                    except Exception as exc:  # noqa: BLE001 - signal incomplete archives
                        self.check(True)
                        archive.writestr(
                            "INCOMPLETE.txt",
                            "Export interrupted. Discard any incomplete videos. "
                            + (
                                str(exc)
                                if isinstance(exc, Failed)
                                else "Try saving separate clips."
                            ),
                        )
        except Stopped:
            self.cancel.set()
        except Exception as exc:  # noqa: BLE001 - never expose file paths or provider errors
            with suppress(Stopped):
                self.report(
                    failed=str(exc)
                    if isinstance(exc, Failed)
                    else "Export failed. Check storage and try saving separate clips."
                )
        finally:
            busy.release()
            self.finished.set()
            self.single_ready.set()

    def response(self, busy):
        async def stream():
            try:
                while self.authorized():
                    try:
                        data = await run_in_threadpool(self.out.get, True, 0.2)
                    except queue.Empty:
                        if self.finished.is_set() and self.out.empty():
                            break
                        continue
                    if self.authorized():
                        yield data
            finally:
                self.cancel.set()

        headers = {}
        media = "application/x-ndjson"
        if not self.batch:
            media = "video/mp4" if self.single else "application/zip"
            filename = (
                wall(self.items[0][2]) + ".mp4"
                if self.single
                else "TapoSync-" + wall(time.time()) + ".zip"
            )
            headers["Content-Disposition"] = f'attachment; filename="{filename}"'
        response = StreamingResponse(stream(), media_type=media, headers=headers)
        threading.Thread(
            target=self.run, args=(busy,), name="recording-export", daemon=True
        ).start()
        if self.single:
            # Only send attachment headers once a complete source is available.
            # Content-Length lets Chrome detect interrupted MP4 transfers.
            self.single_ready.wait()
            if not self.authorized():
                return Response(status_code=403)
            if not self.single_size:
                return Response(status_code=409)
            response.headers["Content-Length"] = str(self.single_size)
        return response
