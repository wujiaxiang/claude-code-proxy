"""log_utils.py — DEBUG 日志脱敏工具（纯标准库）。

只用于日志预览，不参与任何请求/响应转发逻辑：
- 敏感请求头（authorization / x-api-key / api-key / cookie）值保留前 4 字符 + '***'
- JSON 预览中 token 类字段（access_token / refresh_token / token / api_key /
  secret / password / *_token）值保留前 4 字符 + '***'
"""
from __future__ import annotations

import json
import re
from typing import Any, Iterable, Mapping

SENSITIVE_HEADERS = frozenset({
    "authorization",
    "x-api-key",
    "api-key",
    "apikey",
    "cookie",
    "set-cookie",
})

SENSITIVE_FIELDS = frozenset({
    "authorization",
    "access_token",
    "refresh_token",
    "token",
    "api_key",
    "apikey",
    "secret",
    "password",
})

_MASK = "***"

# 截断的 JSON 预览无法 json.loads，用正则兜底匹配 "field": "value" / "field": 123
# rawval 只匹配 JSON 标量，避免吞掉嵌套对象导致内层敏感字段漏检
_JSON_FIELD_RE = re.compile(
    r'(?P<prefix>"(?P<key>[A-Za-z0-9_.-]+)"\s*:\s*)'
    r'(?:"(?P<strval>(?:\\.|[^"\\])*)"|'
    r'(?P<rawval>-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?|null|true|false))'
)
# 直接拼接了原始头行的预览（如 "Authorization: Bearer ..."）
_HEADER_LINE_RE = re.compile(
    r"(?im)^(?P<prefix>\s*(?:authorization|x-api-key|api-key|cookie)\s*:\s*)(?P<val>.+)$"
)


def _redact(value: Any) -> str:
    text = value if isinstance(value, str) else str(value)
    return text[:4] + _MASK


def _is_sensitive_field(key: Any) -> bool:
    k = str(key).lower()
    return k in SENSITIVE_FIELDS or k.endswith("_token")


def _is_sensitive_header(key: Any) -> bool:
    return str(key).lower() in SENSITIVE_HEADERS


def _redact_obj(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {
            k: _redact(v)
            if (_is_sensitive_field(k)
                and isinstance(v, (str, int, float))
                and not isinstance(v, bool))
            else _redact_obj(v)
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [_redact_obj(v) for v in obj]
    return obj


def _mask_json_field(match: re.Match) -> str:
    if not _is_sensitive_field(match.group("key")):
        return match.group(0)
    prefix = match.group("prefix")
    strval = match.group("strval")
    if strval is not None:
        return f'{prefix}"{_redact(strval)}"'
    rawval = match.group("rawval")
    if rawval.lower() in ("null", "true", "false"):
        return match.group(0)
    return f"{prefix}{_redact(rawval)}"


def _mask_header_line(match: re.Match) -> str:
    return match.group("prefix") + _redact(match.group("val").strip())


def sanitize_headers(headers: Mapping[str, Any] | Iterable[tuple[str, Any]] | None) -> dict[str, Any]:
    """返回脱敏后的 headers 副本；敏感头值保留前 4 字符 + '***'。"""
    if not headers:
        return {}
    items = headers.items() if hasattr(headers, "items") else headers
    return {
        str(k): (_redact(v) if _is_sensitive_header(k) and v is not None else v)
        for k, v in items
    }


def sanitize_body_preview(text: Any, limit: int | None = None) -> str:
    """返回脱敏后的 body 预览字符串；可对整个 JSON 或已截断的片段脱敏。"""
    raw = text if isinstance(text, str) else str(text)
    try:
        obj = json.loads(raw)
        if isinstance(obj, (dict, list)):
            out = json.dumps(_redact_obj(obj), ensure_ascii=False, separators=(",", ":"))
            return out[:limit] if limit is not None else out
    except (ValueError, TypeError):
        pass
    out = _JSON_FIELD_RE.sub(_mask_json_field, raw)
    out = _HEADER_LINE_RE.sub(_mask_header_line, out)
    return out[:limit] if limit is not None else out
