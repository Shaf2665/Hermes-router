"""Private provider tool turns survive ordinary SDK call/result round trips."""
import copy
import json
from unittest.mock import Mock

import pytest

import router
import tool_continuation as tc


HOSTS = {"deepseek": "api.deepseek.com", "kimi": "api.kimi.com",
         "gemini": "generativelanguage.googleapis.com", "anthropic": "api.anthropic.com"}
MODELS = {"deepseek": "deepseek-v4-pro", "kimi": "kimi-for-coding",
          "gemini": "gemini-2.5-flash", "anthropic": "claude-sonnet-4-5"}
TOOLS = [{"type": "function", "function": {"name": "weather", "parameters": {"type": "object"}}}]
SECRET = "private-தமிழ்"
CALL = {"id": "upstream-id", "type": "function", "function": {"name": "weather", "arguments": "{}"}}


def provider(name):
    return {"name": name, "model": MODELS[name], "base_url": "https://" + HOSTS[name] + "/v1",
            "protocol": "anthropic" if name == "anthropic" else "openai",
            "keys": ["first", "rotated"]}


def event(obj):
    return ("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode()


def fixture_response(name, streaming, last=False):
    resp = Mock(status_code=200)
    if name == "anthropic":
        blocks = [{"type": "thinking", "thinking": SECRET, "signature": "signed"},
                  {"type": "redacted_thinking", "data": SECRET},
                  {"type": "tool_use", "id": CALL["id"], "name": "weather", "input": {}}]
        if last:
            blocks = [{"type": "text", "text": "Sunny"}]
        reason = "end_turn" if last else "tool_use"
        resp.json.return_value = {"model": MODELS[name], "content": blocks, "stop_reason": reason}
        events = [{"type": "message_start", "message": {"model": MODELS[name]}}]
        for index, block in enumerate(blocks):
            base = block if block["type"] != "thinking" else {"type": "thinking", "thinking": ""}
            events.append({"type": "content_block_start", "index": index, "content_block": base})
            if block["type"] == "thinking":
                for key in ("thinking", "signature"):
                    events.append({"type": "content_block_delta", "index": index,
                                   "delta": {"type": key + "_delta", key: block[key]}})
            if block["type"] == "tool_use":
                events.append({"type": "content_block_delta", "index": index,
                               "delta": {"type": "input_json_delta", "partial_json": "{}"}})
            events.append({"type": "content_block_stop", "index": index})
        events.extend([{"type": "message_delta", "delta": {"stop_reason": reason}}, {"type": "message_stop"}])
        wire = b"".join(map(event, events))
    else:
        msg = {"role": "assistant", "content": None, "tool_calls": [copy.deepcopy(CALL)]}
        if name == "gemini":
            msg["tool_calls"][0]["extra_content"] = {"google": {"thought_signature": SECRET}}
        else:
            msg["reasoning_content"] = SECRET
        if last:
            msg = {"role": "assistant", "content": "Sunny"}
        reason = "stop" if last else "tool_calls"
        resp.json.return_value = {"model": MODELS[name], "choices": [{"message": msg, "finish_reason": reason}]}
        wire = event({"choices": [{"delta": msg}]}) + event({"choices": [{"delta": {}, "finish_reason": reason}]}) + b"data: [DONE]\n\n"
    if streaming:
        resp.iter_content.return_value = iter(bytes([x]) for x in wire)
    return resp


@pytest.fixture
def route(monkeypatch):
    ordered, sent = [], []
    monkeypatch.setattr(router, "request_log", router.RequestRingBuffer())
    monkeypatch.setattr(router, "_continuations", tc.Vault())
    monkeypatch.setattr(router, "_ordered_providers", lambda *_: [
        {"provider": p, "model": p["model"], "list_index": i} for i, p in enumerate(ordered)])
    def key(_name, _model, allowed=None):
        return allowed[0] if allowed else ("rotated" if sent else "first")
    monkeypatch.setattr(router, "pool", Mock(key_count=Mock(return_value=2), get_key=Mock(side_effect=key)))
    monkeypatch.setattr(router, "stats", Mock(breaker_open=Mock(return_value=False)))
    monkeypatch.setattr(router, "_model_supports_tools", lambda *_: True)
    monkeypatch.setattr(router.cache, "get", Mock(side_effect=AssertionError("private cache lookup")))
    monkeypatch.setattr(router.cache, "set", Mock(side_effect=AssertionError("private cache write")))

    def upstream(url, **kw):
        name = next(k for k, host in HOSTS.items() if host in url)
        sent.append((name, kw))
        return fixture_response(name, kw["stream"], len(sent) > 1)

    monkeypatch.setattr(router._HTTP, "post", upstream)
    return ordered, sent


def start(ordered, name, streaming):
    ordered.append(provider(name))
    payload = {"model": "hermes-router", "messages": [{"role": "user", "content": "Weather?"}],
               "tools": TOOLS, "stream": streaming, "max_tokens": 4096}
    result = router._route_completion(payload, streaming)
    if streaming:
        wire = b"".join(result[1])
        assert SECRET not in wire.decode()
        message = json.loads(wire.splitlines()[0][6:])["choices"][0]["delta"]
    else:
        assert result[0] == "json"
        message = result[1]["choices"][0]["message"]
    assert SECRET not in json.dumps(message, ensure_ascii=False)
    ref = message["tool_calls"][0]["id"]
    assert ref.startswith(tc.PREFIX) and ref != CALL["id"]
    payload["messages"].extend([message, {"role": "tool", "tool_call_id": ref, "content": "sunny"}])
    return payload


@pytest.mark.parametrize("name", HOSTS)
@pytest.mark.parametrize("streaming", [False, True])
def test_provider_tool_turn_round_trip(route, name, streaming):
    ordered, sent = route
    with router.app.test_request_context(headers={"Authorization": "Bearer app-key",
                                                  "X-Hermes-Session-Affinity": "current"}):
        payload = start(ordered, name, streaming)
        ordered.insert(0, provider("kimi" if name != "kimi" else "deepseek"))
        result = router._route_completion(payload, False)
        assert result[0] == "json" and result[1]["choices"][0]["message"]["content"] == "Sunny"
        assert [p for p, _ in sent] == [name, name]
        second = sent[1][1]
        assert second.get("allow_redirects") is False
        if name in {"anthropic", "gemini"}:
            assert second["headers"] == sent[0][1]["headers"]
        else:
            assert second["headers"] != sent[0][1]["headers"]
        messages = second["json"]["messages"]
        if name == "anthropic":
            assert messages[1]["content"] == fixture_response(name, False).json()["content"]
            assert messages[2]["content"][0]["tool_use_id"] == CALL["id"]
        else:
            if name == "gemini":
                assert messages[1]["tool_calls"][0]["extra_content"]["google"]["thought_signature"] == SECRET
            else:
                assert messages[1]["reasoning_content"] == SECRET
            assert messages[1]["tool_calls"][0]["id"] == messages[2]["tool_call_id"] == CALL["id"]
        assert router._route_completion(payload, False)[0] == "error"
        assert len(sent) == 2


@pytest.mark.parametrize("change", ["owner", "session", "prefix", "model", "endpoint", "tools",
                                     "assistant", "result", "missing", "duplicate", "expired", "budget"])
def test_invalid_reference_fails_before_forward(route, change):
    ordered, sent = route
    headers = {"Authorization": "Bearer app", "X-Hermes-Session-Affinity": "first"}
    with router.app.test_request_context(headers=headers):
        payload = start(ordered, "deepseek", False)
    msgs = payload["messages"]
    if change == "owner":
        headers["Authorization"] = "Bearer other"
    elif change == "session":
        headers["X-Hermes-Session-Affinity"] = "second"
    elif change == "prefix":
        msgs[0]["content"] = "Elsewhere"
    elif change in {"model", "endpoint"}:
        ordered[0]["model" if change == "model" else "base_url"] = "other"
    elif change == "tools":
        payload["tools"] = []
    elif change == "assistant":
        msgs[1]["tool_calls"][0]["function"]["name"] = "other"
    elif change == "result":
        msgs[-1]["tool_call_id"] += "other"
    elif change == "missing":
        msgs.pop()
    elif change == "duplicate":
        msgs.append(msgs[-1])
    elif change == "expired":
        next(iter(router._continuations.turns.values())).expires = 0
    with router.app.test_request_context(headers=headers):
        if change == "budget":
            router.g.caller_limits = {"cost_per_day": 1}
        assert router._route_completion(payload, False)[0] == "error"
    assert len(sent) == 1


def test_cancellation_invalidates_streamed_reference(route):
    ordered, sent = route
    ordered.append(provider("gemini"))
    payload = {"messages": [{"role": "user", "content": "Weather?"}], "tools": TOOLS}
    result = router._route_completion(payload, True)
    message = json.loads(next(result[1]).splitlines()[0][6:])["choices"][0]["delta"]
    result[1].close()
    ref = message["tool_calls"][0]["id"]
    payload["messages"].extend([message, {"role": "tool", "tool_call_id": ref, "content": "result"}])
    assert router._route_completion(payload, False)[0] == "error"
    assert not router._continuations.turns and len(sent) == 1


@pytest.mark.parametrize("data", [
    {"messages": [{"role": "assistant", "reasoning_content": SECRET}]},
    {"reasoning_content": SECRET},
    {"messages": [], "input": [{"type": "reasoning", "encrypted_content": SECRET}]},
    {"extra_content": {"google": {"thought_signature": SECRET}}},
])
def test_untrusted_legacy_state_never_reaches_a_destination(route, data):
    ordered, sent = route
    ordered.extend(map(provider, HOSTS))
    assert router._route_completion(data, False)[0] == "error"
    assert not sent


def test_private_echo_skips_cache_and_discards_legacy_entry(tmp_path):
    path = tmp_path / "cache.db"
    cache = router.ResponseCache(persist=True, db_path=str(path))
    payload = {"messages": [{"role": "user", "content": "hello"}]}
    response = {"choices": [{"message": {"content": "answer", "reasoning_content": "private"}}]}
    cache.set(payload, response)
    assert cache.get(payload) is None
    cache._db_upsert(cache._hash(payload), response, router.time.time(), "", None)
    cache.close_store()
    cache = router.ResponseCache(persist=True, db_path=str(path))
    assert cache.get(payload) is None
    assert cache._db.execute("SELECT count(*) FROM cache").fetchone()[0] == 0
    cache.close_store()

@pytest.mark.parametrize("session", [False, True])
def test_text_only_deepseek_answer_restores_for_origin_without_leaking(route, monkeypatch, session):
    ordered, sent = route
    ordered.append(provider("deepseek"))
    original_post = router._HTTP.post

    def upstream(url, **kw):
        resp = original_post(url, **kw)
        if len(sent) == 1:
            resp.json.return_value = {"choices": [{"message": {"role": "assistant", "content": "Hello",
                "reasoning_content": SECRET}, "finish_reason": "stop"}]}
        return resp

    monkeypatch.setattr(router._HTTP, "post", upstream)
    headers = {"X-Hermes-Session-Affinity": "same-session"} if session else {}
    with router.app.test_request_context(headers=headers):
        payload = {"messages": [{"role": "user", "content": "Hi"}], "tools": TOOLS}
        first = router._route_completion(payload, False)[1]["choices"][0]["message"]
        assert "reasoning_content" not in first and first["hermes_continuation"].startswith(tc.PREFIX)
        if session:
            first.pop("hermes_continuation")
        payload["messages"].extend([first, {"role": "user", "content": "Now the weather?"}])
        router._route_completion(payload, False)
        restored = sent[1][1]["json"]["messages"][1]
        assert restored["reasoning_content"] == SECRET and "hermes_continuation" not in restored
        ordered[:] = [provider("gemini")]
        router._route_completion(payload, False)
        portable = sent[2][1]["json"]["messages"][1]
        assert portable == {"role": "assistant", "content": "Hello"}


def test_multistep_parallel_pairs_preserve_each_original_id(route, monkeypatch):
    ordered, sent = route
    original_post = router._HTTP.post

    def upstream(url, **kw):
        resp = original_post(url, **kw)
        if len(sent) == 2:
            msg = {"role": "assistant", "content": "", "reasoning_content": "second private step",
                   "tool_calls": [{**CALL, "id": "upstream-2"}, {**CALL, "id": "upstream-3"}]}
            resp.json.return_value = {"choices": [{"message": msg, "finish_reason": "tool_calls"}]}
        return resp

    monkeypatch.setattr(router._HTTP, "post", upstream)
    payload = start(ordered, "deepseek", False)
    msg = router._route_completion(payload, False)[1]["choices"][0]["message"]
    payload["messages"].append(msg)
    for call in reversed(msg["tool_calls"]):
        payload["messages"].append({"role": "tool", "tool_call_id": call["id"], "content": "result"})
    assert router._route_completion(payload, False)[0] == "json"
    history = sent[-1][1]["json"]["messages"]
    assert history[1]["reasoning_content"] == SECRET
    assert history[3]["reasoning_content"] == "second private step"
    assert [m["tool_call_id"] for m in history[4:]] == ["upstream-3", "upstream-2"]


def test_restored_state_counts_toward_context_before_dispatch(route, monkeypatch):
    ordered, sent = route
    payload = start(ordered, "deepseek", False)
    monkeypatch.setattr(router, "_context_limits", lambda *_: {"context_window": 4150, "max_output_tokens": 4096})
    assert router._route_completion(payload, False)[0] == "error"
    assert len(sent) == 1


def test_managed_transcript_contains_only_public_tool_id(route, tmp_path):
    from flask import Blueprint
    from session_api import register_session_routes
    from session_store import SessionStore

    ordered, sent = route
    ordered.append(provider("anthropic"))
    db = tmp_path / "session.db"
    store = SessionStore(db)
    app = router.Flask(__name__)
    api = Blueprint("private_tool_sessions", __name__)

    def infer(_key, history, max_tokens, _context, tools, stream):
        result = router._route_completion({"messages": history, "tools": tools, "max_tokens": max_tokens}, stream)
        assert result[0] == "json"
        msg = result[1]["choices"][0]["message"]
        return {"content": msg.get("content"), **({"tool_calls": msg["tool_calls"]} if msg.get("tool_calls") else {})}, None

    register_session_routes(api, store, lambda: None, lambda: "owner", infer)
    app.register_blueprint(api, url_prefix="/v1/sessions")
    client = app.test_client()
    session_id = client.post("/v1/sessions", json={}).json["id"]
    path = f"/v1/sessions/{session_id}/messages"
    tool = {"type": "function", "name": "weather", "parameters": {"type": "object"}}
    first = client.post(path, headers={"Idempotency-Key": "first"}, json={"content": "Weather?", "max_tokens": 4096, "tools": [tool]})
    assert first.status_code < 300, first.json
    transcript = client.get(path).json
    ref = transcript["data"][0]["output"]["tool_calls"][0]["id"]
    assert ref.startswith(tc.PREFIX) and SECRET not in json.dumps(transcript, ensure_ascii=False)
    second = client.post(path, headers={"Idempotency-Key": "second"}, json={"tool_results": [{"call_id": ref, "content": "sunny"}],
                                     "max_tokens": 4096, "tools": [tool]})
    assert second.status_code < 300, second.json
    assert sent[-1][1]["json"]["messages"][1]["content"][0]["thinking"] == SECRET
    for file in tmp_path.glob("session.db*"):
        assert SECRET.encode() not in file.read_bytes() and json.dumps(SECRET)[1:-1].encode() not in file.read_bytes()


@pytest.mark.parametrize("name", ["anthropic", "gemini"])
def test_signed_state_cannot_move_to_replacement_upstream_account(route, name):
    ordered, sent = route
    payload = start(ordered, name, False)
    ordered[0]["keys"] = ["rotated"]
    assert router._route_completion(payload, False)[0] == "error"
    assert len(sent) == 1
    # No dispatch took place. Returning the original credential allows a retry.
    ordered[0]["keys"].append("first")
    assert router._route_completion(payload, False)[0] == "json"

@pytest.mark.parametrize("name", HOSTS)
def test_explicit_reasoning_preserves_tools(route, monkeypatch, name):
    ordered, sent = route
    if name == "kimi":
        monkeypatch.setitem(MODELS, "kimi", "kimi-k3")
    with router.app.test_request_context(headers={"X-Hermes-Reasoning": "low"}):
        payload = start(ordered, name, False)
        assert router._route_completion(payload, False)[0] == "json"
        assert len(sent) == 2
        field = "thinking" if name in {"anthropic", "deepseek"} else "reasoning_effort"
        assert sent[0][1]["json"][field] == sent[1][1]["json"][field]

@pytest.mark.parametrize("endpoint", ["/v1/responses", "/v1/messages"])
def test_native_client_wire_ids_round_trip(route, monkeypatch, endpoint):
    ordered, sent = route
    ordered.append(provider("anthropic"))
    monkeypatch.setattr(router, "_model_has_confirmed_tool_support", lambda *_: True)
    monkeypatch.setattr(router, "_context_limits", lambda *_: {"context_window": 128000, "max_output_tokens": 8192})
    headers = {"Authorization": "Bearer sk-test", "X-Hermes-Reasoning": "low"}
    client = router.app.test_client()
    if endpoint == "/v1/responses":
        tool = {"type": "function", "name": "weather", "parameters": {"type": "object"}}
        body = {"tools": [tool], "input": [{"role": "user", "content": "Weather?"}]}
    else:
        body = {"tools": [{"name": "weather", "input_schema": {"type": "object"}}],
                "messages": [{"role": "user", "content": "Weather?"}], "max_tokens": 4096}
    first = client.post(endpoint, headers=headers, json=body)
    assert first.status_code == 200, first.json
    assert first.headers["Cache-Control"] == "no-store"
    if endpoint == "/v1/responses":
        call = first.json["output"][0]
        body["input"].extend([call, {"type": "function_call_output", "call_id": call["call_id"], "output": "sunny"}])
    else:
        content = first.json["content"]
        body["messages"].extend([{"role": "assistant", "content": content}, {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": content[0]["id"], "content": "sunny"}]}])
    second = client.post(endpoint, headers=headers, json=body)
    assert second.status_code == 200, second.json
    assert "Sunny" in second.text and SECRET not in second.text
    assert sent[1][1]["json"]["messages"][1]["content"][0]["thinking"] == SECRET


def test_invalid_streamed_tool_arguments_emit_no_reference(route, monkeypatch):
    ordered, _ = route
    ordered.append(provider("deepseek"))
    msg = {"reasoning_content": SECRET, "tool_calls": [{**CALL, "function": {"name": "weather", "arguments": "{"}}]}
    wire = event({"choices": [{"delta": msg, "finish_reason": "tool_calls"}]}) + b"data: [DONE]\n\n"
    resp = Mock(status_code=200, iter_content=Mock(return_value=[wire]))
    monkeypatch.setattr(router._HTTP, "post", Mock(return_value=resp))
    result = router._route_completion({"messages": [{"role": "user", "content": "Weather?"}], "tools": TOOLS}, True)
    public = b"".join(result[1]).decode()
    assert "reasoning_incomplete" in public and tc.PREFIX not in public and SECRET not in public
    assert not router._continuations.turns
