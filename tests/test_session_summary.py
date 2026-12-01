import json
from unittest.mock import Mock

from flask import Blueprint, Flask
import pytest

import router
from session_api import register_session_routes
from session_store import SessionStore
from session_summary import replay, selection_request, validate_selection


def test_extracts_preserve_role_tool_boundaries_and_reject_invented_text():
    messages = [{"role": "user", "content": "Do not deploy"}, {"role": "assistant", "content": "OK"},
                {"role": "user", "content": "check status"},
                {"role": "assistant", "content": None, "tool_calls": [{"id": "tool"}]},
                {"role": "tool", "content": "secret tool result"}]
    end, allowed, prompt = selection_request(messages, None, [], 2048, 4096)
    assert end == 2 and allowed == {0, 1}
    assert "secret tool result" not in str(prompt)
    for raw in ('[false]', '["Deploy now"]', '[2]', '[0, 0]', '[]', '{}'):
        with pytest.raises(ValueError):
            validate_selection(raw, allowed)
    restored = replay(messages, {"covered_messages": end, "message_indices": [0]})
    assert restored[2:] == messages[2:]
    assert json.loads(restored[1]["content"]) == [{"message": 0, "speaker": "user", "quote": "Do not deploy"}]
    assert selection_request([{"role": "system", "content": "preserve"}] + messages, None, [], 2048, 4096) is None


def test_summary_routing_accounting_restart_and_failed_main(tmp_path, monkeypatch):
    def client():
        store = SessionStore(tmp_path / "sessions.db")
        app = Flask(__name__)
        api = Blueprint("sessions", __name__)
        register_session_routes(api, store, router._auth_check, router._caller_token, router._managed_session_completion)
        app.register_blueprint(api, url_prefix="/v1/sessions")
        return app.test_client()

    providers = [{"name": name, "model": model, "models": [model], "base_url": "http://" + name, "keys": ["key"]}
                 for name, model in [("primary", "gpt-4o"), ("selector", "gpt-4o-mini")]]
    candidates = [{"provider": provider, "model": provider["model"], "list_index": i}
                  for i, provider in enumerate(providers)]
    config = {"context_window": 0, "model_limits": {p["name"] + "::" + p["model"]: {
        "context_window": 1100, "max_output_tokens": 128} for p in providers}}
    monkeypatch.setattr(router, "_CONTEXT_CONFIG", config)
    monkeypatch.setattr(router, "PROVIDERS", providers)
    monkeypatch.setattr(router, "_ordered_providers", lambda *args: list(candidates))
    monkeypatch.setattr(router, "pool", Mock(key_count=Mock(return_value=1), get_key=Mock(return_value="key")))
    monkeypatch.setattr(router, "stats", Mock(breaker_open=Mock(return_value=False)))
    monkeypatch.setenv("HR_SESSION_SUMMARY_MODEL", "selector::gpt-4o-mini")
    calls = []
    fail_primary = False
    rate_limited = False

    def forward(url, **kwargs):
        payload = kwargs["json"]
        messages = payload["messages"]
        calls.append((url, messages))
        if messages[0]["role"] == "system" and messages[0]["content"].startswith("Select"):
            assert "selector" in url and "tools" not in payload
            indices = [row["message"] for row in json.loads(messages[1]["content"])]
            assert 0 in indices
            content = "[0]"
        else:
            content = "hello"
            if rate_limited and "primary" in url:
                return Mock(status_code=429, headers={"Retry-After": "1"})
            if fail_primary:
                # Neither eligible main candidate can supply a committed answer.
                return Mock(status_code=200, json=Mock(return_value={"choices": []}))
        return Mock(status_code=200, json=Mock(return_value={"model": payload["model"], "usage": {
            "prompt_tokens": 100, "completion_tokens": 5, "total_tokens": 105},
            "choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}]}))
    monkeypatch.setattr(router._HTTP, "post", forward)
    c = client()
    headers = {"Authorization": "Bearer sk-test"}
    sid = c.post("/v1/sessions", headers=headers, json={}).json["id"]
    url = f"/v1/sessions/{sid}/messages"
    def send(key, content="next", context="summarize"):
        return c.post(url, headers={**headers, "Idempotency-Key": key},
                      json={"content": content, "max_tokens": 20, "context": context})
    assert send("decision", "Keep staging separate").status_code == 200
    assert send("long", "x" * 803).status_code == 200
    assert send("reject", context="reject").status_code == 400
    monkeypatch.setitem(router.KEY_MODEL_SCOPE, "sk-test", {"gpt-4o"})
    before = len(calls)
    assert send("forbidden").json["error"] == "session_summary_model_unavailable"
    assert len(calls) == before
    monkeypatch.delitem(router.KEY_MODEL_SCOPE, "sk-test")
    with monkeypatch.context() as denied:
        denied.setattr(router.key_usage, "reserve", lambda *args: (None, 30, "tokens_per_day"))
        assert send("quota").status_code == 429
        assert len(calls) == before
    fail_primary = True
    assert send("failed").status_code >= 400
    failed = c.get(url, headers=headers).json["data"][-1]
    cp = failed["checkpoint"]
    assert failed["state"] == "failed"
    assert cp["covered_messages"] == 4 and cp["message_indices"] == [0]
    assert cp["usage_source"] == "reported" and cp["usage"]["total_tokens"] == 105
    assert cp["cost_usd"] > 0 and cp["generated_on_turn"] == failed["id"]
    fail_primary = False
    rate_limited = True
    before_resume = len(calls)
    c = client()
    result = send("resume")
    assert result.status_code == 200 and result.json["checkpoint"] == cp
    assert len(calls) == before_resume + 2 and "Keep staging separate" in str(calls[-1])
    assert result.json["provider"] == "selector" and calls[-2][1] == calls[-1][1]
    assert "x" * 803 not in str(calls[-1])
    assert send("resume").json == result.json and len(calls) == before_resume + 2
    assert c.get(url, headers=headers).json["data"][1]["input"] == "x" * 803
    reopened = SessionStore(tmp_path / "sessions.db")
    usage = reopened.overview("sk-test", sid)
    assert usage["checkpoints"] == 1 and usage["checkpoint_tokens"] == 105
    assert usage["checkpoint_cost_usd"] == cp["cost_usd"]
    assert reopened.activity_counts()[2] == 1
