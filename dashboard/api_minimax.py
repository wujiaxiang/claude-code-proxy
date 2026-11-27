"""MiniMax Token Plan quota query API for the dashboard."""

from typing_extensions import TypedDict

from fastapi import HTTPException

import config_store as _cfg
import server as _srv
from dashboard.routes import dashboard_router
from gateways.minimax_quota import MiniMaxQuotaError, MiniMaxQuotaWindow, fetch_minimax_quota

MINIMAX_QUOTA_LABEL = "minimax-tokenplan"


class QuotaWindowResponse(TypedDict):
    remainingPercent: float | None
    used: int | None
    total: int | None
    resetAt: int | None
    resetInMs: int | None
    unlimited: bool
    boost: float


class ModelQuotaResponse(TypedDict):
    name: str
    notInPlan: bool
    interval: QuotaWindowResponse
    weekly: QuotaWindowResponse


class MiniMaxQuotaResponse(TypedDict):
    models: list[ModelQuotaResponse]


def _window_response(window: MiniMaxQuotaWindow) -> QuotaWindowResponse:
    return {
        "remainingPercent": window.remaining_percent,
        "used": window.used_count,
        "total": window.total_count,
        "resetAt": window.reset_at,
        "resetInMs": window.reset_in_ms,
        "unlimited": window.unlimited,
        "boost": window.boost,
    }


@dashboard_router.get("/api/targets/{label}/quota")
async def api_minimax_quota(label: str) -> MiniMaxQuotaResponse:
    """Return MiniMax subscription quota windows without exposing the key."""
    target = next((item for item in _srv._TARGETS if item["label"] == label), None)
    if target is None:
        raise HTTPException(status_code=404, detail=f"target '{label}' 不存在")
    if label != MINIMAX_QUOTA_LABEL:
        raise HTTPException(status_code=404, detail=f"target '{label}' 不支持套餐额度查询")

    token = _cfg.resolve_secret(target, _srv._SECRETS)
    if not token:
        raise HTTPException(status_code=422, detail="MiniMax 订阅密钥未配置")

    try:
        quota = await fetch_minimax_quota(token)
    except MiniMaxQuotaError as error:
        if error.status_code in (401, 403, 1004, 2049):
            raise HTTPException(status_code=401, detail="MiniMax 订阅密钥无效或未授权") from error
        raise HTTPException(status_code=502, detail=str(error)) from error

    return {
        "models": [
            {
                "name": row.model_name,
                "notInPlan": row.not_in_plan,
                "interval": _window_response(row.interval),
                "weekly": _window_response(row.weekly),
            }
            for row in quota.models
        ]
    }
