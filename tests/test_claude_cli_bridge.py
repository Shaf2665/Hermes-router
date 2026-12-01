"""Opt-in official Claude CLI protocol check using a loopback provider stub."""
import json
import os
import shutil
import subprocess
import threading

import pytest
from werkzeug.serving import make_server
import router
from test_cli_bridge import bridge, LIMITS

pytestmark = pytest.mark.skipif(os.environ.get("HERMES_RUN_CLAUDE_SMOKE") != "1" or not shutil.which("claude"),
                                reason="opt-in local Claude binary compatibility check")


def test_installed_claude_accepts_messages_and_resumes_history(monkeypatch, tmp_path):
    monkeypatch.setattr(router, "request_log", router.RequestRingBuffer(50))
    received = []
    def route(payload, streaming, _namespace):
        assert router.g.claude_only and router.g.strict_client_tools
        received.append(payload)
        if not streaming:
            return ("json", {"id": "chatcmpl_test", "model": "claude-test", "choices": [
                {"message": {"role": "assistant", "content": "BRIDGE_OK"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2}})
        def stream():
            for event in [
                {"id": "chatcmpl_test", "model": "claude-test", "choices": [{"index": 0, "delta": {"content": "BRIDGE_OK"}, "finish_reason": None}]},
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
                {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 2}},
            ]:
                yield ("data: " + json.dumps(event) + "\n\n").encode()
            yield b"data: [DONE]\n\n"
        return ("stream", stream(), "test")
    monkeypatch.setattr(router, "_route_completion", route)
    server = make_server("127.0.0.1", 0, router.app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    config = {"url": "http://127.0.0.1:" + str(server.server_port), "model": "hermes-router"}
    env, settings = bridge.child_environment("claude", config, LIMITS, "sk-test")
    env["CLAUDE_CONFIG_DIR"] = str(tmp_path / "client-state")
    env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
    path = tmp_path / "settings.json"
    path.write_text(json.dumps(settings))  # synthetic key only, never a user credential
    base = bridge.executable_argv(bridge.command_for("claude", config, LIMITS))
    try:
        first = subprocess.run([*base, "--settings", str(path), "--output-format", "json", "--max-turns", "1", "-p", "Say BRIDGE_OK without tools"],
                               env=env, cwd=tmp_path, capture_output=True, text=True, input="", timeout=60)
        if first.returncode:
            pytest.fail(first.stdout[-8000:] + "\n" + first.stderr[-3000:])
        result = json.loads(first.stdout)
        assert result["result"] == "BRIDGE_OK" and not result.get("is_error")
        session = result["session_id"]
        resume = bridge.executable_argv(bridge.command_for("claude", config, LIMITS, resume=session))
        second = subprocess.run([*resume, "--settings", str(path), "--output-format", "json", "--max-turns", "1", "-p", "Say it again"],
                                env=env, cwd=tmp_path, capture_output=True, text=True, input="", timeout=60)
        if second.returncode:
            pytest.fail(second.stdout[-8000:] + "\n" + second.stderr[-3000:])
        assert json.loads(second.stdout)["result"] == "BRIDGE_OK"
        assert any(any(m.get("role") == "assistant" and "BRIDGE_OK" in str(m.get("content"))
                       for m in p["messages"]) for p in received)
    finally:
        server.shutdown()
        thread.join(timeout=5)

def test_installed_claude_rate_limit_runs_only_session_hook(tmp_path, monkeypatch, capsys):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from pathlib import Path
    import time
    from test_claude_supervisor import supervisor

    seen = []
    class Stub(BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append(self.path)
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(429)
            self.send_header("Content-Type", "application/json")
            self.send_header("x-should-retry", "false")
            self.end_headers()
            self.wfile.write(b'{"type":"error","error":{"type":"rate_limit_error","message":"Rate limit reached"}}')

    with ThreadingHTTPServer(("127.0.0.1", 0), Stub) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("APPDATA", str(tmp_path))
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "client"))
        monkeypatch.setenv("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1")
        monkeypatch.setattr(supervisor, "check_native_login", lambda env: None)
        assert supervisor.main(["enable"]) == 0
        def run_cli(args, env, settings):
            url = f"http://127.0.0.1:{server.server_port}"
            env.update(ANTHROPIC_BASE_URL=url, ANTHROPIC_API_KEY="test",
                       CLAUDE_CODE_OAUTH_TOKEN="", ANTHROPIC_AUTH_TOKEN="")
            path = tmp_path / "settings.json"
            path.write_text(json.dumps(settings))
            command = bridge.executable_argv(args)
            # Keep stdin open as an interactive terminal would. On POSIX the
            # print-mode client can tear down outstanding hooks immediately at EOF.
            command += ["--settings", str(path), "--max-turns", "1", "-p", "--verbose",
                        "--input-format", "stream-json", "--output-format", "stream-json"]
            with subprocess.Popen(command, env=env, cwd=tmp_path, stdin=subprocess.PIPE,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True) as client:
                try:
                    client.stdin.write(json.dumps({"type": "user", "message": {"role": "user", "content": "test"}}) + "\n")
                    client.stdin.flush()
                    deadline = time.monotonic() + 30
                    marker = Path(env[supervisor.EVENT_DIR]) / "rate-limit"
                    while not marker.exists() and client.poll() is None and time.monotonic() < deadline:
                        time.sleep(.05)
                    client.stdin.close()
                    return client.wait(timeout=10)
                finally:
                    if client.poll() is None:
                        client.kill()
        monkeypatch.setattr(supervisor.hermes_bridge, "launch", run_cli)
        try:
            supervisor.main(["launch"])
            assert any(path.startswith("/v1/messages") for path in seen)
            assert "claude --resume " in capsys.readouterr().err
        finally:
            server.shutdown()
            thread.join(5)
