"""Explicit, bounded startup of the native installation containing this add-on."""
from contextlib import contextmanager
import errno
import http.client
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from urllib.parse import urlsplit

INSTALL = Path(__file__).resolve().parents[4]


def local_port(url):
    parts = urlsplit(url)
    if (parts.scheme != "http" or parts.hostname != "127.0.0.1"
            or parts.path or not parts.port or parts.netloc != f"127.0.0.1:{parts.port}"):
        raise ValueError("Local startup requires http://127.0.0.1:<port> in the bridge configuration. "
                         "Start remote or container installations with their own service manager.")
    return parts.port


def port_available(port):
    """Check an unoccupied port without an HTTP connect timeout on cold starts."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        if os.name == "nt":
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError as exc:
            if exc.errno not in (errno.EADDRINUSE, errno.EACCES):
                raise ValueError("Could not check the configured loopback port") from None
        else:
            return True
    return False


def listening(port):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=4)
    try:
        conn.request("GET", "/health")
        response = conn.getresponse()
        data = response.read(65537)
        if response.status == 200 and len(data) <= 65536:
            health = json.loads(data)
            if (isinstance(health, dict) and health.get("status") == "ok"
                    and isinstance(health.get("providers"), list) and isinstance(health.get("readiness"), dict)):
                return True
    except ConnectionRefusedError:
        return False
    except (OSError, ValueError, http.client.HTTPException) as exc:
        reason = type(exc).__name__
    else:
        reason = f"HTTP {response.status} or unrecognized health response"
    finally:
        conn.close()
    raise ValueError(f"Another service or an unresponsive listener occupies the configured port ({reason}). "
                     "Check it before retrying.")


def start_process(port):
    # Use only the installation containing this script. Never execute a command
    # or installation path supplied by the workspace, a hook or the router.
    windows = sys.platform == "win32"
    python = INSTALL / ("venv/Scripts/python.exe" if windows else "venv/bin/python")
    entry = INSTALL / ("start.ps1" if windows else "hermes-router")
    if not all(p.is_file() for p in (entry, python, INSTALL / "router.py")):
        raise ValueError("Install Hermes natively in this checkout first, or start its external service.")
    # A first boot can mint or replace keys. Only start an installation whose
    # normal file-backed credentials have already been initialized.
    env_file = INSTALL / ".env"
    required = {"PROXY_API_KEYS", "ADMIN_API_KEY"}
    if env_file.is_file() and env_file.stat().st_size <= 1024 * 1024:
        for line in env_file.read_text().splitlines():
            name, _, value = line.partition("=")
            if name.strip() in required:
                keys = {key.strip() for key in value.split(",") if key.strip()}
                if keys - {"sk-router-1", "sk-my-router-key-1"}:
                    required.remove(name.strip())
    if required:
        raise ValueError("Initialize the installation with its normal start command before using local startup.")
    allowed = ("SystemRoot", "WINDIR", "SystemDrive", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
               "TEMP", "TMP", "HOME", "LANG", "LC_ALL")
    env = {key: os.environ[key] for key in allowed if key in os.environ}
    if windows:
        system = Path(os.environ["SystemRoot"]) / "System32"
        # start.ps1 sets cwd, HOST and PORT and executes exactly this venv
        # entry point. Run it directly to retain the real server process handle.
        args = [str(python), str(INSTALL / "router.py")]
        env.update(PATH=str(system), PATHEXT=".COM;.EXE;.BAT;.CMD", ComSpec=str(system / "cmd.exe"))
        options = {"creationflags": subprocess.CREATE_NO_WINDOW}
    else:
        args = ["/bin/bash", str(entry), "start"]
        env.update(PATH=os.defpath, PYTHON=str(python))
        options = {"start_new_session": True}
    env.update(HOST="127.0.0.1", PORT=str(port))
    return subprocess.Popen(args, cwd=INSTALL, env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **options)


@contextmanager
def startup_lock(state_dir):
    lock = state_dir / "claude-supervisor.starting"
    try:
        lock.mkdir(mode=0o700)
    except FileExistsError:
        raise ValueError("A startup is in progress. If the launcher crashed, confirm Hermes is stopped "
                         "and remove the claude-supervisor.starting directory beside bridge.json.") from None
    try:
        yield
    finally:
        lock.rmdir()


def ensure_local(url, state_dir):
    port = local_port(url)
    with startup_lock(state_dir):
        if not port_available(port):
            if listening(port):
                return "reused"
            raise ValueError("The configured port is reserved but not accepting connections")
        process = start_process(port)
        deadline = time.monotonic() + 30
        delay = 0.1
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise ValueError("Local Hermes exited during startup. Run the installation's normal start command to diagnose it.")
            if listening(port):
                return "started"
            time.sleep(delay)
            delay = min(1, delay * 2)
        raise ValueError("Local Hermes did not become reachable in 30 seconds. Check its service before retrying.")
