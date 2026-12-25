"""Dashboard v2 snapshot REST API: GET /api/dashboard/snapshot."""

import asyncio
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import httpx

import config_store as _cfg
import server as _srv
from server import (
    _ANTHROPIC_STATS,
    _MODEL_STATS,
    _TARGET_STATS,
    _crack_env_check,
    _humanize_model_name,
    _scan_dangling_refs,
)
from dashboard.routes import dashboard_router
from dashboard.frontend import _get_lan_ip, _format_uptime
from dashboard.api_targets import _serialize_target_models_json, _target_can_prune

_PROBE_TIMEOUT = httpx.Timeout(0.8, connect=0.4)


async def _probe_port(port: int) -> Tuple[int, bool, str]:
    """Probe a single local target port's /__proxy_info__ with bounded timeout."""
    try:
        client = await _srv.get_http_client()
        resp = await client.get(
            f"http://127.0.0.1:{port}/__proxy_info__",
            timeout=_PROBE_TIMEOUT,
        )
        if resp.status_code == 200:
            started_at = ""
            try:
                info = resp.json()
                if isinstance(info, dict):
                    started_at = str(info.get("startedAt") or "")
            except Exception:
                started_at = ""
            return port, True, started_at
    except Exception:
        pass
    return port, False, ""


def _trend_dict_to_list(raw: Any) -> List[dict]:
    """Convert usage_store {date: {...}} mapping into a date-sorted list."""
    if not isinstance(raw, dict):
        return []
    return [
        {"date": d, **(v if isinstance(v, dict) else {})}
        for d, v in sorted(raw.items())
    ]


def _safe_trend(fn: Any, days: int) -> List[dict]:
    """Query usage_store safely, returning an empty list on any DB error."""
    try:
        return _trend_dict_to_list(fn(days))
    except Exception:
        return []


def _compute_uptime_seconds(started_at_str: str, agg_stats: Optional[dict]) -> Optional[int]:
    """Derive process uptime in seconds from _ANTHROPIC_STATS or aggregator stats."""
    if started_at_str:
        try:
            started = datetime.fromisoformat(started_at_str)
            now = datetime.now(started.tzinfo) if started.tzinfo else datetime.now()
            return max(0, int((now - started).total_seconds()))
        except Exception:
            pass
    if isinstance(agg_stats, dict) and agg_stats.get("uptime_seconds") is not None:
        try:
            return max(0, int(agg_stats["uptime_seconds"]))
        except Exception:
            pass
    return None


_ORIG_ANTHROPIC_STATS = _ANTHROPIC_STATS
_ORIG_MODEL_STATS = _MODEL_STATS
_ORIG_TARGET_STATS = _TARGET_STATS


def _get_anthropic_stats() -> dict:
    return (
        _ANTHROPIC_STATS
        if _ANTHROPIC_STATS is not _ORIG_ANTHROPIC_STATS
        else getattr(_srv, "_ANTHROPIC_STATS", _ANTHROPIC_STATS)
    )


def _get_model_stats() -> dict:
    return (
        _MODEL_STATS
        if _MODEL_STATS is not _ORIG_MODEL_STATS
        else getattr(_srv, "_MODEL_STATS", _MODEL_STATS)
    )


def _get_target_stats() -> dict:
    return (
        _TARGET_STATS
        if _TARGET_STATS is not _ORIG_TARGET_STATS
        else getattr(_srv, "_TARGET_STATS", _TARGET_STATS)
    )


def _aggregate_agg_vm_stats(
    agg_stats: Optional[dict],
) -> Tuple[int, int, int, int, Dict[str, dict]]:
    """Aggregate per-member aggregator stats into target totals and per-VM stats."""
    if not isinstance(agg_stats, dict):
        return 0, 0, 0, 0, {}
    vm_map = agg_stats.get("virtual_models") or {}
    if not isinstance(vm_map, dict):
        return 0, 0, 0, 0, {}

    total = 0
    ok_incl_degraded = 0
    err = 0
    degraded = 0
    per_vm_model_stats: Dict[str, dict] = {}
    for vm_id, members in vm_map.items():
        if not isinstance(members, dict):
            continue
        vm_req = 0
        vm_ok = 0
        vm_err = 0
        vm_deg = 0
        for m in members.values():
            if not isinstance(m, dict):
                continue
            vm_req += int(m.get("requests", 0))
            vm_ok += int(m.get("ok", 0))
            vm_err += int(m.get("err", 0))
            vm_deg += int(m.get("degraded", 0))
        per_vm_model_stats[str(vm_id)] = {
            "requests": vm_req,
            "ok": vm_ok + vm_deg,
            "err": vm_err,
            "degraded": vm_deg,
            "translated429": 0,
        }
        total += vm_req
        ok_incl_degraded += vm_ok + vm_deg
        err += vm_err
        degraded += vm_deg
    return total, ok_incl_degraded, err, degraded, per_vm_model_stats


def _build_snapshot_models(
    target: dict,
    is_free: bool,
    agg_stats: Optional[dict] = None,
    model_stats_override: Optional[Dict[str, dict]] = None,
) -> List[dict]:
    """Build normalized model entries for a target in snapshot response."""
    handler = target.get("handler", "passthrough")
    label = target["label"]
    if handler == "aggregator":
        if not target.get("models"):
            raw_models: List[Any] = [
                {"id": str(vid), "display_name": str(vid), "enabled": True}
                for vid in (target.get("virtualModels") or {})
            ]
        else:
            raw_models = target.get("models") or []
        out = _serialize_target_models_json(target, raw_models)
        vm_stats = (
            model_stats_override
            if model_stats_override is not None
            else _aggregate_agg_vm_stats(agg_stats)[4]
        )
        for item in out:
            ms = vm_stats.get(item["id"])
            if isinstance(ms, dict):
                item["requests"] = int(ms.get("requests", 0))
                item["ok"] = int(ms.get("ok", 0))
                item["err"] = int(ms.get("err", 0))
                item["degraded"] = int(ms.get("degraded", 0))
            else:
                item["degraded"] = 0
        return out

    if handler == "anthropic":
        ms_map = _get_model_stats()
        model_stats = ms_map.get(label, {}) or ms_map.get("anthropic", {}) or {}
        out: List[dict] = []
        for m in target.get("models") or []:
            if not isinstance(m, dict):
                continue
            mid = str(m.get("name") or m.get("id") or "")
            if not mid:
                continue
            aliases = [str(a) for a in (m.get("aliases") or [])]
            keys = list(dict.fromkeys([mid, *aliases]))
            req = 0
            ok = 0
            err = 0
            for k in keys:
                ms = model_stats.get(k)
                if isinstance(ms, dict):
                    req += int(ms.get("requests", 0))
                    ok += int(ms.get("ok", 0))
                    err += int(ms.get("err", 0))
            out.append({
                "id": mid,
                "name": mid,
                "display": _humanize_model_name(mid),
                "enabled": True,
                "aliases": aliases,
                "target": dict(m.get("target") or {}),
                "isFree": is_free,
                "requests": req,
                "ok": ok,
                "err": err,
            })
        return out

    base_models = _serialize_target_models_json(target, target.get("models") or [])
    if handler == "systemone":
        dr_map = target.get("decisionRoutes") or {}
        for item in base_models:
            rt = dr_map.get(item["id"]) or {}
            tags = []
            if rt.get("systemone"):
                tags.append("System One")
            if rt.get("decisions"):
                tags.append("OpenAI Decisions")
            item["protocols"] = tags
    return base_models


def _build_target_stats(
    target: dict,
    probe_started_at: str,
    agg_stats: Optional[dict],
) -> Tuple[dict, str]:
    """Build per-target runtime stats dict and effective startedAt ISO string."""
    label = target["label"]
    handler = target.get("handler", "passthrough")
    degraded = 0

    if handler == "anthropic":
        anth_stats = _get_anthropic_stats()
        ms_map = _get_model_stats()
        total = int(anth_stats.get("totalRequests", 0))
        ok = int(anth_stats.get("passthroughOk", 0))
        err = int(anth_stats.get("passthroughError", 0))
        tr429 = 0
        started_at = probe_started_at or str(anth_stats.get("startedAt") or "")
        model_stats = ms_map.get(label) or ms_map.get("anthropic") or {}
    elif handler == "aggregator" and isinstance(agg_stats, dict):
        total, ok, err, degraded, model_stats = _aggregate_agg_vm_stats(agg_stats)
        tr429 = 0
        ts_float = agg_stats.get("started_at") or 0
        agg_iso = datetime.fromtimestamp(ts_float).isoformat() if ts_float else ""
        started_at = probe_started_at or agg_iso
    else:
        ts = _get_target_stats().get(label, {}) or {}
        total = int(ts.get("totalRequests", 0))
        ok = int(ts.get("passthroughOk", 0))
        err = int(ts.get("passthroughError", 0))
        tr429 = int(ts.get("translated429", 0))
        started_at = probe_started_at or str(ts.get("startedAt") or "")
        model_stats = _get_model_stats().get(label, {}) or {}

    return {
        "totalRequests": total,
        "passthroughOk": ok,
        "passthroughError": err,
        "translated429": tr429,
        "degraded": degraded,
        "successRate": round(ok / total * 100, 1) if total > 0 else 100.0,
        "startedAt": started_at,
        "modelStats": model_stats,
    }, started_at


@dashboard_router.get("/api/dashboard/snapshot")
async def api_dashboard_snapshot():
    """Return compact JSON snapshot for Dashboard v2 (targets, probes, stats, trends)."""
    all_targets = list(_srv._TARGETS or [])
    probe_ports = [
        int(t["listenPort"])
        for t in all_targets
        if t.get("enabled", True)
        and t.get("handler") != "anthropic"
        and t.get("listenPort") is not None
    ]
    probe_results = (
        await asyncio.gather(*[_probe_port(p) for p in probe_ports])
        if probe_ports
        else []
    )
    probe_map: Dict[int, Tuple[bool, str]] = {
        port: (alive, started_at) for port, alive, started_at in probe_results
    }

    agg_engine = getattr(_srv, "_AGGREGATOR_ENGINE", None)
    agg_raw_stats = agg_engine.get_stats() if agg_engine is not None else None
    aggregate_status = (
        {"configured": True, **agg_raw_stats}
        if agg_raw_stats is not None
        else {"configured": False}
    )

    targets_out: List[dict] = []
    total_requests = 0
    total_ok = 0
    total_err = 0
    total_429 = 0

    for t in sorted(all_targets, key=lambda _t: int(_t.get("listenPort") or 0)):
        label = t["label"]
        port = t.get("listenPort")
        category = t.get("category", "free")
        handler = t.get("handler", "passthrough")
        enabled = bool(t.get("enabled", True))
        checkin_only = bool(
            t.get("enabled") is False
            and category == "crack"
            and bool(t.get("crackTool"))
        )
        is_free = (
            bool(t.get("isFree"))
            if t.get("isFree") is not None
            else (category != "paid" and handler != "anthropic")
        )

        if handler == "anthropic":
            alive = enabled
            probe_started = str(_get_anthropic_stats().get("startedAt") or "") if alive else ""
        elif enabled and port is not None:
            alive, probe_started = probe_map.get(int(port), (False, ""))
        else:
            alive, probe_started = False, ""

        stats, started_at = _build_target_stats(t, probe_started, agg_raw_stats)
        uptime = _format_uptime(started_at) if alive else "—"
        norm_models = _build_snapshot_models(
            t,
            is_free,
            agg_stats=agg_raw_stats,
            model_stats_override=stats.get("modelStats") if handler == "aggregator" else None,
        )
        secret_val = _cfg.resolve_secret(t, _srv._SECRETS)

        if handler not in ("anthropic", "aggregator"):
            total_requests += stats["totalRequests"]
            total_ok += stats["passthroughOk"]
            total_err += stats["passthroughError"]
            total_429 += stats["translated429"]

        item = {
            "label": label,
            "name": t.get("name") or label,
            "listenPort": port,
            "category": category,
            "handler": handler,
            "isFree": is_free,
            "enabled": enabled,
            "checkinOnly": checkin_only,
            "alive": alive,
            "uptime": uptime,
            "targetHost": t.get("targetHost", ""),
            "targetPort": t.get("targetPort"),
            "targetProtocol": t.get("targetProtocol", "https"),
            "routePrefix": t.get("routePrefix", ""),
            "crackTool": t.get("crackTool"),
            "secretRef": _cfg.secret_key_for(t),
            "secretSet": bool(secret_val),
            "hasModels": bool(t.get("hasModels")),
            "stats": stats,
            "models": norm_models,
            "modelCount": len(norm_models),
            "enabledModelCount": sum(1 for m in norm_models if m.get("enabled", True)),
            "responsesModels": list(t.get("responsesModels") or []),
            "decisionRoutes": dict(t.get("decisionRoutes") or {}),
            "canPrune": _target_can_prune(t),
        }
        if category == "crack" and t.get("crackTool"):
            item["crackEnv"] = _crack_env_check(t)
        targets_out.append(item)

    models_cfg = _srv._MODELS_CFG or {}
    anthropic_port = int(getattr(_srv, "_ANTHROPIC_PORT", 8081))
    dashboard_port = int(getattr(_srv, "_DASHBOARD_PORT", 8079))
    token_saver = dict(
        getattr(
            _srv,
            "_TOKEN_SAVER_CFG",
            {"enabled": False, "minSize": 1024, "maxSize": 200000},
        )
    )

    try:
        from gateways import usage_store as _usage_store
        trends = {
            "usage7": _safe_trend(_usage_store.get_trend, 7),
            "usage30": _safe_trend(_usage_store.get_trend, 30),
            "anthropic7": _safe_trend(_usage_store.get_anthropic_trend, 7),
            "anthropic30": _safe_trend(_usage_store.get_anthropic_trend, 30),
            "aggregator7": _safe_trend(_usage_store.get_aggregator_trend, 7),
            "aggregator30": _safe_trend(_usage_store.get_aggregator_trend, 30),
        }
    except Exception:
        trends = {
            "usage7": [],
            "usage30": [],
            "anthropic7": [],
            "anthropic30": [],
            "aggregator7": [],
            "aggregator30": [],
        }

    return {
        "serverTime": datetime.now(timezone.utc).isoformat(),
        "lanIp": _get_lan_ip(),
        "listenPort": anthropic_port,
        "dashboardPort": dashboard_port,
        "totalRequests": total_requests,
        "totalOk": total_ok,
        "totalErr": total_err,
        "total429": total_429,
        "uptimeSeconds": _compute_uptime_seconds(
            str(_get_anthropic_stats().get("startedAt") or ""), agg_raw_stats
        ),
        "targets": targets_out,
        "anthropic": {
            "port": anthropic_port,
            "models": list(models_cfg.get("models") or []),
            "modelDefaults": dict(models_cfg.get("modelDefaults") or {}),
            "tokenSaver": token_saver,
        },
        "aggregateStatus": aggregate_status,
        "dangling": _scan_dangling_refs(),
        "trends": trends,
    }
