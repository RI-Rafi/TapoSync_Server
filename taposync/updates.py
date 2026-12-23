"""Local-only updates from the exact public main revision the owner reviewed."""

import json
import os
import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path

from fastapi import HTTPException, Request

from .media import BASE
from .security import machine_only

REPO = "https://github.com/RI-Rafi/TapoSync_Server.git"
SHA = re.compile("[a-f0-9]{40}")


def build_info():
    if getattr(sys, "frozen", False):
        return json.loads((BASE / "update.json").read_text(encoding="utf-8-sig"))
    return {"root": str(BASE), "git": shutil.which("git.exe")}


def check():
    info = build_info()
    git = Path(info.get("git") or shutil.which("git.exe") or "")
    if not git.is_absolute() or git.name.lower() != "git.exe" or not git.is_file():
        raise ValueError("Missing Git")

    def run(*args, cwd=BASE):
        return (
            subprocess.run(
                [str(git), *args],
                cwd=cwd,
                timeout=20,
                check=True,
                capture_output=True,
                creationflags=subprocess.CREATE_NO_WINDOW,
                env={
                    **os.environ,
                    "GIT_TERMINAL_PROMPT": "0",
                    "GCM_INTERACTIVE": "never",
                },
            )
            .stdout.decode()
            .strip()
        )

    current = info.get("commit") or run("rev-parse", "HEAD")
    latest = run("ls-remote", "--exit-code", REPO, "refs/heads/main").split()[0]
    if not SHA.fullmatch(latest) or not SHA.fullmatch(current):
        raise ValueError("Invalid revision")
    result = {
        "current": current,
        "latest": latest,
        "available": current != latest,
        "automatic": False,
    }
    if not result["available"] or not info.get("root"):
        return result
    root = Path(info["root"])
    if not root.is_absolute() or not (root / ".git").is_dir():
        return result
    try:
        head = run("rev-parse", "HEAD", cwd=root)
        if (
            head == current
            and latest
            in run("rev-list", "--max-count=256", "HEAD", cwd=root).splitlines()
        ):
            result.update(available=False, ahead=True)
        elif (
            head in (current, latest)
            and (BASE / "Update.ps1").is_file()
            and run("branch", "--show-current", cwd=root) == "main"
            and run("remote", "get-url", "origin", cwd=root) == REPO
            and not run("status", "--porcelain", "--untracked-files=no", cwd=root)
        ):
            result["automatic"] = True
    except (OSError, subprocess.SubprocessError):
        pass
    return result


def install(app, security):
    lock = threading.Lock()
    process = None

    def checked():
        try:
            return check()
        except (OSError, subprocess.SubprocessError, ValueError, IndexError, TypeError):
            raise HTTPException(
                503,
                "Cannot check GitHub. Check Git, the internet connection and installation, or use the update BAT.",
            ) from None

    @app.get("/api/updates")
    def status(request: Request):
        nonlocal process
        machine_only(request)
        with lock:
            if process is not None:
                if process.poll() is None:
                    return {"running": True}
                failed = process.returncode
                process = None
                if failed:
                    raise HTTPException(
                        503,
                        "The update failed. Check again or use the update BAT for details.",
                    )
        return checked()

    @app.post("/api/updates")
    def update(request: Request, data: dict):
        nonlocal process
        machine_only(request)
        security.confirm(request, data)
        with lock:
            if process is not None and process.poll() is None:
                raise HTTPException(409, "Update already running.")
            result = checked()
            if (
                not result["automatic"]
                or not result["available"]
                or data.get("revision") != result["latest"]
            ):
                raise HTTPException(
                    409, "Check for updates again or use the update BAT."
                )
            shell = (
                Path(os.environ["SystemRoot"])
                / "System32/WindowsPowerShell/v1.0/powershell.exe"
            )
            security.audit(request, "Update", result["latest"][:12])
            try:
                process = subprocess.Popen(
                    [
                        str(shell),
                        "-NoProfile",
                        "-NonInteractive",
                        "-ExecutionPolicy",
                        "RemoteSigned",
                        "-File",
                        str(BASE / "Update.ps1"),
                        "-Target",
                        result["latest"],
                    ],
                    cwd=BASE,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW
                    | subprocess.CREATE_NEW_PROCESS_GROUP,
                    env={
                        **os.environ,
                        "PYINSTALLER_RESET_ENVIRONMENT": "1",
                        "GIT_TERMINAL_PROMPT": "0",
                        "GCM_INTERACTIVE": "never",
                    },
                )
            except OSError:
                raise HTTPException(
                    503, "Unable to launch the updater. Use the update BAT."
                ) from None
        return {"running": True}
