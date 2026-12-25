"""Dashboard v2 HTML5 shell & backwards-compatible Python helpers.

`GET /dashboard` serves a lightweight HTML5 shell that boots the zero-build
ES-module app at `/dashboard/static/app.js`. Legacy helper exports
(`_html_escape`, `_get_lan_ip`, `_format_uptime`, `_model_details_html`,
`_build_card_html`, `DASHBOARD_STYLE`) are preserved for `dashboard/api_*.py`.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import socket
import time
from typing import Optional

from fastapi.responses import HTMLResponse

from server import _humanize_model_name
from dashboard.routes import dashboard_router

_STATIC_DIR = Path(__file__).resolve().parent / "static"
_BOOT_FALLBACK_VER = str(int(time.time()))

DASHBOARD_STYLE = (
    ":root{--bg-canvas:#09090b;--bg-surface:#111113;--border:#27272a;"
    "--text-primary:#f4f4f5;--text-secondary:#a1a1aa;--accent:#60a5fa;}"
)


def _static_version() -> str:
    """Compute a cache-busting version token from static asset mtimes."""
    try:
        mtimes = [
            int(p.stat().st_mtime)
            for p in (_STATIC_DIR / "app.css", _STATIC_DIR / "app.js")
            if p.exists()
        ]
        if mtimes:
            return str(max(mtimes))
    except OSError:
        pass
    return _BOOT_FALLBACK_VER


def _html_escape(s) -> str:
    return (
        str("" if s is None else s)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


_LAN_IP_CACHE: Optional[str] = None


def _get_lan_ip() -> str:
    """探测本机局域网 IP（结果缓存，避免每次渲染都探测）。"""
    global _LAN_IP_CACHE
    if _LAN_IP_CACHE:
        return _LAN_IP_CACHE
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        if ip and not ip.startswith("127."):
            _LAN_IP_CACHE = ip
            return ip
    except Exception:
        pass
    try:
        import fcntl
        import struct as _st

        for ifname in ("eth0", "ens3", "enp0s3", "enp1s0", "wlan0"):
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                addr = socket.inet_ntoa(
                    fcntl.ioctl(
                        s.fileno(), 0x8915, _st.pack("256s", ifname[:15].encode())
                    )[20:24]
                )
                s.close()
                if addr and not addr.startswith("127."):
                    _LAN_IP_CACHE = addr
                    return addr
            except Exception:
                continue
    except Exception:
        pass
    try:
        ip = socket.gethostbyname(socket.gethostname())
        if ip and not ip.startswith("127."):
            _LAN_IP_CACHE = ip
            return ip
    except Exception:
        pass
    _LAN_IP_CACHE = "127.0.0.1"
    return _LAN_IP_CACHE


def _format_uptime(started_at_str) -> str:
    """ISO 时间串 → 人类可读运行时长（如 '1天2小时' / '35分钟' / '12秒'）。"""
    if not started_at_str:
        return "—"
    try:
        started = datetime.fromisoformat(started_at_str)
        now = datetime.now()
        if started.tzinfo is not None and hasattr(started.tzinfo, "utcoffset"):
            now = datetime.now(started.tzinfo)
        total_seconds = int((now - started).total_seconds())
        if total_seconds < 0:
            return "—"
        days = total_seconds // 86400
        hours = (total_seconds % 86400) // 3600
        minutes = (total_seconds % 3600) // 60
        seconds = total_seconds % 60
        if days > 0:
            return f"{days}天{hours}小时"
        if hours > 0:
            return f"{hours}小时{minutes}分钟"
        if minutes > 0:
            return f"{minutes}分钟{seconds}秒"
        return f"{seconds}秒"
    except Exception:
        return "—"


def _model_details_html(
    models,
    model_stats=None,
    label=None,
    edit_mode=False,
    can_prune=False,
    col_429="429",
    target_index=-1,
):
    """Render target model table or edit-mode HTML (kept for format=html callers)."""
    editable = label is not None
    norm = []
    for m in models or []:
        if isinstance(m, dict):
            mid = m.get("id", "") or m.get("name", "")
            display = m.get("display_name", "") or _humanize_model_name(mid)
            enabled = m.get("enabled", True)
            aliases = m.get("aliases") or []
            protocols = [str(x) for x in (m.get("protocols") or [])]
        else:
            mid = str(m)
            display = _humanize_model_name(mid)
            enabled = True
            aliases = []
            protocols = []
        if mid:
            norm.append({
                "id": mid,
                "display": display,
                "enabled": enabled,
                "aliases": [str(a) for a in aliases],
                "protocols": protocols,
            })

    if edit_mode:
        esc_label = _html_escape(label or "")
        enabled_count = sum(1 for n in norm if n.get("enabled", True))
        rows_parts = []
        if not norm:
            rows_parts.append('<div class="no-models">(暂无模型数据，在下方添加)</div>')
        for i, n in enumerate(norm):
            checked = "checked" if n.get("enabled", True) else ""
            dp = f' data-path="targets[{target_index}].models[{i}].enabled"' if target_index >= 0 else ""
            search_key = _html_escape(f'{n["id"]} {n["display"]}'.lower())
            rows_parts.append(
                f'<div class="mrow" data-model="{_html_escape(n["id"])}" data-search="{search_key}">'
                f'  <div class="mrow-info">'
                f'    <div class="mrow-id">{_html_escape(n["id"])}</div>'
                f'    <div class="mrow-name">{_html_escape(n["display"])}</div>'
                f'  </div>'
                f'  <label class="switch" title="展示此模型">'
                f'    <input type="checkbox" class="model-show"{dp} data-model="{_html_escape(n["id"])}" {checked}>'
                f'    <span class="switch-slider"></span>'
                f'  </label>'
                f'</div>'
            )
        return (
            f'<div class="model-editor-sticky">'
            f'<div class="mrow-all-hint" id="model-editor-count">显示 {len(norm)} / {len(norm)} · 已开启 {enabled_count} 个</div>'
            f'</div>'
            f'<div class="model-editor-list">{"".join(rows_parts)}</div>'
            f'<div class="model-msg" data-label="{esc_label}"></div>'
        )

    visible = [n for n in norm if n.get("enabled", True)]
    if not visible:
        return '<div class="no-models">(暂无模型数据)</div>'

    has_stats = model_stats is not None
    has_alias_col = any("aliases" in n for n in visible)
    has_proto_col = any(n.get("protocols") for n in visible)
    rows = []
    for i, n in enumerate(visible, 1):
        mid = n["id"]
        row = (
            f'<tr data-model="{_html_escape(mid)}">'
            f'<td class="num">{i}</td>'
            f'<td class="mid"><code>{_html_escape(mid)}</code></td>'
            f'<td class="name">{_html_escape(n["display"])}</td>'
        )
        if has_proto_col:
            proto_txt = " + ".join(_html_escape(x) for x in n.get("protocols") or [])
            row += f'<td class="proto">{proto_txt or "—"}</td>'
        if has_alias_col:
            alias_txt = ", ".join(_html_escape(a) for a in n.get("aliases") or [])
            row += f'<td class="alias">{alias_txt or "—"}</td>'
        if has_stats:
            ms = model_stats.get(mid) if mid else None
            if ms:
                total = ms.get("requests", 0)
                ok = ms.get("ok", 0)
                err = ms.get("err", 0)
                tr429 = ms.get("translated429", 0)
                rate = round(ok / total * 100, 1) if total > 0 else 100.0
                row += (
                    f'<td class="mstat">{total}</td>'
                    f'<td class="mstat">{rate}%</td>'
                    f'<td class="mstat err">{err}</td>'
                    f'<td class="mstat warn">{tr429}</td>'
                )
            else:
                row += '<td class="mstat">—</td><td class="mstat">—</td><td class="mstat">—</td><td class="mstat">—</td>'
        row += "</tr>"
        rows.append(row)

    proto_th = "<th>协议</th>" if has_proto_col else ""
    alias_th = "<th>别名</th>" if has_alias_col else ""
    extra_th = (
        f"<th>请求</th><th>成功率</th><th>错误</th><th>{_html_escape(str(col_429))}</th>"
        if has_stats
        else ""
    )
    table_html = (
        f'<table class="model-table">'
        f"<thead><tr><th>#</th><th>模型 ID</th><th>名称</th>{proto_th}{alias_th}{extra_th}</tr></thead>"
        f'<tbody>{"".join(rows)}</tbody>'
        f"</table>"
    )
    if not editable:
        return table_html
    return f'{table_html}<div class="model-msg" data-label="{_html_escape(label or "")}"></div>'


def _build_card_html(
    name,
    note,
    kind_badge,
    status_badge,
    status_badge_class,
    kv_items,
    stats_detail=None,
    models=None,
    model_stats=None,
    description="",
    accent_class="",
    raw_html="",
    label=None,
    port=None,
    meta_badges=None,
    can_prune=False,
    col_429="429",
    models_editable=True,
):
    """Render a compact HTML card (kept for backwards compatibility)."""
    kv = "".join(
        f"<div>{_html_escape(k)}</div><div><code>{_html_escape(v)}</code></div>"
        for k, v in (kv_items or [])
    )
    model_html = (
        _model_details_html(
            models,
            model_stats,
            label if models_editable else None,
            edit_mode=False,
            can_prune=can_prune,
            col_429=col_429,
        )
        if models is not None
        else ""
    )
    return (
        f'<div class="card {_html_escape(accent_class)}" '
        f'data-label="{_html_escape(label or "")}" data-port="{_html_escape(port or "")}">'
        f'<div class="card-toggle">{_html_escape(name)} '
        f'<span class="badge">{_html_escape(kind_badge)}</span> '
        f'<span class="badge">{_html_escape(status_badge)}</span></div>'
        f'<div class="card-detail"><div class="kv">{kv}</div>'
        f'{f"<div class=card-desc>{_html_escape(description)}</div>" if description else ""}'
        f'{model_html}{raw_html}</div></div>'
    )


@dashboard_router.get("/dashboard", response_class=HTMLResponse)
async def dashboard():
    """Serve Dashboard v2 HTML5 shell (static ES modules handle rendering)."""
    ver = _static_version()
    html = f"""<!DOCTYPE html>
<html lang="zh-CN" data-theme="dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>LLM Gateway Console</title>
<script>
(function () {{
  try {{
    var t = localStorage.getItem('ccp_theme');
    if (t === 'light' || t === 'dark') {{
      document.documentElement.setAttribute('data-theme', t);
    }}
  }} catch (e) {{}}
}})();
</script>
<link rel="stylesheet" href="/dashboard/static/app.css?v={ver}">
</head>
<body>
<div id="app" class="app-boot">
  <div class="boot-shell" role="status" aria-live="polite">
    <span class="boot-dot"></span>
    <span>Loading Gateway Console…</span>
  </div>
</div>
<noscript>
  <div style="padding:24px;font-family:system-ui,sans-serif;color:#f4f4f5;background:#09090b;">
    Dashboard v2 需要启用 JavaScript。
  </div>
</noscript>
<script type="module" src="/dashboard/static/app.js"></script>
</body>
</html>
"""
    return HTMLResponse(content=html, headers={"Cache-Control": "no-cache"})
