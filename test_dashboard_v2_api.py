"""Unit & async tests for Dashboard v2 backend JSON APIs.

Covers:
1. GET /api/targets/{label}/models?format=json&refresh=0 (cold/warm/live, non-blocking, schema)
2. GET /api/targets/{label}/models?format=html (backwards compatibility)
3. GET /api/dashboard/snapshot (schema, checkinOnly, zero secret leaks, dead/slow ports, DB errors)

Run directly (`python test_dashboard_v2_api.py`) or via pytest (`pytest test_dashboard_v2_api.py`).
"""

import asyncio
import json
import socket
import sys
import time
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi import FastAPI

sys.path.insert(0, str(Path(__file__).parent))

import config_store as _cfg  # noqa: E402
import server as _srv  # noqa: E402
import gateways.models as _gmodels  # noqa: E402
import gateways.usage_store as _usage_store  # noqa: E402
from dashboard import api_targets  # noqa: E402
from dashboard.routes import dashboard_router  # noqa: E402


def _make_test_app() -> FastAPI:
    app = FastAPI()
    app.include_router(dashboard_router)
    return app


def _unused_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


# ─── 1. /api/targets/{label}/models?format=json ──────────────────────────────

def test_target_models_json_cold_warm_and_live_refresh():
    async def _run():
        _gmodels.invalidate_live_models_cache()
        target = {
            "label": "nous-test",
            "listenPort": 8087,
            "category": "crack",
            "handler": "passthrough",
            "targetProtocol": "https",
            "targetHost": "portal.example.invalid",
            "targetPort": 443,
            "routePrefix": "/v1",
            "isFree": False,
            "models": [
                {"id": "m-first", "enabled": False},
                {"id": "m-second", "enabled": True},
            ],
        }
        bg_started = asyncio.Event()
        mode = "slow"

        async def mock_fetch_live(t, *, force_refresh=False):
            if mode == "slow":
                bg_started.set()
                await asyncio.sleep(2.0)
                return ["m-upstream"]
            return ["m-live-1", "m-first"]

        app = _make_test_app()
        model_stats = {
            "nous-test": {
                "m-second": {"requests": 5, "ok": 4, "err": 1, "translated429": 0}
            }
        }

        with (
            patch.object(_srv, "_TARGETS", [target]),
            patch.object(_srv, "_MODEL_REGISTRY", None),
            patch.object(api_targets, "_MODEL_STATS", model_stats),
            patch.object(api_targets, "_fetch_live_models", side_effect=mock_fetch_live),
        ):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                # 1a. Cold cache + refresh=0 -> instant local response, background refresh triggered
                t0 = time.monotonic()
                r_cold = await client.get("/api/targets/nous-test/models?format=json&refresh=0")
                elapsed = time.monotonic() - t0
                assert r_cold.status_code == 200
                assert "application/json" in r_cold.headers.get("content-type", "")
                assert r_cold.headers.get("X-Models-Source") == "local"
                assert elapsed < 0.2, f"cold format=json blocked for {elapsed:.3f}s"

                data = r_cold.json()
                assert data["label"] == "nous-test"
                assert data["port"] == 8087
                assert data["handler"] == "passthrough"
                assert data["category"] == "crack"
                assert data["canPrune"] is False
                assert data["source"] == "local"
                assert data["stale"] is True
                assert data["syncedAt"] is None
                # Canonical order preserved + stats & isFree attached
                assert [m["id"] for m in data["models"]] == ["m-first", "m-second"]
                assert data["models"][0]["enabled"] is False
                assert data["models"][0]["isFree"] is False
                assert data["models"][0]["requests"] == 0
                assert data["models"][1]["enabled"] is True
                assert data["models"][1]["requests"] == 5
                assert data["models"][1]["ok"] == 4
                assert data["models"][1]["err"] == 1

                await asyncio.wait_for(bg_started.wait(), timeout=0.5)
                for task in list(api_targets._BG_REFRESH_TASKS):
                    task.cancel()
                await asyncio.gather(*list(api_targets._BG_REFRESH_TASKS), return_exceptions=True)

                # 1b. Warm cache + refresh=0 -> immediate cache hit with syncedAt
                url, key = _gmodels._live_models_url_and_key(target)
                _gmodels._LIVE_MODELS_CACHE[key] = (
                    time.monotonic(),
                    url,
                    ["m-first", "m-second", "m-third"],
                )
                t1 = time.monotonic()
                r_warm = await client.get("/api/targets/nous-test/models?format=json&refresh=0")
                assert (time.monotonic() - t1) < 0.2
                assert r_warm.status_code == 200
                assert r_warm.headers.get("X-Models-Source") == "cache"
                warm_data = r_warm.json()
                assert warm_data["source"] == "cache"
                assert warm_data["stale"] is False
                assert isinstance(warm_data["syncedAt"], str)
                datetime.fromisoformat(warm_data["syncedAt"])
                assert [m["id"] for m in warm_data["models"]] == ["m-first", "m-second", "m-third"]
                assert warm_data["models"][0]["enabled"] is False
                assert warm_data["models"][2]["enabled"] is True

                # 1c. refresh=1 -> live fetch
                mode = "live"
                r_live = await client.get("/api/targets/nous-test/models?format=json&refresh=1")
                assert r_live.status_code == 200
                assert r_live.headers.get("X-Models-Source") == "live"
                live_data = r_live.json()
                assert live_data["source"] == "live"
                assert live_data["stale"] is False
                assert isinstance(live_data["syncedAt"], str)
                assert [m["id"] for m in live_data["models"]] == ["m-live-1", "m-first", "m-second"]

                # 1d. 404 on unknown target
                r_404 = await client.get("/api/targets/nonexistent/models?format=json")
                assert r_404.status_code == 404

        _gmodels.invalidate_live_models_cache()

    asyncio.run(_run())


# ─── 2. /api/targets/{label}/models?format=html backwards compatibility ─────

def test_target_models_html_backwards_compatible():
    async def _run():
        _gmodels.invalidate_live_models_cache()
        target = {
            "label": "nous-html",
            "listenPort": 8087,
            "category": "crack",
            "handler": "passthrough",
            "targetProtocol": "https",
            "targetHost": "portal.example.invalid",
            "targetPort": 443,
            "models": [
                {"id": "hidden-model", "enabled": False},
                {"id": "visible-model", "enabled": True},
            ],
        }
        app = _make_test_app()
        with (
            patch.object(_srv, "_TARGETS", [target]),
            patch.object(api_targets, "_fetch_live_models", return_value=[]),
        ):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                r_default = await client.get("/api/targets/nous-html/models")
                assert r_default.status_code == 200
                assert "text/html" in r_default.headers.get("content-type", "")
                assert "visible-model" in r_default.text
                assert "hidden-model" not in r_default.text

                r_edit = await client.get("/api/targets/nous-html/models?format=html&edit=1&refresh=0")
                assert r_edit.status_code == 200
                assert "text/html" in r_edit.headers.get("content-type", "")
                assert r_edit.headers.get("X-Models-Source") == "local"
                assert "visible-model" in r_edit.text
                assert "hidden-model" in r_edit.text
                assert "model-editor-list" in r_edit.text

        for task in list(api_targets._BG_REFRESH_TASKS):
            task.cancel()
        await asyncio.gather(*list(api_targets._BG_REFRESH_TASKS), return_exceptions=True)
        _gmodels.invalidate_live_models_cache()

    asyncio.run(_run())


# ─── 3. /api/dashboard/snapshot schema, checkinOnly & secret safety ──────────

def test_snapshot_schema_checkin_only_and_no_secret_leaks():
    async def _run():
        cfg = _cfg.load_targets()
        real_targets = cfg["targets"]
        anth_target = _cfg._get_anthropic_target(cfg) or {}
        models_cfg = {
            "models": anth_target.get("models", []),
            "modelDefaults": anth_target.get("modelDefaults", {"defaultPort": 8082}),
        }
        fake_secrets = {
            "copilot_token": "gho_SUPER_SECRET_CORP_TOKEN_12345",
            "copilot_personal_token": "ghp_SUPER_SECRET_PERSONAL_67890",
            "codebuddy_token": "cb_SECRET_TOKEN_ABCDE",
            "trae_work_token": "tw_SECRET_TOKEN_FGHIJ",
            "openrouter_token": "sk-or-SECRET-KEY-99999",
        }
        # Include any real secrets from secrets.json in leak check as well
        disk_secrets = _cfg.load_secrets()
        forbidden_values = [
            v for v in list(fake_secrets.values()) + list(disk_secrets.values())
            if isinstance(v, str) and len(v) >= 6
        ]

        alive_port = 8082

        class FakeResp:
            def __init__(self, status_code, payload):
                self.status_code = status_code
                self._payload = payload

            def json(self):
                return self._payload

        class FakeProbeClient:
            async def get(self, url, timeout=None):
                if f":{alive_port}/" in url:
                    return FakeResp(200, {"startedAt": datetime.now().isoformat()})
                raise httpx.ConnectError("port down")

        async def fake_get_client():
            return FakeProbeClient()

        app = _make_test_app()
        with (
            patch.object(_srv, "_TARGETS", real_targets),
            patch.object(_srv, "_SECRETS", fake_secrets),
            patch.object(_srv, "_MODELS_CFG", models_cfg),
            patch.object(_srv, "_MODEL_REGISTRY", _gmodels.ModelRegistry({"targets": real_targets, "models": models_cfg["models"]})),
            patch.object(_srv, "get_http_client", fake_get_client),
        ):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                t0 = time.monotonic()
                resp = await client.get("/api/dashboard/snapshot")
                elapsed = time.monotonic() - t0
                assert resp.status_code == 200
                assert elapsed < 0.5, f"snapshot took too long: {elapsed:.3f}s"

                snap = resp.json()
                raw_json = resp.text

        # Top-level schema
        for key in (
            "serverTime", "lanIp", "listenPort", "dashboardPort",
            "totalRequests", "totalOk", "totalErr", "total429", "uptimeSeconds",
            "targets", "anthropic", "aggregateStatus", "dangling", "trends",
        ):
            assert key in snap, f"snapshot missing top-level key: {key}"
        datetime.fromisoformat(snap["serverTime"])

        # Never leak any secret value
        for secret_val in forbidden_values:
            assert secret_val not in raw_json, "snapshot leaked a secret value!"

        # Targets schema + checkinOnly check + gemini excluded
        by_label = {t["label"]: t for t in snap["targets"]}
        assert "gemini" not in by_label, "gemini should not be in targets.json snapshot"
        for expected_checkin in ("codebuddy", "trae-work"):
            assert expected_checkin in by_label, f"missing disabled crack target {expected_checkin}"
            t_item = by_label[expected_checkin]
            assert t_item["enabled"] is False
            assert t_item["checkinOnly"] is True
            assert t_item["alive"] is False
            assert t_item["uptime"] == "—"
            assert t_item["secretSet"] is True

        assert by_label["copilot-enterprise"]["alive"] is True
        assert by_label["copilot-enterprise"]["checkinOnly"] is False
        assert by_label["copilot-enterprise"]["canPrune"] is True
        assert by_label["copilot-enterprise"]["secretSet"] is True
        assert by_label["openrouter"]["alive"] is False

        required_target_keys = (
            "label", "name", "listenPort", "category", "handler", "isFree",
            "enabled", "checkinOnly", "alive", "uptime", "targetHost", "targetPort",
            "targetProtocol", "routePrefix", "crackTool", "secretRef", "secretSet",
            "hasModels", "stats", "models", "modelCount", "enabledModelCount",
            "responsesModels", "decisionRoutes", "canPrune",
        )
        for t_item in snap["targets"]:
            for k in required_target_keys:
                assert k in t_item, f"target {t_item.get('label')} missing key {k}"
            assert isinstance(t_item["secretSet"], bool)
            assert t_item["modelCount"] == len(t_item["models"])

        # Non-crack disabled target must NOT get checkinOnly=True
        disabled_gemini = {
            "label": "gemini",
            "listenPort": 8092,
            "category": "free",
            "handler": "gemini-native",
            "enabled": False,
            "targetHost": "generativelanguage.googleapis.com",
            "targetPort": 443,
            "models": [],
        }
        with (
            patch.object(_srv, "_TARGETS", [disabled_gemini]),
            patch.object(_srv, "_SECRETS", {}),
            patch.object(_srv, "_MODEL_REGISTRY", None),
            patch.object(_srv, "get_http_client", fake_get_client),
        ):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                r2 = await client.get("/api/dashboard/snapshot")
                assert r2.status_code == 200
                items2 = r2.json()["targets"]
                assert len(items2) == 1
                assert items2[0]["checkinOnly"] is False

        # Anthropic & trends schema
        assert {"port", "models", "modelDefaults", "tokenSaver"}.issubset(snap["anthropic"].keys())
        assert isinstance(snap["aggregateStatus"], dict) and "configured" in snap["aggregateStatus"]
        assert isinstance(snap["dangling"], list)
        for tk in ("usage7", "usage30", "anthropic7", "anthropic30", "aggregator7", "aggregator30"):
            assert isinstance(snap["trends"].get(tk), list), f"trends.{tk} must be a list"

    asyncio.run(_run())


# ─── 4. /api/dashboard/snapshot handles dead & slow hanging ports cleanly ────

def test_snapshot_dead_and_hanging_ports_bounded_time():
    async def _run():
        dead_port = _unused_local_port()

        # Bind a TCP server that accepts connections but never sends HTTP bytes (simulates hang)
        async def _hang_handler(reader, writer):
            try:
                await asyncio.sleep(5.0)
            except asyncio.CancelledError:
                pass
            finally:
                writer.close()

        hang_srv = await asyncio.start_server(_hang_handler, "127.0.0.1", 0)
        hang_port = hang_srv.sockets[0].getsockname()[1]

        targets = [
            {
                "label": "dead-target",
                "listenPort": dead_port,
                "category": "free",
                "handler": "passthrough",
                "targetHost": "example.invalid",
                "enabled": True,
                "models": [],
            },
            {
                "label": "hang-target",
                "listenPort": hang_port,
                "category": "free",
                "handler": "passthrough",
                "targetHost": "example.invalid",
                "enabled": True,
                "models": [],
            },
        ]

        app = _make_test_app()
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(30.0), trust_env=False) as real_pool:
                async def real_get_client():
                    return real_pool

                with (
                    patch.object(_srv, "_TARGETS", targets),
                    patch.object(_srv, "_SECRETS", {}),
                    patch.object(_srv, "_MODEL_REGISTRY", None),
                    patch.object(_srv, "get_http_client", real_get_client),
                ):
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                        t0 = time.monotonic()
                        resp = await client.get("/api/dashboard/snapshot")
                        elapsed = time.monotonic() - t0
                        assert resp.status_code == 200
                        assert elapsed < 1.3, f"snapshot hung on stalled port: {elapsed:.3f}s"
                        by_lbl = {t["label"]: t for t in resp.json()["targets"]}
                        assert by_lbl["dead-target"]["alive"] is False
                        assert by_lbl["dead-target"]["uptime"] == "—"
                        assert by_lbl["hang-target"]["alive"] is False
                        assert by_lbl["hang-target"]["uptime"] == "—"
        finally:
            hang_srv.close()
            await hang_srv.wait_closed()

    asyncio.run(_run())


# ─── 5. /api/dashboard/snapshot handles usage_store DB errors gracefully ─────

def test_snapshot_usage_store_db_error_graceful():
    async def _run():
        app = _make_test_app()

        def boom(days):
            raise RuntimeError("sqlite database is locked")

        with (
            patch.object(_srv, "_TARGETS", []),
            patch.object(_srv, "_SECRETS", {}),
            patch.object(_srv, "_MODEL_REGISTRY", None),
            patch.object(_usage_store, "get_trend", side_effect=boom),
            patch.object(_usage_store, "get_anthropic_trend", side_effect=boom),
            patch.object(_usage_store, "get_aggregator_trend", side_effect=boom),
        ):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.get("/api/dashboard/snapshot")
                assert resp.status_code == 200
                trends = resp.json()["trends"]
                assert trends == {
                    "usage7": [],
                    "usage30": [],
                    "anthropic7": [],
                    "anthropic30": [],
                    "aggregator7": [],
                    "aggregator30": [],
                }

    asyncio.run(_run())


# ─── 6. Model metadata preservation (_merge_live_and_local_models & PUT) ──────

def test_merge_live_and_local_models_preserves_metadata():
    local_m1 = {
        "id": "m1",
        "enabled": False,
        "display_name": "Model One",
        "isFree": True,
        "aliases": ["m1-alias"],
        "contextWindow": 128000,
    }
    local_only = {
        "id": "m-local",
        "enabled": True,
        "display_name": "Local Only",
        "isFree": False,
        "aliases": ["local-alias"],
        "contextWindow": 32768,
    }
    local_models = [
        local_m1,
        local_only,
        {"id": "全部模型", "enabled": True},
        "m-str",
    ]
    merged = api_targets._merge_live_and_local_models(["m-new", "m1", "全部模型"], local_models)
    by_id = {m["id"]: m for m in merged}

    assert [m["id"] for m in merged] == ["m-new", "m1", "m-local", "m-str"]
    assert by_id["m-new"] == {"id": "m-new", "enabled": True}
    assert by_id["m1"] == {
        "id": "m1",
        "enabled": False,
        "display_name": "Model One",
        "isFree": True,
        "aliases": ["m1-alias"],
        "contextWindow": 128000,
    }
    assert by_id["m1"] is not local_m1
    assert by_id["m-local"] == local_only
    assert by_id["m-local"] is not local_only
    assert by_id["m-str"] == {"id": "m-str", "enabled": True}
    assert "全部模型" not in by_id

    # Verify _serialize_target_models_json retains display_name & isFree from merged dicts
    serialized = api_targets._serialize_target_models_json(
        {"label": "test-meta", "category": "paid", "handler": "passthrough"},
        merged,
    )
    ser_by_id = {m["id"]: m for m in serialized}
    assert ser_by_id["m1"]["display"] == "Model One"
    assert ser_by_id["m1"]["isFree"] is True
    assert ser_by_id["m1"]["enabled"] is False
    assert ser_by_id["m-local"]["display"] == "Local Only"
    assert ser_by_id["m-local"]["isFree"] is False



def test_serialize_target_models_json_includes_raw_metadata():
    model_obj = {
        "id": "m-raw",
        "enabled": True,
        "display_name": "Raw Model",
        "aliases": ["raw-alias"],
        "isFree": True,
        "contextWindow": 16384,
    }
    serialized = api_targets._serialize_target_models_json(
        {"label": "test-raw", "category": "paid", "handler": "passthrough"},
        [model_obj],
    )
    assert len(serialized) == 1
    m = serialized[0]
    assert m["id"] == "m-raw"
    assert m["enabled"] is True
    assert m["display"] == "Raw Model"
    assert "raw" in m
    assert m["raw"] == {
        "display_name": "Raw Model",
        "aliases": ["raw-alias"],
        "isFree": True,
        "contextWindow": 16384,
    }


def test_put_target_models_replace_mode_drops_removed_keys():
    async def _run():
        orig_m1 = {
            "id": "m1",
            "enabled": True,
            "display_name": "Model One",
            "aliases": ["one"],
            "contextWindow": 100000,
        }
        fake_cfg = {
            "targets": [
                {
                    "label": "replace-target",
                    "listenPort": 8099,
                    "category": "free",
                    "handler": "passthrough",
                    "targetHost": "example.invalid",
                    "models": [orig_m1],
                }
            ]
        }
        saved_cfgs = []

        def fake_load_targets():
            return json.loads(json.dumps(fake_cfg))

        def fake_save_targets(cfg):
            saved_cfgs.append(cfg)
            fake_cfg.clear()
            fake_cfg.update(json.loads(json.dumps(cfg)))

        async def fake_reload_targets():
            return None

        app = _make_test_app()
        with (
            patch.object(_cfg, "load_targets", side_effect=fake_load_targets),
            patch.object(_cfg, "save_targets", side_effect=fake_save_targets),
            patch.object(api_targets, "_reload_targets", side_effect=fake_reload_targets),
            patch.object(api_targets, "invalidate_live_models_cache"),
        ):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                # 1. Without replaceModels (or false), existing merge behavior preserves keys
                resp1 = await client.put(
                    "/api/targets/replace-target",
                    json={
                        "models": [
                            {"id": "m1", "enabled": False}
                        ]
                    },
                )
                assert resp1.status_code == 200, resp1.text
                models_after1 = saved_cfgs[-1]["targets"][0]["models"]
                assert models_after1[0] == {
                    "id": "m1",
                    "enabled": False,
                    "display_name": "Model One",
                    "aliases": ["one"],
                    "contextWindow": 100000,
                }

                # 2. With replaceModels=True, explicitly dropped optional keys are NOT resurrected
                resp2 = await client.put(
                    "/api/targets/replace-target",
                    json={
                        "replaceModels": True,
                        "models": [
                            {"id": "m1", "enabled": True}
                        ]
                    },
                )
                assert resp2.status_code == 200, resp2.text
                models_after2 = saved_cfgs[-1]["targets"][0]["models"]
                assert models_after2[0] == {
                    "id": "m1",
                    "enabled": True,
                }

    asyncio.run(_run())


def test_put_target_models_preserves_metadata_and_handles_edge_cases():
    async def _run():
        orig_m1 = {
            "id": "m1",
            "enabled": True,
            "display_name": "Model One",
            "isFree": True,
            "aliases": ["one", "m1-fast"],
            "contextWindow": 200000,
        }
        orig_m2 = {
            "id": "m2",
            "enabled": True,
            "display_name": "Model Two",
        }
        fake_cfg = {
            "targets": [
                {
                    "label": "meta-target",
                    "listenPort": 8098,
                    "category": "free",
                    "handler": "passthrough",
                    "targetHost": "example.invalid",
                    "models": [orig_m1, orig_m2],
                }
            ]
        }
        saved_cfgs = []

        def fake_load_targets():
            return json.loads(json.dumps(fake_cfg))

        def fake_save_targets(cfg):
            saved_cfgs.append(cfg)
            fake_cfg.clear()
            fake_cfg.update(json.loads(json.dumps(cfg)))

        async def fake_reload_targets():
            return None

        app = _make_test_app()
        with (
            patch.object(_cfg, "load_targets", side_effect=fake_load_targets),
            patch.object(_cfg, "save_targets", side_effect=fake_save_targets),
            patch.object(api_targets, "_reload_targets", side_effect=fake_reload_targets),
            patch.object(api_targets, "invalidate_live_models_cache"),
        ):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.put(
                    "/api/targets/meta-target",
                    json={
                        "models": [
                            {"id": "m1", "enabled": False},
                            {"id": "m3", "enabled": True},
                            {"id": "全部模型", "enabled": True},
                            "全部模型",
                        ]
                    },
                )
                assert resp.status_code == 200, resp.text
                assert resp.json() == {"ok": True, "label": "meta-target"}

                models_after = saved_cfgs[-1]["targets"][0]["models"]
                assert [m["id"] for m in models_after] == ["m1", "m3"]
                assert models_after[0] == {
                    "id": "m1",
                    "enabled": False,
                    "display_name": "Model One",
                    "isFree": True,
                    "aliases": ["one", "m1-fast"],
                    "contextWindow": 200000,
                }
                assert models_after[1] == {"id": "m3", "enabled": True}

                # String reference & duplicate IDs (keep last, preserve metadata)
                resp2 = await client.put(
                    "/api/targets/meta-target",
                    json={
                        "models": [
                            "m1",
                            {"id": "m3", "enabled": True},
                            {"id": "m3", "enabled": False, "contextWindow": 64000},
                            "m4-str",
                        ]
                    },
                )
                assert resp2.status_code == 200, resp2.text
                models_after2 = saved_cfgs[-1]["targets"][0]["models"]
                assert models_after2 == [
                    {
                        "id": "m1",
                        "enabled": False,
                        "display_name": "Model One",
                        "isFree": True,
                        "aliases": ["one", "m1-fast"],
                        "contextWindow": 200000,
                    },
                    {"id": "m3", "enabled": False, "contextWindow": 64000},
                    "m4-str",
                ]

    asyncio.run(_run())


def test_snapshot_reconciles_anthropic_aliases_and_aggregator_models():
    """Test that dashboard snapshot reconciles anthropic aliases and aggregator models correctly."""
    from dashboard import api_snapshot

    # Save original globals
    orig_targets = _srv._TARGETS
    orig_srv_anthropic_stats = _srv._ANTHROPIC_STATS
    orig_srv_model_stats = _srv._MODEL_STATS
    orig_snap_anthropic_stats = api_snapshot._ANTHROPIC_STATS
    orig_snap_model_stats = api_snapshot._MODEL_STATS
    orig_agg_engine = _srv._AGGREGATOR_ENGINE

    # Mock aggregator engine class/stub
    class MockAggEngine:
        def get_stats(self):
            return {
                "virtual_models": {
                    "vm-a": {
                        "member1": {"requests": 3, "ok": 2, "err": 1, "degraded": 0},
                        "member2": {"requests": 1, "ok": 0, "err": 0, "degraded": 1},
                    },
                    "vm-b": {
                        "member1": {"requests": 2, "ok": 2, "err": 0, "degraded": 0},
                    }
                },
                "breakers": {},
                "session": {},
                "started_at": 1700000000.0,
            }

    stub_targets = [
        {
            "label": "anthropic",
            "listenPort": 8081,
            "category": "paid",
            "handler": "anthropic",
            "models": [
                {"id": "claude-sonnet-5", "aliases": ["sonnet", "claude-sonnet-4-20250514"]}
            ]
        },
        {
            "label": "aggregator",
            "listenPort": 8080,
            "category": "aggregate",
            "handler": "aggregator",
            "virtualModels": {
                "vm-a": {},
                "vm-b": {}
            }
        }
    ]

    stub_anthropic_stats = {
        "totalRequests": 5,
        "passthroughOk": 3,
        "passthroughError": 2,
    }

    stub_model_stats = {
        "anthropic": {
            "claude-sonnet-5": {"requests": 1, "ok": 1, "err": 0},
            "sonnet": {"requests": 2, "ok": 1, "err": 1},
            "claude-sonnet-4-20250514": {"requests": 2, "ok": 1, "err": 1},
        }
    }

    app = _make_test_app()

    try:
        _srv._TARGETS = stub_targets
        _srv._ANTHROPIC_STATS = stub_anthropic_stats
        _srv._MODEL_STATS = stub_model_stats
        api_snapshot._ANTHROPIC_STATS = stub_anthropic_stats
        api_snapshot._MODEL_STATS = stub_model_stats
        _srv._AGGREGATOR_ENGINE = MockAggEngine()

        transport = httpx.ASGITransport(app=app)
        async def _run_test():
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                r = await client.get("/api/dashboard/snapshot")
                assert r.status_code == 200, r.text
                data = r.json()

                # Find targets in snapshot
                targets_map = {t["label"]: t for t in data.get("targets", [])}
                
                # Check anthropic target stats & models
                anth_t = targets_map.get("anthropic")
                assert anth_t is not None, "anthropic target missing in snapshot"
                anth_stats = anth_t.get("stats", {})
                assert anth_stats.get("totalRequests") == 5
                assert anth_stats.get("passthroughOk") == 3
                assert anth_stats.get("passthroughError") == 2

                anth_models = {m["id"]: m for m in anth_t.get("models", [])}
                sonnet5_m = anth_models.get("claude-sonnet-5")
                assert sonnet5_m is not None, "claude-sonnet-5 model missing"
                assert sonnet5_m.get("requests") == 5, f"Expected requests==5, got {sonnet5_m}"
                assert sonnet5_m.get("ok") == 3, f"Expected ok==3, got {sonnet5_m}"
                assert sonnet5_m.get("err") == 2, f"Expected err==2, got {sonnet5_m}"

                # Check aggregator target stats & models
                agg_t = targets_map.get("aggregator")
                assert agg_t is not None, "aggregator target missing"
                agg_stats = agg_t.get("stats", {})
                assert agg_stats.get("totalRequests") == 6
                assert agg_stats.get("passthroughOk") == 5
                assert agg_stats.get("passthroughError") == 1
                assert agg_stats.get("translated429") == 0
                assert agg_stats.get("degraded") == 1

                agg_models = {m["id"]: m for m in agg_t.get("models", [])}
                vm_a_m = agg_models.get("vm-a")
                assert vm_a_m is not None, "vm-a model missing"
                assert vm_a_m.get("requests") == 4
                assert vm_a_m.get("ok") == 3
                assert vm_a_m.get("err") == 1
                assert vm_a_m.get("degraded") == 1

                vm_b_m = agg_models.get("vm-b")
                assert vm_b_m is not None, "vm-b model missing"
                assert vm_b_m.get("requests") == 2
                assert vm_b_m.get("ok") == 2
                assert vm_b_m.get("err") == 0
                assert vm_b_m.get("degraded") == 0

        asyncio.run(_run_test())
    finally:
        _srv._TARGETS = orig_targets
        _srv._ANTHROPIC_STATS = orig_srv_anthropic_stats
        _srv._MODEL_STATS = orig_srv_model_stats
        api_snapshot._ANTHROPIC_STATS = orig_snap_anthropic_stats
        api_snapshot._MODEL_STATS = orig_snap_model_stats
        _srv._AGGREGATOR_ENGINE = orig_agg_engine


def test_serialize_target_models_json_pricing_and_free_markers():
    async def _run():
        _gmodels.invalidate_live_models_cache()
        openrouter_target = {
            "label": "openrouter",
            "listenPort": 8090,
            "category": "free",
            "handler": "passthrough",
            "targetProtocol": "https",
            "targetHost": "openrouter.ai",
            "targetPort": 443,
            "routePrefix": "/api/v1",
            "isFree": True,
        }

        class FakeResp:
            def __init__(self, status_code, payload):
                self.status_code = status_code
                self._payload = payload

            def json(self):
                return self._payload

        mock_payload = {
            "data": [
                {"id": "google/lyria-4", "pricing": {"prompt": "0", "completion": "0"}},
                {"id": "anthropic/claude-haiku-5.5", "pricing": {"prompt": "0.0000003", "completion": "0.0000012"}},
                {"id": "openrouter/auto", "pricing": {"prompt": "-1", "completion": "-1"}},
                {"id": "nvidia/nemotron:free"},
                {"id": "custom/zero-free:free", "pricing": {"prompt": "0", "completion": "0"}},
                {"id": "bad/nan-price", "pricing": {"prompt": "nan", "completion": "0"}},
                {"id": "bad/inf-price", "pricing": {"prompt": "inf", "completion": "0"}},
            ]
        }

        class FakeClient:
            async def get(self, url, headers=None, timeout=None):
                return FakeResp(200, mock_payload)

        async def fake_get_client():
            return FakeClient()

        with (
            patch.object(_srv, "get_http_client", fake_get_client),
            patch.object(_srv._cfg, "resolve_secret", return_value=""),
        ):
            ids = await _gmodels._fetch_live_models(openrouter_target, force_refresh=True)

        assert ids == [
            "google/lyria-4",
            "anthropic/claude-haiku-5.5",
            "openrouter/auto",
            "nvidia/nemotron:free",
            "custom/zero-free:free",
            "bad/nan-price",
            "bad/inf-price",
        ]

        # 1a. _LIVE_MODEL_FREE_CACHE populated & get_cached_live_model_free_map works
        _, cache_key = _gmodels._live_models_url_and_key(openrouter_target)
        assert cache_key in _gmodels._LIVE_MODEL_FREE_CACHE
        free_map = _gmodels.get_cached_live_model_free_map(openrouter_target)
        assert free_map == {
            "google/lyria-4": True,
            "anthropic/claude-haiku-5.5": False,
            "openrouter/auto": False,
            "custom/zero-free:free": True,
        }
        # Returned map must be a shallow copy
        free_map["google/lyria-4"] = False
        assert _gmodels.get_cached_live_model_free_map(openrouter_target)["google/lyria-4"] is True
        # URL mismatch returns None
        changed_url_target = dict(openrouter_target, routePrefix="/v2")
        assert _gmodels.get_cached_live_model_free_map(changed_url_target) is None

        # 1b. OpenRouter with warm live pricing cache
        warm_ser = {
            m["id"]: m
            for m in api_targets._serialize_target_models_json(
                openrouter_target,
                [
                    "google/lyria-4",
                    "anthropic/claude-haiku-5.5",
                    "openrouter/auto",
                    "nvidia/nemotron:free",
                    "custom/zero-free:free",
                    "other/unpriced-model",
                ],
            )
        }
        assert warm_ser["google/lyria-4"]["isFree"] is True
        assert warm_ser["anthropic/claude-haiku-5.5"]["isFree"] is False
        assert warm_ser["openrouter/auto"]["isFree"] is False
        assert warm_ser["nvidia/nemotron:free"]["isFree"] is True
        assert warm_ser["custom/zero-free:free"]["isFree"] is True
        assert warm_ser["other/unpriced-model"]["isFree"] is False

        # Explicit per-model override takes precedence even over live_free_map and :free marker
        override_warm = {
            m["id"]: m
            for m in api_targets._serialize_target_models_json(
                openrouter_target,
                [
                    {"id": "google/lyria-4", "isFree": False},
                    {"id": "anthropic/claude-haiku-5.5", "isFree": True},
                    {"id": "custom/paid:free", "isFree": False},
                    {"id": "custom/free", "isFree": True},
                ],
            )
        }
        assert override_warm["google/lyria-4"]["isFree"] is False
        assert override_warm["anthropic/claude-haiku-5.5"]["isFree"] is True
        assert override_warm["custom/paid:free"]["isFree"] is False
        assert override_warm["custom/free"]["isFree"] is True

        # 1c. invalidate_live_models_cache clears _LIVE_MODEL_FREE_CACHE
        _gmodels.invalidate_live_models_cache("openrouter")
        assert cache_key not in _gmodels._LIVE_MODEL_FREE_CACHE
        assert _gmodels.get_cached_live_model_free_map(openrouter_target) is None

        # 2. OpenRouter cold cache (no live pricing cache, mixed :free / /free markers present)
        cold_ser = {
            m["id"]: m
            for m in api_targets._serialize_target_models_json(
                openrouter_target,
                [
                    "nvidia/nemotron:free",
                    "openrouter/free",
                    "anthropic/claude-haiku-5.5",
                ],
            )
        }
        assert cold_ser["nvidia/nemotron:free"]["isFree"] is True
        assert cold_ser["openrouter/free"]["isFree"] is True
        assert cold_ser["anthropic/claude-haiku-5.5"]["isFree"] is False

        # 3. Explicit per-model override on cold cache
        override_cold = {
            m["id"]: m
            for m in api_targets._serialize_target_models_json(
                openrouter_target,
                [
                    {"id": "custom/paid:free", "isFree": False},
                    {"id": "custom/free", "isFree": True},
                ],
            )
        }
        assert override_cold["custom/paid:free"]["isFree"] is False
        assert override_cold["custom/free"]["isFree"] is True

        # 4. Nous (isFree: False target with :free marker)
        nous_target = {
            "label": "nous",
            "listenPort": 8096,
            "category": "crack",
            "handler": "passthrough",
            "isFree": False,
        }
        nous_ser = {
            m["id"]: m
            for m in api_targets._serialize_target_models_json(
                nous_target,
                ["upstage/solar-mini-4-5:free", "other/model"],
            )
        }
        assert nous_ser["upstage/solar-mini-4-5:free"]["isFree"] is True
        assert nous_ser["other/model"]["isFree"] is False

        # 5. Open-Go (isFree: False target with -free marker)
        opengo_target = {
            "label": "open-go",
            "listenPort": 8094,
            "category": "paid",
            "handler": "passthrough",
            "isFree": False,
        }
        opengo_ser = {
            m["id"]: m
            for m in api_targets._serialize_target_models_json(
                opengo_target,
                ["iceman-contributor-free", "paid-model"],
            )
        }
        assert opengo_ser["iceman-contributor-free"]["isFree"] is True
        assert opengo_ser["paid-model"]["isFree"] is False

        # 6. NVIDIA (isFree: True target, NO pricing cache, NO :free / /free / -free markers)
        nvidia_target = {
            "label": "nvidia",
            "listenPort": 8091,
            "category": "free",
            "handler": "passthrough",
            "isFree": True,
        }
        nvidia_ser = {
            m["id"]: m
            for m in api_targets._serialize_target_models_json(
                nvidia_target,
                ["meta/llama-3.3-70b-instruct", "deepseek-ai/deepseek-r1"],
            )
        }
        assert nvidia_ser["meta/llama-3.3-70b-instruct"]["isFree"] is True
        assert nvidia_ser["deepseek-ai/deepseek-r1"]["isFree"] is True

        # Verify expected output schema fields remain intact
        for m in nvidia_ser.values():
            assert {"id", "display", "enabled", "isFree", "requests", "ok", "err"}.issubset(m.keys())

        _gmodels.invalidate_live_models_cache()

    asyncio.run(_run())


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
