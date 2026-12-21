"""Authenticated storage for finalized footage. No password needed during capture."""

import base64
import os
import re
import threading

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id
from fastapi import HTTPException, Response

from .store import protect, reveal

ARCHIVE = b"TapoSync-Media-1"
BACKUP = b"TapoSync-Key-1"
budget = threading.Semaphore(2)


def media_key(store, create=False):
    with store.mutex:
        value = store.get("archive_key")
        if not value and create:
            value = protect(AESGCM.generate_key(bit_length=256))
            store.set("archive_key", value)
        if not value:
            raise ValueError("Archive key unavailable")
        return reveal(value)


def recovery_kit(store, password):
    salt, nonce = os.urandom(16), os.urandom(12)
    wrapping = Argon2id(
        salt=salt, length=32, iterations=3, lanes=2, memory_cost=65536
    ).derive(password.encode())
    sealed = AESGCM(wrapping).encrypt(nonce, media_key(store), BACKUP)
    return base64.b64encode(BACKUP + salt + nonce + sealed).decode()


def thumbnail(path):
    if path.suffix == ".enc":
        return path.with_suffix("").with_suffix(".jpg.enc")
    return path.with_suffix(".jpg")


def seal(store, source, target):
    nonce = os.urandom(12)
    temp = target.with_suffix(".sealing")
    with budget:
        encoded = AESGCM(media_key(store)).encrypt(nonce, source.read_bytes(), ARCHIVE)
        with temp.open("wb") as f:
            f.write(ARCHIVE + nonce)
            f.write(encoded)
            f.flush()
            os.fsync(f.fileno())
        temp.replace(target)


def open_media(store, path):
    return decrypt(store, path.read_bytes())


def encrypt(store, data):
    nonce = os.urandom(12)
    return ARCHIVE + nonce + AESGCM(media_key(store)).encrypt(nonce, data, ARCHIVE)


def decrypt(store, raw):
    if not raw.startswith(ARCHIVE):
        raise InvalidTag()
    n = len(ARCHIVE)
    return AESGCM(media_key(store)).decrypt(raw[n : n + 12], raw[n + 12 :], ARCHIVE)


def serve(store, file, request, video, attachment):
    # Authenticate the whole clip before returning any requested byte range.
    with budget:
        try:
            data = open_media(store, file)
        except InvalidTag:
            raise HTTPException(409, "Recording failed its integrity check.")
        return serve_bytes(data, file.stem, request, video, attachment)


def serve_bytes(data, filename, request, video, attachment):
    total = len(data)
    region = byte_range(total, filename, request, attachment)
    if isinstance(region, Response):
        return region
    start, end, status, headers = region
    if status == 206:
        data = data[start : end + 1]
    return Response(
        data,
        status_code=status,
        headers=headers,
        media_type="video/mp4" if video else "image/jpeg",
    )


def byte_range(total, filename, request, attachment):
    start, end = 0, total - 1
    headers = {"Accept-Ranges": "bytes"}
    if attachment:
        headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    status = 200
    rng = request.headers.get("range")
    if rng:
        match = re.fullmatch(r"bytes=([0-9]{0,18})-([0-9]{0,18})", rng)
        if not match or not any(match.groups()):
            return Response(
                status_code=416, headers={"Content-Range": f"bytes */{total}"}
            )
        a, b = match.groups()
        start = int(a) if a else max(0, total - int(b))
        end = min(total - 1, int(b)) if a and b else total - 1
        if start > end:
            return Response(
                status_code=416, headers={"Content-Range": f"bytes */{total}"}
            )
        headers["Content-Range"] = f"bytes {start}-{end}/{total}"
        status = 206
    return start, end, status, headers
