"""Task B 回归测试：阻塞同步 IO（SQLite / secrets.json / targets.json）从 async 事件循环 offload。

运行：pytest -q test_async_io_offload.py（纯离线，不连上游、不写真实配置/DB）
"""

import asyncio
import os
import sys
import tempfile
import threading
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI

sys.path.insert(0, str(Path(__file__).parent))

import config_store as _cfg  # noqa: E402
import server as _srv  # noqa: E402
import gateways.usage_store as _ustore  # noqa: E402
from dashboard import api_aggregate, api_config, api_secrets  # noqa: E402
from dashboard.routes import dashboard_router  # noqa: E402


def _run(coro):
    return asyncio.run(coro)


def _fresh_db():
    """返回临时 sqlite 路径并 init_db（调用方负责删除目录）。"""
    tmpdir = tempfile.mkdtemp(prefix="async-io-offload-")
    path = os.path.join(tmpdir, "usage.db")
    with patch.object(_ustore, "USAGE_DB_PATH", path):
        _ustore.init_db()
    return tmpdir, path


def test_async_flush_usage_accum_offloads_sqlite_and_keeps_new_counts():
    tmpdir, path = _fresh_db()
    loop_thread = threading.get_ident()
    write_threads = []
    try:
        orig_upsert_day = _ustore.upsert_day

        def _tracked_upsert_day(date, label, model, delta):
            write_threads.append(threading.current_thread().ident)
            # 模拟写库期间到达的新请求：必须落进 swap 后的新桶，不被抹掉
            _srv._bump_usage_target("late-target", "totalRequests")
            return orig_upsert_day(date, label, model, delta)

        with (
            patch.object(_ustore, "USAGE_DB_PATH", path),
            patch.object(_srv, "_TODAY_ACCUM", {"targets": {}, "models": {}}),
        ):
            _srv._bump_usage_target("copilot", "totalRequests")
            _srv._bump_model_tokens("copilot", "gpt-5", None)
            with patch.object(_ustore, "upsert_day", side_effect=_tracked_upsert_day):
                written = _run(_srv._async_flush_usage_accum(_ustore))
            assert written >= 1
            assert write_threads and all(t != loop_thread for t in write_threads), \
                "upsert_day 必须在工作线程执行，不能阻塞事件循环"
            assert _srv._TODAY_ACCUM["targets"]["late-target"]["totalRequests"] == 1
            # 第二轮 flush 把写库期间到达的增量也落盘
            assert _run(_srv._async_flush_usage_accum(_ustore)) >= 1
            rows = _ustore.get_trend(1)
            assert rows
            day_row = next(iter(rows.values()))
            assert day_row["requests"] >= 2, "写库期间到达的请求计数不得丢失"
    finally:
        import shutil
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_async_flush_anthropic_accum_offloads_sqlite():
    tmpdir, path = _fresh_db()
    loop_thread = threading.get_ident()
    write_threads = []
    try:
        orig = _ustore.upsert_anthropic_day

        def _tracked(date, delta):
            write_threads.append(threading.current_thread().ident)
            _srv._bump_anthropic_usage("totalRequests")
            return orig(date, delta)

        with (
            patch.object(_ustore, "USAGE_DB_PATH", path),
            patch.object(_srv, "_ANTHROPIC_ACCUM", {"totalRequests": 0, "passthroughOk": 0, "passthroughError": 0}),
            patch.object(_ustore, "upsert_anthropic_day", side_effect=_tracked),
        ):
            _srv._bump_anthropic_usage("totalRequests", 3)
            assert _run(_srv._async_flush_anthropic_accum()) == 1
            assert write_threads and all(t != loop_thread for t in write_threads)
            assert _srv._ANTHROPIC_ACCUM["totalRequests"] == 1
            assert _run(_srv._async_flush_anthropic_accum()) == 1
            trend = _ustore.get_anthropic_trend(1)
            assert next(iter(trend.values()))["total_requests"] == 4
    finally:
        import shutil
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_async_flush_aggregator_accum_offloads_sqlite():
    tmpdir, path = _fresh_db()
    loop_thread = threading.get_ident()
    write_threads = []
    try:
        orig = _ustore.upsert_aggregator_day

        def _tracked(date, vm_id, member, delta):
            write_threads.append(threading.current_thread().ident)
            return orig(date, vm_id, member, delta)

        with (
            patch.object(_ustore, "USAGE_DB_PATH", path),
            patch.object(_srv, "_AGGREGATOR_ACCUM", {}),
            patch.object(_ustore, "upsert_aggregator_day", side_effect=_tracked),
        ):
            _srv._bump_aggregator_usage("agg:m", 8082, "gpt-5", "ok", None, latency_ms=250.4)
            assert _run(_srv._async_flush_aggregator_accum()) == 1
            assert write_threads and all(t != loop_thread for t in write_threads)
            assert not _srv._AGGREGATOR_ACCUM
            row = next(iter(_ustore.get_aggregator_trend(1).values()))
            assert row["requests"] == 1 and row["latency_sum_ms"] == 250
    finally:
        import shutil
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_dashboard_config_writes_offloaded():
    loop_thread = threading.get_ident()
    threads = {"targets": [], "secrets": []}

    def _record_save_targets(cfg):
        threads["targets"].append(threading.current_thread().ident)

    def _record_save_secrets(secrets):
        threads["secrets"].append(threading.current_thread().ident)

    cfg = {"targets": [{"label": "agg", "handler": "aggregator", "listenPort": 8080,
                        "category": "aggregate", "targetHost": "127.0.0.1"}]}

    async def _run_requests():
        app = FastAPI()
        app.include_router(dashboard_router)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            with (
                patch.object(api_aggregate._cfg, "load_targets", return_value=cfg),
                patch.object(api_aggregate._cfg, "validate_targets", return_value=[]),
                patch.object(api_aggregate._cfg, "save_targets", side_effect=_record_save_targets),
                patch.object(api_aggregate, "_reload_targets", new=AsyncMock()),
            ):
                resp = await client.put("/api/aggregate/config", json={"name": "agg"})
                assert resp.status_code == 200, resp.text
            with (
                patch.object(api_secrets._cfg, "load_targets", return_value=cfg),
                patch.object(api_secrets._cfg, "load_secrets", return_value={}),
                patch.object(api_secrets._cfg, "secret_key_for", return_value="agg_token"),
                patch.object(api_secrets._cfg, "save_secrets", side_effect=_record_save_secrets),
                patch.object(api_secrets, "_refresh_secrets"),
            ):
                resp = await client.put("/api/secrets/agg", json={"value": "dummy"})
                assert resp.status_code == 200, resp.text
            with (
                patch.object(api_config._cfg, "validate_targets", return_value=[]),
                patch.object(api_config._cfg, "save_targets", side_effect=_record_save_targets),
                patch.object(api_config._cfg, "save_secrets", side_effect=_record_save_secrets),
                patch.object(api_config, "_reload_targets", new=AsyncMock()),
                patch.object(api_config, "_refresh_secrets"),
            ):
                resp = await client.post("/api/config/import", json={
                    "version": api_config.CONFIG_EXPORT_VERSION,
                    "targets": cfg,
                    "secrets": {"agg_token": "dummy"},
                })
                assert resp.status_code == 200, resp.text

    _run(_run_requests())
    assert len(threads["targets"]) == 2 and all(t != loop_thread for t in threads["targets"])
    assert len(threads["secrets"]) == 2 and all(t != loop_thread for t in threads["secrets"])
