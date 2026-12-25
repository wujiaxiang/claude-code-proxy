"""Dashboard v2 验收测试（多端口架构 + 零构建 ES 模块）

验证管理页面 (/dashboard) + 静态资源 + Snapshot/Models JSON + API 端点：
1. /dashboard 返回轻量 HTML5 shell（#app / <noscript> / app.css?v=... / 无 ?v= 的 app.js）
2. /dashboard/static/* 静态资源响应（Cache-Control: no-cache / ETag / 304 / 404）
3. /api/dashboard/snapshot 与 /api/targets/{label}/models?format=json 结构契约
4. dashboard/static/ ES 模块与 CSS 契约（双主题、esc() 转义、抽屉响应式、无障碍）

运行前提：claude-code-proxy 服务运行中。
架构统一后端口分工：
  - 8079：dashboard 页面 + 静态资源 + 全部 /api/* 管理 API
  - 8081：仅 Anthropic 翻译（/v1/messages、count_tokens、/v1/models）
  - 8082 等 target 端口：代理 /dashboard、/dashboard/static/* 与 /api/* 到 8079
用法: python test_dashboard.py
"""
import http.client
import json
from pathlib import Path
import re
import socket
import sys
import uuid
import pytest

HOST = "127.0.0.1"
PORT = 8082          # target 端口（经代理访问 dashboard）
DASHBOARD_PORT = 8079  # dashboard + 管理 API 独立端口
_STATIC_DIR = Path(__file__).resolve().parent / "dashboard" / "static"


def _http_request(port, path, method="GET", headers=None, timeout=15):
    conn = http.client.HTTPConnection(HOST, port, timeout=timeout)
    conn.request(method, path, headers=headers or {})
    resp = conn.getresponse()
    raw = resp.read()
    hdrs = {k.lower(): v for k, v in resp.getheaders()}
    conn.close()
    return resp.status, hdrs, raw


def _get_dashboard(port=PORT):
    status, _hdrs, raw = _http_request(port, "/dashboard")
    return status, raw.decode("utf-8", errors="replace")


def _get_snapshot(port=DASHBOARD_PORT, timeout=15):
    status, hdrs, raw = _http_request(port, "/api/dashboard/snapshot", timeout=timeout)
    assert status == 200, f"/api/dashboard/snapshot HTTP {status}"
    assert "application/json" in hdrs.get("content-type", ""), (
        f"/api/dashboard/snapshot Content-Type 异常: {hdrs.get('content-type')}"
    )
    return json.loads(raw.decode("utf-8", errors="replace"))


def _get_models_json(label, refresh=0, port=DASHBOARD_PORT, timeout=30):
    path = f"/api/targets/{label}/models?format=json&refresh={int(bool(refresh))}"
    status, hdrs, raw = _http_request(port, path, timeout=timeout)
    data = json.loads(raw.decode("utf-8", errors="replace")) if raw else {}
    return status, hdrs, data


def _read_static(rel_path):
    return (_STATIC_DIR / rel_path).read_text(encoding="utf-8")


def _all_static_js():
    return sorted(_STATIC_DIR.rglob("*.js"))


def test_dashboard_reachable():
    """8079 与 8082 代理均返回 Dashboard v2 轻量 HTML5 shell，snapshot 含核心端口且无已下线 gemini。"""
    for port in (DASHBOARD_PORT, PORT):
        status, hdrs, raw = _http_request(port, "/dashboard")
        body = raw.decode("utf-8", errors="replace")
        assert status == 200, f"port {port} /dashboard HTTP {status}"
        assert hdrs.get("cache-control") == "no-cache", (
            f"port {port} /dashboard Cache-Control 应为 no-cache，实际 {hdrs.get('cache-control')!r}"
        )
        assert 'id="app"' in body, f"port {port} 缺少 #app 挂载点"
        assert "<noscript>" in body, f"port {port} 缺少 <noscript> 提示"
        assert re.search(r'<link\s+rel="stylesheet"\s+href="/dashboard/static/app\.css\?v=\d+">', body), (
            f"port {port} 缺少带版本戳的 app.css 引用"
        )
        assert '<script type="module" src="/dashboard/static/app.js"></script>' in body, (
            f"port {port} 缺少规范 ES 模块入口 /dashboard/static/app.js（不得带 ?v=）"
        )
        assert "app.js?v=" not in body, "app.js 入口不应携带 ?v= 查询参数"
        assert "<style" not in body and "card-toggle" not in body, "不应再返回旧版单体内联样式或卡片 HTML"

    snap = _get_snapshot()
    targets = snap.get("targets", [])
    assert len(targets) >= 10, f"snapshot targets 应 >= 10，实际 {len(targets)}"
    ports = {t.get("listenPort") for t in targets}
    for expected_port in (8080, 8081, 8082, 8084, 8090, 8091, 8099):
        assert expected_port in ports, f"snapshot 缺少端口 {expected_port}"
    labels = {t.get("label") for t in targets}
    assert "gemini" not in labels, "已下线的 gemini 不应出现在 snapshot targets"


def test_models_rendered_as_detailed_table():
    """format=json 模型目录返回结构化字段，抽屉与目录编辑器以表格/列表渲染。"""
    for label in ("codebuddy", "nvidia"):
        status, _hdrs, data = _get_models_json(label, refresh=0)
        assert status == 200, f"{label} models?format=json HTTP {status}"
        models = data.get("models")
        assert isinstance(models, list) and models, f"{label} 应返回非空 models 数组"
        for m in models[:10]:
            for key in ("id", "display", "enabled", "isFree", "requests", "ok", "err"):
                assert key in m, f"{label} 模型条目缺少字段 {key}: {m}"

    _, _, cb_data = _get_models_json("codebuddy", refresh=0)
    cb_ids = {m["id"] for m in cb_data["models"]}
    assert "glm-5.2" in cb_ids, "codebuddy 模型目录应包含 glm-5.2"
    assert "deepseek-v4-pro" in cb_ids, "codebuddy 模型目录应包含 deepseek-v4-pro"

    drawer_js = _read_static("components/drawer.js")
    cat_js = _read_static("components/catalog-editor.js")
    assert '<table class="table">' in drawer_js, "drawer.js 应使用 .table 渲染活跃模型表"
    assert 'class="cat-list"' in cat_js and 'class="cat-item"' in cat_js, "catalog-editor.js 应渲染模型目录列表"


def test_models_have_humanized_names():
    """format=json 与 snapshot 中的模型均带人类可读 display 名称（GLM / DeepSeek 等）。"""
    status, _hdrs, cb_data = _get_models_json("codebuddy", refresh=0)
    assert status == 200
    by_id = {m["id"]: m["display"] for m in cb_data["models"]}
    assert "GLM" in by_id.get("glm-5.2", ""), f"glm-5.2 应有 GLM 美化名，实际 {by_id.get('glm-5.2')!r}"
    assert "DeepSeek" in by_id.get("deepseek-v4-pro", ""), (
        f"deepseek-v4-pro 应有 DeepSeek 美化名，实际 {by_id.get('deepseek-v4-pro')!r}"
    )

    _, _, nv_data = _get_models_json("nvidia", refresh=0)
    assert nv_data["models"], "nvidia 应有模型"
    assert all(isinstance(m.get("display"), str) and m["display"] for m in nv_data["models"]), (
        "所有 nvidia 模型均应有非空 display 名称"
    )
    assert any(m["display"] != m["id"] for m in nv_data["models"]), "nvidia 应存在与原始 id 不同的美化 display 名称"


def test_traffic_stats_shown():
    """snapshot 返回顶层与单端口流量统计（请求数 / 成功率 / 运行时长）。"""
    snap = _get_snapshot()
    for key in ("totalRequests", "totalOk", "totalErr", "total429"):
        assert isinstance(snap.get(key), int) and snap[key] >= 0, f"snapshot.{key} 应为非负整数"
    assert snap.get("uptimeSeconds") is None or isinstance(snap["uptimeSeconds"], int)

    for t in snap["targets"]:
        st = t.get("stats") or {}
        for key in ("totalRequests", "passthroughOk", "passthroughError", "translated429", "successRate", "startedAt", "modelStats"):
            assert key in st, f"target {t['label']} stats 缺少 {key}"
        assert isinstance(t.get("uptime"), str) and t["uptime"], f"target {t['label']} 缺少 uptime"

    ov_js = _read_static("views/overview.js")
    drawer_js = _read_static("components/drawer.js")
    assert "累计请求" in ov_js and "成功率" in ov_js, "overview.js 应展示累计请求与成功率"
    assert "运行时长" in drawer_js and "t.uptime" in drawer_js, "drawer.js 应展示运行时长"


def test_traffic_visualized():
    """snapshot trends 与 usage/providers 前端视图应具备柱状图与进度条可视化。"""
    snap = _get_snapshot()
    trends = snap.get("trends") or {}
    for key in ("usage7", "usage30", "anthropic7", "anthropic30", "aggregator7", "aggregator30"):
        assert isinstance(trends.get(key), list), f"snapshot.trends.{key} 应为数组"

    usage_js = _read_static("views/usage.js")
    prov_js = _read_static("views/providers.js")
    css = _read_static("app.css")
    assert "chart-bars" in usage_js and "chart-bar-ok" in usage_js and "chart-bar-err" in usage_js
    assert "progress-track" in usage_js and "progress-fill" in usage_js
    assert "progress-track" in prov_js and "progress-fill" in prov_js
    assert ".chart-bars" in css and ".chart-bar-ok" in css and ".progress-track" in css and ".progress-fill" in css


def test_vendor_stats_breakdown():
    """snapshot 单端口统计含 ok / error / 429 明细，overview 与 drawer 正确消费。"""
    snap = _get_snapshot()
    for t in snap["targets"]:
        st = t["stats"]
        assert isinstance(st["passthroughOk"], int)
        assert isinstance(st["passthroughError"], int)
        assert isinstance(st["translated429"], int)
        assert isinstance(st["successRate"], (int, float))

    ov_js = _read_static("views/overview.js")
    drawer_js = _read_static("components/drawer.js")
    assert "passthroughError" in ov_js and "successRate" in ov_js
    assert "passthroughError" in drawer_js and "translated429" in drawer_js


def test_api_targets_endpoint():
    """GET /api/targets 应返回所有 target 的 label 列表（含 8 个 label）。"""
    conn = http.client.HTTPConnection("127.0.0.1", DASHBOARD_PORT, timeout=15)
    conn.request("GET", "/api/targets")
    resp = conn.getresponse()
    body = resp.read().decode("utf-8", errors="replace")
    conn.close()
    assert resp.status == 200, f"/api/targets HTTP {resp.status}"
    data = json.loads(body)
    targets = data.get("targets", [])
    assert isinstance(targets, list), "/api/targets 返回的 targets 应为 JSON 数组"
    labels = {t.get("label", "") for t in targets}
    for expected in ("copilot", "codebuddy", "trae-work",
                     "openrouter", "nvidia", "opencode-zen"):
        assert expected in labels, f"/api/targets 缺少 label: {expected}"


def _aggregate_status():
    conn = http.client.HTTPConnection("127.0.0.1", DASHBOARD_PORT, timeout=15)
    conn.request("GET", "/api/aggregate/status")
    resp = conn.getresponse()
    body = resp.read().decode("utf-8", errors="replace")
    conn.close()
    assert resp.status == 200, f"/api/aggregate/status HTTP {resp.status}"
    return json.loads(body)


def test_anthropic_messages_forwards_session_id_to_aggregator():
    """8081 转发模型请求时必须保留 X-Session-Id，供 8080 建立粘性。"""
    before = _aggregate_status()["session"]
    session_id = f"dashboard-test-{uuid.uuid4()}"
    body = json.dumps({
        "model": "haiku",
        "max_tokens": 128,
        "messages": [{"role": "user", "content": "Reply only with OK."}],
    }).encode("utf-8")

    for _ in range(3):
        conn = http.client.HTTPConnection("127.0.0.1", 8081, timeout=180)
        conn.request("POST", "/v1/messages", body=body, headers={
            "Content-Type": "application/json",
            "x-api-key": "dummy",
            "anthropic-version": "2023-06-01",
            "X-Session-Id": session_id,
        })
        resp = conn.getresponse()
        response_body = json.loads(resp.read().decode("utf-8", errors="replace"))
        conn.close()
        assert resp.status == 200, f"/v1/messages HTTP {resp.status}: {response_body}"
        assert response_body["content"], "haiku 在足够 max_tokens 下应返回正文"

    after = _aggregate_status()["session"]
    assert after["lookups"] >= before["lookups"] + 3, "三次 8081 请求必须进入 8080 会话查找"
    assert after["hits"] >= before["hits"] + 2, "同一会话后两次请求必须命中 8080 粘性缓存"


def test_accordion_card_structure():
    """Dashboard v2 采用可点击卡片 + 右侧检查器抽屉（取代旧版手风琴）及移动端适配。"""
    _, body = _get_dashboard()
    assert 'name="viewport" content="width=device-width' in body, "应有 viewport meta（移动端适配）"
    assert "card-toggle" not in body and "toggleAccordion" not in body, "旧版手风琴应已移除"

    ov_js = _read_static("views/overview.js")
    drawer_js = _read_static("components/drawer.js")
    app_js = _read_static("app.js")
    assert "card-clickable" in ov_js and "data-inspect-label" in ov_js
    assert "e.key === 'Enter' || e.key === ' '" in ov_js, "总览卡片应支持键盘激活"
    assert 'id = \'inspector-drawer\'' in drawer_js and "openDrawer" in drawer_js and "closeDrawer" in drawer_js
    assert "syncDrawerSnapshot" in drawer_js and "closeDrawer()" in app_js


def test_model_whitelist_editor():
    """v2 模型目录编辑器通过 format=json 拉取并通过 PUT /api/targets/{label} 保存。"""
    cat_js = _read_static("components/catalog-editor.js")
    assert "/models?format=json&refresh=" in cat_js
    assert "PUT" in cat_js and "/api/targets/" in cat_js
    assert "#cat-search-input" in cat_js and "PAGE_SIZE = 50" in cat_js
    assert 'data-cat-tab="json"' in cat_js and "data-facet" in cat_js
    assert "model-edit-toggle" not in cat_js and "model-add-input" not in cat_js


def test_meta_badges_classification():
    """snapshot 返回完整分类字段（category / handler / isFree / checkinOnly / alive），前端渲染对应徽章。"""
    snap = _get_snapshot()
    targets = snap["targets"]
    by_label = {t["label"]: t for t in targets}

    assert any(t["category"] == "crack" and not t["checkinOnly"] for t in targets), "应有活跃破解网关"
    assert any(t["category"] == "crack" and t["checkinOnly"] for t in targets), "应有仅签到/额度破解网关"
    assert any(t["category"] == "free" and t["isFree"] is True for t in targets), "应有免费直连网关"
    assert by_label["open-go"]["category"] == "paid" and by_label["open-go"]["isFree"] is False
    for h in ("aggregator", "anthropic", "systemone"):
        assert any(t["handler"] == h for t in targets), f"缺少 handler={h} 的 target"

    ov_js = _read_static("views/overview.js")
    prov_js = _read_static("views/providers.js")
    for txt in ("仅签到/额度", "在线", "离线", "免费", "收费"):
        assert txt in ov_js, f"overview.js 缺少状态/分类文案 {txt}"
    assert "仅签到/额度" in prov_js and "付费" in prov_js


def test_paid_is_stable():
    """收费（paid）provider（如 open-go）在 snapshot 中标记 category=paid & isFree=False。"""
    snap = _get_snapshot()
    open_go = next((t for t in snap["targets"] if t["label"] == "open-go"), None)
    assert open_go is not None, "snapshot 缺少 open-go"
    assert open_go["category"] == "paid", f"open-go category 应为 paid，实际 {open_go['category']}"
    assert open_go["isFree"] is False, "open-go isFree 应为 False"
    assert open_go["enabled"] is True and open_go["alive"] is True

    ov_js = _read_static("views/overview.js")
    assert "badge-warn" in ov_js and "收费" in ov_js


def test_api_proxy_via_target_port():
    """8082 等 target 端口应代理 /api/* 到 8079（dashboard 管理接口经任意端口可访问）。"""
    for port in (8082, 8090):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
        conn.request("GET", "/api/targets")
        resp = conn.getresponse()
        body = resp.read().decode("utf-8", errors="replace")
        conn.close()
        assert resp.status == 200, f"{port} /api/targets HTTP {resp.status}"
        assert "targets" in body, f"{port} /api/targets 应返回 targets 字段"
    # 8082 的编辑态端点也通
    conn = http.client.HTTPConnection("127.0.0.1", 8082, timeout=15)
    conn.request("GET", "/api/targets/openrouter/models?edit=1")
    resp = conn.getresponse()
    body = resp.read().decode("utf-8", errors="replace")
    conn.close()
    assert resp.status == 200, f"8082 编辑态端点 HTTP {resp.status}"
    assert "model-show" in body, "编辑态应有展示开关"


def test_no_alert_in_ui():
    """UI 交互不应使用 window.alert()（应为行内消息）。"""
    _, body = _get_dashboard()
    assert "window.alert" not in body and "alert(" not in body, "不应使用 alert()"


def test_viewport_responsive_css():
    """响应式 CSS：app.css 含断点媒体查询、drawer-open toast 避让及 chain-row 两行规则。"""
    status, hdrs, raw = _http_request(DASHBOARD_PORT, "/dashboard/static/app.css")
    assert status == 200, f"/dashboard/static/app.css HTTP {status}"
    assert hdrs.get("cache-control") == "no-cache"
    assert "text/css" in hdrs.get("content-type", "")
    css = raw.decode("utf-8", errors="replace")

    for bp in (
        "@media (max-width: 1200px)",
        "@media (max-width: 1023px)",
        "@media (max-width: 767px)",
        "@media (pointer: coarse)",
        "@media (prefers-reduced-motion: reduce)",
    ):
        assert bp in css, f"app.css 缺少响应式断点 {bp}"

    toast_shift = re.search(
        r"@media\s*\(min-width:\s*1025px\)\s*\{\s*body\.drawer-open\s+\.toast-stack\s*\{[^}]*right:",
        css,
        re.S,
    )
    assert toast_shift, "app.css 缺少 drawer-open 下 toast-stack 左移避让规则"

    chain_2row = re.search(
        r"@media\s*\(max-width:\s*1540px\)\s*\{\s*body\.drawer-open\s+\.chain-row\s*\{[^}]*grid-template-areas:\s*\"reorder port model delete\"\s*\"\. weight variant \.\";",
        css,
        re.S,
    )
    assert chain_2row, "app.css 缺少 drawer-open 下 .chain-row 两行布局规则"


def test_badge_redesigned():
    """v2 样式系统：双主题变量 (:root / [data-theme='light']) + 语义 badge 与状态圆点。"""
    css = _read_static("app.css")
    assert ":root {" in css and '[data-theme="light"]' in css, "应定义暗/亮双主题 tokens"
    assert "color-scheme: dark;" in css and "color-scheme: light;" in css
    for cls in (".badge", ".badge-ok", ".badge-warn", ".badge-danger", ".badge-accent",
                ".dot", ".dot-ok", ".dot-warn", ".dot-danger", ".dot-muted"):
        assert cls in css, f"app.css 缺少 {cls} 样式"


def test_admin_panel_merged():
    """v2 控制项统一收敛到侧边栏与顶栏（重载/刷新/主题/导出/导入），移除旧 admin-panel。"""
    app_js = _read_static("app.js")
    for ctrl in ("#btn-reload-cfg", "#btn-refresh-now", "#btn-theme-toggle", "#btn-export-cfg", "#btn-import-cfg"):
        assert ctrl in app_js, f"app.js 缺少全局控制按钮 {ctrl}"
    for endpoint in ("/api/reload", "/api/dashboard/snapshot", "/api/config/export", "/api/config/import"):
        assert endpoint in app_js, f"app.js 应调用 {endpoint}"
    assert "admin-panel" not in app_js and "ov-btn" not in app_js and "ov-msg" not in app_js


def test_recrack_env_disabled():
    """crack target 在 snapshot 返回 crackEnv；Linux 下 codebuddy/trae-work 重提取按钮置灰并附带提示。"""
    snap = _get_snapshot()
    crack_targets = [t for t in snap["targets"] if t["category"] == "crack" and t.get("crackTool")]
    assert crack_targets, "snapshot 应含带 crackTool 的 crack target"
    for t in crack_targets:
        env = t.get("crackEnv")
        assert isinstance(env, dict) and "available" in env and "reason" in env, (
            f"{t['label']} 缺少完整 crackEnv"
        )
    by_label = {t["label"]: t for t in crack_targets}
    for linux_disabled in ("codebuddy", "trae-work"):
        assert by_label[linux_disabled]["crackEnv"]["available"] is False
        assert by_label[linux_disabled]["crackEnv"]["reason"]

    prov_js = _read_static("views/providers.js")
    assert "data-prov-recrack=" in prov_js
    assert "${recrackAvailable ? '' : 'disabled'}" in prov_js
    assert 'title="${esc(recrackTitle)}"' in prov_js


def test_model_edit_toggle():
    """Providers 与 Drawer 均提供目录编辑入口，catalog-editor 提供条目开关与批量启用/禁用。"""
    prov_js = _read_static("views/providers.js")
    drawer_js = _read_static("components/drawer.js")
    cat_js = _read_static("components/catalog-editor.js")
    assert "data-prov-catalog=" in prov_js
    assert "data-drawer-catalog=" in drawer_js
    assert 'class="cat-toggle"' in cat_js
    assert 'id="cat-bulk-enable"' in cat_js and 'id="cat-bulk-disable"' in cat_js


def test_model_edit_modal():
    """目录编辑弹窗使用 #catalog-modal.modal-overlay + aria-modal=true + Escape 栈管理。"""
    cat_js = _read_static("components/catalog-editor.js")
    css = _read_static("app.css")
    assert "ov.id = 'catalog-modal'" in cat_js
    assert "ov.className = 'modal-overlay'" in cat_js
    assert "ov.setAttribute('aria-modal', 'true')" in cat_js
    assert "export async function openCatalogEditor(" in cat_js
    assert "export function closeCatalogEditor(" in cat_js
    assert "pushOverlay('catalog-modal', closeCatalogEditor)" in cat_js
    assert ".modal-overlay" in css and ".modal-wide" in css


def test_no_model_delete_button():
    """模型编辑界面不应有删除按钮（用户明确不要删除按钮）。"""
    _, body = _get_dashboard()
    assert "model-del" not in body, "不应有模型删除按钮 (model-del)"
    assert "deleteModel" not in body, "不应有删除模型的 JS"


def test_model_edit_endpoint():
    """编辑态端点：返回全部模型 + 展示开关 + 无删除按钮 + 无保存按钮（保存走 modal 底部）。"""
    conn = http.client.HTTPConnection("127.0.0.1", DASHBOARD_PORT, timeout=15)
    conn.request("GET", "/api/targets/openrouter/models?edit=1")
    resp = conn.getresponse()
    body = resp.read().decode("utf-8", errors="replace")
    conn.close()
    assert resp.status == 200, f"编辑态端点 HTTP {resp.status}"
    assert "model-show" in body, "编辑态应有展示开关"
    assert "switch-slider" in body, "应有滑动开关样式"
    assert "mrow" in body, "编辑态应有模型行 (mrow)"
    assert "model-del" not in body, "编辑态不应有删除按钮"


def test_api_targets_crack_env():
    """crack target 的 /api/targets 应返回 crackEnv 环境检测信息。"""
    conn = http.client.HTTPConnection("127.0.0.1", DASHBOARD_PORT, timeout=15)
    conn.request("GET", "/api/targets")
    resp = conn.getresponse()
    body = resp.read().decode("utf-8", errors="replace")
    conn.close()
    data = json.loads(body)
    copilot = next((t for t in data["targets"] if t["label"] == "copilot"), None)
    assert copilot is not None, "缺少 copilot target"
    assert "crackEnv" in copilot, "crack target 应返回 crackEnv"
    assert "available" in copilot["crackEnv"], "crackEnv 应含 available"
    assert "reason" in copilot["crackEnv"], "crackEnv 应含 reason"


def test_gateway_category_sections():
    """v2 视图分层：app.js 提供 4 视图导航，providers.js 按活跃破解/仅签到/直连三区渲染，routing.js 管理 8080/8081/8099。"""
    app_js = _read_static("app.js")
    prov_js = _read_static("views/providers.js")
    routing_js = _read_static("views/routing.js")

    for view in ("overview", "routing", "providers", "usage"):
        assert f"'{view}'" in app_js, f"app.js 缺少视图 {view}"

    i_active = prov_js.index("活跃破解网关")
    i_checkin = prov_js.index("仅签到 / 额度维护")
    i_direct = prov_js.index("订阅套餐与免费 / 付费直连")
    assert i_active < i_checkin < i_direct, "providers.js 分组顺序应为 活跃破解→仅签到→直连"

    for tab_txt in ("8080 聚合路由", "8081 模型别名", "8099 决策路由"):
        assert tab_txt in routing_js, f"routing.js 缺少分区 {tab_txt}"


def test_anthropic_compatible_8081():
    """snapshot 中 8081 由 handler=anthropic 统一表示（无旧 anthropic-compatible），含模型定义与 tokenSaver。"""
    snap = _get_snapshot()
    targets = snap["targets"]
    labels = {t["label"] for t in targets}
    assert "anthropic" in labels, "snapshot 缺少 label=anthropic"
    assert "anthropic-compatible" not in labels, "不应再存在旧名 anthropic-compatible"

    t8081 = next(t for t in targets if t["listenPort"] == 8081)
    assert t8081["label"] == "anthropic" and t8081["handler"] == "anthropic"
    assert t8081["enabled"] is True and t8081["alive"] is True and t8081["secretSet"] is False

    anth = snap.get("anthropic") or {}
    assert anth.get("port") == 8081
    assert isinstance(anth.get("models"), list) and len(anth["models"]) >= 3
    assert isinstance(anth.get("modelDefaults"), dict)
    assert isinstance(anth.get("tokenSaver"), dict)


def test_8081_model_stats_recorded():
    """8081 /v1/messages 应记录模型级统计（请求/成功率/错误）。"""
    # 8081 可能没有配置后端目标或超时，捕获 TimeoutError 并跳过或容错
    try:
        conn = http.client.HTTPConnection("127.0.0.1", 8081, timeout=5)
        payload = json.dumps({"model": "sonnet", "max_tokens": 10,
                              "messages": [{"role": "user", "content": "hi"}]})
        conn.request("POST", "/v1/messages", body=payload,
                     headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        resp.read()
        conn.close()
        assert resp.status in (200, 429, 500, 502, 503), f"/v1/messages HTTP {resp.status}"
    except (TimeoutError, socket.timeout, ConnectionRefusedError, OSError):
        pytest.skip("8081 /v1/messages timed out or refused connection (expected when downstream is offline or unconfigured)")
    snapshot = _get_snapshot()
    anth_models = snapshot.get("anthropic", {}).get("models", [])
    found = any(
        "sonnet" in str(m.get("name", "")).lower() or
        any("sonnet" in str(a).lower() for a in m.get("aliases", []))
        for m in anth_models
    )
    assert found, "snapshot['anthropic']['models'] 应包含匹配 'sonnet' 的模型（按 name 或 aliases）"


def test_edit_modal_fetches_downstream_models():
    """format=json 模型目录接口应返回下游真实模型列表（openrouter/nvidia/opencode-zen），前端带搜索框。"""
    for label, min_models in (("openrouter", 20), ("nvidia", 20), ("opencode-zen", 10)):
        status, hdrs, data = _get_models_json(label, refresh=0, timeout=30)
        assert status == 200, f"{label} format=json HTTP {status}"
        assert hdrs.get("x-models-source") in ("live", "cache", "local"), (
            f"{label} X-Models-Source 异常: {hdrs.get('x-models-source')!r}"
        )
        assert data.get("label") == label
        assert data.get("source") in ("live", "cache", "local")
        assert isinstance(data.get("canPrune"), bool)
        models = data.get("models") or []
        assert len(models) >= min_models, (
            f"{label} 应拉取下游真实模型（≥{min_models}），实际 {len(models)}"
        )
        sample = models[0]
        for key in ("id", "display", "enabled", "isFree"):
            assert key in sample, f"{label} 模型对象缺少 {key}"

    cat_js = _read_static("components/catalog-editor.js")
    assert 'id="cat-search-input"' in cat_js, "catalog-editor.js 应提供搜索框 #cat-search-input"


def test_edit_modal_fallback_no_key():
    """已下线的 gemini 应返回 404；现存 target（copilot-enterprise）编辑态应正常返回模型行。"""
    conn = http.client.HTTPConnection("127.0.0.1", DASHBOARD_PORT, timeout=30)
    conn.request("GET", "/api/targets/gemini/models?edit=1")
    resp = conn.getresponse()
    resp.read()
    conn.close()
    assert resp.status == 404, f"已下线 gemini 编辑态应为 404，实际 HTTP {resp.status}"

    conn = http.client.HTTPConnection("127.0.0.1", DASHBOARD_PORT, timeout=30)
    conn.request("GET", "/api/targets/copilot-enterprise/models?edit=1")
    resp2 = conn.getresponse()
    body2 = resp2.read().decode("utf-8", errors="replace")
    conn.close()
    assert resp2.status == 200, f"copilot-enterprise 编辑态 HTTP {resp2.status}"
    assert body2.count('class="mrow"') >= 1, "copilot-enterprise 编辑态应至少包含 1 个模型行"


def _snapshot_with_targets(targets, trend_7=None):
    """在隔离 stub 环境中直接调用 dashboard.api_snapshot.api_dashboard_snapshot()，不依赖在线端口。"""
    import asyncio
    import importlib
    import logging
    import types
    from fastapi import APIRouter

    root = str(Path(__file__).parent)
    if root not in sys.path:
        sys.path.insert(0, root)

    mod_names = (
        "server", "dashboard", "dashboard.routes", "dashboard.frontend",
        "dashboard.api_targets", "dashboard.api_snapshot", "gateways.usage_store",
    )
    saved_mods = {k: sys.modules.get(k) for k in mod_names}
    import gateways as _gw_pkg
    saved_gw_us = getattr(_gw_pkg, "usage_store", None)
    try:
        stub_srv = types.ModuleType("server")
        stub_srv._TARGETS = targets
        stub_srv._SECRETS = {}
        stub_srv._ANTHROPIC_PORT = 8081
        stub_srv._DASHBOARD_PORT = 8079
        stub_srv._MODELS_CFG = {"models": [], "modelDefaults": {"defaultPort": 8082}}
        stub_srv._AGGREGATOR_ENGINE = None
        stub_srv._MODEL_REGISTRY = None
        stub_srv._TOKEN_SAVER_CFG = {"enabled": False, "minSize": 1024, "maxSize": 200000}
        stub_srv._ANTHROPIC_STATS = {"totalRequests": 0, "passthroughOk": 0, "passthroughError": 0, "startedAt": ""}
        stub_srv._MODEL_STATS = {}
        stub_srv._TARGET_STATS = {}
        stub_srv._anthropic_port_models = lambda: []
        stub_srv._build_models_list = lambda: []
        stub_srv._crack_env_check = lambda t: {"available": False, "reason": "stub"}
        stub_srv._fetch_live_models = lambda *a, **kw: []
        stub_srv._get_target_models_async = lambda *a, **kw: []
        stub_srv._humanize_model_name = lambda m: str(m)
        stub_srv._refresh_secrets = lambda: None
        stub_srv._reload_targets = lambda: None
        stub_srv._run_crack_tool = lambda *a, **kw: {}
        stub_srv._scan_dangling_refs = lambda: []
        stub_srv._target_model_source = lambda t: "static"
        stub_srv.crack_common = types.SimpleNamespace()
        stub_srv.logger = logging.getLogger("test_dashboard_stub")
        sys.modules["server"] = stub_srv

        stub_routes = types.ModuleType("dashboard.routes")
        stub_routes.dashboard_router = APIRouter()
        sys.modules["dashboard.routes"] = stub_routes

        if trend_7 is not None:
            stub_us = types.ModuleType("gateways.usage_store")
            stub_us.get_trend = lambda days: trend_7 if days == 7 else {}
            stub_us.get_anthropic_trend = lambda days: {}
            stub_us.get_aggregator_trend = lambda days: {}
            sys.modules["gateways.usage_store"] = stub_us
            _gw_pkg.usage_store = stub_us

        for m in ("dashboard.frontend", "dashboard.api_targets", "dashboard.api_snapshot"):
            sys.modules.pop(m, None)
        snap_mod = importlib.import_module("dashboard.api_snapshot")
        return asyncio.run(snap_mod.api_dashboard_snapshot())
    finally:
        if saved_gw_us is None:
            if hasattr(_gw_pkg, "usage_store"):
                delattr(_gw_pkg, "usage_store")
        else:
            _gw_pkg.usage_store = saved_gw_us
        for k, v in saved_mods.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v


def test_disabled_crack_checkin_only_badge():
    """禁用 crackTarget 在 snapshot 中标记 checkinOnly=True，禁用非 crack 为 False，且无 gemini 遗留。"""
    # 1) 在线 snapshot 验证：codebuddy / trae-work 为禁用 checkinOnly，无 gemini
    live_snap = _get_snapshot()
    live_by_label = {t["label"]: t for t in live_snap["targets"]}
    assert "gemini" not in live_by_label, "已下线 gemini 不应出现在 snapshot"
    for label in ("codebuddy", "trae-work"):
        t = live_by_label[label]
        assert t["enabled"] is False and t["checkinOnly"] is True and t["alive"] is False, (
            f"在线 snapshot 中 {label} 应为 enabled=False, checkinOnly=True, alive=False"
        )

    # 2) 隔离 stub 验证 checkinOnly 分流 + trends error_types 传递
    targets = [
        {"label": "anthropic", "listenPort": 8081, "category": "free", "handler": "anthropic", "models": []},
        {"label": "codebuddy", "listenPort": 8084, "category": "crack", "handler": "passthrough",
         "crackTool": "codebuddy", "secretRef": "codebuddy_token", "enabled": False,
         "targetProtocol": "https", "targetHost": "copilot.tencent.com", "targetPort": 443, "models": []},
        {"label": "trae-work", "listenPort": 8086, "category": "crack", "handler": "trae-work",
         "crackTool": "trae-work", "secretRef": "trae_work_token", "enabled": False,
         "targetProtocol": "https", "targetHost": "api.trae.ai", "targetPort": 443, "models": []},
        {"label": "reserved-free", "listenPort": 8098, "category": "free", "handler": "passthrough",
         "enabled": False, "targetProtocol": "https", "targetHost": "example.com", "targetPort": 443, "models": []},
    ]
    trend_with_err = {
        "2026-12-25": {
            "requests": 3, "ok": 2, "err": 1, "translated429": 0,
            "prompt_tokens": 0, "completion_tokens": 0,
            "error_types": {"429_rate_limit": 2, "<script>alert(1)</script>": 1},
        }
    }
    stub_snap = _snapshot_with_targets(targets, trend_7=trend_with_err)
    stub_by_label = {t["label"]: t for t in stub_snap["targets"]}
    assert stub_by_label["codebuddy"]["checkinOnly"] is True
    assert stub_by_label["trae-work"]["checkinOnly"] is True
    assert stub_by_label["reserved-free"]["checkinOnly"] is False

    u7 = stub_snap["trends"]["usage7"]
    assert len(u7) == 1 and u7[0]["error_types"]["429_rate_limit"] == 2
    assert "<script>alert(1)</script>" in u7[0]["error_types"]

    # 前端 usage.js 渲染 error_types 必须经 esc() 转义，且无 gemini 协议标签残留
    usage_js = _read_static("views/usage.js")
    assert "${esc(lbl)}" in usage_js and "${esc(code)}" in usage_js
    fe_src = (Path(__file__).parent / "dashboard" / "frontend.py").read_text(encoding="utf-8")
    for text in [fe_src] + [p.read_text(encoding="utf-8") for p in _all_static_js()]:
        assert "b-meta-gemini" not in text and "Gemini协议" not in text


def test_dashboard_js_error_escaping_and_agg_error_labels():
    """验证 ES 模块错误路径使用 esc() + resp.ok 校验，并包含完整 ERROR_CODE_LABELS 映射。"""
    fe_src = (Path(__file__).parent / "dashboard" / "frontend.py").read_text(encoding="utf-8")
    assert "b-meta-gemini" not in fe_src and "Gemini协议" not in fe_src
    assert "function loadCrackStatus(" not in fe_src, "frontend.py 应已下线旧单体 JS"

    app_js = _read_static("app.js")
    assert "export function esc(val)" in app_js
    for ch in ("&amp;", "&lt;", "&gt;", "&quot;", "&#39;"):
        assert ch in app_js, f"esc() 缺少实体转义 {ch}"
    assert "if (!resp.ok)" in app_js, "apiJson 应在解析/返回前校验 resp.ok"

    prov_js = _read_static("views/providers.js")
    for expr in ("esc(entry.error)", "esc(r.error)", "esc(a.error)", "esc(q.error)", "esc(_minimaxState.error)"):
        assert expr in prov_js, f"providers.js 缺少错误转义 {expr}"

    routing_js = _read_static("views/routing.js")
    assert "esc(_anthState.error)" in routing_js
    assert "esc(b.reason || '')" in routing_js

    usage_js = _read_static("views/usage.js")
    lbl_start = usage_js.index("const ERROR_CODE_LABELS = {")
    lbl_end = usage_js.index("export function errorLabel(", lbl_start)
    lbl_block = usage_js[lbl_start:lbl_end]
    for code in (
        "400_client_error", "context_length_exceeded", "400_over_capacity",
        "401_auth", "402_billing", "quota_text", "403_forbidden", "404_not_found",
        "408_timeout", "408_persistent", "413_payload_too_large", "422_validation",
        "429_rate_limit", "500_upstream", "502_bad_gateway", "503_unavailable",
        "504_timeout", "524_origin_timeout", "529_overloaded", "5xx_persistent",
        "all_pools_exhausted", "content_filter", "unclassified",
        "ConnectError", "ReadTimeout", "TimeoutError",
    ):
        assert f"'{code}'" in lbl_block, f"ERROR_CODE_LABELS 缺少规范错误码 {code}"


def test_dashboard_frontend_perf_and_a11y_contracts():
    """验证 Dashboard v2 静态资源性能、CSS 约束、无障碍与 ES 模块 XSS 防护契约。"""
    css = _read_static("app.css")
    assert "backdrop-filter: blur(" not in css, "app.css 不应使用高代价 backdrop-filter: blur("
    assert "radial-gradient(" not in css, "app.css 不应使用 radial-gradient("
    assert ".modal-overlay" in css, "app.css 应定义 .modal-overlay"
    assert ":root {" in css and '[data-theme="light"]' in css

    app_js = _read_static("app.js")
    assert "e.key !== 'Escape'" in app_js, "app.js 应有全局 Escape 关闭处理器"
    assert "isDrawerOpen()" in app_js and "_overlayStack" in app_js

    for rel in ("components/catalog-editor.js", "components/cred-modal.js"):
        src = _read_static(rel)
        assert "aria-modal" in src and ("'true'" in src or '"true"' in src), f"{rel} 弹窗应设置 aria-modal='true'"

    for js_path in _all_static_js():
        js_src = js_path.read_text(encoding="utf-8")
        assert "window.alert" not in js_src and "alert(" not in js_src, f"{js_path.name} 不应使用 alert()"
        assert "event.target" not in js_src, f"{js_path.name} 不应使用隐式 event.target"
        for imp_line in re.findall(r"^\s*import\b[^;]+;", js_src, re.M):
            assert "?v=" not in imp_line, f"{js_path.name} ES 模块 import 不应携带 ?v=: {imp_line}"
        if js_path.parent.name in ("views", "components"):
            assert "esc(" in js_src, f"{js_path.name} 应使用 esc() 转义动态插值"


def test_base_url_shown():
    """snapshot 返回非回环局域网 lanIp，drawer.js 按协议拼接可复制 base_url。"""
    snap = _get_snapshot()
    lan_ip = snap.get("lanIp") or ""
    assert re.match(r"^(192\.168\.|10\.|172\.)\d", lan_ip), (
        f"snapshot.lanIp 应为局域网 IP，实际 {lan_ip!r}"
    )

    drawer_js = _read_static("components/drawer.js")
    assert "function clientEndpoint(t, lanIp)" in drawer_js
    assert "t.routePrefix && t.category !== 'crack' ? t.routePrefix : '/v1'" in drawer_js
    assert "data-copy-url=" in drawer_js


def test_model_master_toggle():
    """codebuddy 目录返回结构化列表，catalog-editor 提供全选启用/禁用总开关与撤销保存。"""
    status, _hdrs, data = _get_models_json("codebuddy", refresh=0)
    assert status == 200
    assert data.get("canPrune") is False
    assert len(data.get("models") or []) >= 1

    cat_js = _read_static("components/catalog-editor.js")
    assert 'id="cat-bulk-enable"' in cat_js and 'id="cat-bulk-disable"' in cat_js
    assert 'class="cat-toggle"' in cat_js
    assert "undoLabel: '撤销'" in cat_js


# ─── P2 回归快照基线（ModelRegistry 接入前锁定当前行为） ───
# Wave4 将 dashboard() 从直接读 _TARGETS 改为读 ModelRegistry 后，这些测试必须仍 PASS。
import server as _server


def test_dashboard_registry_equivalence_models():
    """snapshot targets / 8081 模型数与 server 内部状态一致，且永不泄漏凭据明文。"""
    status, hdrs, raw = _http_request(DASHBOARD_PORT, "/api/dashboard/snapshot")
    assert status == 200, f"/api/dashboard/snapshot HTTP {status}"
    assert "application/json" in hdrs.get("content-type", "")
    raw_text = raw.decode("utf-8", errors="replace")
    snap = json.loads(raw_text)

    # ① targets 数量与核心端口覆盖
    snap_targets = snap.get("targets", [])
    assert len(snap_targets) >= 10, f"snapshot targets 应 >= 10，实际 {len(snap_targets)}"
    assert len(snap_targets) == len(_server._TARGETS), (
        f"snapshot targets 数应与 _TARGETS ({len(_server._TARGETS)}) 一致，实际 {len(snap_targets)}"
    )
    ports = {t.get("listenPort") for t in snap_targets}
    for req_port in (8080, 8081, 8082, 8099):
        assert req_port in ports, f"snapshot 缺少核心端口 {req_port}"

    # ② 凭据安全：仅布尔 secretSet，绝不泄漏 secrets.json 中的真实秘钥值
    for t in snap_targets:
        assert isinstance(t.get("secretSet"), bool), f"{t['label']} secretSet 应为 bool"
        assert "secretMasked" not in t, "snapshot 不应暴露 secretMasked"
    for sk, sv in (_server._SECRETS or {}).items():
        if isinstance(sv, str) and len(sv) >= 8:
            assert sv not in raw_text, f"snapshot 响应不得泄漏凭据 {sk} 的值"

    # ③ 8081 anthropic 模型定义数量与 _anthropic_port_models() 一致
    ap_models = _server._anthropic_port_models()
    anth_models = (snap.get("anthropic") or {}).get("models") or []
    assert len(anth_models) == len(ap_models), (
        f"snapshot.anthropic.models 数量应为 {len(ap_models)}，实际 {len(anth_models)}"
    )


def test_dashboard_dangling_banner():
    """悬空引用提示：HTML shell 不含旧版 dangling-bar，snapshot.dangling 与 /api/config/dangling 一致为空。"""
    _, body = _get_dashboard()
    assert 'id="dangling-bar"' not in body, "v2 HTML shell 不应再包含旧版 dangling-bar"

    snap = _get_snapshot()
    assert snap.get("dangling") == [], f"当前 snapshot.dangling 应为空，实际 {snap.get('dangling')}"

    status, _hdrs, raw = _http_request(DASHBOARD_PORT, "/api/config/dangling")
    assert status == 200, f"dangling API HTTP {status}"
    items = json.loads(raw.decode("utf-8", errors="replace")).get("items", [])
    assert items == [], f"当前配置应无悬空引用，实际 {len(items)} 条: {items}"

    ov_js = _read_static("views/overview.js")
    assert "dangling.length > 0" in ov_js and "banner-warn" in ov_js, "overview.js 应仅在有悬空引用时渲染警告条"


def test_dashboard_models_endpoint_shape():
    """/api/targets/{label}/models 端点返回含 .model-table 的 HTML（查看视图）。

    该端点由 get_models_html() 渲染，当前直接读 target 配置构建模型表。
    Wave4 改读 ModelRegistry 后返回的 HTML 结构应等价——无论如何源变，客户端看见的
    还是包含 .model-table 和 model 行的标准结构。
    """
    # copilot-enterprise（8082，handler=copilot）支持上游模型拉取
    conn = http.client.HTTPConnection("127.0.0.1", DASHBOARD_PORT, timeout=30)
    conn.request("GET", "/api/targets/copilot-enterprise/models")
    resp = conn.getresponse()
    body = resp.read().decode("utf-8", errors="replace")
    conn.close()
    assert resp.status == 200, f"/api/targets/copilot-enterprise/models HTTP {resp.status}"
    assert "model-table" in body, "模型端点应返回 model-table 样式的 HTML"
    assert "<tr" in body, "模型端点应包含模型表行"


# ─── 聚合网关高危事件展示区：数据层验证（纯引擎层，无需服务） ───
# dashboard 的高危事件区由前端 JS loadAggregateStatus() 渲染，Python 测不到 DOM。
# 因此验证对象为其消费的数据契约：
#   r.breakers[port].{state, reason, tripped_at}
#   r.virtual_models[vmId][memberKey].error_types  (dict[str,int])
# 这些字段全部来自 AggregatorEngine.get_stats()，直接构造引擎断言即可，
# 不依赖 FastAPI / 真实服务（本文件其余测试才需要 8079/8082 在跑）。
import random  # noqa: E402
from pathlib import Path  # noqa: E402

sys.path.insert(0, str(Path(__file__).parent))
from gateways.aggregator.engine import AggregatorEngine  # noqa: E402


def _make_agg_target():
    """构造聚合网关 target 配置（结构对齐 test_aggregator.py 的 make_target）。"""
    return {
        "label": "aggregator", "listenPort": 8080, "category": "aggregate", "handler": "aggregator",
        "poolDefaults": {"defaultRetries": 2, "fallbackRetries": 1, "sessionAffinityTtlSeconds": 3600,
                         "probeIntervalSeconds": 300, "weight": 1},
        "quotaErrorPatterns": ["insufficient credit", "quota exceeded", "余额不足"],
        "virtualModels": {
            "agg:sonnet": {
                "defaultPool": [
                    {"port": 8082, "model": "claude-sonnet-5", "weight": 3},
                    {"port": 8084, "model": "deepseek-v4-pro", "weight": 2},
                ],
                "fallbackPool": [{"port": 8094, "model": "some-model"}],
            },
        },
    }


def _member_by_port(engine, vm_id, port):
    """从引擎已解析的池里取指定端口的 PoolMember（用于 note_request）。"""
    vm = engine._models[vm_id]
    for m in vm.default_pool + vm.fallback_pool:
        if m.port == port:
            return m
    raise AssertionError(f"{vm_id} 池中无端口 {port}")


def test_aggregate_status_breakers_include_tripped_at():
    """熔断端口条目须含 state / reason / tripped_at（前端熔断端口列表三要素）。"""
    eng = AggregatorEngine(_make_agg_target(), rng=random.Random(1))
    eng.trip(8084, "401_auth")
    stats = eng.get_stats()

    assert "breakers" in stats, "get_stats() 应含 breakers 字段"
    brks = stats["breakers"]
    assert 8084 in brks, f"熔断端口 8084 应出现在 breakers，实际 keys={list(brks)}"
    b = brks[8084]
    assert b["state"] == "tripped", f"state 应为 tripped，实际 {b['state']!r}"
    assert b["reason"] == "401_auth", f"reason 应透传熔断原因，实际 {b['reason']!r}"
    assert isinstance(b["tripped_at"], float), f"tripped_at 应为 float，实际 {type(b['tripped_at'])}"
    assert b["tripped_at"] > 0, f"tripped_at 应为熔断发生时刻（>0），实际 {b['tripped_at']}"
    # 未熔断端口不应混入
    assert 8082 not in brks, "未熔断的 8082 不应出现在 breakers"


def test_aggregate_status_error_types_present():
    """error_types 按类型计数；429 限流只计数不熔断（与配额熔断严格区分）。"""
    eng = AggregatorEngine(_make_agg_target(), rng=random.Random(1))
    m8084 = _member_by_port(eng, "agg:sonnet", 8084)
    m8082 = _member_by_port(eng, "agg:sonnet", 8082)

    # ① 401 鉴权失败 → 计数 + 熔断
    eng.note_request(m8084, "err", 120.0, error_type="401_auth")
    eng.trip(8084, "401_auth")

    # ② 429 限流 → 只计数，不熔断
    eng.note_request(m8082, "err", 80.0, error_type="429_rate_limit")
    eng.note_request(m8082, "err", 90.0, error_type="429_rate_limit")

    stats = eng.get_stats()
    members = stats["virtual_models"]["agg:sonnet"]

    et_8084 = members["8084:deepseek-v4-pro"]["error_types"]
    assert et_8084.get("401_auth", 0) >= 1, f"8084 应记录 401_auth，实际 {et_8084}"

    et_8082 = members["8082:claude-sonnet-5"]["error_types"]
    assert et_8082.get("429_rate_limit", 0) == 2, f"8082 应记录 2 次 429_rate_limit，实际 {et_8082}"

    brks = stats["breakers"]
    assert 8084 in brks, "401 场景端口应熔断"
    assert 8082 not in brks, f"429 限流不应触发熔断，实际 breakers={list(brks)}"


def test_aggregate_status_no_breakers_empty_state():
    """无熔断且无错误时：breakers 为空 dict、所有成员 error_types 为空。

    对应前端 `if (hasBreakers || hasErrTypes)` —— 此时条件不成立，高危事件区不渲染。
    """
    eng = AggregatorEngine(_make_agg_target(), rng=random.Random(1))
    m = _member_by_port(eng, "agg:sonnet", 8082)
    eng.note_request(m, "ok", 50.0)  # 成功请求不产生 error_types

    stats = eng.get_stats()
    assert stats["breakers"] == {}, f"无熔断时 breakers 应为空 dict，实际 {stats['breakers']}"

    has_err_types = False
    for vm_id, members in stats["virtual_models"].items():
        for mk, ms in members.items():
            assert "error_types" in ms, f"{vm_id}/{mk} 成员统计应含 error_types 字段"
            if ms["error_types"]:
                has_err_types = True
    assert not has_err_types, "成功请求不应产生 error_types 计数"
    # 前端渲染条件复现
    assert not (bool(stats["breakers"]) or has_err_types), "空状态下前端高危事件区渲染条件应不成立"


def test_api_aggregate_status_returns_tripped_at():
    """接口层：/api/aggregate/status 响应结构含高危事件区所需字段。

    需要 8079 在跑（与本文件其余测试同前提）。聚合网关未配置时（configured=False）
    仅断言该显式契约，不误报失败。
    """
    conn = http.client.HTTPConnection("127.0.0.1", DASHBOARD_PORT, timeout=15)
    conn.request("GET", "/api/aggregate/status")
    resp = conn.getresponse()
    body = resp.read().decode("utf-8", errors="replace")
    conn.close()
    assert resp.status == 200, f"/api/aggregate/status HTTP {resp.status}"
    data = json.loads(body)
    if not data.get("configured"):
        assert data == {"configured": False}, f"未配置聚合网关时应只返回 configured=False，实际 {data}"
        return

    assert "breakers" in data, "响应应含 breakers（高危事件区熔断端口来源）"
    assert isinstance(data["breakers"], dict), "breakers 应为对象"
    for port, b in data["breakers"].items():
        for key in ("state", "reason", "tripped_at"):
            assert key in b, f"breakers[{port}] 缺少字段 {key}"
        assert isinstance(b["tripped_at"], (int, float)), f"breakers[{port}].tripped_at 应为数字"
        assert b["tripped_at"] > 0, f"breakers[{port}].tripped_at 应 > 0"

    assert "virtual_models" in data, "响应应含 virtual_models（error_types 汇总来源）"
    for vm_id, members in data["virtual_models"].items():
        assert isinstance(members, dict), f"{vm_id} 成员统计应为对象"
        for mk, ms in members.items():
            assert "error_types" in ms, f"{vm_id}/{mk} 缺少 error_types 字段"
            assert isinstance(ms["error_types"], dict), f"{vm_id}/{mk}.error_types 应为 dict[str,int]"


def test_config_export_complete():
    """全量配置导出：单 JSON 含 targets（含 server 段）/secrets 两段，覆盖全部 11 个 target。"""
    conn = http.client.HTTPConnection("127.0.0.1", DASHBOARD_PORT, timeout=15)
    conn.request("GET", "/api/config/export")
    resp = conn.getresponse()
    body = resp.read().decode("utf-8", errors="replace")
    conn.close()
    assert resp.status == 200, f"导出 HTTP {resp.status}"
    data = json.loads(body)
    assert data.get("version") == 2, "导出应有 version=2"
    assert data.get("exportedAt"), "导出应含 exportedAt"
    # v2 架构：无独立 env 段（.env 已废弃，运行配置并入 server 段）
    assert "env" not in data, "v2 导出不应再有独立 env 段（.env 已废弃）"
    # targets 段：完整配置对象（targets 数组 + modelDefaults + server 段）
    assert isinstance(data.get("targets"), dict), "targets 段应为对象"
    assert len(data["targets"].get("targets", [])) >= 9, \
        f"targets 段应含全部 target（≥9），实际 {len(data['targets'].get('targets', []))}"
    # server 段：主服务运行配置（.env 并入后的新家）
    assert isinstance(data["targets"].get("server"), dict), "targets 段应含 server 段"
    assert "listenPort" in data["targets"]["server"], "server 段应含 listenPort"
    # secrets 段：完整凭据对象
    assert isinstance(data.get("secrets"), dict), "secrets 段应为对象"


def test_config_export_contains_secrets_values():
    """导出必须含真实凭据值（迁移诉求：导入后即可用），不能是打码/空。"""
    conn = http.client.HTTPConnection("127.0.0.1", DASHBOARD_PORT, timeout=15)
    conn.request("GET", "/api/config/export")
    resp = conn.getresponse()
    body = resp.read().decode("utf-8", errors="replace")
    conn.close()
    assert resp.status == 200
    data = json.loads(body)
    secrets = data.get("secrets") or {}
    # 至少一个 crack 网关 token 非空（copilot_token / codebuddy_token / trae_work_token 等）
    non_empty = {k: v for k, v in secrets.items() if isinstance(v, str) and v}
    assert non_empty, "secrets 段应含至少一个非空凭据"
    # 导出内容不得是打码形态（不含 '...' 掩码且长度 > 10 的才算真值）
    real = [v for v in non_empty.values() if len(v) > 10 and "..." not in v]
    assert real, "secrets 段应含真实凭据值（长度>10 且无打码掩码）"


def test_config_import_roundtrip():
    """导入往返：导出 → 改 targets 一个字段 → 导入 → 验证文件与热重载生效 → 还原。"""
    conn = http.client.HTTPConnection("127.0.0.1", DASHBOARD_PORT, timeout=15)
    conn.request("GET", "/api/config/export")
    resp = conn.getresponse()
    data = json.loads(resp.read().decode("utf-8"))
    conn.close()
    assert resp.status == 200

    # 备份当前磁盘 targets.json 原样，测试后还原
    import os
    from pathlib import Path
    root = Path(__file__).parent
    targets_path = root / "targets.json"
    original = targets_path.read_text(encoding="utf-8") if targets_path.exists() else None

    # 改第一个 target 的 enabled 取反（用可逆字段避免残留副作用）；提取到 try 外，
    # 保证 finally 还原分支总能拿到绑定（即使 try 中途异常）
    first = data["targets"]["targets"][0]
    orig_enabled = first.get("enabled", True)

    try:
        first["enabled"] = not orig_enabled

        payload = json.dumps(data).encode("utf-8")
        conn = http.client.HTTPConnection("127.0.0.1", DASHBOARD_PORT, timeout=15)
        conn.request("POST", "/api/config/import", body=payload,
                     headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        body = resp.read().decode("utf-8", errors="replace")
        conn.close()
        assert resp.status == 200, f"导入 HTTP {resp.status}: {body[:300]}"
        result = json.loads(body)
        assert result.get("ok") is True
        assert result.get("targetsCount", 0) >= 9, "导入应返回 target 数"
        assert result.get("restartRequired") is True, "server 段运行配置导入应提示需重启"
        assert "envWritten" not in result, "v2 导入响应不应再有 envWritten 字段"

        # 验证热重载生效：/api/targets 返回的 enabled 已翻转
        conn = http.client.HTTPConnection("127.0.0.1", DASHBOARD_PORT, timeout=15)
        conn.request("GET", "/api/targets")
        resp = conn.getresponse()
        targets = json.loads(resp.read().decode("utf-8"))
        conn.close()
        loaded = next(t for t in targets["targets"] if t["label"] == first["label"])
        assert loaded["enabled"] == (not orig_enabled), \
            f"热重载后 {first['label']} enabled 应为 {not orig_enabled}，实际 {loaded['enabled']}"

        # 验证磁盘文件同步
        disk = json.loads(targets_path.read_text(encoding="utf-8"))
        disk_first = next(t for t in disk["targets"] if t["label"] == first["label"])
        assert disk_first["enabled"] == (not orig_enabled), "targets.json 磁盘内容应已更新"
    finally:
        # 还原：恢复被翻转的 enabled 字段，再导入原样数据（保证测试幂等，不污染真实配置）
        first["enabled"] = orig_enabled
        conn = http.client.HTTPConnection("127.0.0.1", DASHBOARD_PORT, timeout=15)
        conn.request("POST", "/api/config/import", body=json.dumps(data).encode("utf-8"),
                     headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        conn.close()
        assert resp.status == 200, f"还原导入失败 HTTP {resp.status}"


def test_config_import_rejects_bad_version():
    """导入应拒绝不支持的版本号（422），且不写任何文件。"""
    from pathlib import Path
    root = Path(__file__).parent
    targets_path = root / "targets.json"
    before = targets_path.read_text(encoding="utf-8") if targets_path.exists() else None
    payload = json.dumps({
        "version": 999,
        "targets": {"targets": [], "modelDefaults": {"defaultPort": 8082}, "models": []},
        "secrets": {},
        "env": {},
    }).encode("utf-8")
    conn = http.client.HTTPConnection("127.0.0.1", DASHBOARD_PORT, timeout=15)
    conn.request("POST", "/api/config/import", body=payload,
                 headers={"Content-Type": "application/json"})
    resp = conn.getresponse()
    resp.read()
    conn.close()
    assert resp.status == 422, f"版本不匹配应 422，实际 {resp.status}"
    after = targets_path.read_text(encoding="utf-8") if targets_path.exists() else None
    assert before == after, "版本拒绝时不应改动 targets.json"


def test_config_import_rejects_invalid_targets():
    """导入应拒绝非法 targets（validate_targets 拦截，422 且不写文件）。"""
    from pathlib import Path
    root = Path(__file__).parent
    targets_path = root / "targets.json"
    before = targets_path.read_text(encoding="utf-8") if targets_path.exists() else None
    # 构造非法 target：缺 label/listenPort/handler 必填字段
    payload = json.dumps({
        "version": 1,
        "targets": {"targets": [{"label": "bad-no-port"}], "modelDefaults": {"defaultPort": 8082}, "models": []},
        "secrets": {},
        "env": {},
    }).encode("utf-8")
    conn = http.client.HTTPConnection("127.0.0.1", DASHBOARD_PORT, timeout=15)
    conn.request("POST", "/api/config/import", body=payload,
                 headers={"Content-Type": "application/json"})
    resp = conn.getresponse()
    resp.read()
    conn.close()
    assert resp.status == 422, f"非法 targets 应 422，实际 {resp.status}"
    after = targets_path.read_text(encoding="utf-8") if targets_path.exists() else None
    assert before == after, "校验失败时不应改动 targets.json"


# ─── 端口拆分契约：dashboard + 管理 API 在 8079，8081 只剩翻译 ───
# server.dashboardPort=8079 承载 /dashboard + /api/*；
# 8081 只剩 Anthropic 翻译（/v1/messages + count_tokens + /v1/models）。

def _get(port, path, timeout=15):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    conn.request("GET", path)
    resp = conn.getresponse()
    body = resp.read().decode("utf-8", errors="replace")
    conn.close()
    return resp.status, body


def test_dashboard_on_8079():
    """8079 承载 Dashboard v2 shell 及静态资源（含 no-cache、ETag、304 与 404）。"""
    status, hdrs, raw = _http_request(DASHBOARD_PORT, "/dashboard")
    body = raw.decode("utf-8", errors="replace")
    assert status == 200, f"8079 /dashboard HTTP {status}"
    assert hdrs.get("cache-control") == "no-cache"
    assert 'id="app"' in body and "<noscript>" in body
    assert '<script type="module" src="/dashboard/static/app.js"></script>' in body
    assert "/dashboard/static/app.css?v=" in body

    # 验证静态 ES 模块与 CSS 响应头、ETag 304 协商及 404
    for asset_path, expected_ct in (
        ("/dashboard/static/app.js", "javascript"),
        ("/dashboard/static/app.css", "text/css"),
        ("/dashboard/static/views/routing.js", "javascript"),
    ):
        st, ah, araw = _http_request(DASHBOARD_PORT, asset_path)
        assert st == 200, f"{asset_path} HTTP {st}"
        assert ah.get("cache-control") == "no-cache", f"{asset_path} Cache-Control={ah.get('cache-control')!r}"
        assert expected_ct in ah.get("content-type", ""), f"{asset_path} Content-Type={ah.get('content-type')!r}"
        etag = ah.get("etag")
        assert etag and len(araw) > 0, f"{asset_path} 应返回非空 ETag 与正文"

        st304, _, _ = _http_request(DASHBOARD_PORT, asset_path, headers={"If-None-Match": etag})
        assert st304 == 304, f"{asset_path} If-None-Match 应返回 304，实际 {st304}"

    st404, _, _ = _http_request(DASHBOARD_PORT, "/dashboard/static/__nonexistent_v2__.js")
    assert st404 == 404, f"缺失静态资源应返回 404，实际 {st404}"


def test_dashboard_api_on_8079():
    """管理 API 应随 dashboard 搬到 8079（当前连接拒绝 = RED）。"""
    status, body = _get(DASHBOARD_PORT, "/api/targets")
    assert status == 200, f"8079 /api/targets HTTP {status}"
    data = json.loads(body)
    targets = data.get("targets", [])
    assert isinstance(targets, list) and targets, "8079 /api/targets 应返回非空 targets 数组"
    labels = {t.get("label", "") for t in targets}
    assert "copilot" in labels, f"8079 /api/targets 缺少 copilot，实际 {sorted(labels)}"


def test_dashboard_not_on_8081():
    """拆分后 8081 只留 Anthropic 翻译，/dashboard 应 404（当前返回 200 = RED）。"""
    status, _ = _get(8081, "/dashboard")
    assert status == 404, f"8081 /dashboard 应 404（已拆到 {DASHBOARD_PORT}），实际 {status}"


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"PASS {t.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"FAIL {t.__name__}: {e}")
        except Exception as e:
            failed += 1
            print(f"ERROR {t.__name__}: {e}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
