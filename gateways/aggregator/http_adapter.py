# 聚合网关 HTTP 适配层（从 server.py 拆分，零行为变化）
# 此处符号原样剪切自 server.py，逻辑/参数/返回值/常量均未改动。
#
# 注：_AGGREGATOR_ENGINE 是 server.py 的模块级可变全局（lifespan/_reload_targets/
# _config_watcher 均会 global 重赋值）。这里必须通过 `_srv._AGGREGATOR_ENGINE`
# 模块属性方式读写，绝不能 `from server import _AGGREGATOR_ENGINE`（值拷贝会丢失
# 后续热重载的重赋值，导致引擎状态不一致）。
import asyncio
import json
import uuid
from datetime import datetime

import httpx

import server as _srv
from server import (
    get_http_client,
    logger,
    _PROXY_STRIP_RESP_HEADERS,
    _TARGET_STATS,
    _write_response,
)
from gateways.aggregator import engine as _agg
from gateways.errors import _BEARER_RE, _SK_TOKEN_RE
from gateways.thinking import apply_effort_to_openai_body, resolve_header_effort

_HTTP_REASON_PHRASES: dict[int, str] = {
    400: "Bad Request",
    401: "Unauthorized",
    402: "Payment Required",
    403: "Forbidden",
    404: "Not Found",
    408: "Request Timeout",
    429: "Too Many Requests",
    500: "Internal Server Error",
    502: "Bad Gateway",
    503: "Service Unavailable",
    504: "Gateway Timeout",
    529: "Site Overloaded",
}


def _get_header_ci(headers: dict, name: str) -> str | None:
    if not headers:
        return None
    val = headers.get(name)
    if val:
        return val
    target_lower = name.lower()
    for k, v in headers.items():
        if str(k).lower() == target_lower and v:
            return v
    return None


def _resolve_request_id(headers: dict) -> str:
    raw = _get_header_ci(headers, "x-request-id") or _get_header_ci(headers, "x-correlation-id")
    if raw is not None:
        cleaned = str(raw).strip()
        if cleaned:
            return cleaned
    return f"req_{uuid.uuid4().hex[:12]}"


def _sanitize_error_message(message: str) -> str:
    safe = _BEARER_RE.sub("Bearer [REDACTED]", str(message or ""))
    safe = _SK_TOKEN_RE.sub("[REDACTED]", safe)
    return " ".join(safe.splitlines()).strip()


def _close_writer(writer) -> None:
    try:
        is_closing = getattr(writer, "is_closing", None)
        if is_closing is None or not is_closing():
            writer.close()
    except Exception:
        pass


async def _write_openai_error(
    writer,
    status: int,
    *,
    message: str,
    error_type: str,
    error_code: str,
    request_id: str,
    proxy_origin: str,
    virtual_model: str | None = None,
    retry_after: int | None = None,
) -> None:
    safe_msg = _sanitize_error_message(message)
    payload = json.dumps(
        {
            "error": {
                "message": safe_msg,
                "type": error_type,
                "code": error_code,
                "param": None,
            }
        },
        ensure_ascii=False,
    ).encode("utf-8")
    reason = _HTTP_REASON_PHRASES.get(status, "Error")
    header_lines = (
        f"HTTP/1.1 {status} {reason}\r\n"
        f"Content-Type: application/json\r\n"
        f"Content-Length: {len(payload)}\r\n"
        f"X-Request-Id: {request_id}\r\n"
        f"X-Proxy-Origin: {proxy_origin}\r\n"
        f"X-Proxy-Error-Class: {error_code}\r\n"
    )
    if retry_after is not None:
        header_lines += f"Retry-After: {retry_after}\r\n"
    header_lines += "\r\n"

    logger.warning(
        f"ERR rid={request_id} hop={proxy_origin} vm={virtual_model or '-'} "
        f"out={status} cls={error_code} msg={safe_msg[:200]}"
    )
    try:
        writer.write(header_lines.encode("utf-8") + payload)
        await writer.drain()
    except Exception:
        pass
    _close_writer(writer)


def _ensure_response_request_id(resp, request_id: str) -> None:
    resp_headers = getattr(resp, "headers", None)
    if resp_headers is None:
        return
    try:
        if isinstance(resp_headers, dict):
            for k in [k for k in resp_headers if str(k).lower() == "x-request-id"]:
                del resp_headers[k]
        resp_headers["X-Request-Id"] = request_id
    except Exception:
        pass


async def _handle_aggregate_request(reader, writer, target, method, path, raw_path, headers, body):
    """聚合网关（8080）请求分发：解析虚拟模型 → AggregatorEngine 路由 → 转发到池成员真实端口。

    仅做路由/熔断编排，不解析任何 secretRef/apikeyEnv（聚合层不持有凭据，
    转发目标是本地其他 target 端口，鉴权由那些端口自身处理）。
    聚合层不透传客户端凭据（authorization/x-api-key）——凭据统一由各下游
    端口从 secrets.json 解析注入。
    """
    label = target["label"]
    proxy_origin = f"{label}:{target.get('listenPort', 8080)}"
    request_id = _resolve_request_id(headers)

    if _srv._AGGREGATOR_ENGINE is None:
        try:
            _srv._AGGREGATOR_ENGINE = _agg.AggregatorEngine.from_target(target)
        except Exception as e:
            logger.exception(f"[{label}] AggregatorEngine 初始化失败")
            await _write_openai_error(
                writer,
                500,
                message=f"聚合网关初始化失败: {e}",
                error_type="api_error",
                error_code="500_upstream",
                request_id=request_id,
                proxy_origin=proxy_origin,
            )
            return
    engine = _srv._AGGREGATOR_ENGINE

    # ── GET /v1/models（或 /models）：返回已配置的虚拟模型列表，供客户端自动发现 ──
    #    （OpenAI 格式；虚拟模型 id 即 clients 可直接请求的 model 字段值）
    if method == "GET" and (raw_path or path).split("?")[0].rstrip("/").endswith("/models"):
        virtual_ids = engine.list_virtual_models()
        payload = json.dumps({
            "object": "list",
            "data": [
                {"id": mid, "object": "model", "created": 0, "owned_by": "aggregator"}
                for mid in sorted(virtual_ids)
            ],
        }, ensure_ascii=False).encode("utf-8")
        writer.write(
            (
                f"HTTP/1.1 200 OK\r\n"
                f"Content-Type: application/json\r\n"
                f"X-Request-Id: {request_id}\r\n"
                f"Content-Length: {len(payload)}\r\n\r\n"
            ).encode("utf-8")
            + payload
        )
        await writer.drain()
        _close_writer(writer)
        return

    try:
        body_json = json.loads(body.decode("utf-8")) if body else {}
    except Exception:
        body_json = {}

    virtual_model = body_json.get("model") if isinstance(body_json, dict) else None
    known_models = engine.list_virtual_models()
    if not virtual_model or virtual_model not in known_models:
        await _write_openai_error(
            writer,
            400,
            message=f"未知或缺失的虚拟模型 '{virtual_model}'，已配置模型: {known_models}",
            error_type="invalid_request_error",
            error_code="400_client_error",
            request_id=request_id,
            proxy_origin=proxy_origin,
            virtual_model=str(virtual_model) if virtual_model else None,
        )
        return

    session_id = (
        _get_header_ci(headers, "x-session-id")
        or _get_header_ci(headers, "x-conversation-id")
        or (body_json.get("conversation_id") if isinstance(body_json, dict) else None)
        or (body_json.get("session_id") if isinstance(body_json, dict) else None)
        or (body_json.get("user") if isinstance(body_json, dict) else None)
    )

    async def send_fn(member, info):
        member_body = dict(body_json)
        member_body["model"] = member.model
        # 思考等级优先级：请求头（x-reasoning-effort / x-thinking-effort）> 成员 variant > 客户端 body。
        # 通过 apply_effort_to_openai_body 同步 reasoning_effort 与已存在的 reasoning.effort，
        # 避免下游 8082/8093/8094 在 chat→responses 转换时出现字段冲突；两者均为空时保持 body 原样。
        if isinstance(member_body.get("reasoning"), dict):
            member_body["reasoning"] = dict(member_body["reasoning"])
        override_effort = resolve_header_effort(headers) or member.variant
        if override_effort is not None:
            apply_effort_to_openai_body(member_body, override_effort)
        member_body_bytes = json.dumps(member_body, ensure_ascii=False).encode("utf-8")

        # 聚合层不透传客户端凭据（authorization / x-api-key）：
        # 转发目标是本地 target 端口，凭据由各下游端口自己从 secrets.json 解析注入
        # （crack 注入 secretRef、free/paid 客户端未带 key 时用 secrets.json 兜底）。
        # 客户端连 8080 时带的 key（如 dummy）对聚合层无意义，透传只会覆盖下游
        # 的真实凭据导致 401。
        fwd_headers = {
            k: v
            for k, v in headers.items()
            if k.lower()
            not in (
                "host",
                "connection",
                "content-length",
                "transfer-encoding",
                "authorization",
                "x-api-key",
                "x-request-id",
            )
        }
        fwd_headers["host"] = f"127.0.0.1:{member.port}"
        fwd_headers["x-request-id"] = request_id
        # 会话亲和键透传：聚合层用 session_id 做路由粘性，但若只留在内存不透传，
        # 下游（如 8094 的 muse-spark-1.2-contributor）在需要会话上下文时会 500。
        # 若客户端把会话标识放在 body（session_id/conversation_id/user）而非 header，
        # 会话透传：若会话标识在 body 则补 header 透传下游
        if session_id is not None and _get_header_ci(fwd_headers, "x-session-id") is None:
            fwd_headers["x-session-id"] = str(session_id)
        client = await get_http_client()
        req = client.build_request(method, f"http://127.0.0.1:{member.port}{raw_path}", headers=fwd_headers, content=member_body_bytes)
        resp = await client.send(req, stream=True)
        return resp

    stats = _TARGET_STATS.setdefault(label, {
        "totalRequests": 0, "translated429": 0,
        "passthroughOk": 0, "passthroughError": 0,
        "startedAt": datetime.now().isoformat(),
    })
    stats["totalRequests"] += 1

    try:
        member, resp = await engine.route_request(virtual_model, session_id, send_fn)
    except _agg.AllPoolsExhausted as e:
        stats["passthroughError"] += 1
        decision = getattr(e, "last_decision", None)
        uniform = getattr(e, "uniform_status", True)
        if decision is not None and uniform:
            out_status = decision.http_status
            err_type = decision.error_type
            err_code = decision.error_code
        else:
            out_status = 503
            err_type = decision.error_type if decision is not None else "overloaded_error"
            err_code = "all_pools_exhausted"
        retry_after = getattr(e, "retry_after", None)
        if retry_after is None and decision is not None and out_status in (429, 503, 529):
            retry_after = decision.retry_after
        if out_status not in (429, 503, 529):
            retry_after = None
        summary = decision.message if (decision is not None and decision.message) else str(e)
        await _write_openai_error(
            writer,
            out_status,
            message=f"聚合网关 '{virtual_model}' 池已耗尽 ({err_code}): {summary}",
            error_type=err_type,
            error_code=err_code,
            request_id=request_id,
            proxy_origin=proxy_origin,
            virtual_model=virtual_model,
            retry_after=retry_after,
        )
        return
    except Exception as e:
        stats["passthroughError"] += 1
        logger.exception(f"[{label}] 聚合路由异常")
        await _write_openai_error(
            writer,
            502,
            message=f"聚合网关路由失败 ({virtual_model}): {e}",
            error_type="api_error",
            error_code="502_bad_gateway",
            request_id=request_id,
            proxy_origin=proxy_origin,
            virtual_model=virtual_model,
        )
        return

    content_type = resp.headers.get("content-type", "")
    is_stream = "text/event-stream" in content_type
    if not is_stream:
        try:
            raw_body = await resp.aread()
            resp_headers = "".join(
                f"{k}: {v}\r\n" for k, v in resp.headers.items()
                if k.lower() not in _PROXY_STRIP_RESP_HEADERS and k.lower() != "x-request-id"
            )
            resp_headers += f"X-Request-Id: {request_id}\r\n"
            writer.write(
                f"HTTP/1.1 {resp.status_code} {resp.reason_phrase or 'OK'}\r\n"
                f"{resp_headers}Content-Length: {len(raw_body)}\r\n\r\n".encode("utf-8")
            )
            writer.write(raw_body)
            await writer.drain()
            if resp.status_code < 400:
                stats["passthroughOk"] += 1
            else:
                stats["passthroughError"] += 1
        finally:
            try:
                await resp.aclose()
            except Exception:
                pass
            _close_writer(writer)
        return

    _ensure_response_request_id(resp, request_id)
    status, _ = await _write_response(writer, resp, stats=stats)
    if status is not None and status >= 400:
        stats["passthroughError"] += 1


async def _probe_port(engine, port: int) -> bool:
    """对单个到期熔断端口发探测请求并判定是否允许恢复。"""
    probe_model, breaker_reason = engine.get_probe_info(port)
    ok = False
    resp = None
    try:
        client = await get_http_client()
        # 探测只要求"上游能响应"，部分上游（如 nous）连 404 都会偶发慢到 7s+，
        # 5s 超时会导致探测反复失败、熔断永远无法自动恢复——放宽到 15s。
        resp = await client.post(
            f"http://127.0.0.1:{port}/v1/chat/completions",
            json={
                "model": probe_model or "probe",
                "messages": [{"role": "user", "content": "ping"}],
                "max_tokens": 1,
            },
            headers={"Content-Type": "application/json"},
            timeout=httpx.Timeout(15.0),
        )
        if breaker_reason in ("402_billing", "quota_text"):
            try:
                probe_body = resp.text or ""
            except Exception:
                probe_body = ""
            if 200 <= resp.status_code < 300:
                ok = not engine.quota_error(probe_body)
            elif resp.status_code == 429:
                ok = not engine.quota_error(probe_body)
            else:
                ok = False
        else:
            ok = resp.status_code < 500
    except Exception as e:
        ok = False
        logger.warning(f"[aggregator] probe port {port} failed: {type(e).__name__}: {e}")
    finally:
        if resp is not None:
            try:
                await resp.aclose()
            except Exception:
                pass
    engine.record_probe_result(port, ok)
    logger.info(f"[aggregator] probe port {port}: {'ok, breaker cleared' if ok else 'failed, tripped_at reset'}")
    return ok


async def _aggregator_prober():
    """每 5s 检查聚合网关的熔断端口是否到期，到期则发探测请求判定恢复。"""
    while True:
        await asyncio.sleep(5)
        engine = _srv._AGGREGATOR_ENGINE
        if engine is None:
            continue
        try:
            due_ports = engine.probe_due_ports()
            for port in due_ports:
                await _probe_port(engine, port)
        except Exception:
            logger.exception("aggregator prober error")
