"""Authenticated clip reads for continuous playback and recorder-side copies."""

import io
import json
import os
import re
import secrets
import stat
import string
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Literal

import av
import httpx
import win32file
from fastapi import HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field, PositiveInt

from . import vault
from .security import local, machine_only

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


def copy_clip(engine, row, output, check=None):
    """Prefer local, then pending RAM, then a verified provider. Never combine partial reads."""
    s = engine.s
    encrypted = row["path"].endswith(".enc")
    expected = row["size"]

    def write(blocks):
        def checked():
            for chunk in blocks:
                if check:
                    check()
                yield chunk

        output.seek(0)
        output.truncate()
        if encrypted:
            data = b"".join(checked())
            if len(data) != expected:
                raise ValueError("Incomplete clip")
            output.write(vault.decrypt(s, data))
        else:
            for chunk in checked():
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
            avcc = tracks[0].codec_context.extradata
            if not avcc or len(avcc) < 4 or avcc[0] != 1:
                raise ValueError()
            codecs = "avc1." + avcc[1:4].hex().upper()
            if src.streams.audio:
                tracks.append(src.streams.audio[0])
                if tracks[1].codec_context.name != "aac":
                    raise ValueError()
                config = tracks[1].codec_context.extradata
                if not config or config[0] >> 3 != 2:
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
                # Start each playback fragment at zero. Align small AAC priming
                # offsets, but preserve intentional A/V delays and B-frame order.
                origin = None
                offsets = {}
                for packet in src.demux(*tracks):
                    if packet.dts is None or packet.pts is None:
                        continue
                    index = packet.stream.index
                    if index not in offsets:
                        first = packet.pts * packet.time_base
                        if origin is None:
                            origin = first
                        offsets[index] = (
                            packet.pts
                            if abs(first - origin) <= 0.1
                            else round(origin / packet.time_base)
                        )
                    packet.pts -= offsets[index]
                    packet.dts -= offsets[index]
                    packet.stream = streams[index]
                    dst.mux(packet)
        return Response(
            result.getvalue(), media_type="video/mp4", headers={"X-Codecs": codecs}
        )
    except (av.FFmpegError, ValueError, IndexError, OverflowError):
        raise HTTPException(
            422, "Use the standard player for this recording."
        ) from None


class Batch(BaseModel):
    mode: Literal["separate", "merge", "sequences"] = "separate"
    index: bool = Field(default=False, strict=True)
    # Camera and original start protect a stale selection from SQLite ID reuse.
    cameras: dict[str, list[tuple[PositiveInt, PositiveInt]]]


class Selection(Batch):
    folder: str = Field(min_length=3, max_length=500)


class TailSelection(Batch, extra="forbid"):
    target: Literal["browser", "approved"]
    confirmPassword: str = Field(repr=False, exclude=True)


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


def export_root(s, folder):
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
    return root


def destination(root):
    return Path(
        tempfile.mkdtemp(prefix=time.strftime("TapoSync %Y-%m-%d_%H-%M-%S "), dir=root)
    )


def options(s, security, request):
    remote = security.tailnet.accepts(request)
    return {
        "last": s.get("export-folder", "") if local(request) else "",
        "tailnet": remote,
        "approved": bool(remote and s.get("export-approved")),
    }


def identity(root):
    info = root.stat()
    return json.dumps([str(root), info.st_dev, info.st_ino])


def approve_folder(security, data):
    s = security.s
    if not data["enabled"]:
        s.set("export-approved", "")
        return
    saved = s.get("export-folder")
    if not security.tailnet.enabled or not saved or data.get("folder") != saved:
        raise HTTPException(409, "Refresh Security and confirm the last folder again.")
    try:
        s.set("export-approved", identity(export_root(s, saved)))
    except (OSError, ValueError):
        raise HTTPException(
            400, "Folder unavailable. Save a local export first."
        ) from None


def approved_root(s):
    value = s.get("export-approved", "")
    if value:
        try:
            root = export_root(s, s.get("export-folder", ""))
            if identity(root) == value:
                return root, value
        except (OSError, ValueError, HTTPException):
            pass
    raise HTTPException(403, "Have the recorder owner approve a folder in Security.")


def validate(s, data):
    cameras = s.cameras()
    items = [(cam, i, t) for cam, group in data.cameras.items() for i, t in group]
    if (
        not 1 <= len(items) <= 1000
        or len({i for _, i, _ in items}) != len(items)
        or any(cam not in cameras or i >= 2**63 or t >= 2**63 for cam, i, t in items)
    ):
        raise HTTPException(400, "Choose up to 1,000 distinct recordings.")
    return sorted(items, key=lambda item: (item[0], item[2], item[1]))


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

    def begin(request, data, root=None, approval=None):
        from .exports import Export

        items = validate(s, data)
        if not busy.acquire(False):
            raise HTTPException(409, "Another export is running. Try again shortly.")
        try:
            job = Export(
                engine, security, request, items, data.mode, data.index, root, approval
            )
            security.audit(
                request,
                "Download batch" if root is None else "Save recordings",
                f"{len(items)} clips · {data.mode}",
            )
            return job.response(busy)
        except (OSError, ValueError):
            busy.release()
            raise HTTPException(
                400, "Choose an existing, writable folder on a local drive."
            ) from None
        except BaseException:
            busy.release()
            raise

    @app.post("/api/save-recordings")
    def save_recordings(request: Request, data: Selection):
        machine_only(request)
        try:
            root = export_root(s, data.folder)
        except (OSError, ValueError):
            raise HTTPException(
                400, "Choose an existing, writable folder on a local drive."
            ) from None
        return begin(request, data, root)

    @app.post("/api/tailnet-export")
    def prepare(request: Request, data: TailSelection):
        if not security.tailnet.accepts(request):
            raise HTTPException(403, "Use an approved Tailscale browser.")
        security.confirm(request, {"confirmPassword": data.confirmPassword})
        if data.target == "approved":
            return begin(request, data, *approved_root(s))
        validate(s, data)
        # Chrome handles the attachment as a normal download without creating
        # a large in-memory Blob. Only the requesting session may redeem it.
        with security.lock:
            if not security.tailnet.accepts(request) or not security.authenticate(
                request
            ):
                raise HTTPException(403, "Tailscale access ended.")
            ticket = secrets.token_urlsafe(32)
            security.sessions[request.state.sid]["export"] = (
                ticket,
                time.monotonic() + 60,
                Batch(**data.model_dump()),
            )
        return {"url": "/api/recording-download/" + ticket}

    @app.get("/api/recording-download/{ticket}")
    def download(request: Request, ticket: str):
        with security.lock:
            if not security.tailnet.accepts(request) or not security.authenticate(
                request
            ):
                raise HTTPException(403, "Use an approved Tailscale browser.")
            session = security.sessions[request.state.sid]
            pending = session.get("export")
            if (
                not pending
                or not secrets.compare_digest(ticket.encode(), pending[0].encode())
                or time.monotonic() >= pending[1]
            ):
                raise HTTPException(404, "Download expired. Start a new download.")
            session.pop("export")
        return begin(request, pending[2])
