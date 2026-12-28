"""
test_anthropic_e2e.py —— 8081 Anthropic /v1/messages 端到端回环集成测试套件。

使用真实 `asyncio.start_server` HTTP 回环模拟上游（零外部网络、零 token 消耗），
通过 ASGI 驱动 `server.app` 发起真实 TCP 转发请求，覆盖 9 个核心端到端场景：
  1. 非流式 tool_calls + reasoning_content + content=None → Anthropic [thinking, tool_use] + stop_reason="tool_use"
  2. system 字符串与块列表 → 上游收到 messages[0] role:"system" 且无顶层 "system"
  3. 用户 base64 image + tool_result 含 image + is_error=True → image_url + [Tool Error] + trailing user image
  4. 流式交错并行 tool_calls (index 0,1,0,1) + 重复 function.name + finish_reason 末帧带 token → 单调块索引 + 合法 JSON + 末帧保留
  5. 推理/responsesModels 目标：effort="max" 钳位为 "high"，剥离 temperature 与 top_k
  6. passthrough /v1/messages：CRLF(\\r\\n\\r\\n) SSE + message_start 立即刷新（无死锁）+ 流首 event:error 转非 2xx + 200 JSON error 转换 + cache_control 与 output_config.format 保留（supportsThinking=false）+ secretRef 鉴权隔离
  7. count_tokens 传入 Pydantic 块数组（system + messages + tools）返回准确计数（>20）
  8. POST /v1/messages 携带 document、redacted_thinking、server_tool_use 等扩展块成功返回 200（非 422）
  9. X-Request-Id 回显与上游透传 + GET /v1/models/{alias} 返回 200（未命中返回 404 Anthropic 信封）

用法:
  .venv/bin/python test_anthropic_e2e.py
  .venv/bin/python -m pytest -q test_anthropic_e2e.py
"""

import asyncio
import json
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch
from typing import Any, Callable, Awaitable

import httpx

sys.path.insert(0, str(Path(__file__).parent))

import server as _srv  # noqa: E402
from server_http import _parse_http_request  # noqa: E402


async def _read_http_from_reader(reader: asyncio.StreamReader):
    return await _parse_http_request(reader)


@asynccontextmanager
async def _loopback_upstream(handler: Callable[[str, str, dict, bytes, asyncio.StreamWriter], Awaitable[None]]):
    """启动真实 127.0.0.1 临时端口 HTTP 服务器，捕获每条原始 wire 请求并交给 handler 响应。"""
    captured: list[dict[str, Any]] = []

    async def _on_conn(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            method, path, raw_path, headers, body = await _read_http_from_reader(reader)
            if method is None:
                writer.close()
                return
            captured.append({
                "method": method,
                "path": path,
                "raw_path": raw_path,
                "headers": headers,
                "body": body,
            })
            await handler(method, path, headers, body, writer)
        except Exception:
            try:
                writer.close()
            except Exception:
                pass

    srv = await asyncio.start_server(_on_conn, "127.0.0.1", 0)
    port = srv.sockets[0].getsockname()[1]
    try:
        yield port, captured
    finally:
        srv.close()
        await srv.wait_closed()


async def _send_json_resp(writer: asyncio.StreamWriter, status: int, obj: Any, *, content_type: str = "application/json"):
    payload = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    reason = "OK" if status == 200 else "Error"
    writer.write(
        f"HTTP/1.1 {status} {reason}\r\n"
        f"Content-Type: {content_type}\r\n"
        f"Content-Length: {len(payload)}\r\n"
        f"Connection: close\r\n\r\n".encode("utf-8")
        + payload
    )
    await writer.drain()
    writer.close()


@asynccontextmanager
async def _proxy_env(models_cfg: dict, targets: list[dict] | None = None, secrets: dict | None = None):
    """临时注入 _MODELS_CFG / _TARGETS / _SECRETS，并确保每次测试后关闭连接池避免跨 loop 污染。"""
    old_cfg = _srv._MODELS_CFG
    old_targets = _srv._TARGETS
    old_secrets = _srv._SECRETS
    if _srv._http_client and not _srv._http_client.is_closed:
        await _srv._http_client.aclose()
        _srv._http_client = None
    _srv._MODELS_CFG = models_cfg
    if targets is not None:
        _srv._TARGETS = targets
    if secrets is not None:
        _srv._SECRETS = secrets
    try:
        transport = httpx.ASGITransport(app=_srv.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8081") as client:
            yield client
    finally:
        if _srv._http_client and not _srv._http_client.is_closed:
            await _srv._http_client.aclose()
            _srv._http_client = None
        _srv._MODELS_CFG = old_cfg
        _srv._TARGETS = old_targets
        _srv._SECRETS = old_secrets


def _parse_anthropic_sse(raw_bytes: bytes) -> list[tuple[str, dict]]:
    text = raw_bytes.decode("utf-8").replace("\r\n", "\n")
    events: list[tuple[str, dict]] = []
    for frame in text.split("\n\n"):
        frame = frame.strip()
        if not frame:
            continue
        ev_name = ""
        data_raw = ""
        for line in frame.splitlines():
            if line.startswith("event:"):
                ev_name = line[6:].strip()
            elif line.startswith("data:"):
                data_raw = line[5:].strip()
        if data_raw:
            events.append((ev_name, json.loads(data_raw)))
    return events


async def _asgi_stream_post(
    path: str,
    body_obj: dict,
    *,
    headers: dict[str, str] | None = None,
    on_body_chunk: Callable[[bytes], None] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    """通过原生 ASGI send 回调直调 server.app，实现真正的增量流式接收验证。"""
    payload = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")
    hdrs = [(b"content-type", b"application/json"), (b"host", b"127.0.0.1:8081")]
    for k, v in (headers or {}).items():
        hdrs.append((k.lower().encode("utf-8"), v.encode("utf-8")))

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("utf-8"),
        "query_string": b"",
        "root_path": "",
        "headers": hdrs,
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8081),
    }
    sent = {"consumed": False}

    async def receive():
        if not sent["consumed"]:
            sent["consumed"] = True
            return {"type": "http.request", "body": payload, "more_body": False}
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    out: dict[str, Any] = {"status": 0, "headers": {}, "body": bytearray()}

    async def send(msg):
        if msg["type"] == "http.response.start":
            out["status"] = msg["status"]
            out["headers"] = {k.decode().lower(): v.decode() for k, v in msg.get("headers", [])}
        elif msg["type"] == "http.response.body":
            chunk = msg.get("body", b"")
            if chunk:
                out["body"].extend(chunk)
                if on_body_chunk is not None:
                    on_body_chunk(chunk)

    await _srv.app(scope, receive, send)
    return out["status"], out["headers"], bytes(out["body"])


# ============================================================
# 1. 非流式 tool_calls + reasoning_content + content=None
# ============================================================
def test_e2e_1_nonstream_tool_calls_and_reasoning():
    async def run():
        async def upstream(method, path, headers, body, writer):
            assert path == "/v1/chat/completions"
            # H9: ensure_ascii=False 验证 CJK 字符未转义为 \uXXXX
            assert "北京天气".encode("utf-8") in body
            await _send_json_resp(writer, 200, {
                "id": "chatcmpl-e2e-1",
                "model": "deepseek-v4",
                "choices": [{
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "reasoning_content": "先调用天气工具查询北京实时情况。",
                        "tool_calls": [{
                            "id": "call_weather_1",
                            "type": "function",
                            "function": {
                                "name": "get_weather",
                                "arguments": '{"city": "Beijing"}',
                            },
                        }],
                    },
                    "finish_reason": "tool_calls",
                }],
                "usage": {"prompt_tokens": 15, "completion_tokens": 9},
            })

        async with _loopback_upstream(upstream) as (port, captured):
            cfg = {
                "models": [{
                    "name": "claude-sonnet-e2e",
                    "target": {"port": port, "model": "deepseek-v4"},
                }]
            }
            async with _proxy_env(cfg, targets=[]) as client:
                resp = await client.post("/v1/messages", json={
                    "model": "claude-sonnet-e2e",
                    "max_tokens": 512,
                    "messages": [{"role": "user", "content": "查一下北京天气"}],
                    "tools": [{
                        "name": "get_weather",
                        "description": "查询城市天气",
                        "input_schema": {"type": "object", "properties": {"city": {"type": "string"}}},
                    }],
                })
                assert resp.status_code == 200, resp.text
                data = resp.json()
                assert data["stop_reason"] == "tool_use", data
                assert [b["type"] for b in data["content"]] == ["thinking", "tool_use"], data
                assert data["content"][0]["thinking"] == "先调用天气工具查询北京实时情况。"
                assert data["content"][1]["id"] == "call_weather_1"
                assert data["content"][1]["name"] == "get_weather"
                assert data["content"][1]["input"] == {"city": "Beijing"}
                assert len(captured) == 1

    asyncio.run(run())


# ============================================================
# 2. system 字符串与块列表 → messages[0] role:"system"，无顶层 system
# ============================================================
def test_e2e_2_system_string_and_block_list():
    async def run():
        async def upstream(method, path, headers, body, writer):
            await _send_json_resp(writer, 200, {
                "id": "chatcmpl-sys",
                "model": "deepseek-v4",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2},
            })

        async with _loopback_upstream(upstream) as (port, captured):
            cfg = {
                "models": [{
                    "name": "claude-sys-test",
                    "target": {"port": port, "model": "deepseek-v4"},
                }]
            }
            async with _proxy_env(cfg, targets=[]) as client:
                r1 = await client.post("/v1/messages", json={
                    "model": "claude-sys-test",
                    "max_tokens": 128,
                    "system": "Be concise.",
                    "messages": [{"role": "user", "content": "hi"}],
                })
                assert r1.status_code == 200
                r2 = await client.post("/v1/messages", json={
                    "model": "claude-sys-test",
                    "max_tokens": 128,
                    "system": [
                        {"type": "text", "text": "Part A", "cache_control": {"type": "ephemeral"}},
                        {"type": "text", "text": "Part B"},
                    ],
                    "messages": [{"role": "user", "content": "hi"}],
                })
                assert r2.status_code == 200

            assert len(captured) == 2
            req1 = json.loads(captured[0]["body"])
            assert "system" not in req1, req1
            assert req1["messages"][0] == {"role": "system", "content": "Be concise."}
            # H1: temperature 未显式传时默认 None，不应强行注入 1.0
            assert "temperature" not in req1

            req2 = json.loads(captured[1]["body"])
            assert "system" not in req2, req2
            assert req2["messages"][0] == {"role": "system", "content": "Part A\n\nPart B"}

    asyncio.run(run())


# ============================================================
# 3. 用户 base64 image + tool_result 含 image + is_error=True
# ============================================================
def test_e2e_3_images_and_tool_result_error():
    async def run():
        async def upstream(method, path, headers, body, writer):
            await _send_json_resp(writer, 200, {
                "id": "chatcmpl-img",
                "model": "deepseek-v4",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "analyzed"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 30, "completion_tokens": 3},
            })

        async with _loopback_upstream(upstream) as (port, captured):
            cfg = {
                "models": [{
                    "name": "claude-img-test",
                    "target": {"port": port, "model": "deepseek-v4"},
                }]
            }
            async with _proxy_env(cfg, targets=[]) as client:
                resp = await client.post("/v1/messages", json={
                    "model": "claude-img-test",
                    "max_tokens": 256,
                    "messages": [
                        {"role": "user", "content": [
                            {"type": "text", "text": "Inspect this screenshot"},
                            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}},
                        ]},
                        {"role": "assistant", "content": [
                            {"type": "tool_use", "id": "tu_99", "name": "capture", "input": {}},
                        ]},
                        {"role": "user", "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "tu_99",
                                "is_error": True,
                                "content": [
                                    {"type": "text", "text": "render failed"},
                                    {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "BBBB"}},
                                ],
                            },
                            {"type": "text", "text": "Please check the error image"},
                        ]},
                    ],
                })
                assert resp.status_code == 200, resp.text

            sent = json.loads(captured[0]["body"])
            msgs = sent["messages"]
            # msg 0: user with image_url
            assert msgs[0]["role"] == "user"
            assert any(p.get("type") == "image_url" and p["image_url"]["url"] == "data:image/png;base64,AAAA" for p in msgs[0]["content"])
            # msg 1: assistant tool_calls
            assert msgs[1]["role"] == "assistant"
            # msg 2: role="tool" with [Tool Error]
            assert msgs[2]["role"] == "tool"
            assert msgs[2]["tool_call_id"] == "tu_99"
            assert msgs[2]["content"].startswith("[Tool Error] render failed")
            # msg 3: trailing user message with tool_result image + user text
            assert msgs[3]["role"] == "user"
            assert isinstance(msgs[3]["content"], list)
            assert any(p.get("type") == "image_url" and p["image_url"]["url"] == "data:image/jpeg;base64,BBBB" for p in msgs[3]["content"])
            assert any(p.get("type") == "text" and "Please check the error image" in p["text"] for p in msgs[3]["content"])

    asyncio.run(run())


# ============================================================
# 4. 流式交错并行 tool_calls (index 0,1,0,1) + 重复 function.name + 末帧带 token
# ============================================================
def test_e2e_4_stream_interleaved_parallel_tools_and_final_token():
    async def run():
        chunks = [
            b'data: {"choices":[{"index":0,"delta":{"role":"assistant","content":"Calling "}}]}\r\n\r\n',
            b'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"call_0","type":"function","function":{"name":"alpha","arguments":"{\\"a\\":"}}]}}]}\r\n\r\n',
            b'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":1,"id":"call_1","type":"function","function":{"name":"beta","arguments":"{\\"b\\":"}}]}}]}\r\n\r\n',
            b'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"function":{"name":"alpha","arguments":"1}"}}]}}]}\r\n\r\n',
            b'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":1,"function":{"name":"beta","arguments":"2}"}}]}}]}\r\n\r\n',
            b'data: {"choices":[{"index":0,"delta":{"content":"done!"},"finish_reason":"tool_calls"}]}\r\n\r\n',
            b'data: {"choices":[],"usage":{"prompt_tokens":20,"completion_tokens":12}}\r\n\r\n',
            b'data: [DONE]\r\n\r\n',
        ]

        async def upstream(method, path, headers, body, writer):
            writer.write(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: text/event-stream\r\n"
                b"Connection: close\r\n\r\n"
            )
            await writer.drain()
            for ch in chunks:
                writer.write(ch)
                await writer.drain()
                await asyncio.sleep(0.002)
            writer.close()

        async with _loopback_upstream(upstream) as (port, _):
            cfg = {
                "models": [{
                    "name": "claude-stream-tools",
                    "target": {"port": port, "model": "deepseek-v4"},
                }]
            }
            async with _proxy_env(cfg, targets=[]) as client:
                resp = await client.post("/v1/messages", json={
                    "model": "claude-stream-tools",
                    "max_tokens": 256,
                    "stream": True,
                    "messages": [{"role": "user", "content": "run both tools"}],
                })
                assert resp.status_code == 200
                events = _parse_anthropic_sse(resp.content)

        ev_types = [ev for ev, _ in events]
        assert ev_types[0] == "message_start"
        assert ev_types[-1] == "message_stop"

        # 校验块索引单调且 start/stop 配对
        open_indices: set[int] = set()
        started_indices: list[int] = []
        text_out = []
        tool_blocks: dict[int, dict[str, Any]] = {}
        final_stop_reason = None

        for ev, data in events:
            if ev == "content_block_start":
                idx = data["index"]
                assert idx not in open_indices
                assert not started_indices or idx == started_indices[-1] + 1
                open_indices.add(idx)
                started_indices.append(idx)
                cb = data["content_block"]
                if cb["type"] == "tool_use":
                    tool_blocks[idx] = {"name": cb["name"], "parts": []}
            elif ev == "content_block_delta":
                idx = data["index"]
                assert idx in open_indices
                delta = data["delta"]
                if delta["type"] == "text_delta":
                    text_out.append(delta["text"])
                elif delta["type"] == "input_json_delta":
                    tool_blocks[idx]["parts"].append(delta["partial_json"])
            elif ev == "content_block_stop":
                idx = data["index"]
                assert idx in open_indices
                open_indices.remove(idx)
            elif ev == "message_delta":
                final_stop_reason = data["delta"].get("stop_reason")

        assert not open_indices, f"存在未关闭的块: {open_indices}"
        assert "".join(text_out) == "Calling done!", f"文本内容不符: {text_out}"
        assert len(tool_blocks) == 2
        parsed_tools = {
            tb["name"]: json.loads("".join(tb["parts"]))
            for tb in tool_blocks.values()
        }
        assert parsed_tools == {"alpha": {"a": 1}, "beta": {"b": 2}}, parsed_tools
        assert final_stop_reason == "tool_use"

    asyncio.run(run())


# ============================================================
# 5. reasoning/responsesModels 目标：effort="max"→"high"，剥离 temperature 与 top_k
# ============================================================
def test_e2e_5_reasoning_target_clamps_effort_and_strips_sampling():
    async def run():
        async def upstream(method, path, headers, body, writer):
            await _send_json_resp(writer, 200, {
                "id": "chatcmpl-reason",
                "model": "gpt-5.6-terra",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "42"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 1},
            })

        async with _loopback_upstream(upstream) as (port, captured):
            cfg = {
                "models": [{
                    "name": "claude-reason-alias",
                    "target": {"port": port, "model": "gpt-5.6-terra"},
                }]
            }
            targets = [{
                "label": "reason-target",
                "listenPort": port,
                "responsesModels": ["gpt-5.6-terra"],
            }]
            async with _proxy_env(cfg, targets=targets) as client:
                resp = await client.post("/v1/messages", json={
                    "model": "claude-reason-alias",
                    "max_tokens": 1024,
                    "temperature": 0.7,
                    "top_k": 40,
                    "output_config": {"effort": "max"},
                    "messages": [{"role": "user", "content": "compute"}],
                })
                assert resp.status_code == 200, resp.text

            sent = json.loads(captured[0]["body"])
            assert sent["reasoning_effort"] == "high", sent
            assert "temperature" not in sent, sent
            assert "top_k" not in sent, sent

    asyncio.run(run())


# ============================================================
# 6. passthrough /v1/messages：CRLF + message_start 立即刷新 + event:error + 200 JSON error + profile/auth
# ============================================================
def test_e2e_6_passthrough_crlf_immediate_flush_errors_and_profile():
    async def run():
        client_got_message_start = asyncio.Event()

        # 6a: CRLF SSE + message_start 立即刷新（上游等客户端收到 message_start 后才发后续帧）
        # 同时验证 supportsThinking=false 保留 output_config.format、保留 cache_control、
        # secretRef 注入并剥离客户端 x-api-key。
        async def upstream_slow_crlf(method, path, headers, body, writer):
            assert path == "/v1/messages"
            writer.write(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: text/event-stream\r\n"
                b"Connection: close\r\n\r\n"
            )
            writer.write(
                b'event: message_start\r\n'
                b'data: {"type":"message_start","message":{"id":"msg_crlf","role":"assistant","content":[]}}\r\n\r\n'
            )
            await writer.drain()
            # 死锁验证：若代理阻塞等 content_block_delta，此处会超时失败
            await asyncio.wait_for(client_got_message_start.wait(), timeout=2.0)
            writer.write(
                b'event: content_block_start\r\n'
                b'data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\r\n\r\n'
                b'event: content_block_delta\r\n'
                b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hi"}}\r\n\r\n'
                b'event: content_block_stop\r\n'
                b'data: {"type":"content_block_stop","index":0}\r\n\r\n'
                b'event: message_stop\r\n'
                b'data: {"type":"message_stop"}\r\n\r\n'
            )
            await writer.drain()
            writer.close()

        async with _loopback_upstream(upstream_slow_crlf) as (port, captured):
            cfg = {
                "models": [{
                    "name": "claude-passthrough",
                    "target": {"port": port, "model": "claude-upstream", "protocol": "messages"},
                }]
            }
            targets = [{
                "label": "pt-target",
                "listenPort": port,
                "secretRef": "pt_secret",
                "messagesProfile": {"supportsThinking": False},
            }]
            secrets = {"pt_secret": "sk-real-secret"}
            async with _proxy_env(cfg, targets=targets, secrets=secrets):
                collected = bytearray()

                def _on_chunk(ch: bytes):
                    collected.extend(ch)
                    if b"message_start" in collected and not client_got_message_start.is_set():
                        client_got_message_start.set()

                status_6a, _, _ = await _asgi_stream_post(
                    "/v1/messages",
                    {
                        "model": "claude-passthrough",
                        "max_tokens": 128,
                        "stream": True,
                        "cache_control": {"type": "ephemeral"},
                        "thinking": {"type": "enabled", "budget_tokens": 1024},
                        "output_config": {
                            "effort": "high",
                            "format": {"type": "json_schema", "schema": {"type": "object"}},
                        },
                        "messages": [{"role": "user", "content": "hello"}],
                    },
                    headers={"x-api-key": "dummy-client-key"},
                    on_body_chunk=_on_chunk,
                )
                assert status_6a == 200
                assert client_got_message_start.is_set(), "未在后续帧前立即收到 message_start"
                assert b'"text":"hi"' in collected

            sent_hdrs = captured[0]["headers"]
            assert sent_hdrs.get("authorization") == "Bearer sk-real-secret", sent_hdrs
            assert "x-api-key" not in sent_hdrs, sent_hdrs
            sent_body = json.loads(captured[0]["body"])
            assert sent_body.get("cache_control") == {"type": "ephemeral"}, sent_body
            assert "thinking" not in sent_body, sent_body
            assert sent_body.get("output_config") == {
                "format": {"type": "json_schema", "schema": {"type": "object"}}
            }, sent_body

        # 6b: 流首 CRLF event: error → 转换为非 2xx Anthropic 错误信封
        async def upstream_err_sse(method, path, headers, body, writer):
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n"
                b'event: error\r\ndata: {"type":"error","error":{"type":"overloaded_error","message":"busy now"}}\r\n\r\n'
            )
            await writer.drain()
            writer.close()

        async with _loopback_upstream(upstream_err_sse) as (port, _):
            cfg = {"models": [{"name": "claude-pt-err", "target": {"port": port, "model": "m", "protocol": "messages"}}]}
            async with _proxy_env(cfg, targets=[]) as client:
                r_err = await client.post("/v1/messages", json={
                    "model": "claude-pt-err",
                    "max_tokens": 64,
                    "stream": True,
                    "messages": [{"role": "user", "content": "hi"}],
                })
                assert r_err.status_code == 503, r_err.text
                err_json = r_err.json()
                assert err_json["type"] == "error"
                assert err_json["error"]["type"] == "overloaded_error"
                assert "busy now" in err_json["error"]["message"]

        # 6c: HTTP 200 非 SSE JSON 错误体 → 转换为非 2xx Anthropic JSONResponse
        async def upstream_200_json_err(method, path, headers, body, writer):
            await _send_json_resp(writer, 200, {
                "type": "error",
                "error": {"type": "rate_limit_error", "message": "rate limited inside 200"},
            })

        async with _loopback_upstream(upstream_200_json_err) as (port, _):
            cfg = {"models": [{"name": "claude-pt-200err", "target": {"port": port, "model": "m", "protocol": "messages"}}]}
            async with _proxy_env(cfg, targets=[]) as client:
                r_200err = await client.post("/v1/messages", json={
                    "model": "claude-pt-200err",
                    "max_tokens": 64,
                    "stream": True,
                    "messages": [{"role": "user", "content": "hi"}],
                })
                assert r_200err.status_code == 429, r_200err.text
                assert "application/json" in r_200err.headers.get("content-type", "")
                j = r_200err.json()
                assert j["type"] == "error"
                assert j["error"]["type"] == "rate_limit_error"

    asyncio.run(run())


# ============================================================
# 7. count_tokens 传入 Pydantic 块数组（system + messages + tools）返回准确计数（>20）
# ============================================================
def test_e2e_7_count_tokens_pydantic_block_arrays():
    async def run():
        async with _proxy_env({"models": []}) as client:
            resp = await client.post("/v1/messages/count_tokens", json={
                "model": "claude-sonnet-5",
                "system": [
                    {"type": "text", "text": "You are a thorough code reviewer checking edge cases and wire protocols."}
                ],
                "messages": [
                    {"role": "user", "content": [
                        {"type": "text", "text": "Please review all changes in server.py and verify error handling."}
                    ]},
                    {"role": "assistant", "content": [
                        {"type": "tool_use", "id": "tu_1", "name": "read_file", "input": {"path": "server.py"}}
                    ]},
                ],
                "tools": [{
                    "name": "read_file",
                    "description": "Read source file contents from disk",
                    "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}},
                }],
            })
            assert resp.status_code == 200, resp.text
            tokens = resp.json()["input_tokens"]
            assert tokens > 20, f"期望 count_tokens > 20，实到 {tokens}"

    asyncio.run(run())


# ============================================================
# 8. POST /v1/messages 携带 document / redacted_thinking / server_tool_use 成功返回 200（非 422）
# ============================================================
def test_e2e_8_extended_content_blocks_not_422():
    async def run():
        async def upstream(method, path, headers, body, writer):
            await _send_json_resp(writer, 200, {
                "id": "chatcmpl-ext",
                "model": "deepseek-v4",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "noted"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 2},
            })

        async with _loopback_upstream(upstream) as (port, captured):
            cfg = {"models": [{"name": "claude-ext-blocks", "target": {"port": port, "model": "deepseek-v4"}}]}
            async with _proxy_env(cfg, targets=[]) as client:
                resp = await client.post("/v1/messages", json={
                    "model": "claude-ext-blocks",
                    "max_tokens": 128,
                    "messages": [
                        {"role": "user", "content": [
                            {"type": "document", "source": {"type": "text", "data": "RFC 9110 HTTP Semantics"}},
                            {"type": "text", "text": "Summarize this document"},
                        ]},
                        {"role": "assistant", "content": [
                            {"type": "redacted_thinking", "data": "encrypted-blob"},
                            {"type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search", "input": {"query": "http"}},
                            {"type": "web_search_tool_result", "tool_use_id": "srvtoolu_1", "content": []},
                            {"type": "mcp_tool_use", "id": "mcp_1", "name": "docs", "server_name": "srv", "input": {}},
                            {"type": "text", "text": "Working on it."},
                        ]},
                        {"role": "user", "content": "Go ahead"},
                    ],
                })
                assert resp.status_code == 200, resp.text
                assert resp.json()["content"][0]["text"] == "noted"

            sent = json.loads(captured[0]["body"])
            assert "RFC 9110 HTTP Semantics" in sent["messages"][0]["content"]

    asyncio.run(run())


# ============================================================
# 9. X-Request-Id 回显与上游透传 + GET /v1/models/{alias}
# ============================================================
def test_e2e_9_request_id_and_get_model_by_alias():
    async def run():
        async def upstream(method, path, headers, body, writer):
            await _send_json_resp(writer, 200, {
                "id": "chatcmpl-rid",
                "model": "deepseek-v4",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "pong"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 4, "completion_tokens": 1},
            })

        async with _loopback_upstream(upstream) as (port, captured):
            cfg = {
                "models": [{
                    "name": "claude-sonnet-5",
                    "aliases": ["sonnet-fast", "org/sonnet-alias"],
                    "target": {"port": port, "model": "deepseek-v4"},
                }]
            }
            async with _proxy_env(cfg, targets=[]) as client:
                r_msg = await client.post(
                    "/v1/messages",
                    headers={"X-Request-Id": "e2e-trace-999"},
                    json={
                        "model": "sonnet-fast",
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "ping"}],
                    },
                )
                assert r_msg.status_code == 200, r_msg.text
                assert r_msg.headers.get("x-request-id") == "e2e-trace-999"
                assert captured[0]["headers"].get("x-request-id") == "e2e-trace-999"

                r_m1 = await client.get("/v1/models/sonnet-fast", headers={"X-Request-Id": "rid-m1"})
                assert r_m1.status_code == 200, r_m1.text
                assert r_m1.headers.get("x-request-id") == "rid-m1"
                m1 = r_m1.json()
                assert m1["id"] == "claude-sonnet-5"
                assert m1["type"] == "model"
                assert m1["display_name"]
                assert m1["created_at"]

                r_m2 = await client.get("/v1/models/org/sonnet-alias")
                assert r_m2.status_code == 200, r_m2.text
                assert r_m2.json()["id"] == "claude-sonnet-5"

                r_404 = await client.get("/v1/models/does-not-exist", headers={"X-Request-Id": "rid-404"})
                assert r_404.status_code == 404, r_404.text
                assert r_404.headers.get("x-request-id") == "rid-404"
                assert r_404.json()["type"] == "error"
                assert r_404.json()["error"]["type"] == "not_found_error"

    asyncio.run(run())


# ============================================================
# 10. Dashboard v2 静态资源挂载 & target 端口 /dashboard/* 反向代理
# ============================================================
def test_e2e_10_dashboard_static_mount_and_target_proxy():
    async def run():
        # 验证 dashboard_app 已挂载 /dashboard/static（check_dir=False 时未落盘文件返回 404 而非崩溃）
        dash_transport = httpx.ASGITransport(app=_srv.dashboard_app)
        async with httpx.AsyncClient(transport=dash_transport, base_url="http://127.0.0.1:8079") as dclient:
            r_miss = await dclient.get("/dashboard/static/nonexistent.js")
            assert r_miss.status_code == 404

        # 验证 target 端口 /dashboard 及 /dashboard/static/* 反向代理（含 ETag/Cache-Control/If-None-Match/304/404）
        async def mock_dash_backend(method, path, headers, body, writer):
            if path == "/dashboard/static/app.js":
                if headers.get("if-none-match") == '"v2-etag"':
                    writer.write(
                        b"HTTP/1.1 304 Not Modified\r\n"
                        b'ETag: "v2-etag"\r\n'
                        b"Cache-Control: public, max-age=3600\r\n"
                        b"Connection: close\r\n\r\n"
                    )
                    await writer.drain()
                    writer.close()
                    return
                js_bytes = b"console.log('dashboard v2');"
                writer.write(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: application/javascript; charset=utf-8\r\n"
                    b'ETag: "v2-etag"\r\n'
                    b"Cache-Control: public, max-age=3600\r\n"
                    b"Content-Length: " + str(len(js_bytes)).encode() + b"\r\n"
                    b"Connection: close\r\n\r\n" + js_bytes
                )
                await writer.drain()
                writer.close()
                return
            if path == "/dashboard":
                html = b"<html><body>dashboard</body></html>"
                writer.write(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: text/html; charset=utf-8\r\n"
                    b"Content-Length: " + str(len(html)).encode() + b"\r\n"
                    b"Connection: close\r\n\r\n" + html
                )
                await writer.drain()
                writer.close()
                return
            await _send_json_resp(writer, 404, {"detail": "Not Found"})

        async with _loopback_upstream(mock_dash_backend) as (dash_port, _):
            old_dash_port = _srv._DASHBOARD_PORT
            _srv._DASHBOARD_PORT = dash_port
            target = {
                "label": "e2e-dash-proxy",
                "listenPort": 0,
                "category": "free",
                "handler": "passthrough",
                "targetHost": "example.com",
            }
            target_srv = await asyncio.start_server(
                lambda r, w: _srv._handle_target_request(r, w, target),
                "127.0.0.1",
                0,
            )
            tport = target_srv.sockets[0].getsockname()[1]
            try:
                async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{tport}", trust_env=False) as client:
                    r_root = await client.get("/dashboard")
                    assert r_root.status_code == 200
                    assert b"dashboard" in r_root.content

                    r_js = await client.get("/dashboard/static/app.js?v=2")
                    assert r_js.status_code == 200
                    assert "application/javascript" in r_js.headers.get("content-type", "")
                    assert r_js.headers.get("etag") == '"v2-etag"'
                    assert r_js.headers.get("cache-control") == "public, max-age=3600"
                    assert r_js.content == b"console.log('dashboard v2');"

                    r_304 = await client.get("/dashboard/static/app.js", headers={"If-None-Match": '"v2-etag"'})
                    assert r_304.status_code == 304
                    assert r_304.headers.get("etag") == '"v2-etag"'

                    r_404 = await client.get("/dashboard/static/missing.css")
                    assert r_404.status_code == 404
            finally:
                _srv._DASHBOARD_PORT = old_dash_port
                target_srv.close()
                await target_srv.wait_closed()

    asyncio.run(run())


# ============================================================
# 11. Header x-reasoning-effort 在 OpenAI 翻译分支受 maxEffort / supportsEffortNone / temperature 剥离约束
# ============================================================
def test_e2e_11_header_effort_clamped_and_strips_sampling():
    async def run():
        async def upstream(method, path, headers, body, writer):
            await _send_json_resp(writer, 200, {
                "id": "chatcmpl-hdr-effort",
                "model": "gpt-5.6-terra",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2},
            })

        async with _loopback_upstream(upstream) as (port, captured):
            cfg = {
                "models": [
                    {
                        "name": "claude-hdr-max",
                        "target": {"port": port, "model": "gpt-5.6-terra"},
                    },
                    {
                        "name": "claude-hdr-no-none",
                        "target": {"port": port, "model": "claude-sonnet-4-6"},
                    },
                ]
            }
            targets = [{
                "label": "hdr-effort-target",
                "listenPort": port,
                "responsesModels": ["gpt-5.6-terra"],
                "messagesProfile": {
                    "maxEffort": "high",
                    "supportsEffortNone": False,
                    "stripTopPOnReasoning": True,
                },
            }]
            async with _proxy_env(cfg, targets=targets) as client:
                # 1) x-reasoning-effort: max is clamped to maxEffort="high" and strips temperature + top_p
                r1 = await client.post(
                    "/v1/messages",
                    headers={"x-reasoning-effort": "max"},
                    json={
                        "model": "claude-hdr-max",
                        "max_tokens": 256,
                        "temperature": 0.7,
                        "top_p": 0.9,
                        "messages": [{"role": "user", "content": "compute"}],
                    },
                )
                assert r1.status_code == 200, r1.text

                # 2) x-reasoning-effort: none overrides body effort="high", respects supportsEffortNone=False, preserves temperature
                r2 = await client.post(
                    "/v1/messages",
                    headers={"x-reasoning-effort": "none"},
                    json={
                        "model": "claude-hdr-no-none",
                        "max_tokens": 256,
                        "temperature": 0.4,
                        "output_config": {"effort": "high"},
                        "messages": [{"role": "user", "content": "hi"}],
                    },
                )
                assert r2.status_code == 200, r2.text

            sent1 = json.loads(captured[0]["body"])
            assert sent1["reasoning_effort"] == "high", sent1
            assert "temperature" not in sent1, sent1
            assert "top_p" not in sent1, sent1

            sent2 = json.loads(captured[1]["body"])
            assert "reasoning_effort" not in sent2, sent2
            assert sent2["temperature"] == 0.4, sent2

    asyncio.run(run())


# ============================================================
# 12. Claude CLI (?beta=true) 多轮 tool_use/tool_result + cache_control + stop 上限 + output_config.format + usage
# ============================================================
def test_e2e_12_claude_cli_beta_query_and_multiturn_tools_cache():
    async def run():
        async def upstream(method, path, headers, body, writer):
            await _send_json_resp(writer, 200, {
                "id": "chatcmpl-cli-12",
                "model": "deepseek-v4",
                "choices": [{
                    "index": 0,
                    "message": {"role": "assistant", "content": '{"summary": "done"}'},
                    "finish_reason": "stop",
                }],
                "usage": {
                    "prompt_tokens": 120,
                    "completion_tokens": 18,
                    "prompt_tokens_details": {
                        "cached_tokens": 80,
                        "cache_creation_input_tokens": 10,
                    },
                },
            })

        async with _loopback_upstream(upstream) as (port, captured):
            cfg = {
                "models": [{
                    "name": "claude-cli-e2e",
                    "target": {"port": port, "model": "deepseek-v4"},
                }]
            }
            async with _proxy_env(cfg, targets=[]) as client:
                resp = await client.post(
                    "/v1/messages?beta=true",
                    headers={
                        "anthropic-version": "2023-06-01",
                        "anthropic-beta": "claude-code-20250219,prompt-caching-2024-07-31",
                        "user-agent": "claude-cli/2.1.358 (external, cli)",
                    },
                    json={
                        "model": "claude-cli-e2e",
                        "max_tokens": 1024,
                        "system": [
                            {
                                "type": "text",
                                "text": "You are Claude Code.",
                                "cache_control": {"type": "ephemeral"},
                            },
                            {"type": "text", "text": "Respond concisely."},
                        ],
                        "tools": [
                            {
                                "name": "read_file",
                                "description": "Read a workspace file",
                                "input_schema": {
                                    "type": "object",
                                    "properties": {"path": {"type": "string"}},
                                    "required": ["path"],
                                },
                                "cache_control": {"type": "ephemeral"},
                            },
                            {
                                "name": "inspect_image",
                                "description": "Inspect UI screenshot",
                                "input_schema": {
                                    "type": "object",
                                    "properties": {"target": {"type": "string"}},
                                },
                            },
                        ],
                        "tool_choice": {"type": "auto", "disable_parallel_tool_use": True},
                        "stop_sequences": ["STOP_1", "STOP_2", "STOP_3", "STOP_4", "STOP_5", "STOP_6"],
                        "metadata": {"user_id": "user_cli21358_account_acct1_session_sess1"},
                        "output_config": {
                            "format": {
                                "type": "json_schema",
                                "name": "cli_summary",
                                "strict": True,
                                "schema": {
                                    "type": "object",
                                    "properties": {"summary": {"type": "string"}},
                                    "required": ["summary"],
                                },
                            }
                        },
                        "messages": [
                            {
                                "role": "user",
                                "content": [
                                    {
                                        "type": "text",
                                        "text": "Read missing.txt and inspect screenshot",
                                        "cache_control": {"type": "ephemeral"},
                                    }
                                ],
                            },
                            {
                                "role": "assistant",
                                "content": [
                                    {
                                        "type": "tool_use",
                                        "id": "toolu_err_1",
                                        "name": "read_file",
                                        "input": {"path": "/tmp/missing.txt"},
                                    },
                                    {
                                        "type": "tool_use",
                                        "id": "toolu_img_2",
                                        "name": "inspect_image",
                                        "input": {"target": "screen.png"},
                                    },
                                ],
                            },
                            {
                                "role": "user",
                                "content": [
                                    {
                                        "type": "tool_result",
                                        "tool_use_id": "toolu_err_1",
                                        "is_error": True,
                                        "content": "ENOENT: file not found",
                                    },
                                    {
                                        "type": "tool_result",
                                        "tool_use_id": "toolu_img_2",
                                        "cache_control": {"type": "ephemeral"},
                                        "content": [
                                            {"type": "text", "text": "screenshot ok"},
                                            {
                                                "type": "image",
                                                "source": {
                                                    "type": "base64",
                                                    "media_type": "image/png",
                                                    "data": "iVBORw0KGgo=",
                                                },
                                            },
                                        ],
                                    },
                                    {"type": "text", "text": "Return JSON summary."},
                                ],
                            },
                        ],
                    },
                )
                assert resp.status_code == 200, resp.text
                body = resp.json()

            sent = json.loads(captured[0]["body"])
            assert "system" not in sent, sent
            msgs = sent["messages"]
            assert msgs[0]["role"] == "system", msgs[0]
            assert "You are Claude Code." in msgs[0]["content"]
            assert "Respond concisely." in msgs[0]["content"]
            assert sent["parallel_tool_calls"] is False, sent
            assert len(sent["stop"]) == 4, sent["stop"]
            assert sent["stop"] == ["STOP_1", "STOP_2", "STOP_3", "STOP_4"], sent["stop"]
            assert "user" not in sent, sent
            assert sent["response_format"] == {
                "type": "json_schema",
                "json_schema": {
                    "name": "cli_summary",
                    "schema": {
                        "type": "object",
                        "properties": {"summary": {"type": "string"}},
                        "required": ["summary"],
                    },
                    "strict": True,
                },
            }, sent

            tool_msgs = [m for m in msgs if m.get("role") == "tool"]
            assert len(tool_msgs) == 2, msgs
            err_msg = next(m for m in tool_msgs if m["tool_call_id"] == "toolu_err_1")
            assert err_msg["content"].startswith("[Tool Error] ENOENT: file not found"), err_msg
            img_tool_msg = next(m for m in tool_msgs if m["tool_call_id"] == "toolu_img_2")
            assert img_tool_msg["content"] == "screenshot ok", img_tool_msg

            trailing = msgs[-1]
            assert trailing["role"] == "user", trailing
            assert isinstance(trailing["content"], list), trailing
            assert any(
                p.get("type") == "image_url"
                and p["image_url"]["url"] == "data:image/png;base64,iVBORw0KGgo="
                for p in trailing["content"]
            ), trailing
            assert any(
                p.get("type") == "text" and "Return JSON summary." in p["text"]
                for p in trailing["content"]
            ), trailing

            assert body["stop_reason"] == "end_turn", body
            assert body["content"] == [{"type": "text", "text": '{"summary": "done"}'}], body
            assert body["usage"] == {
                "input_tokens": 30,
                "output_tokens": 18,
                "cache_read_input_tokens": 80,
                "cache_creation_input_tokens": 10,
            }, body["usage"]

    asyncio.run(run())


# ============================================================
# 13. 流式 tool_calls 复用 index=0 + 无 finish_reason/[DONE] 直接断流 EOF 收尾
# ============================================================
def test_e2e_13_streaming_reused_tool_index_and_abrupt_eof():
    async def run():
        chunks = [
            b'data: {"choices":[{"index":0,"delta":{"role":"assistant","tool_calls":[{"index":0,"id":"call_reuse_1","type":"function","function":{"name":"read_file","arguments":"{\\"path\\":"}}]}}]}\r\n\r\n',
            b'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"function":{"arguments":"\\"src/app.py\\"}"}}]}}]}\r\n\r\n',
            b'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"call_reuse_2","type":"function","function":{"name":"grep_search","arguments":"{\\"query\\":"}}]}}]}\r\n\r\n',
            b'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"function":{"arguments":"\\"main\\"}"}}]}}]}\r\n\r\n',
        ]

        async def upstream(method, path, headers, body, writer):
            writer.write(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: text/event-stream\r\n"
                b"Connection: close\r\n\r\n"
            )
            await writer.drain()
            for ch in chunks:
                writer.write(ch)
                await writer.drain()
                await asyncio.sleep(0.002)
            # Abrupt EOF without finish_reason or [DONE]
            writer.close()
            await writer.wait_closed()

        async with _loopback_upstream(upstream) as (port, _):
            cfg = {
                "models": [{
                    "name": "claude-stream-reuse",
                    "target": {"port": port, "model": "deepseek-v4"},
                }]
            }
            async with _proxy_env(cfg, targets=[]) as client:
                resp = await asyncio.wait_for(
                    client.post("/v1/messages", json={
                        "model": "claude-stream-reuse",
                        "max_tokens": 256,
                        "stream": True,
                        "tools": [
                            {"name": "read_file", "input_schema": {"type": "object"}},
                            {"name": "grep_search", "input_schema": {"type": "object"}},
                        ],
                        "messages": [{"role": "user", "content": "inspect app"}],
                    }),
                    timeout=5.0,
                )
                assert resp.status_code == 200, resp.text
                events = _parse_anthropic_sse(resp.content)

        ev_types = [ev for ev, _ in events]
        assert ev_types[0] == "message_start", ev_types
        assert "message_delta" in ev_types, ev_types
        assert ev_types[-2:] == ["message_delta", "message_stop"], ev_types

        open_indices: set[int] = set()
        started_indices: list[int] = []
        tool_blocks: list[dict[str, Any]] = []
        by_idx: dict[int, dict[str, Any]] = {}

        for ev, data in events:
            if ev == "content_block_start":
                idx = data["index"]
                assert idx not in open_indices
                assert not started_indices or idx == started_indices[-1] + 1
                open_indices.add(idx)
                started_indices.append(idx)
                cb = data["content_block"]
                assert cb["type"] == "tool_use", cb
                entry = {"id": cb["id"], "name": cb["name"], "parts": []}
                tool_blocks.append(entry)
                by_idx[idx] = entry
            elif ev == "content_block_delta":
                idx = data["index"]
                assert idx in open_indices
                assert data["delta"]["type"] == "input_json_delta"
                by_idx[idx]["parts"].append(data["delta"]["partial_json"])
            elif ev == "content_block_stop":
                idx = data["index"]
                assert idx in open_indices
                open_indices.remove(idx)

        assert not open_indices, f"unclosed blocks: {open_indices}"
        assert len(tool_blocks) == 2, tool_blocks
        assert tool_blocks[0]["id"] == "call_reuse_1"
        assert tool_blocks[0]["name"] == "read_file"
        assert json.loads("".join(tool_blocks[0]["parts"])) == {"path": "src/app.py"}
        assert tool_blocks[1]["id"] == "call_reuse_2"
        assert tool_blocks[1]["name"] == "grep_search"
        assert json.loads("".join(tool_blocks[1]["parts"])) == {"query": "main"}

    asyncio.run(run())


# ============================================================
# 14. 流式请求遇上游 HTTP 429：返回 Anthropic rate_limit_error 信封、Retry-After、X-Request-Id 并脱敏 Bearer secret
# ============================================================
def test_e2e_14_stream_upstream_429_redacts_secret_and_anthropic_envelope():
    async def run():
        async def upstream(method, path, headers, body, writer):
            payload = json.dumps({
                "error": {
                    "message": "Rate limit reached for Authorization: Bearer sk-e2e-leak-7777; slow down",
                    "type": "rate_limit_error",
                    "code": "rate_limit_exceeded",
                }
            }).encode("utf-8")
            writer.write(
                b"HTTP/1.1 429 Too Many Requests\r\n"
                b"Content-Type: application/json\r\n"
                b"Retry-After: 7\r\n"
                + f"Content-Length: {len(payload)}\r\n".encode("utf-8")
                + b"Connection: close\r\n\r\n"
                + payload
            )
            await writer.drain()
            writer.close()

        async with _loopback_upstream(upstream) as (port, captured):
            cfg = {
                "models": [{
                    "name": "claude-429-redact",
                    "target": {"port": port, "model": "deepseek-v4"},
                }]
            }
            async with _proxy_env(cfg, targets=[]) as client:
                resp = await client.post("/v1/messages", json={
                    "model": "claude-429-redact",
                    "max_tokens": 128,
                    "stream": True,
                    "messages": [{"role": "user", "content": "hello"}],
                })

                assert resp.status_code == 429, resp.text
                assert "application/json" in resp.headers.get("content-type", "")
                assert resp.headers.get("retry-after") == "7", dict(resp.headers)
                assert resp.headers.get("x-request-id"), dict(resp.headers)
                assert "sk-e2e-leak-7777" not in resp.text, resp.text

                err_body = resp.json()
                assert err_body["type"] == "error", err_body
                assert err_body["error"]["type"] == "rate_limit_error", err_body
                assert "[REDACTED]" in err_body["error"]["message"], err_body

            sent = json.loads(captured[0]["body"])
            assert sent["stream"] is True, sent

    asyncio.run(run())


# ============================================================
# 15. 上游 400 context-window 错误（流式与非流式）归一化为 Claude Code 可触发自动压缩的 "prompt is too long: ..."
# ============================================================
def test_e2e_15_context_length_exceeded_normalized_to_prompt_too_long():
    async def run():
        ghe_body = {
            "error": {
                "code": "invalid_request_body",
                "message": "Your input exceeds the context window of this model. Please adjust your input and try again.",
            }
        }
        already_prefixed_body = {
            "error": {
                "code": "context_length_exceeded",
                "message": "prompt is too long: 210000 tokens > 200000 maximum",
            }
        }

        async def upstream_ghe(method, path, headers, body, writer):
            await _send_json_resp(writer, 400, ghe_body)

        async with _loopback_upstream(upstream_ghe) as (port, _):
            cfg = {
                "models": [{
                    "name": "claude-ctx-overflow",
                    "target": {"port": port, "model": "gpt-5.4"},
                }]
            }
            async with _proxy_env(cfg, targets=[]) as client:
                for stream_flag in (False, True):
                    resp = await client.post("/v1/messages", json={
                        "model": "claude-ctx-overflow",
                        "max_tokens": 128,
                        "stream": stream_flag,
                        "messages": [{"role": "user", "content": "huge prompt"}],
                    })
                    assert resp.status_code == 400, f"stream={stream_flag}: {resp.status_code} {resp.text}"
                    assert resp.headers.get("x-proxy-error-class") == "context_length_exceeded", dict(resp.headers)
                    parsed = resp.json()
                    assert parsed["type"] == "error", parsed
                    assert parsed["error"]["type"] == "invalid_request_error", parsed
                    msg = parsed["error"]["message"]
                    assert msg.lower().startswith("prompt is too long"), parsed
                    assert "exceeds the context window" in msg, parsed
                    assert msg.lower().count("prompt is too long") == 1, parsed

        async def upstream_prefixed(method, path, headers, body, writer):
            await _send_json_resp(writer, 400, already_prefixed_body)

        async with _loopback_upstream(upstream_prefixed) as (port, _):
            cfg = {
                "models": [{
                    "name": "claude-ctx-prefixed",
                    "target": {"port": port, "model": "gpt-5.4"},
                }]
            }
            async with _proxy_env(cfg, targets=[]) as client:
                resp = await client.post("/v1/messages", json={
                    "model": "claude-ctx-prefixed",
                    "max_tokens": 128,
                    "stream": True,
                    "messages": [{"role": "user", "content": "huge prompt"}],
                })
                assert resp.status_code == 400, resp.text
                assert resp.headers.get("x-proxy-error-class") == "context_length_exceeded", dict(resp.headers)
                parsed = resp.json()
                assert parsed["type"] == "error", parsed
                assert parsed["error"]["type"] == "invalid_request_error", parsed
                msg = parsed["error"]["message"]
                assert msg == "prompt is too long: 210000 tokens > 200000 maximum", parsed
                assert msg.lower().count("prompt is too long") == 1, parsed

    asyncio.run(run())


# ============================================================
# 16. 8081 OpenAI 翻译分支透传 x-conversation-id / x-opencode-session 并从 metadata.user_id 推导 x-session-id
# ============================================================
def test_e2e_16_session_and_conversation_header_propagation():
    import hashlib

    async def run():
        async def upstream(method, path, headers, body, writer):
            await _send_json_resp(writer, 200, {
                "id": "chatcmpl-sess",
                "model": "deepseek-v4",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2},
            })

        async with _loopback_upstream(upstream) as (port, captured):
            cfg = {
                "models": [{
                    "name": "claude-sess-test",
                    "target": {"port": port, "model": "deepseek-v4"},
                }]
            }
            async with _proxy_env(cfg, targets=[]) as client:
                # Case 1: short user_id (<=64) + x-conversation-id + x-opencode-session, no x-session-id
                short_uid = "user_short_12345"
                r1 = await client.post(
                    "/v1/messages",
                    headers={
                        "x-conversation-id": "conv-abc-1",
                        "x-opencode-session": "oc-sess-99",
                    },
                    json={
                        "model": "claude-sess-test",
                        "max_tokens": 64,
                        "metadata": {"user_id": short_uid},
                        "messages": [{"role": "user", "content": "hi"}],
                    },
                )
                assert r1.status_code == 200, r1.text

                # Case 2: long user_id (>64) -> sha256 hex
                long_uid = "u_" + ("x" * 80)
                r2 = await client.post(
                    "/v1/messages",
                    json={
                        "model": "claude-sess-test",
                        "max_tokens": 64,
                        "metadata": {"user_id": long_uid},
                        "messages": [{"role": "user", "content": "hi"}],
                    },
                )
                assert r2.status_code == 200, r2.text

                # Case 3: explicit x-session-id takes precedence over metadata.user_id
                r3 = await client.post(
                    "/v1/messages",
                    headers={"x-session-id": "explicit-sid-777"},
                    json={
                        "model": "claude-sess-test",
                        "max_tokens": 64,
                        "metadata": {"user_id": short_uid},
                        "messages": [{"role": "user", "content": "hi"}],
                    },
                )
                assert r3.status_code == 200, r3.text

            assert len(captured) == 3
            h1 = captured[0]["headers"]
            assert h1.get("x-conversation-id") == "conv-abc-1", h1
            assert h1.get("x-opencode-session") == "oc-sess-99", h1
            assert h1.get("x-session-id") == short_uid, h1

            h2 = captured[1]["headers"]
            assert h2.get("x-session-id") == hashlib.sha256(long_uid.encode("utf-8")).hexdigest(), h2

            h3 = captured[2]["headers"]
            assert h3.get("x-session-id") == "explicit-sid-777", h3

    asyncio.run(run())


# ============================================================
# 17. passthrough 200 peek 嵌错误（含 context_window_exceeded）补全 "prompt is too long: " 且不重复前缀
# ============================================================
def test_e2e_17_passthrough_peek_context_length_prompt_too_long():
    async def run():
        async def upstream_unprefixed(method, path, headers, body, writer):
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n"
                b'event: error\r\ndata: {"type":"error","error":{"type":"invalid_request_error","message":"context_window_exceeded: input exceeds model limit"}}\r\n\r\n'
            )
            await writer.drain()
            writer.close()

        async def upstream_prefixed(method, path, headers, body, writer):
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n"
                b'event: error\r\ndata: {"type":"error","error":{"type":"invalid_request_error","message":"prompt is too long: 210000 > 200000"}}\r\n\r\n'
            )
            await writer.drain()
            writer.close()

        async with _loopback_upstream(upstream_unprefixed) as (port, _):
            cfg = {"models": [{"name": "claude-pt-ctx", "target": {"port": port, "model": "m", "protocol": "messages"}}]}
            async with _proxy_env(cfg, targets=[]) as client:
                r1 = await client.post("/v1/messages", json={
                    "model": "claude-pt-ctx",
                    "max_tokens": 64,
                    "stream": True,
                    "messages": [{"role": "user", "content": "hi"}],
                })
                assert r1.status_code == 400, r1.text
                b1 = r1.json()
                assert b1["error"]["message"] == "prompt is too long: context_window_exceeded: input exceeds model limit", b1

        async with _loopback_upstream(upstream_prefixed) as (port, _):
            cfg = {"models": [{"name": "claude-pt-ctx-pref", "target": {"port": port, "model": "m", "protocol": "messages"}}]}
            async with _proxy_env(cfg, targets=[]) as client:
                r2 = await client.post("/v1/messages", json={
                    "model": "claude-pt-ctx-pref",
                    "max_tokens": 64,
                    "stream": True,
                    "messages": [{"role": "user", "content": "hi"}],
                })
                assert r2.status_code == 400, r2.text
                b2 = r2.json()
                assert b2["error"]["message"] == "prompt is too long: 210000 > 200000", b2
                assert b2["error"]["message"].lower().count("prompt is too long") == 1, b2

    asyncio.run(run())


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    passed = 0
    failed = 0
    for fn in tests:
        try:
            fn()
            passed += 1
            print(f"PASS {fn.__name__}")
        except Exception as exc:
            failed += 1
            print(f"FAIL {fn.__name__}: {exc!r}")
    print(f"\n{passed}/{len(tests)} passed")
    return 1 if failed else 0


# ============================================================
# 18. 8081 models[] 可选窗口字段 + extraHeaders + 流超时 600s + 空闲 SSE ping
# ============================================================
def test_e2e_18_model_window_extra_headers_and_idle_ping():
    async def run():
        async def upstream(method, path, headers, body, writer):
            # 先立即回响应头，再空闲 0.2s 后发 body，触发翻译流分支的空闲 ping
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n")
            await writer.drain()
            await asyncio.sleep(0.2)
            writer.write(
                b'data: {"id":"c1","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":"hi"},"finish_reason":null}]}\r\n\r\n'
                b'data: {"id":"c1","object":"chat.completion.chunk","choices":[{"index":0,"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":2,"completion_tokens":1}}\r\n\r\n'
                b"data: [DONE]\r\n\r\n"
            )
            await writer.drain()
            writer.close()

        orig_send = _srv._retry_upstream_send
        seen_timeouts = []

        async def spy_send(client, req, stream=False, label=""):
            seen_timeouts.append((req.extensions.get("timeout") or {}).get("read"))
            return await orig_send(client, req, stream=stream, label=label)

        async with _loopback_upstream(upstream) as (port, captured):
            cfg = {"models": [{
                "name": "claude-sonnet-5",
                "aliases": ["sonnet-w"],
                "target": {"port": port, "model": "gpt-6.1-terra"},
                "contextWindow": 400000, "maxOutputTokens": 128000,
                "extraHeaders": {"X-Model-Extra": "terra-1"},
            }]}
            with patch.object(_srv, "_ANTHROPIC_SSE_IDLE_PING_SECONDS", 0.05), \
                 patch.object(_srv, "_retry_upstream_send", spy_send):
                async with _proxy_env(cfg, targets=[]) as client:
                    r = await client.post("/v1/messages", json={
                        "model": "sonnet-w", "max_tokens": 64, "stream": True,
                        "messages": [{"role": "user", "content": "ping"}],
                    })
                    assert r.status_code == 200, r.text
                    assert "event: ping" in r.text, r.text
                    assert "message_stop" in r.text, r.text
                    assert seen_timeouts == [600.0], seen_timeouts
                    assert captured[0]["headers"].get("x-model-extra") == "terra-1", captured[0]["headers"]
                    assert "x-github-api-version" not in {k.lower() for k in captured[0]["headers"]}
                    rm = await client.get("/v1/models/sonnet-w")
                    assert rm.status_code == 200, rm.text
                    body_m = rm.json()
                    assert body_m["context_window"] == 400000 and body_m["max_input_tokens"] == 400000, body_m
                    assert body_m["max_tokens"] == 128000, body_m

    asyncio.run(run())


if __name__ == "__main__":
    sys.exit(main())
