"""Authenticated clip reads for continuous playback and recorder-side copies."""

import io
import json
import os
import re
import shutil
import stat
import string
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import av
import httpx
import win32file
from fastapi import HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field, PositiveInt
from starlette.concurrency import run_in_threadpool

from . import vault
from .security import machine_only
from .store import GB, key_for

# A slow preview or cloud copy must not occupy a capture encryption slot.
playback_budget = threading.BoundedSemaphore(2)


def backups(engine, row):
    s = engine.s
    copies = s.rows(
        """SELECT * FROM copies WHERE clip=? AND state='ok'
        ORDER BY provider=? DESC,provider""",
        (row["id"], s.settings.destination(row["cam"])),
    )
    for copy in copies:
        worker = engine.clouds.get(copy["provider"])
        if worker and copy["size"] == row["size"]:
            yield worker, {**row, **copy}


def copy_clip(engine, row, output):
    """Prefer local, then pending RAM, then a verified provider. Never combine partial reads."""
    s = engine.s
    encrypted = row["path"].endswith(".enc")
    expected = row["size"]

    def write(blocks):
        output.seek(0)
        output.truncate()
        if encrypted:
            data = b"".join(blocks)
            if len(data) != expected:
                raise ValueError("Incomplete clip")
            output.write(vault.decrypt(s, data))
        else:
            for chunk in blocks:
                output.write(chunk)
            if output.tell() != expected:
                raise ValueError("Incomplete clip")

    if row["local"]:
        try:
            with s.file(row["path"]).open("rb") as source:
                write(iter(lambda: source.read(256 * 1024), b""))
                return
        except (OSError, ValueError, vault.InvalidTag):
            pass
    with s.guard:
        held = s.pool.held.get(row["path"])
    if held:
        try:
            write([held[1]])
            return
        except (ValueError, vault.InvalidTag):
            pass
    for worker, item in backups(engine, row):
        try:
            with worker.playback(item) as chunks:
                write(chunks)
                return
        except (
            OSError,
            ValueError,
            vault.InvalidTag,
            httpx.HTTPError,
            subprocess.SubprocessError,
        ):
            continue
    raise HTTPException(
        409,
        "Clip unavailable, incomplete or changed. Check the drive and cloud connection.",
    )


def read_clip(engine, row):
    data = io.BytesIO()
    copy_clip(engine, row, data)
    data.seek(0)
    return data


def fragment(data):
    """Repackage H.264/AAC as appendable MP4 without decoding or changing the archive."""
    result = io.BytesIO()
    try:
        with av.open(data, format="mov", options={"protocol_whitelist": "pipe"}) as src:
            tracks = [src.streams.video[0]]
            if tracks[0].codec_context.name != "h264":
                raise ValueError()
            codecs = "avc1.42E01E"
            if src.streams.audio:
                tracks.append(src.streams.audio[0])
                if tracks[1].codec_context.name != "aac":
                    raise ValueError()
                codecs += ", mp4a.40.2"
            with av.open(
                result,
                "w",
                format="mp4",
                options={
                    "movflags": "frag_keyframe+delay_moov+default_base_moof+skip_trailer",
                },
            ) as dst:
                streams = {t.index: dst.add_stream_from_template(t) for t in tracks}
                for packet in src.demux(*tracks):
                    if packet.dts is not None:
                        packet.stream = streams[packet.stream.index]
                        dst.mux(packet)
        return Response(
            result.getvalue(), media_type="video/mp4", headers={"X-Codecs": codecs}
        )
    except (av.FFmpegError, ValueError, IndexError, OverflowError):
        raise HTTPException(
            422, "Use the standard player for this recording."
        ) from None


class Selection(BaseModel):
    folder: str = Field(min_length=3, max_length=500)
    # Camera and original start protect a stale selection from SQLite ID reuse.
    cameras: dict[str, list[tuple[PositiveInt, PositiveInt]]]


def local_folder(value):
    """Reject network paths, device names and redirects before filesystem access."""
    path = Path(value)
    if (
        not re.fullmatch(r"[a-zA-Z]:\\", path.anchor)
        or any(
            part in ("..", ".")
            or part.endswith((" ", "."))
            or re.search(r'[<>:"|?*\x00-\x1f]', part)
            or Path(part).is_reserved()
            for part in path.parts[1:]
        )
        or win32file.GetDriveType(path.anchor)
        not in (win32file.DRIVE_FIXED, win32file.DRIVE_REMOVABLE)
    ):
        raise ValueError()
    for part in [*reversed(path.parents), path]:
        if part.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError()
    if not path.is_dir():
        raise ValueError()
    return path.resolve(strict=True)


def destination(s, folder):
    root = local_folder(folder)
    excluded = [s.home, Path(s.settings.archive)]
    excluded.extend(
        Path(c.folder)
        for c in s.cameras().values()
        if c.source == "folder" and c.folder
    )
    if any(root.is_relative_to(p.resolve()) for p in excluded):
        raise HTTPException(
            400,
            "Choose a folder outside TapoSync data, recordings and watched folders.",
        )
    return Path(
        tempfile.mkdtemp(prefix=time.strftime("TapoSync %Y-%m-%d_%H-%M-%S "), dir=root)
    )


def save_one(engine, dest, cam, clip, start):
    s = engine.s
    rows = s.rows(
        "SELECT * FROM clips WHERE id=? AND cam=? AND start=?", (clip, cam, start)
    )
    if not rows:
        return "Recording no longer available."
    row = rows[0]
    try:
        dest.mkdir(exist_ok=True)
        local_folder(str(dest))
        reserve = (
            s.settings.reserve * GB
            if dest.anchor.lower() == Path(s.settings.archive).anchor.lower()
            else 0
        )
        if shutil.disk_usage(dest).free < row["size"] + reserve:
            return "Insufficient free space after the storage reserve."
        final = dest / (Path(key_for(cam, start)).name + ".mp4")
        # Windows rename refuses an existing destination, including a repeated
        # wall time during daylight saving. Never replace a completed copy.
        if final.exists():
            final = final.with_stem(f"{final.stem}-{clip}")
        fd, tmp = tempfile.mkstemp(dir=dest, suffix=".partial")
        partial = Path(tmp)
        try:
            with os.fdopen(fd, "wb") as out:
                copy_clip(engine, row, out)
                out.flush()
                os.fsync(out.fileno())
            partial.rename(final)
        finally:
            partial.unlink(missing_ok=True)
    except HTTPException as exc:
        return exc.detail
    except (ValueError, OSError):
        return "Cannot write to this folder. Check permissions and space."
    return ""


def install(app, engine, security):
    s = engine.s
    busy = threading.Lock()

    @app.get("/api/recording-folders")
    def folders(request: Request, path: str = ""):
        machine_only(request)
        if not path:
            return {
                "path": "",
                "parent": "",
                "folders": [
                    d + ":\\"
                    for d in string.ascii_uppercase
                    if win32file.GetDriveType(d + ":\\")
                    in (win32file.DRIVE_FIXED, win32file.DRIVE_REMOVABLE)
                ],
            }
        try:
            root = local_folder(path)
            with os.scandir(root) as entries:
                names = [
                    str(root / e.name)
                    for e in entries
                    if e.is_dir(follow_symlinks=False)
                    and not e.stat(follow_symlinks=False).st_file_attributes
                    & (
                        stat.FILE_ATTRIBUTE_REPARSE_POINT
                        | stat.FILE_ATTRIBUTE_HIDDEN
                        | stat.FILE_ATTRIBUTE_SYSTEM
                    )
                ]
            return {
                "path": str(root),
                "parent": str(root.parent) if root.parent != root else "",
                "folders": sorted(names, key=str.casefold),
            }
        except (OSError, ValueError):
            raise HTTPException(
                400, "Choose an accessible local folder on the recorder."
            ) from None

    @app.post("/api/save-recordings")
    def save_recordings(request: Request, data: Selection):
        machine_only(request)
        cameras = s.cameras()
        items = [(cam, i, t) for cam, group in data.cameras.items() for i, t in group]
        if (
            not 1 <= len(items) <= 1000
            or len(set(items)) != len(items)
            or any(
                cam not in cameras or i >= 2**63 or t >= 2**63 for cam, i, t in items
            )
        ):
            raise HTTPException(400, "Choose up to 1,000 distinct recordings.")
        if not busy.acquire(False):
            raise HTTPException(409, "Another recording import is running.")
        try:
            batch = destination(s, data.folder)
            security.audit(request, "Save recordings", str(len(items)))
        except (OSError, ValueError):
            busy.release()
            raise HTTPException(
                400, "Choose an existing, writable folder on a local drive."
            ) from None
        except BaseException:
            busy.release()
            raise

        def line(**values):
            return json.dumps(values) + "\n"

        async def progress():
            try:
                yield line(folder=str(batch))
                for cam, i, t in items:
                    if engine.shutdown.is_set() or not await run_in_threadpool(
                        security.authenticate, request
                    ):
                        yield line(stopped=True)
                        return
                    name = re.sub(
                        r'[<>:"/\\|?*\x00-\x1f]', "_", cameras[cam].name
                    ).strip(" .")
                    sub = (
                        batch
                        / f"{list(cameras).index(cam) + 1:02} - {name or 'Camera'}"
                    )
                    error = await run_in_threadpool(save_one, engine, sub, cam, i, t)
                    yield line(id=i, cam=cam, start=t, error=error)
                yield line(done=True)
            finally:
                busy.release()

        return StreamingResponse(progress(), media_type="application/x-ndjson")
