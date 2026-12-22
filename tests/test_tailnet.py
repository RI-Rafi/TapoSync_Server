"""Test private dashboard access without joining a real tailnet."""

import hashlib
import json
import socket
import ssl
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from run import certificate, tailscale_server
from taposync import tailnet
from taposync.api import build
from taposync.engine import Engine
from taposync.security import private
from taposync.store import Store

LOGIN = {"email": "browser@example.test", "password": "local test password only"}
CONFIRM = {"confirmPassword": LOGIN["password"]}
SERVER = "100.90.1.4"
PEER = "100.90.1.8"
URL = f"https://{SERVER}:8443"
SWITCH = "/api/security/tailscale"
CERT = "/api/security/tailscale-certificate"


def client(app, ip=PEER, url=URL):
    return TestClient(app, base_url=url, client=(ip, 1234), headers={"X-TapoSync": "1"})


@pytest.fixture
def recorder(tmp_path):
    s = Store(tmp_path)
    app = build(Engine(s))
    access = app.state.security
    owner = client(app, "127.0.0.1", "http://127.0.0.1:8765")
    assert owner.post("/api/setup", json={**LOGIN, "ticket": access.setup}).is_success
    try:
        yield owner, access.tailnet
    finally:
        with access.lock:
            site = access.tailnet.disconnect()
        if site:
            site.worker.join(timeout=4)
        s.db.close()


class Server:
    started = True
    should_exit = False

    def run(self):
        while not self.should_exit:
            time.sleep(0.01)


def fake(_):
    return Server(), b"mock public certificate"


def test_windows_discovery_checks_cli_and_adapter(tmp_path, monkeypatch):
    monkeypatch.setenv("ProgramFiles", str(tmp_path))
    assert not tailnet.discover()[0]
    cli = tmp_path / "Tailscale" / "tailscale.exe"
    cli.parent.mkdir()
    cli.touch()
    devices = {"Wi-Fi": [SimpleNamespace(address=SERVER, family=socket.AF_INET)]}
    monkeypatch.setattr(tailnet.psutil, "net_if_addrs", lambda: devices)
    state = {
        "BackendState": "Running",
        "TUN": True,
        "TailscaleIPs": ["fd7a::1", SERVER],
    }

    def run(args, **opts):
        assert args == [str(cli), "status", "--json", "--peers=false"]
        assert opts["timeout"] and opts["creationflags"]
        return SimpleNamespace(stdout=json.dumps(state).encode())

    monkeypatch.setattr(tailnet.subprocess, "run", run)
    assert not tailnet.discover()[0]
    devices["Tailscale"] = devices.pop("Wi-Fi")
    assert tailnet.discover()[0] == SERVER
    state["BackendState"] = "Stopped"
    assert not tailnet.discover()[0]
    state.update(BackendState="Running", TailscaleIPs=[PEER])
    assert not tailnet.discover()[0]
    for ip in (
        "0.0.0.0",
        "100.63.255.255",
        "100.128.0.0",
        "192.168.1.1",
        "127.0.0.1",
        "::1",
    ):
        assert not tailnet.tail_address(ip)
        with pytest.raises(ValueError):
            certificate(tmp_path, ip, tailscale=True)
    assert not private(SERVER)
    with pytest.raises(ValueError):
        certificate(tmp_path, SERVER)


def test_toggle_and_remote_browser_permissions(recorder, monkeypatch):
    owner, network = recorder
    s = network.access.s
    assert not network.enabled and not network.current
    assert not owner.get("/api/security").json()["lan"]
    assert owner.get(CERT).status_code == 409
    assert owner.post(SWITCH, json={"enabled": True}).status_code == 401
    assert owner.post(SWITCH, json={**CONFIRM, "enabled": "yes"}).status_code == 400
    assert not network.enabled
    assert owner.post(SWITCH, json={**CONFIRM, "enabled": True}).is_success
    assert build(Engine(s)).state.security.tailnet.enabled
    monkeypatch.setattr(tailnet, "discover", lambda: (SERVER, ""))
    network.check(owner.app, fake)
    site = network.current
    assert network.status()["url"] == URL
    assert client(owner.app).get("/api/access").status_code == 403
    for ip in ("192.168.1.8", "127.0.0.1", "203.0.113.4"):
        assert (
            client(site, ip)
            .get("/api/access", headers={"X-Forwarded-For": PEER})
            .status_code
            == 403
        )
    for url in (
        "http://127.0.0.1:8765",
        "https://192.168.0.10:8443",
        "https://100.90.1.5:8443",
        URL.replace("https:", "http:"),
    ):
        assert client(site, url=url).get("/api/access").status_code == 403
    remote = client(site)
    assert remote.get("/api/access").json()["local"] is False
    assert remote.get("/api/state").status_code == 401
    assert (
        remote.post(
            "/api/login", json=LOGIN, headers={"Origin": "https://example.test"}
        ).status_code
        == 403
    )
    request = remote.post("/api/login", json=LOGIN).json()
    assert request["pending"]
    device = next(
        d for d in owner.get("/api/security").json()["devices"] if d["tailscale"]
    )
    assert device["id"].endswith(request["code"])
    action = {**CONFIRM, "device": device["id"]}
    assert owner.post("/api/security/approve", json=action).is_success
    login = remote.post("/api/login", json=LOGIN)
    assert login.json()["ok"] and "Secure" in login.headers["set-cookie"]
    assert not remote.get("/api/state").json()["local"]
    assert remote.get("/api/clips").is_success
    assert remote.get("/api/security").json()["tailscale"] is None
    assert remote.get(CERT).status_code == 403
    assert remote.get("/api/remote").status_code == 403
    assert remote.get("/api/recording-folders").status_code == 403
    schedule = {
        "action": "apply",
        "camera": "camera-1",
        "source": "live",
        "slots": "0" * 336,
        "enabled": True,
        "version": 0,
    }
    assert remote.get("/api/schedules").is_success
    assert remote.post("/api/schedules", json=schedule).status_code == 401
    assert remote.post("/api/schedules", json={**schedule, **CONFIRM}).is_success
    assert owner.get("/api/schedules").json()["rules"]["camera-1"]["slots"] == "0" * 336
    for path in (
        SWITCH,
        "/api/clear-queue/drive",
        "/api/save-recordings",
        "/api/security/password",
        "/api/settings",
        "/api/delete-local",
        "/api/security/approve",
    ):
        assert remote.post(path, json={**CONFIRM, "enabled": False}).status_code == 403
    assert owner.post("/api/security/select", json=action).status_code == 400
    wrong = client(site, "100.90.1.9")
    wrong.cookies.update(remote.cookies)
    assert wrong.get("/api/state").status_code == 401
    assert owner.post(SWITCH, json={**CONFIRM, "enabled": False}).is_success
    assert not network.current and site.server.should_exit
    assert (
        remote.post("/api/schedules", json={**schedule, **CONFIRM}).status_code == 403
    )
    assert remote.get("/api/state").status_code == 403
    assert owner.get("/api/state").is_success
    assert not build(Engine(s)).state.security.tailnet.enabled
    assert owner.post(SWITCH, json={**CONFIRM, "enabled": True}).is_success
    network.check(owner.app, fake)
    assert remote.get("/api/state").status_code == 403
    renewed = client(network.current)
    renewed.cookies.update(remote.cookies)
    assert renewed.get("/api/state").status_code == 401
    assert renewed.post("/api/login", json=LOGIN).json()["ok"]
    assert owner.post("/api/security/revoke", json=action).is_success
    assert renewed.get("/api/state").status_code == 401


def test_wait_for_vpn_and_rebind(recorder, monkeypatch):
    owner, network = recorder
    address = ""
    monkeypatch.setattr(tailnet, "discover", lambda: (address, "Waiting"))
    network.configure(True)
    network.check(owner.app, fake)
    assert network.status()["status"] == "Waiting" and not network.current
    address = SERVER
    network.check(owner.app, fake)
    first = network.current
    network.check(owner.app, fake)
    assert first is network.current
    address = "100.92.0.3"
    network.check(owner.app, fake)
    assert first.server.should_exit and network.status()["ip"] == address
    address = ""
    network.check(owner.app, fake)
    assert network.enabled and not network.current and not network.status()["url"]
    assert owner.get("/api/state").is_success


def test_monitor_checks_saved_preference_and_fails_closed(recorder, monkeypatch):
    owner, original = recorder
    original.configure(True)
    app = build(Engine(original.access.s))
    network = app.state.security.tailnet
    shutdown = threading.Event()
    calls = []

    def discover():
        calls.append(True)
        if len(calls) == 1:
            return "", "Waiting for adapter"
        if len(calls) == 3:
            raise OSError("Private CLI details")
        return SERVER, ""

    def wait_until(check):
        for _ in range(200):
            if check():
                return
            time.sleep(0.01)
        pytest.fail("Tailscale monitor timed out")

    monkeypatch.setattr(tailnet, "discover", discover)
    worker = threading.Thread(
        target=network.run, args=(app, fake, shutdown), daemon=True
    )
    worker.start()
    try:
        wait_until(lambda: network.status()["status"] == "Waiting for adapter")
        network.wake.set()
        wait_until(lambda: network.status()["url"] == URL)
        site = network.current
        network.wake.set()
        wait_until(lambda: not network.current)
        assert site.server.should_exit
        assert "Private" not in network.status()["status"]
        assert owner.get("/api/state").is_success
        network.wake.set()
        wait_until(lambda: network.status()["url"] == URL)
        network.configure(False)
        assert not network.status()["url"]
    finally:
        shutdown.set()
        network.wake.set()
        worker.join(4)
    assert not worker.is_alive()


def test_real_tls_on_isolated_loopback(recorder, monkeypatch):
    owner, network = recorder
    home = network.access.s.home

    def loopback(site):
        server, der = tailscale_server(home, site)
        assert server.config.host == SERVER and server.config.port == 8443
        assert not server.config.proxy_headers
        server.config.host, server.config.port = "127.0.0.1", 0
        return server, der

    monkeypatch.setattr(tailnet, "discover", lambda: (SERVER, ""))
    network.configure(True)
    network.check(owner.app, loopback)
    site = network.current
    for _ in range(200):
        if site.ready():
            break
        time.sleep(0.02)
    assert site.ready()
    der = owner.get(CERT).content
    assert hashlib.sha256(der).hexdigest().upper() == network.status()["fingerprint"]
    assert not (home / "lan-key.pem").exists()
    context = ssl.create_default_context(cadata=der)
    address = site.server.servers[0].sockets[0].getsockname()
    with (
        socket.create_connection(address, timeout=5) as conn,
        context.wrap_socket(conn, server_hostname=SERVER) as tls,
    ):
        assert tls.getpeercert(binary_form=True) == der
        # A localhost request on this listener must not become an admin request.
        tls.sendall(
            f"GET /api/access HTTP/1.1\r\nHost: {SERVER}:8443\r\nX-Forwarded-For: {PEER}\r\nConnection: close\r\n\r\n".encode()
        )
        assert b"403" in tls.recv(4096).splitlines()[0]
    network.configure(False)
    site.worker.join(timeout=4)
    assert not site.worker.is_alive()
