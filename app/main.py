"""FlightOS Tailscale extension: runs tailscaled on the host network and serves its settings page."""

import html
import json
import os
import re
import signal
import subprocess
import tempfile
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional
from urllib.parse import parse_qs

STATE_DIR = Path(os.environ.get("TS_STATE_DIR", "/var/lib/tailscale"))
SOCKET = os.environ.get("TS_SOCKET", "/var/run/tailscale/tailscaled.sock")
WEB_PORT = int(os.environ.get("TS_WEB_PORT", "8075"))
VERSION = os.environ.get("FLIGHTOS_EXTENSION_VERSION", "dev")
# Lets the extension run next to a Tailscale installed on the host, which already owns tailscale0 and port 41641
OPTIONS_FILE = STATE_DIR / "options.json"
DEFAULT_OPTIONS: Dict[str, Any] = {"tun": "tailscale0", "port": 41641}
# Tailscale turns device names into DNS labels
HOSTNAME_PATTERN = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
LOGIN_TIMEOUT = "60s"
NET_DIR = Path("/sys/class/net")
BLOCKED = (
    "{tun} is in use by another Tailscale on this vehicle, probably one installed on the host. "
    "The extension starts by itself once that one stops (sudo systemctl disable --now tailscaled)."
)

STATES = {
    "NoState": "Starting",
    "Starting": "Connecting",
    "NeedsLogin": "Not signed in",
    "NeedsMachineAuth": "Waiting for approval in the Tailscale admin console",
    "Stopped": "Disconnected",
    "Running": "Connected",
}


def load_options() -> Dict[str, Any]:
    options = dict(DEFAULT_OPTIONS)
    if OPTIONS_FILE.exists():
        options.update(json.loads(OPTIONS_FILE.read_text(encoding="utf-8")))
    return options


def tun_in_use(tun: str) -> bool:
    # The kernel deletes a TUN interface when the process holding it exits, so an existing one has another owner
    return tun != "userspace-networking" and (NET_DIR / tun).exists()


def tailscaled_command(options: Dict[str, Any]) -> List[str]:
    return [
        "tailscaled",
        f"--statedir={STATE_DIR}",
        f"--socket={SOCKET}",
        f"--tun={options['tun']}",
        f"--port={int(options['port'])}",
    ]


def up_command(hostname: str, auth_key_file: Optional[Path] = None) -> List[str]:
    # --reset keeps 'up' from refusing to run when earlier settings differ; DNS stays with FlightOS
    command = ["up", "--reset", "--accept-dns=false"]
    if hostname:
        command.append(f"--hostname={hostname}")
    if auth_key_file is not None:
        command += [f"--auth-key=file:{auth_key_file}", f"--timeout={LOGIN_TIMEOUT}"]
    return command


def run_tailscale(args: List[str], timeout: float = 15) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(
        ["tailscale", f"--socket={SOCKET}", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def read_status() -> Optional[Dict[str, Any]]:
    try:
        result = run_tailscale(["status", "--json"], timeout=5)
    except subprocess.TimeoutExpired:
        return None
    if result.returncode != 0 and not result.stdout.strip():
        return None
    try:
        return dict(json.loads(result.stdout))
    except json.JSONDecodeError:
        return None


def summarize(status: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if status is None:
        return {"state": "tailscaled is not running", "running": False, "signed_in": False}
    backend = status.get("BackendState", "")
    me = status.get("Self") or {}
    user = (status.get("User") or {}).get(str(me.get("UserID")), {})
    peers = (status.get("Peer") or {}).values()
    return {
        "state": STATES.get(backend, backend),
        "running": backend == "Running",
        "signed_in": backend in ("Running", "Starting", "Stopped", "NeedsMachineAuth"),
        "auth_url": status.get("AuthURL", ""),
        "hostname": me.get("HostName", ""),
        "dns_name": me.get("DNSName", "").rstrip("."),
        "ips": status.get("TailscaleIPs") or [],
        "tailnet": (status.get("CurrentTailnet") or {}).get("Name", ""),
        "user": user.get("LoginName", ""),
        "peers_online": sum(1 for peer in peers if peer.get("Online")),
        "health": status.get("Health") or [],
        "version": status.get("Version", "").split("-")[0],
    }


class Daemon:
    def __init__(self) -> None:
        self.process: Optional["subprocess.Popen[bytes]"] = None
        self.log: Deque[str] = deque(maxlen=200)
        self.started_at = 0.0
        self.checked_at = 0.0
        self.restarts = 0
        self.blocked = ""
        self.lock = threading.Lock()

    def start(self) -> None:
        with self.lock:
            if self.process is not None and self.process.poll() is None:
                return
            options = load_options()
            self.checked_at = time.monotonic()
            if tun_in_use(options["tun"]):
                # Starting anyway would fail, and tailscaled's startup cleanup strips the other instance's addresses
                if not self.blocked:
                    self.log.append(f"--- {options['tun']} is in use by another Tailscale, waiting for it to stop ---")
                self.blocked = BLOCKED.format(tun=options["tun"])
                self.process = None
                return
            self.blocked = ""
            Path(SOCKET).parent.mkdir(parents=True, exist_ok=True)
            self.process = subprocess.Popen(  # pylint: disable=consider-using-with
                tailscaled_command(options),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
            self.started_at = time.monotonic()
            threading.Thread(target=self._read_output, args=(self.process,), daemon=True).start()

    def _read_output(self, process: "subprocess.Popen[bytes]") -> None:
        assert process.stdout is not None
        for raw in process.stdout:
            line = raw.decode(errors="replace").rstrip()
            self.log.append(line)
            print(line, flush=True)

    def supervise(self) -> None:
        with self.lock:
            exited = self.process is not None and self.process.poll() is not None
            code = self.process.returncode if self.process is not None else None
        if exited:
            if time.monotonic() - self.started_at < 10:
                time.sleep(5)
            self.restarts += 1
            self.log.append(f"--- tailscaled exited with code {code}, restarting ---")
            self.start()
        elif self.blocked and time.monotonic() - self.checked_at > 10:
            self.start()

    def stop(self) -> None:
        with self.lock:
            process, self.process = self.process, None
        if process is not None and process.poll() is None:
            process.send_signal(signal.SIGTERM)
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()


class Login:
    """The interactive 'tailscale up' that waits for the login link to be approved."""

    def __init__(self) -> None:
        self.process: Optional["subprocess.Popen[str]"] = None
        self.output: Deque[str] = deque(maxlen=5)
        self.lock = threading.Lock()

    def start(self, hostname: str) -> None:
        with self.lock:
            if self.process is not None and self.process.poll() is None:
                return
            self.output.clear()
            self.process = subprocess.Popen(  # pylint: disable=consider-using-with
                ["tailscale", f"--socket={SOCKET}", *up_command(hostname)],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            threading.Thread(target=self._read_output, args=(self.process,), daemon=True).start()

    def _read_output(self, process: "subprocess.Popen[str]") -> None:
        assert process.stdout is not None
        for line in process.stdout:
            if line.strip():
                self.output.append(line.strip())

    def active(self) -> bool:
        with self.lock:
            return self.process is not None and self.process.poll() is None

    def error(self) -> str:
        with self.lock:
            failed = self.process is not None and self.process.poll() not in (None, 0)
        return " ".join(self.output) if failed else ""

    def cancel(self) -> None:
        with self.lock:
            process, self.process = self.process, None
        if process is not None and process.poll() is None:
            process.kill()


DAEMON = Daemon()
LOGIN = Login()


def login_with_key(hostname: str, auth_key: str) -> str:
    """Signs in with a pre-auth key and returns an error message, empty on success."""
    LOGIN.cancel()
    # Passed as a file so the key never shows up in the host's process list
    with tempfile.NamedTemporaryFile("w", dir=STATE_DIR, prefix=".authkey-", delete=False) as key_file:
        os.chmod(key_file.name, 0o600)
        key_file.write(auth_key)
    try:
        result = run_tailscale(up_command(hostname, Path(key_file.name)), timeout=75)
    except subprocess.TimeoutExpired:
        return "Tailscale did not answer in time."
    finally:
        os.unlink(key_file.name)
    if result.returncode != 0:
        return (result.stderr or result.stdout).strip().replace(auth_key, "•••") or "Sign-in failed."
    return ""


PAGE = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Tailscale</title>
<meta name="viewport" content="width=device-width, initial-scale=1">{refresh}
<style>
body{{font-family:system-ui,sans-serif;margin:0;background:#0f1720;color:#e6edf3}}
main{{max-width:760px;margin:0 auto;padding:24px}}
h1{{font-size:22px;margin:0 0 4px}} h2{{font-size:16px;margin:28px 0 10px}}
p.sub{{color:#8b98a5;margin:0 0 20px}}
label{{display:block;margin:12px 0 4px;color:#c9d4df;font-size:14px}}
input[type=text],input[type=password]{{width:100%;box-sizing:border-box;padding:8px 10px;
border:1px solid #2d3b4a;border-radius:6px;background:#16212c;color:#e6edf3;font-size:14px}}
button{{margin-top:14px;padding:9px 18px;border:0;border-radius:6px;background:#2f81f7;color:#fff;
font-size:14px;cursor:pointer}}
button.quiet{{background:#30363d}}
a{{color:#58a6ff}}
table{{width:100%;border-collapse:collapse;font-size:14px}} td{{padding:6px 4px;border-bottom:1px solid #22303d}}
td:first-child{{color:#8b98a5;width:34%}}
.ok{{color:#3fb950}} .warn{{color:#d29922}}
.note{{background:#16212c;border:1px solid #2d3b4a;border-radius:6px;padding:10px 12px}}
pre{{background:#0a1118;padding:10px;overflow:auto;max-height:320px;font-size:12px}}
</style></head><body><main>
<h1>Tailscale</h1>
<p class="sub">Reach this vehicle from anywhere through your Tailscale network &middot; extension {version}</p>
{message}
<h2>Status</h2><table>{status_rows}</table>
{actions}
<h2>tailscaled log</h2><pre>{log}</pre>
</main></body></html>"""

SIGN_IN = """<h2>Sign in</h2>
<form method="post" action="login">
<label>Device name in Tailscale (optional, letters, digits and -)</label>
<input type="text" name="hostname" value="{hostname}" placeholder="{default_hostname}">
<button type="submit">Get a login link</button>
<p class="sub">Open the link, sign in to Tailscale and approve this vehicle.</p>
</form>
<form method="post" action="login-key">
<label>Or sign in with an auth key from the Tailscale admin console</label>
<input type="text" name="hostname" value="{hostname}" placeholder="Device name (optional)">
<input type="password" name="auth_key" value="" placeholder="tskey-auth-..." autocomplete="off" style="margin-top:8px">
<button type="submit">Sign in with key</button>
<p class="sub">The key is used once and is not stored.</p>
</form>"""

SIGNED_IN = """<h2>Device</h2>
<form method="post" action="rename">
<label>Device name in Tailscale</label>
<input type="text" name="hostname" value="{hostname}">
<button type="submit">Rename</button>
</form>
<form method="post" action="logout"
onsubmit="return confirm('Sign this vehicle out? It stays unreachable through Tailscale until it signs in again.')">
<button type="submit" class="quiet">Sign out</button>
</form>"""


def status_rows(summary: Dict[str, Any]) -> str:
    rows = [("State", summary["state"], "ok" if summary["running"] else "warn")]
    if DAEMON.blocked:
        rows.append(("Waiting", DAEMON.blocked, "warn"))
    for label, key in (("Device", "dns_name"), ("Tailnet", "tailnet"), ("Signed in as", "user")):
        if summary.get(key):
            rows.append((label, summary[key], ""))
    if summary.get("ips"):
        rows.append(("Tailscale IP", ", ".join(summary["ips"]), ""))
    if summary.get("signed_in"):
        rows.append(("Devices online", str(summary["peers_online"]), ""))
    for problem in summary.get("health", []):
        rows.append(("Warning", problem, "warn"))
    mode = "userspace networking" if load_options()["tun"] == "userspace-networking" else "kernel network interface"
    rows.append(("Mode", mode, ""))
    if summary.get("version"):
        rows.append(("Tailscale version", summary["version"], ""))
    if DAEMON.restarts:
        rows.append(("tailscaled restarts", str(DAEMON.restarts), "warn"))
    return "".join(
        f'<tr><td>{html.escape(label)}</td><td class="{css}">{html.escape(value)}</td></tr>'
        for label, value, css in rows
    )


def render_page(message: str = "", hostname: str = "") -> bytes:
    summary = summarize(read_status())
    waiting = not summary["signed_in"] and LOGIN.active()
    if waiting and summary.get("auth_url") and not message:
        url = html.escape(summary["auth_url"], quote=True)
        message = (
            f'<p class="note">Open <a href="{url}" target="_blank" rel="noopener">{url}</a> '
            "and approve this vehicle. This page updates by itself.</p>"
        )
    elif waiting and not message:
        message = '<p class="note">Asking Tailscale for a login link&hellip;</p>'
    elif not summary["signed_in"] and LOGIN.error() and not message:
        message = note(f"Sign-in failed: {LOGIN.error()}", "warn")
    if summary["signed_in"]:
        actions = SIGNED_IN.format(hostname=html.escape(summary.get("hostname", ""), quote=True))
    else:
        actions = SIGN_IN.format(
            hostname=html.escape(hostname, quote=True), default_hostname=html.escape(os.uname().nodename, quote=True)
        )
    return PAGE.format(
        refresh='\n<meta http-equiv="refresh" content="3;url=./">' if waiting else "",
        version=html.escape(VERSION),
        message=message,
        status_rows=status_rows(summary),
        actions=actions,
        log=html.escape("\n".join(DAEMON.log)),
    ).encode()


def note(text: str, css: str = "") -> str:
    return f'<p class="note {css}">{html.escape(text)}</p>'


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # pylint: disable=redefined-builtin
        return

    def _send(self, body: bytes, content_type: str = "text/html; charset=utf-8", code: int = 200) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _redirect_home(self) -> None:
        self.send_response(303)
        self.send_header("Location", "./")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:  # pylint: disable=invalid-name
        path = self.path.split("?")[0]
        if path == "/health":
            self._send(b'{"alive":true}', "application/json")
        elif path == "/register_service":
            service = {
                "name": "Tailscale",
                "description": "Reach this vehicle from anywhere through Tailscale",
                "icon": "mdi-vpn",
                "company": "Wingxtra Aerospace",
                "version": VERSION,
                "webpage": "https://github.com/Wingxtra-Aerospace/flightos-tailscale",
                "api": "",
            }
            self._send(json.dumps(service).encode(), "application/json")
        elif path == "/status":
            self._send(json.dumps({**summarize(read_status()), "blocked": DAEMON.blocked}).encode(), "application/json")
        elif path in ("/", "/index.html"):
            self._send(render_page())
        else:
            self._send(b"not found", "text/plain", 404)

    def do_POST(self) -> None:  # pylint: disable=invalid-name
        action = self.path.split("?")[0].rstrip("/").split("/")[-1]
        length = int(self.headers.get("Content-Length", "0"))
        form = {key: values[0] for key, values in parse_qs(self.rfile.read(length).decode()).items()}
        hostname = form.get("hostname", "").strip()
        if hostname and not HOSTNAME_PATTERN.match(hostname):
            self._send(render_page(note("Device names use letters, digits and -, up to 63 characters.", "warn")))
            return
        if action == "login":
            LOGIN.start(hostname)
            self._redirect_home()
        elif action == "login-key":
            auth_key = form.get("auth_key", "").strip()
            error = login_with_key(hostname, auth_key) if auth_key else "Paste an auth key first."
            self._send(render_page(note(error, "warn") if error else note("Signed in.", "ok"), hostname))
        elif action == "rename" and hostname:
            result = run_tailscale(["set", f"--hostname={hostname}"])
            self._send(
                render_page(note((result.stderr or "Rename failed.").strip(), "warn") if result.returncode else "")
            )
        elif action == "logout":
            LOGIN.cancel()
            result = run_tailscale(["logout"], timeout=30)
            self._send(
                render_page(note((result.stderr or "Sign-out failed.").strip(), "warn") if result.returncode else "")
            )
        else:
            self._send(b"not found", "text/plain", 404)


def supervise_forever() -> None:
    DAEMON.start()
    while True:
        DAEMON.supervise()
        time.sleep(1)


def main() -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    threading.Thread(target=supervise_forever, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", WEB_PORT), Handler)

    def shutdown(*_args: Any) -> None:
        LOGIN.cancel()
        DAEMON.stop()
        os._exit(0)  # pylint: disable=protected-access

    signal.signal(signal.SIGTERM, shutdown)
    server.serve_forever()


if __name__ == "__main__":
    main()
