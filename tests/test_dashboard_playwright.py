"""Real-browser dashboard checks; all inference stays on a local mock provider."""
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
AUTH_KEY = "sk-test"
ADMIN_KEY = "sk-test-admin"
HOSTILE = '\"><img src=x onerror="window.hermesXss=true">'


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def router_server(tmp_path, request):
    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self._send({"data": [{"id": "test-local"}]})

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            messages = payload.get("messages") or []
            selector = messages and messages[0].get("role") == "system" and messages[0]["content"].startswith("Select")
            content = "[0]" if selector else "OK"
            self._send({"id": "test-completion", "model": "test-local", "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 8, "completion_tokens": 1, "total_tokens": 9}})

        def _send(self, data):
            payload = json.dumps(data).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    thread = threading.Thread(target=upstream.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{_free_port()}"
    env = os.environ.copy()
    for name in list(env):
        if any(part in name for part in ("API_KEY", "_TOKEN", "LOCAL_BASE_URL", "LOCAL_MODEL")):
            env.pop(name)
    env.update({
        "HOST": "127.0.0.1", "PORT": base_url.rsplit(":", 1)[1],
        "PROXY_API_KEYS": AUTH_KEY, "ADMIN_API_KEY": ADMIN_KEY,
        "HR_ENV_FILE": str(tmp_path / "router.env"), "HR_USAGE_DB": str(tmp_path / "usage.db"),
        "ROUTER_AUTH_FILE": str(tmp_path / "auth.json"),
        "ROUTER_STATE_FILE": str(tmp_path / "router_state.json"),
        "ROUTER_MODEL_POLICY_FILE": str(tmp_path / "model-policy.json"),
        "HERMES_INSTANCES_FILE": str(tmp_path / "instances.json"),
        "CACHE_DB_PATH": str(tmp_path / "cache.db"), "CACHE_PERSIST": "0",
        "AUTO_DISCOVER_MODELS": "0", "REQUEST_LOG_SIZE": "50", "LOG_LEVEL": "WARNING",
        "WORKER_THREADS": "4", "LOCAL_BASE_URL": f"http://127.0.0.1:{upstream.server_port}/v1",
        "LOCAL_MODEL": "test-local",
        "HR_SESSION_SUMMARY_MODEL": "local::test-local",
        "HR_MANAGED_SESSIONS": "1" if getattr(request, "param", False) else "0",
    })
    log = (tmp_path / "server.log").open("w", encoding="utf-8")
    proc = subprocess.Popen([sys.executable, str(ROOT / "router.py")], cwd=tmp_path, env=env, stdout=log, stderr=subprocess.STDOUT)
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError((tmp_path / "server.log").read_text())
            try:
                with urllib.request.urlopen(base_url + "/health", timeout=1):
                    break
            except (OSError, urllib.error.URLError):
                time.sleep(.1)
        else:
            raise RuntimeError("test router failed to start")
        yield base_url
    finally:
        proc.terminate()
        proc.wait(timeout=5)
        log.close()
        upstream.shutdown()
        upstream.server_close()


@pytest.fixture
def page():
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1366, "height": 900})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        yield page
        browser.close()
        assert not errors, errors


def login(page, base_url):
    page.goto(base_url + "/dashboard", wait_until="domcontentloaded")
    page.locator("#key-input").fill(ADMIN_KEY)
    page.get_by_role("button", name="Open Dashboard").click()
    expect(page.locator("#key-gate")).to_be_hidden()
    expect(page.locator("#plain-title")).not_to_contain_text("Checking")


def test_reasoning_settings_save_and_failure(router_server, page):
    login(page, router_server)
    page.get_by_role("button", name="Settings", exact=True).click()
    page.locator("#reasoning-default").select_option("low")
    expect(page.locator("#reasoning-msg")).to_contain_text("Saved")
    page.reload()
    expect(page.locator("#reasoning-default")).to_have_value("low")
    page.locator("#reasoning-target").select_option("local::test-local")
    expect(page.locator("#reasoning-support")).to_contain_text("auto")
    page.locator("#reasoning-override").select_option("auto")
    expect(page.locator("#reasoning-msg")).to_contain_text("Saved")
    page.route("**/v1/config/reasoning", lambda route: route.fulfill(
        status=500, json={"error": {"message": "Could not save reasoning settings"}}))
    page.locator("#reasoning-default").select_option("high")
    expect(page.locator("#reasoning-msg")).to_contain_text("Could not save")
    expect(page.locator("#reasoning-default")).to_have_value("low")


def test_model_switch_changes_live_requests_without_restart(router_server, page):
    requests_seen = []
    page.on("request", lambda r: requests_seen.append(r.url))
    login(page, router_server)
    page.get_by_role("button", name="Providers", exact=True).click()
    switch = page.get_by_role("switch", name="Route through local / test-local", exact=True)
    expect(switch).to_have_attribute("aria-checked", "true")
    payload = {"model": "hermes-router", "messages": [{"role": "user", "content": "hello"}]}
    auth = {"Authorization": "Bearer " + AUTH_KEY}
    assert page.request.post(router_server + "/v1/chat/completions", headers=auth, data=payload).status == 200
    switch.click()
    expect(switch).to_have_attribute("aria-checked", "false")
    expect(page.locator("#model-routing-message")).to_contain_text("All chat models are disabled")
    assert page.request.post(router_server + "/v1/chat/completions", headers=auth, data=payload).status == 503
    page.reload()
    expect(switch).to_have_attribute("aria-checked", "false")
    switch.click()
    expect(switch).to_have_attribute("aria-checked", "true")
    expect(page.locator("#model-routing-message")).to_contain_text("no restart needed")
    assert page.request.post(router_server + "/v1/chat/completions", headers=auth, data=payload).status == 200
    assert not any("/v1/config/restart" in url for url in requests_seen)


def test_model_switch_save_failure_keeps_confirmed_state(router_server, page):
    login(page, router_server)
    page.get_by_role("button", name="Providers", exact=True).click()
    page.route("**/v1/config/models/enabled", lambda route: route.fulfill(
        status=503, json={"error": {"message": "Could not save model switch. Routing is unchanged."}}))
    switch = page.get_by_role("switch", name="Route through local / test-local", exact=True)
    switch.click()
    expect(page.locator("#model-routing-message")).to_contain_text("Could not save")
    expect(switch).to_have_attribute("aria-checked", "true")
    expect(switch).to_be_enabled()


def test_compact_provider_cards_search_and_refresh(router_server, page):
    long_id = "needle-" + "x" * 110

    def status(route):
        data = route.fetch().json()
        template = data["providers"]["local"]
        providers = {}
        for name, count in (("anthropic", 1), ("gemini", 2), ("groq", 3), ("openrouter", 24)):
            providers[name] = {**template, "model_states": [
                {"model": long_id if i == 23 else f"model-{i}", "enabled": i != 1,
                 "kind": "embeddings" if i == 23 else "chat"} for i in range(count)]}
        providers["anthropic"]["keys"] = []
        providers["gemini"]["discovery"] = {"state": "running", "message": "Looking up models"}
        providers["groq"]["discovery"] = {"state": "error", "message": "Catalog unavailable"}
        providers["openrouter"]["stats"] = {**template["stats"], "avg_latency_ms": 132, "total_requests": 2}
        data["providers"] = providers
        route.fulfill(json=data)

    page.emulate_media(reduced_motion="reduce")
    page.set_viewport_size({"width": 1536, "height": 960})
    page.route("**/v1/status", status)
    login(page, router_server)
    page.get_by_role("button", name="Providers", exact=True).click()
    cards = page.locator("#provider-card-grid .provider-card")
    small = cards.filter(has_text="anthropic")
    large = cards.filter(has_text="openrouter")
    expect(small.locator(".pill")).to_have_text("no ready keys")
    expect(small.locator(".provider-meta")).not_to_contain_text("Avg")
    expect(large).to_contain_text("23/24 models enabled")
    expect(large).to_contain_text("Avg 132ms")
    expect(page.get_by_text("Looking up models", exact=True)).to_be_visible()
    expect(page.get_by_text("Catalog unavailable", exact=True)).to_be_visible()
    expect(large.get_by_role("switch")).to_have_count(3)
    assert abs(small.bounding_box()["y"] - large.bounding_box()["y"]) < 1.0
    assert small.bounding_box()["height"] < large.bounding_box()["height"]
    search = page.get_by_role("searchbox", name="Search providers and models")
    search.fill("NEEDLE")
    expect(page.locator("#provider-card-grid .provider-card:visible")).to_have_count(1)
    expect(large.get_by_role("switch")).to_have_count(1)
    expect(large.get_by_text("Embeddings")).to_be_visible()
    search.clear()
    expect(large.get_by_role("switch")).to_have_count(3)
    large.get_by_role("button", name="Show all 24 models for openrouter").click()
    expect(large.get_by_role("switch")).to_have_count(24)
    large.locator("summary").click()
    search.fill("needle")
    switch = large.get_by_role("switch", name=re.compile("needle"))
    switch.focus()
    page.evaluate("() => refresh()")
    expect(switch).to_be_focused()
    expect(search).to_have_value("needle")
    expect(large.get_by_role("button", name="Discover free models")).to_be_visible()
    search.fill("OpenRouter")
    expect(large.get_by_role("switch")).to_have_count(24)
    search.clear()
    for width in (360, 390):
        page.set_viewport_size({"width": width, "height": 844})
        assert len(set(cards.evaluate_all("els => els.map(e => e.offsetLeft)"))) == 1
        assert large.evaluate("el => el.scrollWidth <= el.clientWidth")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    large.get_by_role("button", name="Show fewer for openrouter").click()
    expect(large.get_by_role("switch")).to_have_count(3)
    page.route("**/v1/config/providers/openrouter/discover", lambda route: route.fulfill(
        status=503, json={"error": "Discovery unavailable"}))
    discover = large.get_by_role("button", name="Discover free models")
    discover.click()
    expect(large.get_by_role("status")).to_have_text("Discovery unavailable")
    expect(discover).to_be_enabled()


def test_all_registered_models_are_visible_and_names_are_escaped(router_server, page):
    def status(route):
        data = route.fetch().json()
        template = data["providers"]["local"]
        data["providers"] = {"provider-" + str(i): {**template, "model_states": [
            {"model": HOSTILE, "enabled": False, "kind": "chat"},
            {"model": "second", "enabled": True, "kind": "chat"}]} for i in range(9)}
        route.fulfill(json=data)
    page.route("**/v1/status", status)
    login(page, router_server)
    page.get_by_role("button", name="Providers", exact=True).click()
    expect(page.get_by_role("switch")).to_have_count(18)
    expect(page.get_by_role("switch", name="Route through provider-8 / " + HOSTILE, exact=True)).to_have_attribute("aria-checked", "false")
    assert page.locator("#provider-card-grid img").count() == 0
    assert page.evaluate("window.hermesXss") is None


def test_provider_search_billing_filters_and_existing_key(router_server, page):
    auth = {"Authorization": "Bearer " + ADMIN_KEY}
    assert page.request.post(router_server + "/v1/config/keys/openrouter", headers=auth,
                             data={"key":"synthetic-test-key", "discover_free":False}).ok
    login(page, router_server)
    page.get_by_role("button", name="Providers", exact=True).click()
    search = page.locator("#provider-search")
    search.fill("ANTHRO")
    page.get_by_role("button", name="Set up Anthropic").click()
    expect(page.locator("#cfg-key-provider")).to_have_value("anthropic")
    page.locator("#cfg-key-value").fill("do-not-reuse")
    search.fill("openrouter")
    page.get_by_role("button", name="Set up OpenRouter").click()
    expect(page.locator("#cfg-key-value")).to_have_value("")
    prices = {"vendor/paid":"paid", "vendor/free:free":"free", "vendor/check":"unknown"}
    page.route("**/v1/config/providers/openrouter/models", lambda route: route.fulfill(
        json={"models": list(prices), "billing": prices, "notice":"Test catalog"}))
    writes = []
    page.on("request", lambda req: writes.append(req.url) if "/config/keys/" in req.url else None)
    page.get_by_role("button", name="Refresh model list").click()
    expect(page.locator("#cfg-provider-model-status")).to_contain_text("3 models")
    expect(page.locator("#cfg-provider-models input:checked")).to_have_count(0)
    page.locator("#catalog-billing").select_option("paid")
    page.get_by_role("checkbox", name="vendor/paid").check()
    page.locator("#catalog-billing").select_option("free")
    page.locator("#catalog-query").fill("free")
    expect(page.locator("#cfg-provider-models input:visible")).to_have_count(1)
    expect(page.locator("#catalog-count")).to_contain_text("1 selected")
    expect(page.locator("#catalog-review")).to_contain_text("vendor/paid")
    page.get_by_role("button", name="Save provider", exact=True).click()
    expect(page.locator("#cfg-key-msg")).to_contain_text("Saved")
    assert not writes
    assert page.request.get(router_server + "/v1/config/providers", headers=auth).json()["configured_models"]["openrouter"] == "vendor/paid"
    for width in (390, 360):
        page.set_viewport_size({"width": width, "height": 810})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.get_by_role("button", name="Connect", exact=True).click()
    page.locator("#client-format").select_option("vscode")
    expect(page.locator("#connect-endpoint")).to_have_text(router_server)
    page.locator("#client-format").select_option("compatible")
    expect(page.locator("#connect-endpoint")).to_have_text(router_server + "/v1")
    expect(page.locator("#client-snippet")).to_contain_text("YOUR_APPLICATION_KEY")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_remove_saved_provider_key_without_live_provider(router_server, page):
    login(page, router_server)
    page.get_by_role("button", name="Providers", exact=True).click()
    inventory = page.locator("#saved-provider-keys")
    expect(inventory).to_have_text("No saved provider keys.")
    page.locator("#cfg-key-provider").select_option("gemini")
    page.locator("#cfg-auto-free").select_option("manual")
    page.locator("#cfg-provider-custom-models").fill("test-local")
    page.locator("#cfg-key-value").fill("synthetic-browser-ABC123")
    page.get_by_role("button", name="Save provider", exact=True).click()
    expect(page.locator("#cfg-key-msg")).to_contain_text("Saved")
    expect(inventory).to_contain_text("gemini")
    expect(inventory).to_contain_text("ABC123")
    expect(inventory).not_to_contain_text("synthetic-browser")
    expect(page.locator("#provider-card-grid")).not_to_contain_text("gemini")
    remove = inventory.get_by_role("button", name=re.compile("Remove gemini"))
    dialog = page.get_by_role("dialog")
    remove.click()
    expect(dialog).to_contain_text("gemini")
    expect(dialog).to_contain_text("ABC123")
    expect(dialog).to_contain_text("last saved key")
    expect(dialog.get_by_role("button", name="Cancel")).to_be_focused()
    page.keyboard.press("Enter")
    expect(dialog).to_be_hidden()
    expect(remove).to_be_enabled()

    def reject(route):
        if route.request.method == "DELETE":
            route.fulfill(status=500, json={"error": "synthetic-browser-ABC123"})
        else:
            route.continue_()

    page.route("**/v1/config/keys", reject)
    page.set_viewport_size({"width": 360, "height": 800})
    remove.click()
    confirm = dialog.get_by_role("button", name="Remove saved key")
    expect(confirm).to_be_visible()
    confirm.click()
    result = page.locator("#saved-key-result")
    expect(result).to_contain_text("not confirmed")
    expect(result).not_to_contain_text("synthetic-browser")
    expect(remove).to_be_enabled()
    page.unroute("**/v1/config/keys", reject)
    remove.click()
    confirm.click()
    expect(result).to_contain_text("Removed the saved copy")
    expect(inventory).to_have_text("No saved provider keys.")
    expect(page.locator("#saved-key-pending")).to_contain_text("Restart Hermes manually")
    page.reload()
    expect(page.locator("#saved-key-pending")).to_contain_text("gemini")
    expect(inventory).to_have_text("No saved provider keys.")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_provider_presets_key_link_live_models_and_multiple_selection(router_server, page):
    login(page, router_server)
    page.locator('[data-page="providers"]').click()
    page.locator('#cfg-key-provider').select_option('kilo_gateway')
    expect(page.locator('#cfg-provider-url')).to_have_value('https://ai-gateway.kilo.ai/api/v1')
    expect(page.locator('#cfg-provider-key-link')).to_have_attribute('href', 'https://app.kilo.ai/')
    page.locator('#cfg-auto-free').select_option('manual')
    page.locator('#cfg-key-value').fill('mock-provider-key')
    page.get_by_role('button', name='Save provider', exact=True).click()
    expect(page.locator('#cfg-key-msg')).to_contain_text('Select at least one model')
    page.route('**/v1/config/providers/kilo_gateway/models', lambda route: route.fulfill(
        json={'models': ['model-a:free', 'model-b:free'], 'notice': 'Check prices.'}))
    page.locator('#cfg-auto-free').select_option('manual')
    page.get_by_role('button', name='Refresh model list', exact=True).click()
    expect(page.locator('#cfg-provider-model-status')).to_contain_text('2 models')
    for checkbox in page.locator('#cfg-provider-models input').all():
        checkbox.check()
    page.get_by_role('button', name='Save provider', exact=True).click()
    expect(page.locator('#cfg-key-msg')).to_contain_text('2 model(s)')
    expect(page.locator('#cfg-key-value')).to_have_value('')
    result = page.request.get(router_server + '/v1/config/providers').json()
    assert result['configured_models']['kilo_gateway'] == 'model-a:free,model-b:free'
    assert 'mock-provider-key' not in page.evaluate('JSON.stringify(localStorage)')
    page.locator('#cfg-key-value').fill('must-not-follow-provider-switch')
    page.locator('#cfg-key-provider').select_option('groq')
    expect(page.locator('#cfg-key-value')).to_have_value('')
    expect(page.locator('#cfg-provider-key-link')).to_have_attribute('href', 'https://console.groq.com/keys')
    page.set_viewport_size({'width': 390, 'height': 844})
    assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth')


def test_provider_catalog_failure_keeps_suggestions(router_server, page):
    login(page, router_server)
    page.locator('[data-page="providers"]').click()
    page.locator('#cfg-key-provider').select_option('kilo_gateway')
    page.locator('#cfg-auto-free').select_option('manual')
    page.locator('#cfg-key-value').fill('mock-provider-key')
    page.route('**/v1/config/providers/kilo_gateway/models', lambda route: route.fulfill(
        status=502, json={'error': {'message': 'Provider cannot list models'}}))
    page.locator('#cfg-auto-free').select_option('manual')
    page.get_by_role('button', name='Refresh model list', exact=True).click()
    expect(page.locator('#cfg-provider-model-status')).to_contain_text('Provider cannot list models')
    expect(page.locator('#cfg-provider-models')).to_contain_text('kilo-auto/free')


def test_session_login_resume_logout_and_no_persistent_secret(router_server, page):
    page.goto(router_server + "/dashboard", wait_until="domcontentloaded")
    expect(page.get_by_text("Enter your administrator credential")).to_be_visible()
    page.locator("#key-input").fill(AUTH_KEY)
    page.get_by_role("button", name="Open Dashboard").click()
    expect(page.locator("#gate-error")).to_contain_text("retry")
    expect(page.locator("#key-input")).to_have_value("")
    page.locator("#key-input").fill(ADMIN_KEY)
    page.get_by_role("button", name="Open Dashboard").click()
    expect(page.locator("#key-gate")).to_be_hidden()
    assert page.evaluate("JSON.stringify(localStorage)") == "{}"
    assert ADMIN_KEY not in page.content()
    cookies = page.context.cookies()
    assert cookies and cookies[0]["httpOnly"]
    page.reload()
    expect(page.locator("#key-gate")).to_be_hidden()
    page.get_by_role("button", name="Sign out").click()
    expect(page.locator("#key-gate")).to_be_visible()
    page.reload()
    expect(page.locator("#key-gate")).to_be_visible()


def test_connect_real_request_uses_new_app_key_and_live_access(router_server, page):
    login(page, router_server)
    page.get_by_role("button", name="Connect", exact=True).click()
    page.get_by_role("button", name="Create application key", exact=True).click()
    expect(page.locator("#connect-key-panel")).to_be_visible()
    page.screenshot(path=str(ROOT / ".pytest_cache" / "dashboard-connect.png"), full_page=True)
    app_key = page.locator("#connect-key").input_value()
    assert app_key.startswith("sk-router-") and app_key != ADMIN_KEY
    with page.expect_request("**/v1/chat/completions") as sent:
        page.get_by_role("button", name="Send test request").click()
    assert sent.value.headers["authorization"] == "Bearer " + app_key
    assert "cookie" not in sent.value.headers
    expect(page.locator("#connect-test-msg")).to_contain_text("Request succeeded", timeout=15000)
    expect(page.locator("#connect-test-msg")).to_contain_text("test-local")
    expect(page.locator("#connect-test-msg")).to_contain_text("OK")
    assert app_key not in page.locator("#client-snippet").inner_text()
    denied = page.request.get(router_server + "/v1/status", headers={"Authorization": "Bearer " + app_key})
    assert denied.status in (401, 403)
    page.get_by_role("button", name="Settings", exact=True).click()
    page.locator("#settings-access > summary").click()
    expect(page.locator("#access-keys-tbody")).to_contain_text(app_key[-6:])
    expect(page.locator("#restart-banner")).not_to_be_visible()
    page.screenshot(path=str(ROOT / ".pytest_cache" / "dashboard-settings.png"), full_page=True)


def test_untrusted_metadata_partial_failure_and_primary_navigation(router_server, page):
    def status(route):
        data = route.fetch().json()
        data["providers"][HOSTILE] = {"model": HOSTILE, "keys": [{"status": "ready"}], "stats": {}}
        data.setdefault("features", {})["addons"] = [{"name": HOSTILE, "title": HOSTILE, "desc": HOSTILE, "env": HOSTILE, "kind": "flag", "enabled": False}]
        route.fulfill(json=data)
    page.route("**/v1/logs?*", lambda route: route.fulfill(json={"entries": [{"ts": "2026-11-02", "provider": HOSTILE, "model": HOSTILE, "endpoint": HOSTILE, "status": HOSTILE}]}))
    page.route("**/v1/status", status)
    page.route("**/v1/usage", lambda route: route.fulfill(status=503, json={"error": "usage unavailable"}))
    login(page, router_server)
    expect(page.locator("#panel-errors")).to_contain_text("Usage")
    expect(page.locator("#plain-title")).to_contain_text("ready")
    for label, name in [("Providers", "providers"), ("Connect", "connect"), ("Activity", "logs"), ("Settings", "settings"), ("Home", "overview")]:
        page.get_by_role("button", name=label, exact=True).click()
        expect(page.locator("#page-" + name)).to_be_visible()
    page.get_by_role("button", name="Providers", exact=True).click()
    expect(page.locator("#provider-card-grid")).to_contain_text(HOSTILE)
    assert page.locator("#provider-card-grid img").count() == 0
    assert page.locator("#provider-tbody img").count() == 0
    page.get_by_role("button", name="Activity", exact=True).click()
    expect(page.locator("#log-tbody")).to_contain_text(HOSTILE)
    assert page.locator("#log-tbody img").count() == 0
    page.get_by_role("button", name="Settings", exact=True).click()
    expect(page.locator("#addon-grid")).to_contain_text(HOSTILE)
    assert page.locator("#addon-grid img").count() == 0
    assert page.evaluate("window.hermesXss || false") is False
    page.set_viewport_size({"width": 360, "height": 800})
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    expect(page.get_by_role("button", name="Settings", exact=True)).to_be_in_viewport()
    page.get_by_role("button", name="Home", exact=True).click()
    page.screenshot(path=str(ROOT / ".pytest_cache" / "dashboard-mobile.png"), full_page=True)


def test_visible_page_polling_deduplicates_and_pauses(router_server, page):
    page.add_init_script("""
      const originalFetch=window.fetch; window.hermesFetchConcurrency={};
      window.fetch=async (...args)=>{
        const path=String(args[0]).split('?')[0], counts=window.hermesFetchConcurrency;
        if(!['/v1/status','/v1/logs'].includes(path))return originalFetch(...args);
        const stat=counts[path] ||= {active:0,max:0};stat.active++;stat.max=Math.max(stat.max,stat.active);
        try{await new Promise(resolve=>setTimeout(resolve,150));return await originalFetch(...args);}
        finally{stat.active--;}
      };
    """)
    calls = []
    page.on("request", lambda request: calls.append(request.url))
    login(page, router_server)
    assert not any("/v1/instances" in url or "/v1/logs" in url or "/v1/config/proxy-keys" in url for url in calls)
    page.get_by_role("button", name="Activity", exact=True).click()
    expect(page.locator("#log-tbody")).to_contain_text("No requests")
    page.wait_for_timeout(100)
    calls.clear()
    page.get_by_role("button", name="Refresh", exact=True).click(click_count=3)
    page.wait_for_timeout(200)
    assert all("/v1/logs" in url for url in calls)
    assert page.evaluate("Object.values(window.hermesFetchConcurrency).every(stat=>stat.max===1)")
    page.evaluate("Object.defineProperty(document, 'hidden', {configurable:true,get:()=>true});document.dispatchEvent(new Event('visibilitychange'))")
    calls.clear()
    page.wait_for_timeout(5300)
    assert calls == []
    page.evaluate("Object.defineProperty(document, 'hidden', {configurable:true,get:()=>false});document.dispatchEvent(new Event('visibilitychange'))")
    page.wait_for_timeout(300)
    assert any("/v1/logs" in url for url in calls)


def test_pending_provider_change_and_failed_restart_are_truthful(router_server, page):
    login(page, router_server)
    page.get_by_role("button", name="Providers", exact=True).click()
    page.locator("#cfg-key-provider").select_option("openai")
    page.locator("#cfg-auto-free").select_option("manual")
    page.locator("#cfg-key-value").fill("mock-provider-key-no-network")
    page.locator("#cfg-provider-models input").first.check()
    page.get_by_role("button", name="Save provider", exact=True).click()
    expect(page.locator("#cfg-key-msg")).to_contain_text("Saved")
    expect(page.locator("#cfg-key-value")).to_have_value("")
    page.get_by_role("button", name="Home", exact=True).click()
    expect(page.locator("#plain-state")).to_contain_text("restart required")
    page.route("**/v1/config/restart", lambda route: route.fulfill(status=409, json={"error": {"message": "Restart unsupported in this runtime"}}))
    page.once("dialog", lambda dialog: dialog.accept())
    page.get_by_role("button", name="Restart Now").click()
    expect(page.locator("#panel-errors")).to_contain_text("Restart unsupported")
    expect(page.locator("#panel-errors")).to_contain_text("start.ps1")
    expect(page.locator("#restart-banner")).to_be_visible()
    page.get_by_role("button", name="Later", exact=True).click()
    expect(page.locator("#plain-state")).to_contain_text("restart required")


def test_external_instance_snapshot_and_application_access_actions(router_server, page):
    login(page, router_server)
    page.get_by_role("button", name="Settings", exact=True).click()
    page.locator("#settings-instances > summary").click()
    expect(page.locator("#instances-tbody")).to_contain_text("No instances yet")
    page.locator("#mode-docker").click()
    page.locator("#inst-host-port").fill("8320")
    expect(page.locator("#inst-base-url")).to_have_value("http://localhost:8320/v1")
    page.locator("#mode-external").click()
    expect(page.locator("#inst-port-fields")).not_to_be_visible()
    page.locator("#inst-name").fill("local dashboard instance")
    page.locator("#inst-base-url").fill(router_server + "/v1")
    page.locator("#inst-api-key").fill(AUTH_KEY)
    page.get_by_role("button", name="Register instance", exact=True).click()
    expect(page.locator("#instances-tbody")).to_contain_text("local dashboard instance")
    expect(page.locator("#instances-tbody")).to_contain_text("healthy", timeout=12000)
    expect(page.locator("#instances-tbody")).to_contain_text("fresh")
    assert "[object Object]" not in page.locator("#instances-tbody").inner_text()
    page.locator("#settings-access > summary").click()
    page.locator("#ak-name").fill(HOSTILE)
    page.locator("#ak-rpm").fill("5")
    page.get_by_role("button", name="Create key", exact=True).click()
    expect(page.locator("#new-key-panel")).to_be_visible()
    key = page.locator("#new-key-value").input_value()
    expect(page.locator("#access-keys-tbody")).to_contain_text(HOSTILE)
    assert page.locator("#access-keys-tbody img").count() == 0
    row = page.locator("#access-keys-tbody tr").filter(has_text=key[-6:])
    row.get_by_role("button", name="Edit", exact=True).click()
    row.locator('input[aria-label="Application name"]').fill("Renamed application")
    row.get_by_role("button", name="Save", exact=True).click()
    expect(page.locator("#access-keys-tbody")).to_contain_text("Renamed application")
    page.once("dialog", lambda dialog: dialog.accept())
    row.get_by_role("button", name="Revoke", exact=True).click()
    expect(page.locator("#access-keys-tbody")).not_to_contain_text(key[-6:])
    denied = page.request.get(router_server + "/v1/models", headers={"Authorization": "Bearer " + key})
    assert denied.status == 401
    expect(page.locator("#restart-banner")).not_to_be_visible()


def test_process_alive_does_not_claim_provider_ready(router_server, page):
    def unavailable(route):
        data = route.fetch().json()
        data["readiness"] = {"state": "unavailable", "configured_providers": 1, "available_providers": 0}
        route.fulfill(json=data)
    page.route("**/v1/status", unavailable)
    login(page, router_server)
    expect(page.locator("#plain-state")).to_contain_text("not ready")
    expect(page.locator("#plain-title")).to_contain_text("No provider is ready")
    expect(page.locator("#plain-message")).to_contain_text("Check provider credentials")


@pytest.mark.parametrize('outcome', ['saved', 'rejected', 'network', 'missing-message'])
def test_feature_toggle_feedback_recovers(router_server, page, outcome):
    login(page, router_server)
    page.get_by_role('button', name='Settings', exact=True).click()
    switch = page.locator('#addon-model_discovery')
    expect(switch).to_be_visible()
    calls = []

    def save(route):
        calls.append(route.request.post_data_json)
        if outcome == 'network':
            route.abort()
        elif outcome == 'rejected':
            route.fulfill(status=503, json={'error': {'message': HOSTILE}})
        else:
            route.fulfill(json={'enabled': True, 'restart_required': False})

    page.route('**/v1/config/features/model_discovery', save)
    # Saving must finish even when a separate dashboard refresh is slow.
    page.evaluate('() => { refresh = () => new Promise(() => {}); }')
    if outcome == 'missing-message':
        page.locator('#settings-save-msg').evaluate('(el) => el.remove()')
    switch.click()
    expect(switch).to_be_enabled()
    expect(switch).not_to_have_class(re.compile(r'.*\bbusy\b.*'))
    assert calls == [{'enabled': True}]
    if outcome == 'saved':
        expect(page.locator('#settings-save-msg')).to_contain_text('Saved and applied')
        expect(page.locator('#restart-banner')).not_to_be_visible()
    elif outcome in ('network', 'rejected'):
        expect(page.locator('#settings-save-msg')).to_contain_text('Could not confirm')
        assert page.locator('#settings-save-msg img').count() == 0
        assert page.evaluate('window.hermesXss || false') is False


def test_automatic_free_discovery_save_needs_no_model_selection(router_server, page):
    calls=[]
    page.route('**/v1/config/keys/openrouter', lambda route: (calls.append(route.request.post_data_json), route.fulfill(json={"restart_required":False,"discovery":"queued","total_keys":1})))
    page.route('**/v1/config/model/openrouter', lambda route: (calls.append('unexpected model override'), route.abort()))
    login(page,router_server)
    page.get_by_role('button',name='Providers',exact=True).click()
    page.locator('#cfg-key-provider').select_option('openrouter')
    expect(page.locator('#cfg-manual-models')).not_to_be_visible()
    page.locator('#cfg-key-value').fill('mock-auto-secret')
    page.get_by_role('button',name='Save provider',exact=True).click()
    expect(page.locator('#cfg-key-msg')).to_contain_text('no restart needed')
    expect(page.locator('#cfg-key-value')).to_have_value('')
    assert calls == [{"key":"mock-auto-secret","discover_free":True}]
    page.locator('#cfg-key-provider').select_option('groq')
    expect(page.locator('#cfg-free-tier-label')).to_be_visible()
    expect(page.locator('#cfg-free-tier')).not_to_be_checked()



@pytest.mark.parametrize("router_server", [True], indirect=True)
def test_sessions_dashboard_uses_app_key_and_renders_transcripts_as_text(router_server, page):
    headers = {"Authorization": "Bearer " + AUTH_KEY}
    configured = page.request.post(router_server + "/v1/config/context",
        headers={"Authorization": "Bearer " + ADMIN_KEY}, data={"model_limits": {
            "local::test-local": {"context_window": 4096, "max_output_tokens": 256},
        }})
    assert configured.ok
    created = page.request.post(router_server + "/v1/sessions", headers=headers,
                                data={"title": HOSTILE})
    assert created.status == 201
    session_id = created.json()["id"]
    turn = page.request.post(router_server + f"/v1/sessions/{session_id}/messages",
                             headers={**headers, "Idempotency-Key": "browser-test"},
                             data={"content": HOSTILE, "max_tokens": 16})
    assert turn.ok, turn.text()
    prior = page.request.post(router_server + f"/v1/sessions/{session_id}/messages",
                              headers={**headers, "Idempotency-Key": "long-turn"},
                              data={"content": "x" * 2000, "max_tokens": 16})
    assert prior.ok
    assert page.request.post(router_server + "/v1/config/context",
        headers={"Authorization": "Bearer " + ADMIN_KEY}, data={"model_limits": {
            "local::test-local": {"context_window": 1800, "max_output_tokens": 256},
        }}).ok
    page.goto(router_server + "/sessions")
    page.get_by_label("Application key").fill(ADMIN_KEY)
    page.get_by_role("button", name="Load sessions").click()
    expect(page.get_by_role("status")).to_contain_text("valid application key")
    page.get_by_label("Application key").fill(AUTH_KEY)
    page.get_by_role("button", name="Load sessions").click()
    page.get_by_label("Session", exact=True).select_option(session_id)
    expect(page.locator("#turns")).to_contain_text(HOSTILE)
    page.get_by_label("Search by title, project or session ID").fill(session_id)
    page.get_by_role("button", name="Search", exact=True).click()
    page.get_by_label("Session", exact=True).select_option(session_id)
    expect(page.locator("#metadata")).to_contain_text(session_id)
    page.get_by_label("Continue the conversation").fill("Continue from the saved turn")
    page.get_by_label("Maximum output tokens").fill("16")
    page.get_by_label("When history exceeds the model's limit").select_option("summarize")
    page.get_by_role("button", name="Send message", exact=True).click()
    expect(page.get_by_role("status")).to_have_text("Turn saved.")
    expect(page.locator("#turns")).to_contain_text("quoted message indices 0")
    assert page.evaluate("window.hermesXss") is None
    assert page.evaluate("localStorage.length") == 0
    page.get_by_label("Title", exact=True).fill("Updated")
    page.get_by_role("button", name="Save title").click()
    expect(page.get_by_role("status")).to_have_text("Title saved.")
    with page.expect_download() as exported:
        page.get_by_role("button", name="Export transcript").click()
    transcript = json.loads(exported.value.path().read_text())
    assert transcript["session"]["title"] == "Updated"
    assert transcript["turns"][0]["input"] == HOSTILE
    page.get_by_role("button", name="Clear", exact=True).click()
    expect(page.locator("#turns")).to_be_empty()
    expect(page.get_by_label("Application key")).to_be_empty()


def test_access_key_model_scope_create_use_and_clear(router_server, page):
    login(page, router_server)
    page.get_by_role("button", name="Settings", exact=True).click()
    page.locator("#settings-access > summary").click()
    item = page.locator("#ak-model-scope .scope-item").filter(has_text="test-local")
    expect(item).to_contain_text("local")
    page.locator("#ak-model-filter").fill("no-such-model")
    expect(item).to_be_hidden()
    page.locator("#ak-model-filter").fill("TEST")
    expect(item).to_be_visible()
    page.locator("#ak-name").fill("local-only")
    item.locator("input").check()
    page.get_by_role("button", name="Create key", exact=True).click()
    expect(page.locator("#new-key-panel")).to_be_visible()
    key = page.locator("#new-key-value").input_value()
    row = page.locator("#access-keys-tbody tr").filter(has_text=key[-6:])
    expect(row).to_contain_text("Models: test-local")
    assert page.locator("#ak-model-filter").input_value() == ""
    assert not page.locator("#ak-model-scope input:checked").count()
    listed = page.request.get(router_server + "/v1/config/proxy-keys", headers={"Authorization": "Bearer " + ADMIN_KEY}).json()
    assert next(k for k in listed["keys"] if k["key_tail"] == key[-6:])["allowed_models"] == ["test-local"]
    reply = page.request.post(router_server + "/v1/chat/completions", headers={"Authorization": "Bearer " + key},
                              data={"model": "hermes-router", "messages": [{"role": "user", "content": "hi"}]})
    assert reply.ok and reply.json()["choices"][0]["message"]["content"] == "OK"
    row.get_by_role("button", name="Edit", exact=True).click()
    scope = row.locator('[aria-label="Models this key may use"] input[value="test-local"]')
    expect(scope).to_be_checked()
    scope.uncheck()
    row.get_by_role("button", name="Save", exact=True).click()
    expect(row).to_contain_text("Models: all")


def test_workspace_sidebar_search_analytics_and_mobile(router_server, page):
    login(page, router_server)
    expect(page.locator("#workspace-page-title")).to_have_text("Home")
    expect(page.locator("#overview-health")).to_contain_text("local")
    payload = {"model": "hermes-router", "messages": [{"role": "user", "content": "hello workspace"}]}
    assert page.request.post(router_server + "/v1/chat/completions",
                             headers={"Authorization": "Bearer " + AUTH_KEY}, data=payload).status == 200
    page.get_by_role("button", name="Refresh", exact=True).first.click()
    expect(page.locator("#overview-distribution")).to_contain_text("local")
    page.get_by_role("button", name="Collapse sidebar").click()
    expect(page.locator(".app-shell")).to_have_class(re.compile(r"\bcompact\b"))
    expect(page.locator("#sidebar-toggle")).to_have_attribute("aria-expanded", "false")
    page.get_by_role("button", name="Providers", exact=True).click()
    expect(page.locator("#workspace-page-title")).to_have_text("Providers")
    search = page.get_by_role("searchbox", name="Search providers and models")
    search.fill("does-not-exist")
    expect(page.locator("#provider-search-empty")).to_be_visible()
    expect(page.locator("#provider-card-grid .provider-card:visible")).to_have_count(0)
    search.fill("test-local")
    expect(page.locator("#provider-search-empty")).to_be_hidden()
    expect(page.get_by_role("switch", name="Route through local / test-local")).to_be_visible()
    page.get_by_role("button", name="Refresh", exact=True).click()
    expect(search).to_have_value("test-local")
    page.get_by_role("button", name="Expand sidebar").click()
    expect(page.locator("#sidebar-toggle")).to_have_attribute("aria-expanded", "true")
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.get_by_role("button", name="Settings", exact=True).click()
    page.get_by_role("button", name="Application access", exact=True).click()
    expect(page.locator("#settings-access")).to_have_attribute("open", "")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert page.evaluate("localStorage.length") == 0


def test_overview_analytics_renders_untrusted_provider_as_text(router_server, page):
    def status(route):
        data = route.fetch().json()
        template = data["providers"]["local"]
        data["providers"] = {HOSTILE: {**template, "stats": {
            **template.get("stats", {}), "total_requests": 12, "errors": 0}}}
        route.fulfill(json=data)
    page.route("**/v1/status", status)
    login(page, router_server)
    expect(page.locator("#overview-distribution")).to_contain_text(HOSTILE)
    expect(page.locator("#overview-health")).to_contain_text(HOSTILE)
    assert page.locator(".overview-analytics img").count() == 0
    assert page.evaluate("window.hermesXss") is None
