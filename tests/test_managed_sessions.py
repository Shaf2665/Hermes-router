from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

from flask import Blueprint, Flask, request
import pytest

from session_api import register_session_routes
from session_store import SessionQuotaError, SessionStore


def client(store, infer=None):
    app = Flask(__name__)
    api = Blueprint("managed_sessions", __name__)

    def authenticate():
        if request.headers.get("Authorization") not in {"first", "second"}:
            return "", 401

    if infer is None:
        infer = lambda _key, history, _limit, _context, _tools, _stream: ({"content": history[-1]["content"]}, None)
    register_session_routes(api, store, authenticate, lambda: request.headers["Authorization"], infer)
    app.register_blueprint(api, url_prefix="/v1/sessions")
    return app.test_client()


def test_metadata_lifecycle_and_ownership(tmp_path):
    path = tmp_path / "sessions.db"
    first = {"Authorization": "first"}
    second = {"Authorization": "second"}
    base = "/v1/sessions"
    c = client(SessionStore(path))
    assert c.get(base).status_code == 401
    assert c.post(base, headers=first, json={"messages": []}).status_code == 400
    assert c.post(base, headers=first, json={"title": "\ud800"}).status_code == 400
    response = c.post(base, headers=first, json={"title": "Notes", "metadata": {"project": "web"}})
    assert response.status_code == 201
    assert response.headers["Cache-Control"] == "no-store"
    item = response.json
    assert "owner" not in item
    url = f"{base}/{item['id']}"
    c = client(SessionStore(path))
    assert c.get(url, headers=first).json == item
    assert c.get(base, headers=second).json["data"] == []
    assert c.get(url, headers=second).status_code == 404
    assert c.patch(url, headers=second, json={"title": "Other"}).status_code == 404
    assert c.delete(url, headers=second).status_code == 404
    updated = c.patch(url, headers=first, json={"title": "Updated"}).json
    assert updated["title"] == "Updated"
    assert updated["metadata"] == item["metadata"]
    assert c.delete(url, headers=first).status_code == 204
    assert c.get(url, headers=first).status_code == 404


def test_metrics_exclude_expired_sessions(tmp_path, monkeypatch):
    monkeypatch.setattr("session_store.time.time", lambda: 100)
    store = SessionStore(tmp_path / "sessions.db", ttl_seconds=5)
    item = store.create("private key", "private title", {})
    seq, _ = store.begin_turn("private key", item["id"], "retry", {"content": "private input"}, None)
    count, states, size = store.metrics()
    assert (count, states) == (1, {"pending": 1, "committed": 0, "failed": 0})
    assert size > 0
    store.finish_turn("private key", item["id"], seq)
    assert store.metrics()[1]["failed"] == 1
    monkeypatch.setattr("session_store.time.time", lambda: 105)
    assert store.metrics()[:2] == (0, {"pending": 0, "committed": 0, "failed": 0})


def test_expiry_pagination_and_atomic_quota(tmp_path, monkeypatch):
    monkeypatch.setattr("session_store.time.time", lambda: 100)
    store = SessionStore(tmp_path / "sessions.db", ttl_seconds=10, max_per_key=2)

    def create(_index):
        try:
            return store.create("app", "", {})
        except SessionQuotaError:
            return None

    with ThreadPoolExecutor(max_workers=4) as executor:
        items = [item for item in executor.map(create, range(8)) if item]
    assert len(items) == 2
    first = store.list("app", "", 1)
    second = store.list("app", first["next_cursor"], 1)
    assert second["next_cursor"] is None
    assert {first["data"][0]["id"], second["data"][0]["id"]} == {item["id"] for item in items}
    monkeypatch.setattr("session_store.time.time", lambda: 110)
    assert store.get("app", items[0]["id"]) is None
    assert store.create("app", "", {})


@pytest.mark.parametrize("enabled", ["0", "1"])
def test_router_registers_sessions_only_when_enabled(tmp_path, enabled):
    root = Path(__file__).resolve().parents[1]
    db = tmp_path / "sessions.db"
    result = subprocess.run(
        [sys.executable, "-c", """
import json
import router
client = router.app.test_client()
response = client.get('/v1/sessions', headers={'Authorization': 'Bearer sk-test'})
assert response.status_code == EXPECTED, response.status_code
toggle = '/v1/config/managed-sessions'
assert client.post(toggle, headers={'Authorization':'Bearer sk-test'}, json={'enabled': True}).status_code in (401, 403)
admin_headers = {'Authorization':'Bearer sk-test-admin'}
next_state = EXPECTED != 200
assert client.post(toggle, headers=admin_headers, json={'enabled': next_state}).json == {
    'enabled': next_state, 'restart_required': True}
assert router._env_read_line('HR_MANAGED_SESSIONS') == str(int(next_state))
if EXPECTED == 200:
    admin = {'Authorization': 'Bearer sk-test-admin'}
    app = {'Authorization': 'Bearer sk-test'}
    path = '/v1/config/session-limits'
    assert client.post(path, headers=app, json={'retention_days': 10}).status_code in (401, 403)
    assert client.post(path, headers=admin, json={'retention_days': 0}).status_code == 400
    assert client.post(path, headers=admin, json={'retention_days': 10}).json['retention_days'] == 10
    assert router.store.ttl_seconds == 864000
    assert router._env_read_line('HR_SESSION_RETENTION_DAYS') == '10'
    assert 'hermes_router_session_store_up 1' in client.get('/metrics', headers=admin).text
    assert client.get('/v1/sessions', headers=admin).status_code == 401
    created = client.post('/v1/sessions', headers=app, json={})
    assert created.status_code == 201
    sid = created.json['id']
    from unittest.mock import Mock
    provider = {'name': 'local', 'model': 'test', 'models': ['test'],
                'base_url': 'http://127.0.0.1:1', 'keys': ['test-key']}
    router.PROVIDERS = [provider]
    router._CONTEXT_CONFIG = {'context_window': 0, 'model_limits': {
        'local::test': {'context_window': 4096, 'max_output_tokens': 128}}}
    router._ordered_providers = lambda *args: [
        {'provider': provider, 'model': 'test', 'list_index': 0}]
    router.pool = Mock(key_count=Mock(return_value=1), get_key=Mock(return_value='test-key'))
    router.stats = Mock(breaker_open=Mock(return_value=False))
    inputs = []
    def forward(url, **kwargs):
        inputs.append(kwargs['json']['messages'])
        response = Mock(status_code=200)
        response.json.return_value = {'model': 'test', 'choices': [{
            'message': {'role': 'assistant', 'content': 'hello', 'reasoning_content': 'private'},
            'finish_reason': 'stop'}]}
        return response
    router._HTTP.post = forward
    for limit, token, content, status in ((300, 'bad', 'oversized', 400),
                                        (10, 'one', 'first', 200), (10, 'two', 'follow up', 200)):
        response = client.post('/v1/sessions/' + sid + '/messages',
                               headers={**app, 'Idempotency-Key': token},
                               json={'content': content, 'max_tokens': limit})
        assert response.status_code == status, response.json
        assert 'private' not in response.text
    assert len(inputs) == 2
    assert inputs[1] == [{'role': 'user', 'content': 'first'},
                         {'role': 'assistant', 'content': 'hello'},
                         {'role': 'user', 'content': 'follow up'}]
    router._CONTEXT_CONFIG = {'context_window': 0, 'model_limits': {
        'local::test': {'context_window': 220, 'max_output_tokens': 128}}}
    response = client.post('/v1/sessions/' + sid + '/messages',
                           headers={**app, 'Idempotency-Key': 'over-context'},
                           json={'content': 'new turn', 'max_tokens': 10})
    assert response.status_code == 400, response.json
    response = client.post('/v1/sessions/' + sid + '/messages',
                           headers={**app, 'Idempotency-Key': 'window'},
                           json={'content': 'new turn', 'max_tokens': 10, 'context': 'window'})
    assert response.status_code == 200, response.json
    assert response.json['omitted_turns'] == 2
    assert inputs[-1] == [{'role': 'user', 'content': 'new turn'}]
    router._CONTEXT_CONFIG["model_limits"]["local::test"]["context_window"] = 4096
    router._model_state[('local', 'test')] = {'supports_tools': True, 'tools_confirmed': True}
    tool_session = client.post('/v1/sessions', headers=app, json={}).json['id']
    tool_url = '/v1/sessions/' + tool_session + '/messages'
    tools = [{'type': 'function', 'name': 'weather', 'parameters': {'type': 'object'}}]
    tool_call = {'index': 0, 'id': 'tool-1', 'type': 'function',
                 'function': {'name': 'weather', 'arguments': '{}'}}
    def upstream_with_tools(url, **kwargs):
        if not kwargs['stream']:
            assert kwargs['json']['messages'][-1] == {
                'role': 'tool', 'tool_call_id': 'tool-1', 'content': '24C'}
            return forward(url, **kwargs)
        response = Mock(status_code=200)
        events = [{'choices': [{'delta': {'tool_calls': [tool_call]},
                                'finish_reason': 'tool_calls'}]}]
        response.iter_content.return_value = iter(
            [('data: ' + json.dumps(event) + chr(10) * 2).encode() for event in events]
            + [b'data: [DONE]' + bytes([10, 10])])
        return response
    router._HTTP.post = upstream_with_tools
    started = client.post(tool_url, headers={**app, 'Idempotency-Key': 'tool'},
                          json={'content': 'weather?', 'max_tokens': 10,
                                'tools': tools, 'stream': True})
    assert 'session.committed' in started.text, started.text
    transcript = client.get(tool_url, headers=app).json['data']
    assert transcript[0]['output']['tool_calls'][0]['id'] == 'tool-1'
    continued = client.post(tool_url, headers={**app, 'Idempotency-Key': 'result'},
                            json={'tool_results': [{'call_id': 'tool-1', 'content': '24C'}],
                                  'max_tokens': 10, 'tools': tools})
    assert continued.status_code == 200, continued.json
    router.PROXY_API_KEYS.remove('sk-test')
    assert client.get('/v1/sessions/' + created.json['id'], headers=app).status_code == 401
""".replace("EXPECTED", "200" if enabled == "1" else "404")],
        env={**os.environ, "PYTHONPATH": str(root), "HR_MANAGED_SESSIONS": enabled,
             "HR_SESSION_DB": str(db), "HR_USAGE_DB": str(tmp_path / "usage.db"),
             "HR_ENV_FILE": str(tmp_path / ".env")},
        cwd=tmp_path, capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert db.exists() == (enabled == "1")


def test_committed_turn_is_replayed_after_restart_and_scoped(tmp_path):
    path = tmp_path / "sessions.db"
    store = SessionStore(path)
    key = {"Authorization": "first", "Idempotency-Key": "turn-1"}
    base = "/v1/sessions"
    c = client(store)
    session_id = c.post(base, headers=key, json={}).json["id"]
    url = f"{base}/{session_id}/messages"
    body = {"content": "hello", "max_tokens": 100}
    first = c.post(url, headers=key, json=body)
    assert first.status_code == 200
    c = client(SessionStore(path))
    assert c.post(url, headers=key, json=body).json == first.json
    assert c.post(url, headers=key, json={**body, "content": "different"}).status_code == 409
    second = {"Authorization": "second", "Idempotency-Key": "turn-1"}
    assert c.get(url, headers=second).status_code == 404
    assert c.post(url, headers=second, json=body).status_code == 404
    assert c.get(url, headers=key).json["data"][0]["output"] == first.json
    assert c.delete(f"{base}/{session_id}", headers=key).status_code == 204
    assert c.get(url, headers=key).status_code == 404


def test_pending_turn_blocks_concurrent_requests_and_survives_reopen(tmp_path):
    from session_store import SessionTurnError

    path = tmp_path / "sessions.db"
    store = SessionStore(path)
    session_id = store.create("app", "", {})["id"]
    body = {"content": "only once", "max_tokens": 100}

    def begin(index):
        try:
            return store.begin_turn("app", session_id, str(index), body, None)[0]
        except SessionTurnError as exc:
            assert exc.code == "turn_pending"
            return None

    with ThreadPoolExecutor(max_workers=4) as executor:
        assert sum(seq is not None for seq in executor.map(begin, range(8))) == 1

    reopened = SessionStore(path)
    assert reopened.turns("app", session_id, 0, 10)["data"][0]["state"] == "pending"
    with pytest.raises(SessionTurnError, match="turn_pending"):
        reopened.begin_turn("app", session_id, "new", body, None)



def test_missing_database_returns_unavailable_without_recreating_file(tmp_path):
    path = tmp_path / "sessions #1.db"
    c = client(SessionStore(path))
    path.unlink()
    response = c.get("/v1/sessions", headers={"Authorization": "first"})
    assert response.status_code == 503
    assert response.json == {"error": "session_storage_unavailable"}
    assert not path.exists()


def test_search_and_project_quotas_are_key_scoped(tmp_path):
    store = SessionStore(tmp_path / "sessions.db", max_per_project=1, max_message_chars=4)
    c = client(store)
    base = "/v1/sessions"
    key = {"Authorization": "first"}
    other = {"Authorization": "second"}
    project = {"metadata": {"project": "Orchid"}}
    sid = c.post(base, headers=key, json=project).json["id"]
    assert c.post(base, headers=other, json=project).status_code == 201
    assert c.post(base, headers=key, json=project).status_code == 429
    another = c.post(base, headers=key, json={"title": "Unrelated"}).json["id"]
    assert c.patch(base + "/" + another, headers=key, json=project).status_code == 429
    assert [row["id"] for row in c.get(base + "?q=orchid", headers=key).json["data"]] == [sid]
    response = c.post(f"{base}/{sid}/messages", headers={**key, "Idempotency-Key": "one"},
                      json={"content": "too long", "max_tokens": 8})
    assert response.status_code == 413
    assert c.get(f"{base}/{sid}/messages", headers=key).json["data"] == []
    overview = c.get(f"{base}/{sid}?usage=1", headers=key).json["usage"]
    assert overview["state"] == "empty" and overview["tokens"] is None
    assert c.get(f"{base}/{sid}?usage=1", headers=other).status_code == 404


def test_damaged_turn_schema_is_rejected_on_startup(tmp_path):
    path = tmp_path / "sessions.db"
    SessionStore(path)
    with sqlite3.connect(path) as db:
        db.execute("DROP TABLE session_turns")
    with pytest.raises(sqlite3.DatabaseError, match="session_turns"):
        SessionStore(path)


def test_full_database_during_commit_keeps_uncertain_turn_pending(tmp_path, monkeypatch):
    path = tmp_path / "sessions.db"
    store = SessionStore(path)
    item = store.create("first", "", {})
    connect = sqlite3.connect
    def limited_connect(*args, **kwargs):
        db = connect(*args, **kwargs)
        pages = db.execute("PRAGMA page_count").fetchone()[0]
        db.execute(f"PRAGMA max_page_count={pages}")
        return db

    calls = []
    def infer(*args):
        calls.append(1)
        return {"content": "x" * 16384}, None

    monkeypatch.setattr(sqlite3, "connect", limited_connect)
    c = client(store, infer)
    url = f"/v1/sessions/{item['id']}/messages"
    headers = {"Authorization": "first", "Idempotency-Key": "once"}
    body = {"content": "hello", "max_tokens": 8192}
    assert c.post(url, headers=headers, json=body).status_code == 503
    assert c.get(url, headers=headers).json["data"][0]["state"] == "pending"
    assert c.post(url, headers=headers, json=body).status_code == 409
    assert calls == [1]


def test_v1_session_database_migrates_without_losing_metadata(tmp_path):
    path = tmp_path / "sessions.db"
    store = SessionStore(path)
    item = store.create("app", "Old title", {"project": "legacy"})
    with sqlite3.connect(path) as connection:
        connection.execute("DROP TABLE session_turns")
        connection.execute("PRAGMA user_version=1")
    reopened = SessionStore(path)
    assert reopened.get("app", item["id"]) == item
    assert reopened.turns("app", item["id"], 0, 10) == {"data": [], "next_cursor": None}



def test_tool_turns_pair_results_once_and_restore_portable_history(tmp_path):
    path = tmp_path / "sessions.db"
    calls = [{"id": "weather-1", "type": "function",
              "function": {"name": "weather", "arguments": '{"city":"Paris"}', "signature": "PRIVATE"}}]
    tools = [{"type": "function", "name": "weather", "parameters": {"type": "object"}}]
    received = []

    def infer(_key, history, _limit, _context, incoming_tools, _stream):
        assert incoming_tools[0]["function"]["name"] == "weather"
        received.append(history)
        if len(received) == 1:
            return {"content": None, "tool_calls": calls}, None
        return {"content": "Sunny"}, None

    def send(c, url, retry, **body):
        return c.post(url, headers={"Authorization": "first", "Idempotency-Key": retry},
                      json={"max_tokens": 100, "tools": tools, **body})

    headers = {"Authorization": "first"}
    c = client(SessionStore(path), infer)
    sid = c.post("/v1/sessions", headers=headers, json={}).json["id"]
    url = f"/v1/sessions/{sid}/messages"
    request = send(c, url, "1", content="What's the weather?")
    assert request.status_code == 200
    assert "PRIVATE" not in request.text
    c = client(SessionStore(path), infer)
    assert send(c, url, "bad", content="Skip the result").json == {"error": "tool_results_required"}
    assert send(c, url, "bad", tool_results=[{"call_id": "wrong", "content": "no"}]).status_code == 409
    results = [{"call_id": "weather-1", "content": "24C"}]
    complete = send(c, url, "2", tool_results=results)
    assert complete.status_code == 200
    assert send(c, url, "2", tool_results=results).json == complete.json
    assert send(c, url, "3", tool_results=results).json == {"error": "unexpected_tool_results"}
    assert len(received) == 2
    assert received[1] == [
        {"role": "user", "content": "What's the weather?"},
        {"role": "assistant", "content": None, "tool_calls": request.json["tool_calls"]},
        {"role": "tool", "tool_call_id": "weather-1", "content": "24C"},
    ]
    assert c.get(url, headers=headers).json["data"][1]["tool_results"] == received[1][2:]


def _stream_source(events):
    return (("data: " + (event if isinstance(event, str) else json.dumps(event))
             + "\n\n").encode() for event in events)


@pytest.mark.parametrize("ending", ["complete", "eof", "disconnect"])
def test_stream_commits_only_after_done(tmp_path, ending):
    path = tmp_path / "sessions.db"
    events = [
        {"choices": [{"index": 0, "delta": {"content": "hello", "reasoning_content": "PRIVATE"}}]},
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
    ]
    if ending != "eof":
        events.append("[DONE]")
    called = []

    def infer(_key, _history, _limit, _context, _tools, streaming):
        assert streaming
        called.append(True)
        return {"source": _stream_source(events), "model": "test", "provider": "stub",
                "omitted_turns": 0}, None

    headers = {"Authorization": "first", "Idempotency-Key": "stream"}
    c = client(SessionStore(path), infer)
    sid = c.post("/v1/sessions", headers=headers, json={}).json["id"]
    url = f"/v1/sessions/{sid}/messages"
    body = {"content": "hi", "max_tokens": 100, "stream": True}
    response = c.post(url, headers=headers, json=body, buffered=ending != "disconnect")
    assert response.status_code == 200
    if ending == "disconnect":
        assert b"session.delta" in next(iter(response.response))
        response.close()
    else:
        assert "session.delta" in response.text
        assert "PRIVATE" not in response.text
    c = client(SessionStore(path), infer)
    transcript = c.get(url, headers=headers).json["data"]
    replay = c.post(url, headers=headers, json=body, buffered=True)
    assert called == [True]
    if ending == "complete":
        assert "session.committed" in response.text
        assert transcript[0]["output"]["content"] == "hello"
        assert "session.committed" in replay.text and "session.delta" not in replay.text
    else:
        if ending == "eof":
            assert "session.error" in response.text
        assert transcript[0]["state"] == "pending"
        assert "output" not in transcript[0]
        assert replay.status_code == 409



def test_turn_quota_preserves_committed_retry(tmp_path):
    store = SessionStore(tmp_path / "sessions.db", max_turns=1)
    headers = {"Authorization": "first", "Idempotency-Key": "original"}
    c = client(store)
    session_id = c.post("/v1/sessions", headers=headers, json={}).json["id"]
    url = f"/v1/sessions/{session_id}/messages"
    body = {"content": "hello", "max_tokens": 100}
    first = c.post(url, headers=headers, json=body)
    assert first.status_code == 200
    assert c.post(url, headers={**headers, "Idempotency-Key": "second"}, json=body).status_code == 429
    assert c.post(url, headers=headers, json=body).json == first.json
