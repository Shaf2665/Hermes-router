"""Managed provider credentials are separate from live pools and app credentials."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import router


URL = "/v1/config/keys"
ADMIN = {"Authorization": "Bearer sk-test-admin"}
FIRST = "synthetic-one-abcdef"
SECOND = "synthetic-two-abcdef"


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(router, "AUTH_FILE", tmp_path / "auth.json")
    monkeypatch.setattr(router, "ENV_FILE_PATH", tmp_path / "router.env")
    monkeypatch.setattr(router, "_REMOVED_PROVIDER_KEYS", {})
    monkeypatch.setattr(router, "_AUTH_KEYS", {"gemini": [FIRST, SECOND]})
    router.AUTH_FILE.write_text(json.dumps({
        "providers": {"gemini": [FIRST, SECOND], "groq": ["tiny", FIRST]},
        "access_keys": ["app-secret"], "proxy_keys": ["legacy-secret"],
        "custom_providers": {"custom": {"api_key": "custom-secret"}},
        "codex_accounts": [{"refresh_token": "oauth-secret"}],
    }))
    return router.app.test_client()


def test_admin_session_and_csrf(client):
    for headers in ({}, {"Authorization": "Bearer sk-test"}):
        for method in ("GET", "DELETE"):
            result = client.open(URL, method=method, headers=headers)
            assert result.status_code == 401
            assert result.cache_control.no_store
    csrf = client.post("/v1/admin/session", json={"api_key": "sk-test-admin"}).json["csrf_token"]
    row = client.get(URL).json["keys"][0]
    assert client.delete(URL, json=row).status_code == 403
    headers = {"X-CSRF-Token": csrf}
    assert client.delete(URL, json=row, headers={**headers, "Origin": "https://other.example"}).status_code == 403
    assert client.delete(URL, json=row, headers=headers).status_code == 200


def test_identity_is_scoped_stable_and_persistent(client, caplog):
    original = json.loads(router.AUTH_FILE.read_text())
    result = client.get(URL, headers=ADMIN)
    assert result.cache_control.no_store
    a, b, short, other = result.json["keys"]
    assert a["label"] != b["label"] and "abcdef" in a["label"]
    assert len({r["id"] for r in [a, b, short, other]}) == 4
    assert router._provider_tail("tiny") != "tiny"
    for value in [FIRST, SECOND, "tiny", "app-secret", "legacy-secret", "custom-secret", "oauth-secret"]:
        assert value not in result.text and value not in caplog.text
    assert client.delete(URL, headers=ADMIN, json={**b, "provider": "groq"}).status_code == 404
    original["providers"]["gemini"].reverse()
    router.AUTH_FILE.write_text(json.dumps(original))
    assert client.get(URL, headers=ADMIN).json["keys"][0] == b
    removed = client.delete(URL, headers=ADMIN, json=b)
    assert removed.json == {"removed": True, "restart_required": True, "in_environment": False}
    assert removed.cache_control.no_store
    assert client.delete(URL, headers=ADMIN, json=b).status_code == 404
    assert client.delete(URL, headers=ADMIN, json=a).status_code == 409  # now the last key
    original["providers"]["gemini"] = [FIRST]
    assert json.loads(router.AUTH_FILE.read_text()) == original
    assert router._AUTH_KEYS["gemini"] == [FIRST, SECOND]
    assert client.get(URL, headers=ADMIN).json["pending_restart"] == ["gemini"]
    # Re-import with the persisted store, never starting a network listener.
    env = dict(os.environ, ROUTER_AUTH_FILE=str(router.AUTH_FILE),
               PYTHONPATH=str(Path(router.__file__).parent), HR_ENV_FILE=str(router.ENV_FILE_PATH))
    subprocess.run([sys.executable, "-B", "-c",
                    "import router; assert router._AUTH_KEYS['gemini'] == ['synthetic-one-abcdef']; "
                    "assert not router._REMOVED_PROVIDER_KEYS"],
                   env=env, cwd=router.AUTH_FILE.parent, check=True)


def test_environment_copies_are_never_deleted(client, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY_2", FIRST)
    router.ENV_FILE_PATH.write_text("GEMINI_API_KEYS=env-only," + SECOND)
    for _ in range(2):
        row = client.get(URL, headers=ADMIN).json["keys"][0]
        assert row["in_environment"]
        assert client.delete(URL, headers=ADMIN, json=row).json["in_environment"]
    data = client.get(URL, headers=ADMIN).json
    assert data["environment_remaining"] == ["gemini"]
    assert all(r["provider"] != "gemini" for r in data["keys"])
    assert os.environ["GEMINI_API_KEY_2"] == FIRST
    assert router.ENV_FILE_PATH.read_text() == "GEMINI_API_KEYS=env-only," + SECOND


@pytest.mark.parametrize("invalid", [
    "{", "[]", '{"providers":[]}', '{"providers":{"gemini":[null]}}',
    '{"providers":{}, "providers":{"gemini":["synthetic-one-abcdef","synthetic-two-abcdef"]}}', None,
])
def test_storage_failures_are_redacted_and_preserve_file(client, monkeypatch, invalid, caplog):
    row = client.get(URL, headers=ADMIN).json["keys"][0]
    if invalid is not None:
        router.AUTH_FILE.write_text(invalid)
        assert client.get(URL, headers=ADMIN).status_code == 500
    else:
        def fail(*args):
            raise OSError(FIRST)
        monkeypatch.setattr(router.os, "replace", fail)
    before = router.AUTH_FILE.read_bytes()
    response = client.delete(URL, headers=ADMIN, json=row)
    assert response.status_code == 500
    assert FIRST not in response.text and FIRST not in caplog.text
    assert router.AUTH_FILE.read_bytes() == before
    assert not router._REMOVED_PROVIDER_KEYS
