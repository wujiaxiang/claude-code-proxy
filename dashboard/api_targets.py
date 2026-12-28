"""Dashboard REST API 路由：api_targets/api_update_target/api_prune_models/api_target_mapping/api_target_models_html（从 routes.py 抽出，行为不变）。"""

import asyncio
import json
import socket
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

import httpx
from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse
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
from gateways.models import (
    _LIVE_MODELS_CACHE,
    _live_models_url_and_key,
    get_cached_live_model_free_map,
    get_cached_live_models,
    invalidate_live_models_cache,
)

_BG_REFRESH_TASKS: set = set()


def _schedule_live_models_refresh(target: dict) -> None:
    """Kick off a non-blocking background refresh of live models for target."""
    if not target.get("targetHost"):
        return

    async def _runner():
        try:
            await _fetch_live_models(target, force_refresh=True)
        except TypeError:
            await _fetch_live_models(target)
        except Exception:
            pass

    try:
        task = asyncio.create_task(_runner())
    except RuntimeError:
        return
    _BG_REFRESH_TASKS.add(task)
    task.add_done_callback(_BG_REFRESH_TASKS.discard)


def _merge_live_and_local_models(live: List[str], local_models: list) -> list:
    """Merge upstream model ids with local targets.json entries, preserving metadata."""
    local: Dict[str, dict] = {}
    for m in local_models or []:
        if isinstance(m, dict):
            mid = str(m.get("id") or "")
            if mid and mid != "全部模型":
                local[mid] = dict(m)
        elif m is not None:
            mid = str(m)
            if mid and mid != "全部模型" and mid not in local:
                local[mid] = {"id": mid, "enabled": True}
    merged, seen = [], set()
    for raw_mid in live or []:
        mid = str(raw_mid) if raw_mid is not None else ""
        if not mid or mid == "全部模型" or mid in seen:
            continue
        seen.add(mid)
        existing = local.get(mid)
        if existing is not None:
            merged.append({**existing, "id": mid, "enabled": existing.get("enabled", True)})
        else:
            merged.append({"id": mid, "enabled": True})
    for mid, existing in local.items():
        if mid and mid != "全部模型" and mid not in seen:
            seen.add(mid)
            merged.append({**existing, "id": mid, "enabled": existing.get("enabled", True)})
    return merged


_MODEL_DEDUP_DELETED = object()


def _merge_target_models_update(
    existing_models: list,
    incoming_models: list,
    *,
    replace: bool = False,
) -> list:
    """Merge incoming model list with existing targets.json metadata unless replace=True."""
    existing_by_id: Dict[str, dict] = {}
    if not replace:
        for em in existing_models or []:
            if isinstance(em, dict):
                eid = em.get("id")
                if eid and eid != "全部模型":
                    existing_by_id[eid] = dict(em)

    merged_models = []
    seen_pos: Dict[str, int] = {}
    for m in incoming_models:
        if isinstance(m, dict):
            mid = m.get("id")
            if mid == "全部模型":
                continue
            if mid and mid in existing_by_id:
                item = {**existing_by_id[mid], **m}
            else:
                item = dict(m)
        elif isinstance(m, str):
            if m == "全部模型":
                continue
            mid = m
            item = dict(existing_by_id[mid]) if mid in existing_by_id else m
        else:
            mid = None
            item = m

        if mid:
            if mid in seen_pos:
                merged_models[seen_pos[mid]] = _MODEL_DEDUP_DELETED
            seen_pos[mid] = len(merged_models)
        merged_models.append(item)

    return [x for x in merged_models if x is not _MODEL_DEDUP_DELETED]

@dashboard_router.get("/api/targets")
async def api_targets():
    """返回全部 target 配置 + secrets 元信息（key 打码）+ 统计 + 破解环境检测。"""
    result = []
    for t in _srv._TARGETS:
        secret = _cfg.resolve_secret(t, _srv._SECRETS)
        item = {
            **t,
            "secretSet": bool(secret),
            "secretMasked": _cfg.mask_secret(secret),
            "stats": _TARGET_STATS.get(t["label"], {}),
        }
        if t.get("category") == "crack" and t.get("crackTool"):
            item["crackEnv"] = _crack_env_check(t)
        result.append(item)
    return {
        "anthropicForwardPort": _srv._MODELS_CFG["modelDefaults"].get("defaultPort", 8082),
        "targets": result,
    }


@dashboard_router.put("/api/models")
async def api_update_models(update: ModelsUpdate):
    """更新模型定义，写 targets.json 的 anthropic target（8081）嵌套 models[]/modelDefaults 并热重载。"""
    cfg = _cfg.load_targets()
    anth = _cfg._get_anthropic_target(cfg)
    if anth is None:
        raise HTTPException(status_code=422, detail="targets.json 缺少 handler=anthropic 的 8081 target（模型定义归属）")
    if update.models is not None:
        anth["models"] = update.models
    if update.modelDefaults is not None:
        anth["modelDefaults"] = update.modelDefaults
    errors = _cfg.validate_targets(cfg)
    if errors:
        raise HTTPException(status_code=422, detail=errors)
    await asyncio.to_thread(_cfg.save_targets, cfg)
    await _reload_targets()
    return {"ok": True}




@dashboard_router.put("/api/targets/{label}")
async def api_update_target(label: str, update: TargetUpdate):
    """更新 target 非私密字段，写 targets.json 并热重载。"""
    cfg = _cfg.load_targets()
    for t in cfg["targets"]:
        if t["label"] == label:
            payload = update.model_dump(exclude_none=True)
            payload.pop("label", None)
            replace_models = bool(payload.pop("replaceModels", False))
            # ── 防御：过滤总开关等 UI 辅助行，replaceModels=True 时保留入参原样、否则与已有字典合并保留元数据 ──
            if "models" in payload and isinstance(payload["models"], list):
                payload["models"] = _merge_target_models_update(
                    t.get("models") or [],
                    payload["models"],
                    replace=replace_models,
                )
            t.update(payload)
            break
    else:
        raise HTTPException(status_code=404, detail=f"target '{label}' 不存在")
    errors = _cfg.validate_targets(cfg)
    if errors:
        raise HTTPException(status_code=422, detail=errors)
    await asyncio.to_thread(_cfg.save_targets, cfg)
    invalidate_live_models_cache(label)
    await _reload_targets()
    return {"ok": True, "label": label}



@dashboard_router.post("/api/targets/{label}/prune-models")
async def api_prune_models(label: str):
    """清理过期模型：拉取下游最新模型列表，删除 targets.json 中不在最新列表的模型。

    对照最新模型列表（_fetch_live_models 优先，失败则返回 422），把配置中
    「最新列表不存在」的模型从 targets.json 移除并热重载（含内存 _srv._TARGETS）。
    返回删除的模型列表。
    """
    target = next((t for t in _srv._TARGETS if t["label"] == label), None)
    if target is None:
        raise HTTPException(status_code=404, detail=f"target '{label}' 不存在")
    invalidate_live_models_cache(label)
    live = await _fetch_live_models(target, force_refresh=True)
    if not live:
        raise HTTPException(status_code=422, detail="无法拉取下游最新模型列表（上游不可达），无法清理")
    live_set = set(live)
    cfg = _cfg.load_targets()
    cfg_target = next((t for t in cfg["targets"] if t["label"] == label), None)
    if cfg_target is None:
        raise HTTPException(status_code=404, detail=f"target '{label}' 不存在")
    # 模型定义保护：遍历 8081 anthropic target 嵌套 models[]（兼容旧顶层 models[]）中
    # target.port 落在本 target 的记录，其 target.model 若在上游不存在则修正为同族可用模型
    # （agg: 开头的聚合虚拟模型跳过，非上游模型）。保护后的 target.model 集合用于
    # kept/removed 判定，避免把仍被模型定义引用的模型误删。不落盘 cfg 内的修正，仅用于本次判定。
    anth = _cfg._get_anthropic_target(cfg)
    cfg_models = (anth.get("models") if isinstance(anth, dict) else None) or cfg.get("models", [])
    protected_set = set()
    for rec in cfg_models:
        if not (isinstance(rec, dict) and isinstance(rec.get("target"), dict)):
            continue
        if int(rec["target"].get("port", -1)) != cfg_target["listenPort"]:
            continue
        tm = rec["target"].get("model")
        if not tm or str(tm).startswith("agg:"):
            continue
        if tm in live_set:
            protected_set.add(tm)
        else:
            fallback = None
            if any("haiku" in mm for mm in live_set):
                fallback = next((mm for mm in live_set if "haiku" in mm), None)
            elif any("sonnet" in mm for mm in live_set):
                fallback = next((mm for mm in live_set if "sonnet" in mm), None)
            if fallback:
                protected_set.add(fallback)
    removed = []
    kept = []
    for m in cfg_target.get("models", []):
        mid = m.get("id") if isinstance(m, dict) else str(m)
        if mid and mid in live_set:
            kept.append(m)
        elif mid and mid in protected_set:
            kept.append(m)
        else:
            removed.append(mid)
    if removed:
        cfg_target["models"] = kept
        errors = _cfg.validate_targets(cfg)
        if errors:
            raise HTTPException(status_code=422, detail=errors)
        await asyncio.to_thread(_cfg.save_targets, cfg)
        await _reload_targets()
    return {"ok": True, "label": label, "removed": removed, "keptCount": len(kept)}



@dashboard_router.get("/api/targets/{label}/mapping")
async def api_target_mapping(label: str):
    """返回下拉数据源候选：本 target 模型列表 + 聚合虚拟模型列表。"""
    target = next((t for t in _srv._TARGETS if t["label"] == label), None)
    if target is None:
        raise HTTPException(status_code=404, detail=f"target '{label}' 不存在")
    model_ids = []
    for m in target.get("models", []) or []:
        mid = m.get("id") if isinstance(m, dict) else str(m)
        if mid:
            model_ids.append(mid)
    agg_models = []
    for t in _srv._TARGETS:
        if t.get("handler") == "aggregator" and t.get("enabled", True):
            agg_models.extend(sorted((t.get("virtualModels") or {}).keys()))
    return {
        "label": label,
        "models": model_ids,
        "aggModels": agg_models,
    }



def _cached_synced_at_iso(target: dict, is_fresh: bool) -> Optional[str]:
    """Derive ISO-8601 sync timestamp from _LIVE_MODELS_CACHE monotonic timestamp."""
    url, cache_key = _live_models_url_and_key(target)
    if url and cache_key:
        entry = _LIVE_MODELS_CACHE.get(cache_key)
        if entry is not None and entry[1] == url:
            age_secs = max(0.0, time.monotonic() - float(entry[0]))
            return (datetime.now(timezone.utc) - timedelta(seconds=age_secs)).isoformat()
    return datetime.now(timezone.utc).isoformat() if is_fresh else None


async def _resolve_target_models_fast(
    target: dict, refresh: bool = False
) -> Tuple[list, str, bool, Optional[str]]:
    """Fast non-blocking cache/local model resolution with optional live refresh.

    Returns (models, source, stale, synced_at_iso).
    """
    local_models = target.get("models", [])
    models = local_models
    has_upstream = bool(target.get("targetHost"))
    if refresh:
        live = await _fetch_live_models(target, force_refresh=True)
        if live:
            return (
                _merge_live_and_local_models(live, local_models),
                "live",
                False,
                datetime.now(timezone.utc).isoformat(),
            )
        return models, "local", has_upstream, None

    cached = get_cached_live_models(target)
    if cached is not None:
        cached_ids, is_fresh = cached
        if cached_ids:
            models = _merge_live_and_local_models(cached_ids, local_models)
        if not is_fresh:
            _schedule_live_models_refresh(target)
        return models, "cache", (not is_fresh), _cached_synced_at_iso(target, is_fresh)

    _schedule_live_models_refresh(target)
    return models, "local", has_upstream, None


def _target_can_prune(target: dict) -> bool:
    """Whether target supports pruning expired models against upstream /models."""
    port = target.get("listenPort")
    if _srv._MODEL_REGISTRY is not None and port is not None:
        return bool(_srv._MODEL_REGISTRY.capabilities.get(port, {}).get("can_prune"))
    return _target_model_source(target) == "copilot" or target.get("hasModels") is True


def _has_free_model_marker(mid: str) -> bool:
    """Return True if model ID ends with a known free-tier marker."""
    return mid.lower().endswith((":free", "/free", "-free"))


def _serialize_target_models_json(target: dict, models: list) -> List[dict]:
    """Normalize target models into structured JSON dicts preserving canonical order."""
    label = target["label"]
    category = target.get("category", "free")
    handler = target.get("handler", "passthrough")
    target_is_free = (
        bool(target.get("isFree"))
        if target.get("isFree") is not None
        else (category != "paid" and handler != "anthropic")
    )
    try:
        live_free_map = get_cached_live_model_free_map(target)
    except Exception:
        live_free_map = None

    extracted_ids: List[str] = []
    for m in models or []:
        mid = str(m.get("id") or m.get("name") or "") if isinstance(m, dict) else str(m)
        if mid and mid != "全部模型":
            extracted_ids.append(mid)
    has_free_markers = bool(live_free_map) or any(
        _has_free_model_marker(mid) for mid in extracted_ids
    )

    def _resolve_is_free(mid: str, explicit: Optional[bool] = None) -> bool:
        if explicit is not None:
            return bool(explicit)
        if live_free_map is not None and mid in live_free_map:
            return bool(live_free_map[mid])
        if _has_free_model_marker(mid):
            return True
        if has_free_markers:
            return False
        return target_is_free

    model_stats = _MODEL_STATS.get(label, {}) or {}
    out: List[dict] = []
    for m in models or []:
        raw = None
        if isinstance(m, dict):
            mid = str(m.get("id") or m.get("name") or "")
            display = m.get("display_name") or m.get("display") or (_humanize_model_name(mid) if mid else "")
            enabled = bool(m.get("enabled", True))
            explicit_free = m.get("isFree")
            raw = {k: v for k, v in m.items() if k not in ("id", "enabled")}
        else:
            mid = str(m)
            display = _humanize_model_name(mid) if mid else ""
            enabled = True
            explicit_free = None
        if not mid or mid == "全部模型":
            continue
        m_is_free = _resolve_is_free(mid, explicit_free)
        ms = model_stats.get(mid)
        item = {
            "id": mid,
            "display": display,
            "enabled": enabled,
            "isFree": m_is_free,
            "requests": int(ms.get("requests", 0)) if isinstance(ms, dict) else 0,
            "ok": int(ms.get("ok", 0)) if isinstance(ms, dict) else 0,
            "err": int(ms.get("err", 0)) if isinstance(ms, dict) else 0,
        }
        if raw:
            item["raw"] = raw
        out.append(item)
    return out


@dashboard_router.get("/api/targets/{label}/models", response_class=HTMLResponse)
async def api_target_models_html(label: str, edit: int = 0, refresh: int = 0, format: str = "html"):
    """返回单个 target 的模型区 HTML 或结构化 JSON（format=json）。

    供 dashboard 前端「编辑模型」切换时无整页刷新重渲染，以及 Dashboard v2 JSON 消费。
    format=html（默认）100% 保持原行为不变；format=json 复用非阻塞缓存/本地 + 后台刷新逻辑。
    """
    from fastapi.responses import HTMLResponse as _HR
    target = next((t for t in _srv._TARGETS if t["label"] == label), None)
    if target is None:
        raise HTTPException(status_code=404, detail=f"target '{label}' 不存在")
    headers: Dict[str, str] = {}
    if format == "json":
        models, source, stale, synced_at = await _resolve_target_models_fast(
            target, refresh=bool(refresh)
        )
        headers["X-Models-Source"] = source
        return JSONResponse(
            content={
                "label": target["label"],
                "port": target.get("listenPort"),
                "handler": target.get("handler", "passthrough"),
                "category": target.get("category", "free"),
                "canPrune": _target_can_prune(target),
                "source": source,
                "stale": stale,
                "syncedAt": synced_at,
                "models": _serialize_target_models_json(target, models),
            },
            headers=headers,
        )

    target_idx = next((i for i, t in enumerate(_srv._TARGETS) if t.get("label") == label), -1)
    if edit:
        models, source, _stale, _synced_at = await _resolve_target_models_fast(
            target, refresh=bool(refresh)
        )
        headers["X-Models-Source"] = source
    else:
        # aggregator 的模型是 virtualModels（由聚合网关卡片单独渲染，且不属于本端点
        # 的白名单编辑语义），此处沿用旧行为只看 models[]，避免凭空多出 10 个虚拟模型。
        models = ([] if _target_model_source(target) == "aggregator"
                  else await _get_target_models_async(label))
    html = _model_details_html(
        models,
        model_stats=_MODEL_STATS.get(label, {}),
        label=label,
        edit_mode=bool(edit),
        target_index=target_idx,
    )
    return _HR(html, headers=headers)


# ══════════════════════════════════════════════════════════════════════════════

