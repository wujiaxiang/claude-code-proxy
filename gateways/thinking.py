"""Unified thinking/reasoning effort normalization and OpenAI effort mapping."""

from __future__ import annotations

from collections.abc import Mapping

EFFORT_LEVELS: tuple[str, ...] = (
    "none",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
)

_EFFORT_RANK: dict[str, int] = {level: idx for idx, level in enumerate(EFFORT_LEVELS)}


def _as_non_neg_int(val: object) -> int | None:
    if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
        return val
    return None


def normalize_effort(raw: object) -> str | None:
    """Normalize a raw effort value to a canonical EFFORT_LEVELS string or None."""
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip().lower()
    return cleaned if cleaned in _EFFORT_RANK else None


def clamp_effort(effort: str, max_level: str) -> str:
    """Clamp effort at max_level according to EFFORT_LEVELS order."""
    norm_effort = normalize_effort(effort)
    norm_max = normalize_effort(max_level)
    if norm_effort is None:
        return effort
    if norm_max is None:
        return norm_effort
    if _EFFORT_RANK[norm_effort] > _EFFORT_RANK[norm_max]:
        return norm_max
    return norm_effort


def resolve_header_effort(headers: Mapping[str, str]) -> str | None:
    """Resolve effort case-insensitively from x-reasoning-effort, then x-thinking-effort."""
    lowered = {k.lower(): v for k, v in headers.items() if isinstance(k, str)}
    for key in ("x-reasoning-effort", "x-thinking-effort"):
        if key in lowered:
            effort = normalize_effort(lowered[key])
            if effort is not None:
                return effort
    return None


def extract_openai_effort(body: Mapping[str, object]) -> str | None:
    """Extract normalized effort from OpenAI reasoning_effort or reasoning.effort."""
    direct = normalize_effort(body.get("reasoning_effort"))
    if direct is not None:
        return direct
    reasoning = body.get("reasoning")
    if isinstance(reasoning, Mapping):
        return normalize_effort(reasoning.get("effort"))
    return None


def extract_anthropic_effort(body: Mapping[str, object]) -> str | None:
    """Extract normalized effort from Anthropic output_config, thinking, or OpenAI fallback."""
    output_cfg = body.get("output_config")
    if isinstance(output_cfg, Mapping):
        effort = normalize_effort(output_cfg.get("effort"))
        if effort is not None:
            return effort

    thinking = body.get("thinking")
    if isinstance(thinking, Mapping):
        t_type = thinking.get("type")
        enabled = thinking.get("enabled")
        if t_type == "disabled" or enabled is False:
            return "none"
        if t_type == "adaptive":
            return "medium"
        if t_type == "enabled" or enabled is True:
            budget = _as_non_neg_int(thinking.get("budget_tokens"))
            if budget is not None:
                if budget == 0:
                    return "none"
                if budget < 2048:
                    return "low"
                if budget < 8192:
                    return "medium"
                if budget < 24576:
                    return "high"
                return "max"
            return "medium"

    return extract_openai_effort(body)


def apply_effort_to_openai_body(body: dict, effort: str) -> None:
    """Set reasoning_effort (and reasoning.effort if reasoning dict exists) without conflicts."""
    normalized = normalize_effort(effort)
    if normalized is None:
        return
    body["reasoning_effort"] = normalized
    reasoning = body.get("reasoning")
    if isinstance(reasoning, dict):
        reasoning["effort"] = normalized
