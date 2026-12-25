"""纯三协议 token usage 归一化与序列化模块（openai_chat / openai_responses / anthropic）。

零网络与 server 依赖；所有数值字段严格过滤 bool / None / 非 int。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

UsageSource = Literal["openai_chat", "openai_responses", "anthropic"]


@dataclass(frozen=True)
class NormalizedUsage:
    """跨三协议统一 token 计数（input_total 含缓存读/写 token）。"""

    input_total: int | None
    output_total: int | None
    cache_read: int = 0
    cache_creation: int = 0
    reasoning: int = 0


def _as_int(val: object) -> int | None:
    """仅接受严格 int（排除 bool、None 与其他非整型）。"""
    return val if isinstance(val, int) and not isinstance(val, bool) else None


def _subdict(raw: dict[str, Any], key: str) -> dict[str, Any]:
    val = raw.get(key)
    return val if isinstance(val, dict) else {}


def normalize_usage(raw: object, *, source: UsageSource) -> NormalizedUsage | None:
    """将上游 raw usage dict 归一化为 NormalizedUsage；无效或无已知 token 键返回 None。"""
    if not isinstance(raw, dict):
        return None
    if source == "openai_chat":
        ptd, ctd = _subdict(raw, "prompt_tokens_details"), _subdict(raw, "completion_tokens_details")
        pt, it = _as_int(raw.get("prompt_tokens")), _as_int(raw.get("input_tokens"))
        ct, ot = _as_int(raw.get("completion_tokens")), _as_int(raw.get("output_tokens"))
        input_total = pt if pt is not None else it
        output_total = ct if ct is not None else ot
        cr_ptd, cr_hit = _as_int(ptd.get("cached_tokens")), _as_int(raw.get("prompt_cache_hit_tokens"))
        cc_1, cc_2 = _as_int(ptd.get("cache_creation")), _as_int(ptd.get("cache_creation_input_tokens"))
        rsn = _as_int(ctd.get("reasoning_tokens"))
        if all(x is None for x in (input_total, output_total, cr_ptd, cr_hit, cc_1, cc_2, rsn)):
            return None
        return NormalizedUsage(
            input_total=input_total,
            output_total=output_total,
            cache_read=cr_ptd or cr_hit or 0,
            cache_creation=cc_1 or cc_2 or 0,
            reasoning=rsn or 0,
        )
    if source == "openai_responses":
        itd, otd = _subdict(raw, "input_tokens_details"), _subdict(raw, "output_tokens_details")
        input_total, output_total = _as_int(raw.get("input_tokens")), _as_int(raw.get("output_tokens"))
        cr, rsn = _as_int(itd.get("cached_tokens")), _as_int(otd.get("reasoning_tokens"))
        cc_top = _as_int(raw.get("cache_creation_input_tokens"))
        cc_itd = _as_int(itd.get("cache_creation_input_tokens"))
        cc_itd2 = _as_int(itd.get("cache_creation"))
        cc = next((x for x in (cc_top, cc_itd, cc_itd2) if x is not None), None)
        if all(x is None for x in (input_total, output_total, cr, cc, rsn)):
            return None
        return NormalizedUsage(
            input_total=input_total,
            output_total=output_total,
            cache_read=cr or 0,
            cache_creation=cc or 0,
            reasoning=rsn or 0,
        )
    if source == "anthropic":
        raw_in, out_total = _as_int(raw.get("input_tokens")), _as_int(raw.get("output_tokens"))
        cr, cc = _as_int(raw.get("cache_read_input_tokens")), _as_int(raw.get("cache_creation_input_tokens"))
        if all(x is None for x in (raw_in, out_total, cr, cc)):
            return None
        cache_read, cache_creation = cr or 0, cc or 0
        return NormalizedUsage(
            input_total=(raw_in if raw_in is not None else 0) + cache_read + cache_creation,
            output_total=out_total,
            cache_read=cache_read,
            cache_creation=cache_creation,
        )
    raise ValueError(f"unsupported usage source: {source!r}")


def to_openai_usage(u: NormalizedUsage | None) -> dict[str, Any] | None:
    """转为 OpenAI Chat Completions usage 结构；u 为 None 返回 None。"""
    if u is None:
        return None
    prompt_tokens, completion_tokens = u.input_total or 0, u.output_total or 0
    out: dict[str, Any] = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
    }
    if u.cache_read > 0 or u.cache_creation > 0:
        ptd: dict[str, int] = {}
        if u.cache_read > 0:
            ptd["cached_tokens"] = u.cache_read
        if u.cache_creation > 0:
            ptd["cache_creation"] = u.cache_creation
        out["prompt_tokens_details"] = ptd
    if u.reasoning > 0:
        out["completion_tokens_details"] = {"reasoning_tokens": u.reasoning}
    return out


def to_anthropic_usage(u: NormalizedUsage | None) -> dict[str, int]:
    """转为 Anthropic usage 结构（不伪造 0 缓存键）；u 为 None 返回最小安全结构。"""
    if u is None:
        return {"input_tokens": 0, "output_tokens": 0}
    out: dict[str, int] = {
        "input_tokens": max((u.input_total or 0) - u.cache_read - u.cache_creation, 0),
        "output_tokens": u.output_total or 0,
    }
    if u.cache_read > 0:
        out["cache_read_input_tokens"] = u.cache_read
    if u.cache_creation > 0:
        out["cache_creation_input_tokens"] = u.cache_creation
    return out
