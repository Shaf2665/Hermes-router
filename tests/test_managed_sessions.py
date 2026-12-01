from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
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

    register_session_routes(api, store, authenticate, lambda: request.headers["Authorization"])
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
    router.PROXY_API_KEYS.remove('sk-test')
    assert client.get('/v1/sessions/' + created.json['id'], headers=app).status_code == 401
""".replace("EXPECTED", "200" if enabled == "1" else "404")],
        env={**os.environ, "PYTHONPATH": str(root), "HR_MANAGED_SESSIONS": enabled,
             "HR_SESSION_DB": str(db), "HR_USAGE_DB": str(tmp_path / "usage.db")},
        cwd=tmp_path, capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert db.exists() == (enabled == "1")
