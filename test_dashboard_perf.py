"""Performance & bugfix unit/async tests for dashboard & gateway modules.

Run directly (`python test_dashboard_perf.py`) or via pytest (`pytest test_dashboard_perf.py`).
"""

import asyncio
import json
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).parent))

import config_store as _cfg  # noqa: E402
import crack_codebuddy_q  # noqa: E402
import server as _srv  # noqa: E402
import gateways.models as _gmodels  # noqa: E402
from dashboard import api_codebuddy_acp, api_crack, api_targets  # noqa: E402


# ─── 1. api_crack_status: off-loop + 30s TTL cache + singleflight + refresh ───

def test_api_crack_status_nonblocking_cache_singleflight_and_refresh():
    async def _run():
        api_crack.invalidate_crack_cache()
        calls = 0
        call_threads = []

        def slow_get_crack_status(label, secrets):
            nonlocal calls
            calls += 1
            call_threads.append(threading.current_thread().ident)
            time.sleep(0.3)
            return {"label": label, "call": calls}

        main_thread = threading.current_thread().ident
        fake_targets = [{"label": "codebuddy", "listenPort": 8084, "category": "crack"}]

        with (
            patch.object(_srv, "_TARGETS", fake_targets),
            patch.object(_srv, "_SECRETS", {"codebuddy_token": "tok"}),
            patch.object(api_crack.crack_common, "get_crack_status", side_effect=slow_get_crack_status),
        ):
            # 1a. Runs in worker thread (not blocking event loop) + singleflight coalesces concurrent calls
            fast_ticks = 0

            async def ticker():
                nonlocal fast_ticks
                for _ in range(5):
                    await asyncio.sleep(0.02)
                    fast_ticks += 1

            t0 = time.monotonic()
            res1, res2, _ = await asyncio.gather(
                api_crack.api_crack_status("codebuddy"),
                api_crack.api_crack_status("codebuddy"),
                ticker(),
            )
            elapsed = time.monotonic() - t0
            assert fast_ticks == 5, f"event loop stalled during get_crack_status: fast_ticks={fast_ticks}"
            assert calls == 1, f"singleflight should coalesce to 1 call, got {calls}"
            assert res1 == {"label": "codebuddy", "call": 1}
            assert res2 == {"label": "codebuddy", "call": 1}
            assert call_threads[0] != main_thread, "get_crack_status must run off the event loop thread"
            assert elapsed >= 0.25

            # 1b. Cached hit within 30s TTL returns immediately without calling upstream
            t1 = time.monotonic()
            res3 = await api_crack.api_crack_status("codebuddy")
            cache_elapsed = time.monotonic() - t1
            assert calls == 1
            assert res3 == {"label": "codebuddy", "call": 1}
            assert cache_elapsed < 0.05

            # 1c. refresh=True bypasses cache
            res4 = await api_crack.api_crack_status("codebuddy", refresh=True)
            assert calls == 2
            assert res4 == {"label": "codebuddy", "call": 2}

            # 1d. invalidate_crack_cache clears cache
            api_crack.invalidate_crack_cache("codebuddy")
            res5 = await api_crack.api_crack_status("codebuddy")
            assert calls == 3
            assert res5 == {"label": "codebuddy", "call": 3}

        api_crack.invalidate_crack_cache()

    asyncio.run(_run())


# ─── 2. crack_codebuddy_q: _call closes httpx.Client & uses bounded timeout ───

def test_crack_codebuddy_q_closes_client_and_timeout():
    closed_flags = []
    seen_timeouts = []

    class FakeResp:
        status_code = 200

        def json(self):
            return {"code": 0, "data": {}}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            seen_timeouts.append(kwargs.get("timeout"))
            self.closed = False

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            self.closed = True
            closed_flags.append(True)

        def post(self, url, **kwargs):
            return FakeResp()

    with patch.object(crack_codebuddy_q.httpx, "Client", FakeClient):
        base, data, status = crack_codebuddy_q._call("POST", "/v2/test", "tok", body={})

    assert status == 200
    assert data == {"code": 0, "data": {}}
    assert closed_flags == [True], "httpx.Client must be closed via context manager"
    assert len(seen_timeouts) == 1
    t = seen_timeouts[0]
    assert t.connect == 5.0 and t.read == 10.0, f"unexpected timeout: {t}"


# ─── 3. _fetch_live_models: cache + singleflight + stale fallback + force_refresh ───

def test_fetch_live_models_cache_singleflight_stale_and_force_refresh():
    async def _run():
        _gmodels.invalidate_live_models_cache()
        target = {
            "label": "openrouter-test",
            "targetProtocol": "https",
            "targetHost": "example.invalid",
            "targetPort": 443,
            "routePrefix": "/api/v1",
        }
        upstream_calls = 0
        mode = "ok"

        class FakeResp:
            def __init__(self, status_code, payload):
                self.status_code = status_code
                self._payload = payload

            def json(self):
                return self._payload

        class FakeAsyncClient:
            async def get(self, url, headers=None, timeout=None):
                nonlocal upstream_calls
                upstream_calls += 1
                await asyncio.sleep(0.05)
                if mode == "fail":
                    raise RuntimeError("upstream down")
                if mode == "ok2":
                    return FakeResp(200, {"data": [{"id": "m1"}, {"id": "m2"}, {"id": "m3"}]})
                return FakeResp(200, {"data": [{"id": "m1"}, {"id": "m2"}]})

        fake_client = FakeAsyncClient()

        async def fake_get_http_client():
            return fake_client

        with (
            patch.object(_srv, "get_http_client", fake_get_http_client),
            patch.object(_srv, "_SECRETS", {}),
        ):
            # 3a. Concurrent cold callers coalesce via singleflight to 1 upstream call
            r1, r2, r3 = await asyncio.gather(
                _gmodels._fetch_live_models(target),
                _gmodels._fetch_live_models(target),
                _gmodels._fetch_live_models(target),
            )
            assert upstream_calls == 1, f"expected 1 upstream call, got {upstream_calls}"
            assert r1 == ["m1", "m2"] and r2 == ["m1", "m2"] and r3 == ["m1", "m2"]

            # 3b. Cache hit does not call upstream
            r4 = await _gmodels._fetch_live_models(target)
            assert upstream_calls == 1
            assert r4 == ["m1", "m2"]

            # 3c. Expire TTL, simulate upstream error -> returns stale cached list
            ts, url, ids = _gmodels._LIVE_MODELS_CACHE["openrouter-test"]
            _gmodels._LIVE_MODELS_CACHE["openrouter-test"] = (ts - _gmodels._LIVE_MODELS_CACHE_TTL - 10, url, ids)
            mode = "fail"
            r5 = await _gmodels._fetch_live_models(target)
            assert upstream_calls == 2
            assert r5 == ["m1", "m2"], f"expected stale cache fallback, got {r5}"

            # 3d. force_refresh=True hits upstream even when fresh
            mode = "ok2"
            r6 = await _gmodels._fetch_live_models(target, force_refresh=True)
            assert upstream_calls == 3
            assert r6 == ["m1", "m2", "m3"]

        _gmodels.invalidate_live_models_cache()

    asyncio.run(_run())


# ─── 4. api_target_models_html: edit=1, refresh=0 returns immediately ───

def test_api_target_models_html_fast_nonblocking_on_edit_open():
    async def _run():
        _gmodels.invalidate_live_models_cache()
        target = {
            "label": "openrouter-fast",
            "listenPort": 8090,
            "category": "free",
            "handler": "passthrough",
            "targetProtocol": "https",
            "targetHost": "openrouter.ai",
            "targetPort": 443,
            "routePrefix": "/api/v1",
            "models": [{"id": "local/model-a", "enabled": True}],
        }
        bg_started = asyncio.Event()

        async def slow_fetch_live(t, *, force_refresh=False):
            bg_started.set()
            await asyncio.sleep(2.0)
            return ["upstream/model-b"]

        with (
            patch.object(_srv, "_TARGETS", [target]),
            patch.object(api_targets, "_fetch_live_models", side_effect=slow_fetch_live),
        ):
            # 4a. Cold cache + refresh=0 -> immediate local response (<100ms), background task scheduled
            t0 = time.monotonic()
            resp = await api_targets.api_target_models_html("openrouter-fast", edit=1, refresh=0)
            elapsed = time.monotonic() - t0
            body = resp.body.decode("utf-8")
            assert elapsed < 0.1, f"edit=1, refresh=0 took {elapsed:.3f}s (expected <0.1s)"
            assert resp.headers.get("X-Models-Source") == "local"
            assert "local/model-a" in body
            await asyncio.wait_for(bg_started.wait(), timeout=0.5)

            # Cancel pending background refresh tasks so loop shuts down cleanly
            for task in list(api_targets._BG_REFRESH_TASKS):
                task.cancel()
            await asyncio.gather(*list(api_targets._BG_REFRESH_TASKS), return_exceptions=True)

            # 4b. Warm cache + refresh=0 -> immediate cached response with upstream models
            url, key = _gmodels._live_models_url_and_key(target)
            _gmodels._LIVE_MODELS_CACHE[key] = (time.monotonic(), url, ["cached/model-c"])
            t1 = time.monotonic()
            resp2 = await api_targets.api_target_models_html("openrouter-fast", edit=1, refresh=0)
            elapsed2 = time.monotonic() - t1
            body2 = resp2.body.decode("utf-8")
            assert elapsed2 < 0.1
            assert resp2.headers.get("X-Models-Source") == "cache"
            assert "cached/model-c" in body2

        _gmodels.invalidate_live_models_cache()

    asyncio.run(_run())


# ─── 5. api_prune_models: protects models nested in handler=="anthropic" target ───

def test_api_prune_models_protects_nested_anthropic_models():
    async def _run():
        _gmodels.invalidate_live_models_cache()
        cfg = {
            "models": [],  # top-level emptied after T3 schema migration
            "targets": [
                {
                    "label": "anthropic",
                    "listenPort": 8081,
                    "category": "free",
                    "handler": "anthropic",
                    "models": [
                        {
                            "name": "haiku",
                            "aliases": [],
                            "target": {"port": 8082, "model": "claude-haiku-4.5"},
                        }
                    ],
                },
                {
                    "label": "copilot-ent",
                    "listenPort": 8082,
                    "category": "crack",
                    "handler": "copilot",
                    "targetHost": "api.example.com",
                    "crackTool": "crack_copilot.py",
                    "models": [
                        {"id": "claude-haiku-4.5", "enabled": True},
                        {"id": "gpt-4o-live", "enabled": True},
                        {"id": "deprecated-model", "enabled": True},
                    ],
                },
            ],
        }
        saved_cfgs = []

        async def fake_fetch_live(t, *, force_refresh=False):
            assert force_refresh is True, "prune-models must force_refresh=True"
            return ["gpt-4o-live", "claude-haiku-4.5"]

        orig_get_anth = _cfg._get_anthropic_target
        anth_lookups = []

        def spy_get_anth(c):
            res = orig_get_anth(c)
            anth_lookups.append(res)
            return res

        with (
            patch.object(_srv, "_TARGETS", cfg["targets"]),
            patch.object(api_targets, "_fetch_live_models", side_effect=fake_fetch_live),
            patch.object(_cfg, "load_targets", return_value=cfg),
            patch.object(_cfg, "_get_anthropic_target", side_effect=spy_get_anth),
            patch.object(_cfg, "validate_targets", return_value=[]),
            patch.object(_cfg, "save_targets", side_effect=lambda c: saved_cfgs.append(c)),
            patch.object(api_targets, "_reload_targets", AsyncMock(return_value=[])),
        ):
            res = await api_targets.api_prune_models("copilot-ent")

        assert res["ok"] is True
        assert res["removed"] == ["deprecated-model"]
        assert res["keptCount"] == 2
        assert len(anth_lookups) == 1 and anth_lookups[0]["handler"] == "anthropic"
        assert len(saved_cfgs) == 1
        kept_ids = [m["id"] for m in saved_cfgs[0]["targets"][1]["models"]]
        assert kept_ids == ["claude-haiku-4.5", "gpt-4o-live"]

    asyncio.run(_run())


# ─── 6. api_codebuddy_acp: preserves agent config + mtime catalog cache ───

def test_api_codebuddy_acp_preserves_agent_and_caches_catalog():
    with tempfile.TemporaryDirectory() as tmp:
        cfg_path = Path(tmp) / "codebuddy-acp-config.json"
        cfg_path.write_text(
            json.dumps({
                "pro": {"default_model": "hy4-preview", "fallback_model": "deepseek-v4.1-flash"},
                "flash": {"default_model": "hy3", "fallback_model": "deepseek-v4.1-flash"},
                "agent": {"name": "custom-agent", "enabled": False, "prompt": "Be concise."},
            }),
            encoding="utf-8",
        )
        storage_dir = Path(tmp) / "local_storage"
        storage_dir.mkdir()
        entry_file = storage_dir / "entry_abc.info"
        entry_file.write_text("{}", encoding="utf-8")

        reader_path = Path(tmp) / "codebuddy_catalog.py"
        counter_file = Path(tmp) / "read_count.txt"
        reader_path.write_text(
            f"LOCAL_STORAGE = {str(storage_dir)!r}\n"
            f"_COUNT_FILE = {str(counter_file)!r}\n"
            "def read_models():\n"
            "    n = int(open(_COUNT_FILE).read()) if __import__('os').path.exists(_COUNT_FILE) else 0\n"
            "    open(_COUNT_FILE, 'w').write(str(n + 1))\n"
            "    return [{'id': 'hy4-preview', 'billing': 'free'}]\n"
            "def refresh():\n"
            "    return read_models()\n",
            encoding="utf-8",
        )

        old_mod_cache = api_codebuddy_acp._CATALOG_MOD_CACHE
        old_rows_cache = api_codebuddy_acp._CATALOG_ROWS_CACHE
        try:
            api_codebuddy_acp._CATALOG_MOD_CACHE = None
            api_codebuddy_acp._CATALOG_ROWS_CACHE = None
            with (
                patch.object(api_codebuddy_acp, "CONFIG_PATH", str(cfg_path)),
                patch.object(api_codebuddy_acp, "_CATALOG_READER_PATH", str(reader_path)),
            ):
                loaded = api_codebuddy_acp._read_config()
                assert loaded["agent"] == {
                    "name": "custom-agent",
                    "enabled": False,
                    "prompt": "Be concise.",
                }, f"agent config lost: {loaded['agent']}"

                rows1 = api_codebuddy_acp._read_catalog(refresh=False)
                rows2 = api_codebuddy_acp._read_catalog(refresh=False)
                assert rows1 == [{"id": "hy4-preview", "billing": "free"}]
                assert rows2 == rows1
                assert counter_file.read_text() == "1", "catalog should be served from mtime cache on 2nd call"
        finally:
            api_codebuddy_acp._CATALOG_MOD_CACHE = old_mod_cache
            api_codebuddy_acp._CATALOG_ROWS_CACHE = old_rows_cache


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    passed = 0
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"PASS {fn.__name__}")
            passed += 1
        except Exception as e:
            print(f"FAIL {fn.__name__}: {type(e).__name__}: {e}")
            failed += 1
    print(f"\n{passed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
