import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = (Path(__file__).resolve().parents[1] / "plugins" / "hermes-router" /
          "addons" / "claude-auto-bridge" / "supervisor.py")
spec = importlib.util.spec_from_file_location("claude_supervisor", SCRIPT)
supervisor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(supervisor)


def event(session_id, cwd, **changes):
    return json.dumps({"hook_event_name": "StopFailure", "error": "rate_limit",
                       "session_id": session_id, "cwd": str(cwd), **changes}).encode()


@pytest.mark.parametrize("error", ["unknown", "billing_error", "authentication_failed", "server_error"])
def test_unrelated_exit_does_not_record_rate_limit(tmp_path, error):
    scope = {supervisor.EVENT_DIR: str(tmp_path), supervisor.SESSION_ID: "session",
             supervisor.WORK_DIR: str(tmp_path)}
    supervisor.record_event(event("session", tmp_path, error=error), scope)
    supervisor.record_event(event("other-session", tmp_path), scope)
    supervisor.record_event(event("session", tmp_path.parent), scope)
    supervisor.record_event(b"[" * (supervisor.MAX_EVENT_BYTES + 1), scope)
    assert not list(tmp_path.iterdir())


def test_lifecycle_only_changes_owned_marker(monkeypatch, tmp_path, capsys):
    config = tmp_path / "bridge.json"
    config.write_text("preserve me")
    monkeypatch.setattr(supervisor.hermes_bridge, "config_path", lambda: config)
    assert supervisor.main(["status"]) == 0
    assert capsys.readouterr().out.strip() == "disabled"
    assert supervisor.main(["launch"]) == 2
    for command in ("enable", "enable", "disable", "enable", "uninstall", "uninstall"):
        assert supervisor.main([command]) == 0
    assert config.read_text() == "preserve me"
    assert list(tmp_path.iterdir()) == [config]


def test_supervised_rate_limit_only_offers_manual_review(monkeypatch, capsys, tmp_path):
    called = []
    monkeypatch.setattr(supervisor, "check_native_login", lambda env: None)
    monkeypatch.setattr(supervisor.hermes_bridge, "config_path", lambda: tmp_path / "bridge.json")
    assert supervisor.main(["enable"]) == 0
    monkeypatch.setenv(supervisor.hermes_bridge.KEY_ENV, "test-key")

    def launch(args, env, settings):
        called.append(args)
        assert supervisor.hermes_bridge.KEY_ENV not in env
        hook = settings["hooks"]["StopFailure"][0]["hooks"][0]
        assert hook["args"][-1] == "hook"
        payload = event(args[-1], Path.cwd(), error_details="private prompt details")
        supervisor.record_event(payload, env)
        supervisor.record_event(payload, env)
        assert (Path(env[supervisor.EVENT_DIR]) / "rate-limit").read_bytes() == b""
        return 7

    monkeypatch.setattr(supervisor.hermes_bridge, "launch", launch)
    assert supervisor.main(["launch"]) == 7
    output = capsys.readouterr().err
    assert len(called) == 1
    assert "rate limit" in output
    assert called[0][-1] in output
    assert "private prompt details" not in output

@pytest.mark.parametrize("url", ["http://localhost:8319", "http://127.0.0.1:8319/path",
    "https://remote.example", "http://127.0.0.1.evil:8319", "http://user@127.0.0.1:8319",
    "http://127.0.0.1:bogus", "http://127.0.0.1:0", "http://127.0.0.1:8319;cmd"])
def test_external_services_never_start_local_process(url, tmp_path, monkeypatch):
    monkeypatch.setattr(supervisor.local_router, "start_process", lambda *_: pytest.fail("unexpected launch"))
    with pytest.raises(ValueError):
        supervisor.local_router.ensure_local(url, tmp_path)


def test_disabled_check_route_has_no_side_effects(tmp_path, monkeypatch):
    monkeypatch.setattr(supervisor.hermes_bridge, "config_path", lambda: tmp_path / "bridge.json")
    monkeypatch.setattr(supervisor, "check_route", lambda *_: pytest.fail("unexpected probe"))
    assert supervisor.main(["check-route", "--start-local"]) == 2
    assert not list(tmp_path.iterdir())


def test_start_lock_and_interrupted_start_leave_shared_service_alone(tmp_path, monkeypatch):
    manager = supervisor.local_router
    with manager.startup_lock(tmp_path), pytest.raises(ValueError, match="progress"):
        manager.ensure_local("http://127.0.0.1:8319", tmp_path)
    monkeypatch.setattr(manager, "listening", lambda _: False)
    def cancel(_):
        raise KeyboardInterrupt
    monkeypatch.setattr(manager, "start_process", cancel)
    with pytest.raises(KeyboardInterrupt):
        manager.ensure_local("http://127.0.0.1:8319", tmp_path)
    assert not list(tmp_path.iterdir())


def test_invalid_health_never_receives_key_or_starts_another_process(tmp_path, monkeypatch):
    from http.server import HTTPServer, BaseHTTPRequestHandler
    import threading
    headers = []
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            headers.append(self.headers.get("Authorization"))
            self.send_response(302)
            self.send_header("Location", "/other")
            self.end_headers()
    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.handle_request, daemon=True)
        thread.start()
        monkeypatch.setattr(supervisor.local_router, "start_process", lambda *_: pytest.fail("unexpected launch"))
        with pytest.raises(ValueError, match="listener"):
            supervisor.local_router.ensure_local(f"http://127.0.0.1:{server.server_port}", tmp_path)
        thread.join(5)
    assert headers == [None]


def test_native_install_start_authenticated_reuse_and_uninstall(tmp_path, monkeypatch, capsys):
    import http.client
    import shutil
    import socket
    import subprocess
    import sys
    import textwrap

    install = tmp_path / "Hermes tést"
    install.mkdir()
    for script in ("start.ps1", "hermes-router"):
        shutil.copy(supervisor.local_router.INSTALL / script, install)
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(install / "venv")], check=True)
    (install / ".env").write_text("ADMIN_API_KEY=example-admin\nPROXY_API_KEYS=example-app\n")
    (install / "router.py").write_text(textwrap.dedent("""
        import json, os
        from http.server import HTTPServer, BaseHTTPRequestHandler
        assert not os.environ.get("HERMES_ROUTER_API_KEY") and not os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/health":
                    assert not self.headers.get("Authorization")
                    data = {"status":"ok", "providers":[], "readiness":{}}
                elif self.path == "/stop-test":
                    self.send_response(200)
                    self.end_headers()
                    self.server.running = False
                    return
                else:
                    assert self.headers["Authorization"] == "Bearer example-app"
                    if self.path == "/v1/bridge-info":
                        data = {"version":1, "responses":"stateless", "claude_messages":"/claude/v1/messages"}
                    elif self.path == "/claude/v1/client-config":
                        data = {"model":{"id":"hermes-router", "max_input_tokens":1000, "max_output_tokens":200,
                                         "context_window":1200, "capabilities":{"tool_calling":True}}}
                    else:
                        raise AssertionError(self.path)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(data).encode())
        server = HTTPServer((os.environ["HOST"], int(os.environ["PORT"])), Handler)
        server.running = True
        server.timeout = 3
        import time
        end = time.monotonic() + 60
        while server.running and time.monotonic() < end:
            server.handle_request()
    """))
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    config = tmp_path / "bridge.json"
    monkeypatch.setattr(supervisor.local_router, "INSTALL", install)
    monkeypatch.setattr(supervisor.hermes_bridge, "config_path", lambda: config)
    monkeypatch.setenv(supervisor.hermes_bridge.KEY_ENV, "example-app")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "example-native-secret")
    supervisor.hermes_bridge.save_config(config, f"http://127.0.0.1:{port}", "hermes-router")
    assert supervisor.main(["enable"]) == 0
    try:
        assert supervisor.main(["check-route", "--start-local"]) == 3
        assert supervisor.main(["check-route", "--start-local"]) == 3
        assert supervisor.main(["uninstall"]) == 0
        assert supervisor.local_router.listening(port)
        output = capsys.readouterr().out
        assert "started" in output and "reused" in output and "Paid session launch is disabled" in output
        assert "example-app" not in output and "example-native-secret" not in output
    finally:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
        try:
            conn.request("GET", "/stop-test")
            conn.getresponse().read()
        except OSError:
            pass
        finally:
            conn.close()

@pytest.mark.parametrize("method", ["api_key", "api_key_helper", "third_party", "none", "oauth_token", None])
def test_only_verified_native_login_can_start(monkeypatch, method):
    from types import SimpleNamespace
    monkeypatch.setattr(supervisor.hermes_bridge, "executable_argv", lambda args: args)
    monkeypatch.setattr(supervisor.subprocess, "run", lambda *a, **kw:
                        SimpleNamespace(stdout=json.dumps({"authMethod": method}).encode(), returncode=0))
    with pytest.raises(ValueError, match="native claude.ai"):
        supervisor.check_native_login({})
