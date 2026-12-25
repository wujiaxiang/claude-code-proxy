"""Dashboard REST API 路由：api_crack_status/api_crack_schema/api_recrack/api_reload（从 routes.py 抽出，行为不变）。"""

import asyncio
import json
import socket
import time
import weakref
from datetime import datetime
from typing import Dict, List, Optional

import httpx
from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

import config_store as _cfg
import server as _srv
from server import (
    _ANTHROPIC_STATS,
    _MODEL_STATS,
    _TARGET_STATS,
    _anthropic_port_models,
    _build_models_list,
    _crack_env_check,
    _fetch_live_models,
    _get_target_models_async,
    _humanize_model_name,
    _refresh_secrets,
    _reload_targets,
    _run_crack_tool,
    _scan_dangling_refs,
    _target_model_source,
    crack_common,
    logger,
)
from dashboard.routes import dashboard_router
from dashboard.schemas import (
    ModelsUpdate, AggregateConfigUpdate, TargetUpdate, SecretUpdate, SecretBulkUpdate,
)
from dashboard.frontend import (
    _html_escape, _get_lan_ip, _format_uptime, _model_details_html, _build_card_html,
)

_CRACK_STATUS_CACHE_TTL = 30.0
_CRACK_STATUS_CACHE: Dict[str, tuple[float, dict]] = {}  # label -> (monotonic_ts, status_dict)
_CRACK_STATUS_LOCKS: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def _get_crack_lock(label: str) -> asyncio.Lock:
    """Return a per-label asyncio.Lock bound to the current running event loop."""
    loop = asyncio.get_running_loop()
    locks = _CRACK_STATUS_LOCKS.setdefault(loop, {})
    lock = locks.get(label)
    if lock is None:
        lock = asyncio.Lock()
        locks[label] = lock
    return lock


def invalidate_crack_cache(label: Optional[str] = None) -> None:
    """Clear cached crack status for a specific label or all labels."""
    if label is None:
        _CRACK_STATUS_CACHE.clear()
    else:
        _CRACK_STATUS_CACHE.pop(label, None)


@dashboard_router.get("/api/crack/{label}/status")
async def api_crack_status(label: str, refresh: bool = False):
    """破解网关状态查询：额度明细（含过期时间）+ 签到状态 + token 有效期。

    由 crack_common.CRACK_STATUS_HANDLERS 按 label 分发（按各网关实现情况
    返回额度/签到/token 状态）。
    通过 asyncio.to_thread 脱离事件循环执行同步网络调用，并带 30s TTL 缓存 +
    单飞锁防并发雪崩；传 refresh=1 可强制绕过缓存刷新。
    """
    if crack_common is None:
        raise HTTPException(status_code=503, detail="crack_common 模块不可用")
    target = next((t for t in _srv._TARGETS if t["label"] == label), None)
    if target is None:
        raise HTTPException(status_code=404, detail=f"target '{label}' 不存在")

    if not refresh:
        entry = _CRACK_STATUS_CACHE.get(label)
        if entry is not None and (time.monotonic() - entry[0]) < _CRACK_STATUS_CACHE_TTL:
            return entry[1]

    lock = _get_crack_lock(label)
    async with lock:
        if not refresh:
            entry = _CRACK_STATUS_CACHE.get(label)
            if entry is not None and (time.monotonic() - entry[0]) < _CRACK_STATUS_CACHE_TTL:
                return entry[1]
        data = await asyncio.to_thread(crack_common.get_crack_status, label, _srv._SECRETS)
        _CRACK_STATUS_CACHE[label] = (time.monotonic(), data)
        return data



@dashboard_router.get("/api/crack/{label}/schema")
async def api_crack_schema(label: str):
    """返回该网关的凭据 schema（供 dashboard 凭据弹窗动态渲染表单）。"""
    if crack_common is None:
        raise HTTPException(status_code=503, detail="crack_common 模块不可用")
    schema = crack_common.CREDENTIAL_SCHEMAS.get(label)
    if schema is None:
        raise HTTPException(status_code=404, detail=f"网关 '{label}' 无凭据 schema")
    return schema



@dashboard_router.post("/api/targets/{label}/recrack")
async def api_recrack(label: str):
    """触发破解工具重新提取 token。"""
    target = next((t for t in _srv._TARGETS if t["label"] == label), None)
    if target is None:
        raise HTTPException(status_code=404, detail=f"target '{label}' 不存在")
    tool = target.get("crackTool")
    if not tool:
        raise HTTPException(status_code=422, detail=f"target '{label}' 无 crackTool")
    ok = await asyncio.to_thread(_run_crack_tool, tool)
    if not ok:
        return {"ok": False, "label": label, "message": "破解工具执行失败，请查看日志或手工填写"}
    invalidate_crack_cache(label)
    return {"ok": True, "label": label, "message": "破解工具执行成功"}



@dashboard_router.post("/api/reload")
async def api_reload():
    changes = await _reload_targets()
    invalidate_crack_cache()
    return {"ok": True, "changes": changes}



