"""Loopback subprocess used by test_claude_supervisor on each native OS."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import threading
import time

assert not os.environ.get("HERMES_ROUTER_API_KEY")
assert not os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")
release = threading.Event()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/health":
            assert not self.headers.get("Authorization")
            data = {"status": "ok", "providers": [], "readiness": {}}
        elif self.path in ("/stream", "/release-stream", "/stop-test"):
            self.send_response(200)
            self.end_headers()
            if self.path == "/stream":
                self.wfile.write(b"first\n")
                self.wfile.flush()
                if release.wait(10):
                    self.wfile.write(b"last\n")
            elif self.path == "/release-stream":
                release.set()
            else:
                self.server.running = False
            return
        else:
            assert self.headers["Authorization"] == "Bearer example-app"
            if self.path == "/v1/bridge-info":
                data = {"version": 1, "responses": "stateless", "claude_messages": "/claude/v1/messages"}
            elif self.path == "/claude/v1/client-config":
                data = {"model": {"id": "hermes-router", "max_input_tokens": 1000, "max_output_tokens": 200,
                                  "context_window": 1200, "capabilities": {"tool_calling": True}}}
            else:
                raise AssertionError(self.path)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())


with ThreadingHTTPServer((os.environ["HOST"], int(os.environ["PORT"])), Handler) as server:
    server.running = True
    server.timeout = 1
    deadline = time.monotonic() + 60
    while server.running and time.monotonic() < deadline:
        server.handle_request()
