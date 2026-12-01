"""Compare 20 stateless and saved turns against an in-process, fixed upstream."""
import json
import os
from pathlib import Path
import runpy
import statistics
import subprocess
import sys
import time
import tracemalloc
from unittest.mock import Mock


def measure(enabled):
    runpy.run_path(str(Path(__file__).with_name("conftest.py")))
    os.environ["HR_MANAGED_SESSIONS"] = str(int(enabled))
    os.environ["HR_SESSION_DB"] = str(Path.cwd() / "benchmark.db")
    import router

    provider = {"name": "local", "model": "test", "models": ["test"],
                "base_url": "http://localhost:1/v1", "keys": ["fixture"]}
    router.PROVIDERS = [provider]
    router._CONTEXT_CONFIG = {"context_window": 0, "model_limits": {
        "local::test": {"context_window": 16384, "max_output_tokens": 128}}}
    router._ordered_providers = lambda *args: [{"provider": provider, "model": "test", "list_index": 0}]
    router.pool = Mock(key_count=Mock(return_value=1), get_key=Mock(return_value="fixture"))
    router.stats = Mock(breaker_open=Mock(return_value=False))
    router.cache = router.ResponseCache(ttl=0)
    response = Mock(status_code=200)
    response.json.side_effect = lambda: {"choices": [{"message": {"role": "assistant", "content": "OK"},
                                                       "finish_reason": "stop"}]}
    router._HTTP.post = Mock(return_value=response)
    client = router.app.test_client()
    headers = {"Authorization": "Bearer sk-test"}
    url = "/v1/chat/completions"
    if enabled:
        session = client.post("/v1/sessions", headers=headers, json={})
        assert session.status_code == 201
        url = "/v1/sessions/" + session.json["id"] + "/messages"
    history, times = [], []
    tracemalloc.start()
    for i in range(20):
        question = f"Remember note {i}"
        history.append({"role": "user", "content": question})
        body = {"content": question} if enabled else {"messages": history, "model": router.ROUTER_MODEL}
        started = time.perf_counter()
        result = client.post(url, headers={**headers, "Idempotency-Key": str(i)}, json={**body, "max_tokens": 16})
        times.append((time.perf_counter() - started) * 1000)
        assert result.status_code == 200, result.json
        history.append({"role": "assistant", "content": "OK"})
    _, peak = tracemalloc.get_traced_memory()
    assert router._HTTP.post.call_count == 20
    db = Path(os.environ["HR_SESSION_DB"])
    print(json.dumps({"managed": enabled, "median_ms": round(statistics.median(times), 2),
                      "peak_python_kib": round(peak / 1024), "session_db_bytes": db.stat().st_size if db.exists() else 0}))


if __name__ == "__main__":
    if len(sys.argv) == 2:
        measure(sys.argv[1] == "on")
    else:
        for mode in ("off", "on"):
            subprocess.run([sys.executable, __file__, mode], check=True)
