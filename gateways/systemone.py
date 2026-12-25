"""System One 决策协议聚合端口（handler=systemone）。

决策模型不生成文本：它们按带类型定义的问题评估 `state`，返回可直接消费的值与概率。
上游把这些模型分散在不同 target 端口上，且协议路径不统一（2026-12-03 实测）：

  8082 copilot-enterprise(GHE)  microsoft-decision-1-1  → /v1/systemone（System One）
                                gpt-6-luna-decisions   → /v1/decisions（OpenAI Decisions 格式）
  8093 opencode-zen             jev-1.13-free          → /zen/v1/systemone
  8094 open-go                  jev-1.14 / gemini-decision-1 / gpt-6-luna-decision
                                                       → /zen/go/v1/systemone

本端口按请求体里的 `model` 路由到对应本地 target 端口，并挑对协议路径；**不做格式转换**
（决策请求/响应体是上游私有契约，转换只会引入失真）。路由表由 targets.json 的
`decisionRoutes` 驱动：

    "decisionRoutes": {
      "<model>": {"port": 8082, "systemone": "/v1/systemone"},
      "<model>": {"port": 8082, "decisions": "/v1/decisions"}
    }

路由目标永远是本地其他 target 端口，鉴权由那些端口自己处理（本端口不持有凭据）。
"""

import json

import httpx

# 客户端协议名 → 可接受的本地路径（含 /v1 与无前缀两种写法）
_PROTOCOLS = {
    "systemone": ("/v1/systemone", "/systemone"),
    "decisions": ("/v1/decisions", "/decisions"),
}


def _clean_path(raw_path, path):
    p = (raw_path or path or "").split("?")[0]
    return p.rstrip("/") or "/"


def _protocol_for_path(clean_path):
    for proto, paths in _PROTOCOLS.items():
        if clean_path in paths:
            return proto
    return None


def _routes(target):
    routes = target.get("decisionRoutes")
    return routes if isinstance(routes, dict) else {}


def _models_payload(routes):
    data = []
    for mid, route in sorted(routes.items()):
        if not isinstance(route, dict):
            continue
        data.append({
            "id": mid,
            "object": "model",
            "created": 0,
            "owned_by": f"port-{route.get('port')}",
            "type": "decision",
            "protocols": sorted(p for p in _PROTOCOLS if route.get(p)),
        })
    return {"object": "list", "data": data}


async def _handle_systemone_request(writer, target, method, path, raw_path, headers, body, stats, label):
    """决策协议聚合端口入口：GET /v1/models 列模型；POST /v1/systemone|/v1/decisions 路由转发。"""
    from server import (
        logger,
        _TARGET_HTTPX_TIMEOUT,
        _bump_model_stats,
        _write_error_response,
        _write_response,
    )

    clean = _clean_path(raw_path, path)
    routes = _routes(target)

    # ── 模型发现（OpenAI 列表格式，只列决策模型，附各自支持的协议）──
    if method in ("GET", "HEAD") and clean in ("/v1/models", "/models"):
        payload_bytes = json.dumps(_models_payload(routes), ensure_ascii=False).encode("utf-8")
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n%s"
            % (len(payload_bytes), payload_bytes)
        )
        await writer.drain()
        writer.close()
        return

    protocol = _protocol_for_path(clean)
    if protocol is None:
        await _write_error_response(
            writer, 404,
            f"[{label}] 未知路径 {clean}；支持 POST /v1/systemone、POST /v1/decisions，GET /v1/models 列模型",
        )
        return
    if method != "POST":
        await _write_error_response(writer, 405, f"[{label}] {clean} 仅支持 POST")
        return

    try:
        body_json = json.loads(body.decode("utf-8")) if body else {}
    except Exception:
        await _write_error_response(writer, 400, "请求体不是合法 JSON")
        return
    if not isinstance(body_json, dict):
        await _write_error_response(writer, 400, "请求体必须是 JSON 对象")
        return

    model = body_json.get("model")
    route = routes.get(model) if isinstance(model, str) else None
    if not isinstance(route, dict):
        await _write_error_response(
            writer, 400,
            f"未知决策模型 {model!r}；可用: {sorted(routes)}",
        )
        return

    port = route.get("port")
    upstream_path = route.get(protocol)
    if not port or not upstream_path:
        await _write_error_response(
            writer, 400,
            f"模型 {model} 不支持 {protocol} 协议（支持: {sorted(p for p in _PROTOCOLS if route.get(p))}）",
        )
        return

    # 透传客户端 body/headers；剥离与本端口路由无关的头（下游端口自行注入自己那份 secret）
    fwd_headers = {
        k: v for k, v in (headers or {}).items()
        if k.lower() not in (
            "host", "connection", "content-length", "transfer-encoding",
            "authorization", "x-api-key", "accept-encoding",
        )
    }
    fwd_headers["host"] = f"127.0.0.1:{port}"
    fwd_headers["content-type"] = "application/json"
    upstream_url = f"http://127.0.0.1:{port}{upstream_path}"
    logger.info(f"[{label}] decision route: model={model} protocol={protocol} → {upstream_url}")

    write_state = {"headers_sent": False}
    try:
        async with httpx.AsyncClient(timeout=_TARGET_HTTPX_TIMEOUT, trust_env=False) as client:
            req = client.build_request("POST", upstream_url, headers=fwd_headers, content=body)
            resp = await client.send(req, stream=True)
            status, _ = await _write_response(
                writer, resp, stats=stats, write_state=write_state, _label=label,
            )
        ok = status is not None and status < 400
        _bump_model_stats(label, model, "ok" if ok else "err")
        if not ok:
            if stats is not None:
                stats["passthroughError"] = stats.get("passthroughError", 0) + 1
            logger.warning(f"[{label}] decision upstream model={model} HTTP {status}")
    except httpx.TimeoutException:
        _bump_model_stats(label, model, "err")
        if stats is not None:
            stats["passthroughError"] = stats.get("passthroughError", 0) + 1
        if write_state.get("headers_sent"):
            try:
                writer.close()
            except Exception:
                pass
        else:
            await _write_error_response(writer, 504, f"决策上游 {model} 超时（{upstream_url}）")
    except Exception:
        _bump_model_stats(label, model, "err")
        if stats is not None:
            stats["passthroughError"] = stats.get("passthroughError", 0) + 1
        logger.exception(f"[{label}] decision forwarding failed: model={model} → {upstream_url}")
        if write_state.get("headers_sent"):
            try:
                writer.close()
            except Exception:
                pass
        else:
            await _write_error_response(writer, 502, f"决策上游 {model} 连接失败（{upstream_url}）")
