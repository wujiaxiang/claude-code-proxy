"""MiniMax Token Plan quota response parser and read-only status service."""

from __future__ import annotations

import atexit
import json
import threading
from dataclasses import dataclass

import httpx
from anyio import to_thread
from pydantic import BaseModel, ConfigDict, Field, ValidationError

QUOTA_URL = "https://api.minimaxi.com/v1/token_plan/remains"

# A dedicated client (separate from the proxy's shared pool) keeps the upstream
# connection alive between clicks: the TLS handshake to api.minimaxi.com costs
# 3-5s from this host, while a reused connection answers in ~0.1s. httpx.Client
# is thread-safe, so the worker thread can share it.
_client: httpx.Client | None = None
_client_lock = threading.Lock()


def _get_client() -> httpx.Client:
    """Lazily create the shared quota client (thread-safe)."""
    global _client
    if _client is None:
        with _client_lock:
            if _client is None:
                _client = httpx.Client(
                    timeout=httpx.Timeout(15.0, connect=10.0),
                    trust_env=False,
                )
                atexit.register(_client.close)
    return _client


class MiniMaxQuotaError(Exception):
    """Quota API returned an unusable response."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)


class _BaseResponse(_StrictModel):
    status_code: int = 0
    status_msg: str = ""


class _QuotaRow(_StrictModel):
    model_name: str
    end_time: int | None = None
    remains_time: int | None = None
    current_interval_total_count: int = 0
    current_interval_usage_count: int = 0
    current_interval_remaining_percent: float | None = None
    current_interval_status: int | None = None
    weekly_end_time: int | None = None
    weekly_remains_time: int | None = None
    current_weekly_total_count: int = 0
    current_weekly_usage_count: int = 0
    current_weekly_remaining_percent: float | None = None
    current_weekly_status: int | None = None
    weekly_boost_permille: int = 1000


class _QuotaPayload(_StrictModel):
    base_resp: _BaseResponse = Field(default_factory=_BaseResponse)
    model_remains: list[_QuotaRow]


@dataclass(frozen=True, slots=True)
class MiniMaxQuotaWindow:
    """One quota window (5-hour rolling window or weekly window).

    remaining_percent is the **remaining** share (official field name
    ``current_*_remaining_percent``), never the used share.
    used_count / total_count are only populated for count-based plans: the
    time-based M Plan returns 0/0, which means "not provided" rather than
    "nothing used".
    """

    remaining_percent: float | None
    reset_at: int | None
    reset_in_ms: int | None
    unlimited: bool
    used_count: int | None = None
    total_count: int | None = None
    boost: float = 1.0


@dataclass(frozen=True, slots=True)
class MiniMaxModelQuota:
    model_name: str
    interval: MiniMaxQuotaWindow
    weekly: MiniMaxQuotaWindow
    not_in_plan: bool


@dataclass(frozen=True, slots=True)
class MiniMaxQuota:
    models: tuple[MiniMaxModelQuota, ...]


def parse_quota_response(payload: bytes) -> MiniMaxQuota:
    """Parse MiniMax's JSON response and reject API/business errors."""
    try:
        parsed = _QuotaPayload.model_validate_json(payload)
    except (json.JSONDecodeError, ValidationError) as error:
        raise MiniMaxQuotaError("MiniMax returned malformed quota data") from error
    if parsed.base_resp.status_code != 0:
        raise MiniMaxQuotaError(
            parsed.base_resp.status_msg or "MiniMax quota request failed",
            parsed.base_resp.status_code,
        )
    return MiniMaxQuota(tuple(_parse_model_quota(row) for row in parsed.model_remains))


def _window(
    percent: float | None,
    used: int,
    total: int,
    reset_at: int | None,
    reset_in_ms: int | None,
    unlimited: bool,
    boost: float = 1.0,
) -> MiniMaxQuotaWindow:
    """Build one window, deriving the percent from counts when the API omits it."""
    if percent is None and total > 0:
        percent = max(0.0, (total - used) / total * 100)
    if percent is not None:
        percent = min(200.0, max(0.0, percent * boost))
    return MiniMaxQuotaWindow(
        remaining_percent=percent,
        reset_at=reset_at,
        reset_in_ms=reset_in_ms,
        unlimited=unlimited,
        used_count=used if total > 0 else None,
        total_count=total if total > 0 else None,
        boost=boost,
    )


def _parse_model_quota(row: _QuotaRow) -> MiniMaxModelQuota:
    interval_total = row.current_interval_total_count
    interval_used = row.current_interval_usage_count
    weekly_total = row.current_weekly_total_count
    weekly_used = row.current_weekly_usage_count
    not_in_plan = (
        interval_total == 0
        and weekly_total == 0
        and row.current_interval_status == 3
        and row.current_weekly_status == 3
    )
    # Weekly quota carries a promotional multiplier (weekly_boost_permille, e.g.
    # 1500 = 1.5x), so the remaining share may exceed 100%. The 5-hour window
    # has no multiplier.
    weekly_boost = max(0.0, row.weekly_boost_permille) / 1000
    return MiniMaxModelQuota(
        model_name=row.model_name,
        interval=_window(
            row.current_interval_remaining_percent,
            interval_used,
            interval_total,
            row.end_time,
            row.remains_time,
            unlimited=False,
        ),
        weekly=_window(
            row.current_weekly_remaining_percent,
            weekly_used,
            weekly_total,
            row.weekly_end_time,
            row.weekly_remains_time,
            unlimited=row.current_weekly_status == 3 and not not_in_plan,
            boost=weekly_boost,
        ),
        not_in_plan=not_in_plan,
    )


def _fetch_quota_sync(token: str) -> bytes:
    """Blocking upstream call — executed in a worker thread, never on the event loop.

    The dashboard serves crack-status queries that block the event loop with
    synchronous upstream calls; running this query on the loop would starve it
    and surface as a bogus upstream failure.
    """
    response = _get_client().get(
        QUOTA_URL,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
    )
    response.raise_for_status()
    return response.content


async def fetch_minimax_quota(token: str) -> MiniMaxQuota:
    """Fetch quota with the subscription key from the official CN endpoint."""
    try:
        payload = await to_thread.run_sync(_fetch_quota_sync, token)
    except httpx.HTTPStatusError as error:
        raise MiniMaxQuotaError(
            "MiniMax rejected the quota request",
            error.response.status_code,
        ) from error
    except httpx.HTTPError as error:
        raise MiniMaxQuotaError(
            f"MiniMax 额度服务连接失败（{type(error).__name__}）"
        ) from error
    return parse_quota_response(payload)
