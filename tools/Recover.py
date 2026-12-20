"""Offline recovery of a downloaded TapoSync recording. Requires cryptography."""

import argparse
import base64
from getpass import getpass
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id


def restore(kit, password, media):
    backup = b"TapoSync-Key-1"
    prefix = b"TapoSync-Media-1"
    raw = base64.b64decode(kit.strip(), validate=True)
    if not raw.startswith(backup) or not media.startswith(prefix):
        raise ValueError("Wrong format")
    raw = raw[len(backup) :]
    wrapping = Argon2id(
        salt=raw[:16], length=32, iterations=3, lanes=2, memory_cost=65536
    ).derive(password.encode())
    key = AESGCM(wrapping).decrypt(raw[16:28], raw[28:], backup)
    body = media[len(prefix) :]
    return AESGCM(key).decrypt(body[:12], body[12:], prefix)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kit", type=Path)
    parser.add_argument("recording", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    try:
        data = restore(
            args.kit.read_text(),
            getpass("Master password at the time of export: "),
            args.recording.read_bytes(),
        )
    except (InvalidTag, ValueError):
        raise SystemExit(
            "Could not authenticate the recovery kit and recording."
        ) from None
    with args.destination.open("xb") as out:
        out.write(data)
