"""错误翻译层与统一错误分类契约：ErrorDecision、classify_error、上游错误码映射。

从 server.py 下沉并统一网关/聚合错误决策。保留历史导出符号（_map_upstream_error /
_vendor_body_retryable / _VENDOR_ERROR_*）供现有调用点与测试继续使用。
"""

from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Literal, Mapping, Optional, Sequence, Tuple

PoolAction = Literal[
    "pass_through",
    "retry_same_then_failover",
    "failover_immediately",
    "trip_port_and_failover",
]


@dataclass(frozen=True)
class ErrorDecision:
    """统一错误分类结果，供 HTTP 响应构造与聚合池路由/熔断决策共享。"""

    http_status: int
    error_type: str
    error_code: str
    message: str
    retry_after: int | None
    pool_action: PoolAction
    is_billing_quota: bool = False


# Canonical error_code -> concise Chinese dashboard labels
ERROR_CODE_LABELS: dict[str, str] = {
    "400_client_error": "请求参数错误",
    "context_length_exceeded": "上下文超长",
    "401_auth": "凭据失效",
    "402_billing": "欠费",
    "quota_text": "配额耗尽",
    "403_forbidden": "禁止访问",
    "404_not_found": "资源不存在",
    "408_timeout": "请求超时",
    "408_persistent": "408 持续",
    "413_payload_too_large": "请求体过大",
    "422_validation": "参数校验失败",
    "429_rate_limit": "限流",
    "500_upstream": "上游 500",
    "502_bad_gateway": "网关错误",
    "503_unavailable": "服务不可用",
    "504_timeout": "网关超时",
    "524_origin_timeout": "源站超时",
    "529_overloaded": "上游过载",
    "5xx_persistent": "5xx 持续",
    "all_pools_exhausted": "池全部耗尽",
    "content_filter": "内容审核拦截",
    "unclassified": "未分类",
}


# ─── 上游错误码映射表（数据驱动，新增网关只需追加一行）───
# 字段特征, 目标状态码, SSE error type, 说明
_VENDOR_ERROR_MAPS = [
    ("ResourceExhausted", 429, "rate_limit_error", "nvidia/openrouter 资源耗尽（并发限制）"),
    ("Worker local total request limit reached", 429, "rate_limit_error", "nvidia/openrouter 本地并发已满"),
    ("rate_limit_exceeded", 429, "rate_limit_error", "OpenAI 标准限流码"),
    ("too_many_requests", 429, "rate_limit_error", "OpenAI 标准限流码"),
    ("RateLimitError", 429, "rate_limit_error", "litellm 限流异常类名"),
    ("rate-limited", 429, "rate_limit_error", "openrouter 免费池上游限流（temporarily rate-limited upstream）"),
]

# ─── 扩展：Anthropic 标准 error.type 枚举（非限流类）───
_ANTHROPIC_ERROR_MAPS = [
    ("authentication_error", 401, "authentication_error", "Anthropic 认证错误（无效/缺失 API key）"),
    ("Invalid API key", 401, "authentication_error", "OpenAI 风格认证错误文案"),
    ("invalid_request_error", 400, "invalid_request_error", "Anthropic 请求参数错误"),
    ("permission_error", 403, "permission_error", "Anthropic 权限错误（无访问权限）"),
    ("forbidden", 403, "permission_error", "网关 403 权限错误文案"),
    ("not_found_error", 404, "not_found_error", "Anthropic 资源未找到（模型/端点不存在）"),
    ("Model not found", 404, "not_found_error", "上游模型不存在文案"),
    ("overloaded_error", 503, "overloaded_error", "Anthropic 过载（服务不可用）"),
    ("overloaded", 503, "overloaded_error", "上游过载文案（nvidia/openrouter 5xx 过载）"),
    ("timeout_error", 504, "timeout_error", "Anthropic 上游超时"),
    ("deadline exceeded", 504, "timeout_error", "gRPC/上游 deadline 超时文案"),
    ("api_error", 500, "api_error", "Anthropic 内部服务器错误"),
    ("Internal server error", 500, "api_error", "上游 500 文案"),
]

# 与限流表合并为统一的下游识别表（限流优先，保持既有行为不变）
_VENDOR_ERROR_MAPS = _VENDOR_ERROR_MAPS + _ANTHROPIC_ERROR_MAPS

# ─── 标准 OpenAI error 信封的限流特征正则（回退匹配用）───
_VENDOR_ERROR_PATTERNS = [
    re.compile(r'"ResourceExhausted"', re.IGNORECASE),
    re.compile(r"Worker local total request limit reached", re.IGNORECASE),
    re.compile(r'"(error_)?code"\s*:\s*"?(rate_limit_exceeded|too_many_requests)"?', re.IGNORECASE),
    re.compile(r'"type"\s*:\s*"rate_limit_error"', re.IGNORECASE),
]

# ─── 统一透传引擎配置（环境变量可覆盖）───
_VENDOR_RETRY_AFTER = int(os.environ.get("VENDOR_RETRY_AFTER_SECONDS", "3"))

_CONTEXT_LENGTH_PHRASES = (
    "context_length_exceeded",
    "context_window_exceeded",
    "exceeds the context window",
    "context length",
    "prompt is too long",
    "input is too long",
    "maximum context length",
    "maximum context window",
    "max_prompt_tokens",
    "input token count",
    "token count exceeds",
    "reduce the length of the messages",
)

_RATE_LIMIT_PHRASES = (
    "over capacity",
    "resourceexhausted",
    "resource_exhausted",
    "rate_limit_exceeded",
    "too_many_requests",
    "worker local total request limit reached",
    "ratelimiterror",
    "rate-limited",
    "rate limit",
    "tokens per minute",
)

_QUOTA_CHECK_STATUSES = frozenset((400, 401, 402, 403, 429, 500, 502, 503))
_MAPPED_NON_QUOTA_STATUSES = frozenset((404, 408, 413, 422, 504, 524, 529))

_QUOTA_ERROR_TYPES: dict[int, str] = {
    400: "invalid_request_error",
    401: "authentication_error",
    402: "billing_error",
    403: "permission_error",
    429: "rate_limit_error",
    503: "overloaded_error",
}

_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{4,}")
_SK_TOKEN_RE = re.compile(r"\bsk-[A-Za-z0-9._-]{4,}")


def _map_upstream_error(body_text: str) -> Optional[Tuple[int, str]]:
    """根据错误映射表（大小写不敏感）把上游错误体转成 (http_status, sse_error_type)。"""
    if not body_text:
        return None
    lower_body = body_text.lower()
    for _keyword, _status, _err_type, _desc in _VENDOR_ERROR_MAPS:
        if _keyword.lower() in lower_body:
            return (_status, _err_type)
    if re.search(r'"error"\s*:', body_text, re.IGNORECASE):
        if any(p.search(body_text) for p in _VENDOR_ERROR_PATTERNS):
            return (429, "rate_limit_error")
    return None


def _vendor_body_retryable(body_text: str) -> bool:
    """判断上游错误体是否应被转成可重试的标准错误。"""
    return _map_upstream_error(body_text) is not None


def parse_retry_after(
    headers: Mapping[str, str] | None,
    *,
    default: int | None = None,
    min_s: int = 1,
    max_s: int = 60,
) -> int | None:
    """从响应头大小写不敏感解析 Retry-After（支持整数/浮点秒数及 HTTP-date），钳位到 [min_s, max_s]。"""
    if not headers:
        return default
    raw_val: object = None
    for k, v in headers.items():
        if str(k).lower() == "retry-after":
            raw_val = v
            break
    if raw_val is None:
        return default
    raw_str = str(raw_val).strip()
    if not raw_str:
        return default
    try:
        num = float(raw_str)
    except (ValueError, TypeError):
        num = None
    if num is not None:
        if not math.isfinite(num):
            return default
        secs = math.ceil(num)
        return max(min_s, min(max_s, secs))
    try:
        dt = parsedate_to_datetime(raw_str)
    except (ValueError, TypeError):
        return default
    if dt is None:
        return default
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    delta = (dt - datetime.now(timezone.utc)).total_seconds()
    if delta <= 0:
        return default
    secs = math.ceil(delta)
    return max(min_s, min(max_s, secs))


def _extract_error_message(body_text: str) -> str:
    """从错误体提取可读消息（JSON error.message/message/detail 优先），脱敏并截断至 300 字符。"""
    if not body_text or not isinstance(body_text, str):
        return ""
    msg = ""
    stripped = body_text.strip()
    if stripped.startswith("{"):
        try:
            parsed = json.loads(stripped)
        except Exception:
            parsed = None
        if isinstance(parsed, dict):
            err = parsed.get("error")
            if isinstance(err, dict):
                candidate = err.get("message")
                if isinstance(candidate, str) and candidate.strip():
                    msg = candidate
            elif isinstance(err, str) and err.strip():
                msg = err
            if not msg:
                for key in ("message", "detail"):
                    val = parsed.get(key)
                    if isinstance(val, str) and val.strip():
                        msg = val
                        break
                    if val is not None and not isinstance(val, (dict, list)):
                        msg = str(val)
                        break
    if not msg:
        msg = stripped
    msg = _BEARER_RE.sub("Bearer [REDACTED]", msg)
    msg = _SK_TOKEN_RE.sub("[REDACTED]", msg)
    return msg.strip()[:300]


def _matches_quota_patterns(
    body_text: str, quota_patterns: Sequence[re.Pattern[str] | str]
) -> bool:
    if not body_text or not quota_patterns:
        return False
    for pat in quota_patterns:
        if isinstance(pat, str):
            if not pat:
                continue
            if re.search(pat, body_text, re.IGNORECASE):
                return True
        elif isinstance(pat, re.Pattern):
            if pat.search(body_text):
                return True
    return False


def _is_rate_limit_body(body_text: str) -> bool:
    if not body_text:
        return False
    lower_body = body_text.lower()
    if any(phrase in lower_body for phrase in _RATE_LIMIT_PHRASES):
        return True
    mapped = _map_upstream_error(body_text)
    return mapped is not None and mapped[0] == 429


def _has_context_length_phrase(body_text: str, msg: str) -> bool:
    haystack = f"{body_text}\n{msg}".lower()
    return any(p in haystack for p in _CONTEXT_LENGTH_PHRASES)


def _rate_limit_decision(msg: str, headers: Mapping[str, str] | None) -> ErrorDecision:
    return ErrorDecision(
        http_status=429,
        error_type="rate_limit_error",
        error_code="429_rate_limit",
        message=msg,
        retry_after=parse_retry_after(headers, default=3),
        pool_action="failover_immediately",
        is_billing_quota=False,
    )


def classify_error(
    status_code: int | None,
    body_text: str = "",
    headers: Mapping[str, str] | None = None,
    quota_patterns: Sequence[re.Pattern[str] | str] = (),
) -> ErrorDecision:
    """将上游状态码、响应体与响应头统一分类为结构化 ErrorDecision。"""
    msg = _extract_error_message(body_text)

    # 1. 网络/连接级失败（无 HTTP 状态码）
    if status_code is None:
        return ErrorDecision(
            http_status=502,
            error_type="api_error",
            error_code="502_bad_gateway",
            message=msg or "upstream connection failed",
            retry_after=2,
            pool_action="failover_immediately",
            is_billing_quota=False,
        )

    # 2xx 永不触发配额词判定与熔断
    if 200 <= status_code < 300:
        return ErrorDecision(
            http_status=status_code,
            error_type="api_error",
            error_code="unclassified",
            message=msg,
            retry_after=None,
            pool_action="pass_through",
            is_billing_quota=False,
        )

    # 2. 配额文本模式（仅在指定可疑状态码或未映射非 2xx 上检查）
    if (
        status_code in _QUOTA_CHECK_STATUSES
        or status_code not in _MAPPED_NON_QUOTA_STATUSES
    ) and _matches_quota_patterns(body_text, quota_patterns):
        return ErrorDecision(
            http_status=status_code,
            error_type=_QUOTA_ERROR_TYPES.get(status_code, "api_error"),
            error_code="402_billing" if status_code == 402 else "quota_text",
            message=msg,
            retry_after=None,
            pool_action="trip_port_and_failover",
            is_billing_quota=True,
        )

    # 3. 400 细分：伪装限流 / 上下文超长 / 普通客户端错误（限流优先，避免 TPM 误判超长）
    if status_code == 400:
        if _is_rate_limit_body(body_text):
            return _rate_limit_decision(msg, headers)
        if _has_context_length_phrase(body_text, msg):
            return ErrorDecision(
                400, "invalid_request_error", "context_length_exceeded", msg, None, "pass_through"
            )
        return ErrorDecision(
            400, "invalid_request_error", "400_client_error", msg, None, "failover_immediately"
        )

    # 4-11. 标准 4xx
    if status_code == 401:
        return ErrorDecision(401, "authentication_error", "401_auth", msg, None, "failover_immediately")
    if status_code == 402:
        return ErrorDecision(402, "billing_error", "402_billing", msg, None, "trip_port_and_failover", True)
    if status_code == 403:
        return ErrorDecision(403, "permission_error", "403_forbidden", msg, None, "failover_immediately")
    if status_code == 404:
        return ErrorDecision(404, "not_found_error", "404_not_found", msg, None, "pass_through")
    if status_code == 408:
        return ErrorDecision(
            408, "timeout_error", "408_timeout", msg, parse_retry_after(headers, default=1), "retry_same_then_failover"
        )
    if status_code == 413:
        return ErrorDecision(413, "request_too_large", "413_payload_too_large", msg, None, "pass_through")
    if status_code == 422:
        return ErrorDecision(422, "invalid_request_error", "422_validation", msg, None, "pass_through")
    if status_code == 429:
        return _rate_limit_decision(msg, headers)

    # 12-14. 500/502/503 支持限流特征提升为 429
    if status_code == 500:
        if _is_rate_limit_body(body_text):
            return _rate_limit_decision(msg, headers)
        return ErrorDecision(500, "api_error", "500_upstream", msg, None, "retry_same_then_failover")
    if status_code == 502:
        if _is_rate_limit_body(body_text):
            return _rate_limit_decision(msg, headers)
        return ErrorDecision(
            502, "api_error", "502_bad_gateway", msg, parse_retry_after(headers, default=2), "retry_same_then_failover"
        )
    if status_code == 503:
        if _is_rate_limit_body(body_text):
            return _rate_limit_decision(msg, headers)
        return ErrorDecision(
            503, "overloaded_error", "503_unavailable", msg, parse_retry_after(headers, default=5), "retry_same_then_failover"
        )

    # 15-17. 超时与过载
    if status_code == 504:
        return ErrorDecision(504, "timeout_error", "504_timeout", msg, None, "failover_immediately")
    if status_code == 524:
        return ErrorDecision(504, "timeout_error", "524_origin_timeout", msg, None, "failover_immediately")
    if status_code == 529:
        return ErrorDecision(
            529, "overloaded_error", "529_overloaded", msg, parse_retry_after(headers, default=5), "failover_immediately"
        )

    # 18. 其余非 2xx：回退识别限流/认证/过载等信封，否则 unclassified
    if _is_rate_limit_body(body_text):
        return _rate_limit_decision(msg, headers)
    mapped = _map_upstream_error(body_text)
    if mapped is not None:
        mapped_status, _ = mapped
        return classify_error(mapped_status, body_text, headers=headers)
    return ErrorDecision(status_code, "api_error", "unclassified", msg, None, "pass_through")


# 导出供 server.py 及网关调用方使用
__all__ = [
    "ERROR_CODE_LABELS",
    "ErrorDecision",
    "PoolAction",
    "_VENDOR_ERROR_MAPS",
    "_VENDOR_ERROR_PATTERNS",
    "_VENDOR_RETRY_AFTER",
    "_map_upstream_error",
    "_vendor_body_retryable",
    "classify_error",
    "parse_retry_after",
]
