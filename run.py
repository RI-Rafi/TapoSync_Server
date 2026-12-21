import argparse
import datetime as dt
import ipaddress
import multiprocessing
import os
import time
import webbrowser
from pathlib import Path

import uvicorn
import win32api
import win32event
import win32job

from taposync.api import build
from taposync.engine import Engine, spawn
from taposync.security import private, ticket
from taposync.store import Store
from taposync.tailnet import PORT, tail_address

URL = "http://127.0.0.1:8765"


def certificate(home, ip, *, tailscale=False):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives import serialization as ser
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    name = "tailscale" if tailscale else "lan"
    cert = home / f"{name}.pem"
    key = home / f"{name}-key.pem"
    addr = ipaddress.IPv4Address(ip)
    if tailscale and not tail_address(ip):
        raise ValueError("Expected a Tailscale IPv4 address")
    if not tailscale and not private(ip):
        raise ValueError("Expected a private LAN interface address")
    today = dt.datetime.now(dt.UTC)
    if cert.exists() and key.exists():
        old = x509.load_pem_x509_certificate(cert.read_bytes())
        if (
            old.not_valid_after_utc > today + dt.timedelta(days=7)
            and str(
                old.extensions.get_extension_for_class(
                    x509.SubjectAlternativeName
                ).value.get_values_for_type(x509.IPAddress)[0]
            )
            == ip
        ):
            return str(cert), str(key)
    secret = ec.generate_private_key(ec.SECP256R1())
    label = "TapoSync Tailscale" if tailscale else "TapoSync LAN"
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, label)])
    value = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(secret.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(today - dt.timedelta(days=1))
        .not_valid_after(today + dt.timedelta(days=365))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(addr)]), False)
        .sign(secret, hashes.SHA256())
    )
    key.write_bytes(
        secret.private_bytes(
            ser.Encoding.PEM, ser.PrivateFormat.PKCS8, ser.NoEncryption()
        )
    )
    cert.write_bytes(value.public_bytes(ser.Encoding.PEM))
    return str(cert), str(key)


def tailscale_server(home, endpoint):
    from cryptography import x509
    from cryptography.hazmat.primitives.serialization import Encoding

    cert, key = certificate(home, endpoint.ip, tailscale=True)
    public = x509.load_pem_x509_certificate(Path(cert).read_bytes()).public_bytes(
        Encoding.DER
    )
    config = uvicorn.Config(
        endpoint,
        host=endpoint.ip,
        port=PORT,
        ssl_certfile=cert,
        ssl_keyfile=key,
        access_log=False,
        log_config=None,
        proxy_headers=False,
        ws="none",
        lifespan="off",
        timeout_graceful_shutdown=2,
    )
    return uvicorn.Server(config), public


def icon_image():
    from PIL import Image, ImageDraw

    image = Image.new("RGBA", (128, 128))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((0, 0, 127, 127), 32, "#5be6b1")
    for i in range(3):
        draw.arc((18, 18, 110, 110), i * 120, i * 120 + 98, "#0a1c1b", 12)
    draw.ellipse((42, 42, 86, 86), "#0a1c1b")
    return image


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--quiet", action="store_true")
    parser.add_argument("--lan", default="")
    parser.add_argument(
        "--home", default=str(Path(os.environ["LOCALAPPDATA"]) / "TapoSync")
    )
    args = parser.parse_args()

    def open_dashboard():
        owner_store = Store(Path(args.home).resolve())
        try:
            claim = ticket(owner_store)
        finally:
            owner_store.db.close()
        webbrowser.open(URL + ("/#setup=" + claim if claim else "/"))

    # Retain this handle until exit, including across interactive and boot sessions.
    _mutex = win32event.CreateMutex(None, True, r"Global\TapoSyncRecorder")
    if win32api.GetLastError() == 183:
        if not args.quiet:
            open_dashboard()
        return
    # Terminate rclone and ffmpeg children if Windows kills this parent.
    job = win32job.CreateJobObject(None, "TapoSync-" + str(os.getpid()))
    try:
        info = win32job.QueryInformationJobObject(
            job, win32job.JobObjectExtendedLimitInformation
        )
        info["BasicLimitInformation"]["LimitFlags"] |= (
            win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        )
        win32job.SetInformationJobObject(
            job, win32job.JobObjectExtendedLimitInformation, info
        )
        win32job.AssignProcessToJobObject(job, win32api.GetCurrentProcess())
    except win32job.error:
        job = None
    s = Store(Path(args.home).resolve())
    if job is None:
        s.log(
            "warning",
            "Windows job containment is unavailable. Check helper processes after a crash.",
        )
    engine = Engine(s)
    app = build(engine, args.lan)

    def server(host, port, **kw):
        return uvicorn.Server(
            uvicorn.Config(
                app,
                host=host,
                port=port,
                access_log=False,
                log_config=None,
                proxy_headers=False,
                ws="none",
                **kw,
            )
        )

    srv = server("127.0.0.1", 8765)
    # Only the local installer uses this Windows event. No HTTP shutdown endpoint.
    update_event = win32event.CreateEvent(
        None, True, False, rf"Global\TapoSyncUpdate-{os.getpid()}"
    )

    def wait_for_update(icon=None):
        win32event.WaitForSingleObject(update_event, win32event.INFINITE)
        engine.shutdown.set()
        for stop, _, _ in list(engine.workers.values()):
            stop.set()
        srv.should_exit = True
        if icon is not None:
            icon.stop()

    engine.start()
    lan = None
    if args.lan:
        cert, key = certificate(s.home, args.lan)
        lan = server(args.lan, 8443, ssl_certfile=cert, ssl_keyfile=key)

        def serve_lan():
            # The Wi-Fi adapter can be offline when the machine boots.
            while not engine.shutdown.is_set():
                try:
                    lan.run()
                    return
                except (OSError, SystemExit):
                    if engine.shutdown.wait(30):
                        return

        spawn(serve_lan)
    tailnet = app.state.security.tailnet
    monitor = spawn(
        tailnet.run,
        app,
        lambda endpoint: tailscale_server(s.home, endpoint),
        engine.shutdown,
    )
    try:
        if args.headless:
            spawn(wait_for_update)
            try:
                srv.run()
            except KeyboardInterrupt:
                pass
        else:
            import pystray

            worker = spawn(srv.run)
            while worker.is_alive() and not srv.started:
                time.sleep(0.1)
            if not srv.started:
                raise RuntimeError("Could not start dashboard on port 8765")
            if not args.quiet:
                open_dashboard()

            def open_ui(icon, item):
                open_dashboard()

            def quit_ui(icon, item):
                icon.stop()

            icon = pystray.Icon(
                "TapoSync",
                icon_image(),
                "TapoSync",
                pystray.Menu(
                    pystray.MenuItem("Open dashboard", open_ui, default=True),
                    pystray.MenuItem("Open data folder", lambda: os.startfile(s.home)),
                    pystray.MenuItem("Stop TapoSync", quit_ui),
                ),
            )

            def setup(icon):
                icon.visible = True
                spawn(wait_for_update, icon)

            icon.run(setup=setup)
            srv.should_exit = True
            worker.join(timeout=5)
    finally:
        if lan:
            lan.should_exit = True
        engine.shutdown.set()
        tailnet.wake.set()
        engine.stop()
        monitor.join(timeout=6)


if __name__ == "__main__":
    multiprocessing.freeze_support()
    main()
