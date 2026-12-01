from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

from flask import Blueprint, Flask, request
import pytest

from session_api import register_session_routes
from session_store import SessionQuotaError, SessionStore


def client(store):
    app = Flask(__name__)
    api = Blueprint("managed_sessions", __name__)

    def authenticate():
        if request.headers.get("Authorization") not in {"first", "second"}:
            return "", 401

    register_session_routes(api, store, authenticate, lambda: request.headers["Authorization"],
                            lambda _key, history, _limit, _context: ({"content": history[-1]["content"]}, None))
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
import router
client = router.app.test_client()
response = client.get('/v1/sessions', headers={'Authorization': 'Bearer sk-test'})
assert response.status_code == EXPECTED, response.status_code
if EXPECTED == 200:
    admin = {'Authorization': 'Bearer sk-test-admin'}
    app = {'Authorization': 'Bearer sk-test'}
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
    router.PROXY_API_KEYS.remove('sk-test')
    assert client.get('/v1/sessions/' + created.json['id'], headers=app).status_code == 401
""".replace("EXPECTED", "200" if enabled == "1" else "404")],
        env={**os.environ, "PYTHONPATH": str(root), "HR_MANAGED_SESSIONS": enabled,
             "HR_SESSION_DB": str(db), "HR_USAGE_DB": str(tmp_path / "usage.db")},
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
