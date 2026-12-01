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


def test_supervised_rate_limit_only_offers_manual_review(monkeypatch, capsys):
    called = []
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
