"""Build a reduced Topo client locally from verified upstream files."""

import ast
import hashlib
import shutil
from pathlib import Path
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
HERE = ROOT / "taposync"
PIN = "422c058f78d2d35bb59bc0cbd7dfb9998844819f"
UP = ROOT / "build" / "topo" / PIN
FILES = {
    "tapo_cloud_app.py": "dc8ea13a13c3e7c7ed505cbe28405429b921f1d9a1310a26302ba878d3297467",
    "tapo_cloud_probe.py": "a01188de1d9677c1402841e286aa459abd1f90d5e442d448388f7cd1f3d096ec",
    "certs/tapo-cloud-roots.pem": "61d2b06d4947e010da83add4010966a870f805cfae8b15438eba451b61760e5f",
    "LICENSE": "a54859eee0f5bc152d02a3fd05724dc3d03702c77ad50abe721f8c64e1ebab49",
}

for name, expected in FILES.items():
    dest = UP / name
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not dest.exists() or hashlib.sha256(dest.read_bytes()).hexdigest() != expected:
        with urlopen(
            f"https://raw.githubusercontent.com/filirnd/topo/{PIN}/{name}", timeout=40
        ) as response:
            data = response.read(2**20)
        if hashlib.sha256(data).hexdigest() != expected:
            raise SystemExit("Topo checksum mismatch for " + name)
        dest.write_bytes(data)

source = ast.parse((UP / "tapo_cloud_probe.py").read_text(encoding="utf8"))
items = []
for node in source.body:
    if isinstance(node, (ast.Import, ast.ImportFrom, ast.Assign)) or getattr(
        node, "name", ""
    ) in {"error_code", "result_of", "create_verify_context", "_MpegTsPtsTracker"}:
        items.append(node)
    elif isinstance(node, ast.ClassDef) and node.name == "TapoCloud":
        node.body = [
            m
            for m in node.body
            if isinstance(m, ast.FunctionDef)
            and (
                m.lineno < 1079
                or m.name in ("login", "request_mfa", "verify_mfa", "list_cameras")
            )
        ]
        items.append(node)
app = ast.parse((UP / "tapo_cloud_app.py").read_text(encoding="utf8"))
for name in (
    "_extract_mulaw_audio",
    "_MulawTsExtractor",
    "_send_relay_control",
    "_relay_session_id",
):
    (helper,) = [n for n in ast.walk(app) if getattr(n, "name", "") == name]
    helper.decorator_list = []
    items.append(helper)


class Quiet(ast.NodeTransformer):
    def visit_Expr(self, node):
        if (
            isinstance(node.value, ast.Call)
            and getattr(node.value.func, "id", "") == "print"
        ):
            return ast.Pass()
        return node


code = ast.unparse(Quiet().visit(ast.Module(body=items, type_ignores=[])))
# Use the same multipart reader with a smaller ceiling for live frames.
code = code.replace(
    "buffer: bytearray) -> tuple[str, bytes, dict[str, str]]:",
    "buffer: bytearray, max_part=64 << 20) -> tuple[str, bytes, dict[str, str]]:",
).replace("length > 64 << 20", "length > max_part")
assert "length > max_part" in code and "max_part=64" in code
code = code.replace(
    "Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parent))",
    "Path(__file__).resolve().parent",
)
assert "_MEIPASS" not in code
code = code.replace("load_or_create_terminal_uuid()", "uuid.uuid4().hex.upper()")
code = code.replace("'terminalBindEnabled': True", "'terminalBindEnabled': False")
code = code.replace("Topo - desktop app for Tapo camera", "TapoSync")
code = code.replace(
    "from urllib.request import Request, urlopen",
    "from urllib.request import Request, HTTPRedirectHandler, HTTPSHandler, build_opener",
)
# Allow the unattended worker to pace actual relay reads before buffering.
compete = "'X-Compete': '1'"
assert code.count(compete) == 1
code = code.replace(
    compete, "'X-Compete': '0' if getattr(self, 'gap_recovery', False) else '1'"
)
wrap = "with self.verify_context.wrap_socket(plain, server_hostname=host) as sock:"
assert code.count(wrap) == 1
code = code.replace(
    wrap,
    wrap
    + "\n                if getattr(self, 'pace', None):\n                    sock = self.pace(sock)",
)
code = code.replace(
    "while time.monotonic() < deadline:",
    "while time.monotonic() < deadline + getattr(sock, 'paced_seconds', 0):",
)
code = code.replace("sock.settimeout(3)", "sock.settimeout(20)")
# Preserve the exact relay protocol and pacing, with an optional file-like sink.
sink = "with open(out_path, 'wb') as output:"
assert code.count(sink) == 1
code = code.replace(
    sink,
    "with (contextlib.nullcontext(out_path) if hasattr(out_path, 'write') else open(out_path, 'wb')) as output:",
)
regional = "regional_url = str(result['appServerUrl'])"
assert code.count(regional) == 1
code = code.replace(
    regional,
    regional
    + """
            validate_region(regional_url)""",
)
code += """
def validate_region(url):
    p = urlsplit(url)
    if (p.scheme != "https" or not (p.hostname or "").endswith(".tplinkcloud.com")
        or p.port not in (443, None) or p.username is not None or p.query or p.fragment
        or p.path not in ("", "/")):
        raise RuntimeError("Unexpected account region")

class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*a,**kw):
        raise RuntimeError("Unexpected redirect")

def urlopen(request, *, context, timeout):
    if request.type != "https":
        raise RuntimeError("Secure transport required")
    return build_opener(HTTPSHandler(context=context), _NoRedirect()).open(request, timeout=timeout)
"""
assert "terminalBindEnabled': False" in code
assert "save_session" not in code and "move_motor" not in code
(HERE / "topo_client.py").write_text(
    "# Adapted from filirnd/topo "
    + PIN
    + "\n# Copyright (c) 2026 Topo Author. MIT, see TOPO-LICENSE.txt\n"
    + code
    + "\n",
    encoding="utf8",
)
(HERE / "certs").mkdir(exist_ok=True)
shutil.copyfile(
    UP / "certs" / "tapo-cloud-roots.pem", HERE / "certs" / "tapo-cloud-roots.pem"
)
shutil.copyfile(UP / "LICENSE", HERE / "TOPO-LICENSE.txt")
