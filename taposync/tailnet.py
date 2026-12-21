"""Opt-in HTTPS on the Windows Tailscale adapter. No VPN or firewall changes."""

import hashlib
import ipaddress
import json
import os
import re
import socket
import subprocess
import threading
from pathlib import Path

import psutil

PORT = 8443
NETWORK = ipaddress.IPv4Network("100.64.0.0/10")
SCOPE = "taposync.tailnet"


def tail_address(ip):
    try:
        return ipaddress.IPv4Address(ip) in NETWORK
    except ValueError:
        return False


def discover():
    # Never execute an arbitrary tailscale.exe from the working directory or PATH.
    cli = Path(os.environ["ProgramFiles"]) / "Tailscale" / "tailscale.exe"
    if not cli.is_file():
        return "", "Waiting for Tailscale. Install the Windows app on this recorder."
    ips = {
        a.address
        for name, addresses in psutil.net_if_addrs().items()
        if re.fullmatch(r"tailscale(?: \d+)?", name, re.IGNORECASE)
        for a in addresses
        if a.family == socket.AF_INET and tail_address(a.address)
    }
    if ips:
        result = subprocess.run(
            [str(cli), "status", "--json", "--peers=false"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        state = json.loads(result.stdout)
        if state.get("BackendState") == "Running" and state.get("TUN") is True:
            for ip in state.get("TailscaleIPs") or []:
                if ip in ips:
                    return ip, ""
    return (
        "",
        "Waiting for a connected Tailscale IPv4 adapter. Check sign-in on the recorder.",
    )


class Endpoint:
    """A per-listener marker, never derived from client-supplied headers."""

    def __init__(self, app, ip):
        self.app, self.ip = app, ip
        self.server = self.worker = None
        self.cert = b""

    async def __call__(self, scope, receive, send):
        scope[SCOPE] = self
        await self.app(scope, receive, send)

    def ready(self):
        return (
            self.worker.is_alive()
            and self.server.started
            and not self.server.should_exit
        )

    def run(self):
        try:
            self.server.run()
        except (OSError, SystemExit, ValueError):
            # Uvicorn raises SystemExit on a busy address. The supervisor
            # reports that failure separately from a successful bind.
            pass


class Tailnet:
    def __init__(self, access):
        self.access = access
        self.enabled = access.s.get("tailscale") == 1 and bool(access.s.get("owner"))
        self.wake = threading.Event()
        self.current = None
        self.message = "Checking Tailscale…" if self.enabled else "Off"

    def accepts(self, request):
        site = self.current
        return (
            self.enabled
            and site is not None
            and request.scope.get(SCOPE) is site
            and site.ready()
            and request.url.scheme == "https"
            and request.headers.getlist("host") == [f"{site.ip}:{PORT}"]
            and tail_address(request.client.host)
        )

    def status(self):
        with self.access.lock:
            site = self.current
            data = {
                "enabled": self.enabled,
                "status": self.message,
                "ip": "",
                "url": "",
                "fingerprint": "",
            }
            if site and site.ready():
                data.update(
                    ip=site.ip,
                    url=f"https://{site.ip}:{PORT}",
                    status="Listening",
                    fingerprint=hashlib.sha256(site.cert).hexdigest().upper(),
                )
            elif site and not site.worker.is_alive():
                data["status"] = (
                    f"Could not open HTTPS port {PORT}. Retrying automatically."
                )
            return data

    def disconnect(self):
        # Caller holds the security lock. Reject requests immediately, including
        # keep-alive connections from an earlier binding of this same IP.
        site, self.current = self.current, None
        if site:
            site.server.should_exit = True
        sessions = self.access.sessions
        for sid in list(sessions):
            if tail_address(sessions[sid]["ip"]):
                del sessions[sid]
        return site

    def configure(self, enabled):
        with self.access.lock:
            self.access.s.set("tailscale", int(enabled))
            self.enabled = enabled
            if not enabled:
                self.disconnect()
            self.message = "Checking Tailscale…" if enabled else "Off"
            self.wake.set()

    def check(self, app, factory):
        # Discovery must never hold up local sign-in, recording or uploads.
        if not self.enabled:
            return
        ip, message = discover()
        with self.access.lock:
            if not self.enabled:
                return
            site = self.current
            if site and site.ip == ip and site.worker.is_alive():
                return
            self.disconnect()
            if not ip:
                self.message = message
                return
            if not tail_address(ip):
                raise ValueError("Invalid Tailscale address")
            site = Endpoint(app, ip)
            site.server, site.cert = factory(site)
            site.worker = threading.Thread(target=site.run, daemon=True)
            site.worker.start()
            self.current = site
            self.message = "Starting HTTPS…"

    def run(self, app, factory, shutdown):
        try:
            while not shutdown.is_set():
                self.wake.clear()
                try:
                    self.check(app, factory)
                except Exception:  # noqa: BLE001 - fail closed without exposing CLI output
                    with self.access.lock:
                        self.disconnect()
                        if self.enabled:
                            self.message = "Cannot verify Tailscale or start HTTPS. Retrying automatically."
                if not shutdown.is_set():
                    self.wake.wait(30 if self.enabled else None)
        finally:
            with self.access.lock:
                site = self.disconnect()
            if site:
                site.worker.join(timeout=3)
