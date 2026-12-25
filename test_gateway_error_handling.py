"""
test_gateway_error_handling.py — Wave 1 统一转发引擎错误码归一化测试（脚本式，无 pytest）
用法: python test_gateway_error_handling.py

覆盖 Todo 1-3 的全部行为验证场景：
1. ConnectError → 502
2. ConnectTimeout → 502
3. ReadTimeout → 504
4. RemoteProtocolError 不抛 NameError
5. body 嵌错误码改写 (200 → 504)
6. 防误报-合法 choices (200 保持 200)
7. 防误报-上游非 200 (500 不被 body 覆盖)
8. 流中途断连 (headers 已提交) → 单次状态行 + warning
9. 正常流不受影响
10. /api/* 流式代理路径中途断连，只返回一个状态行
"""
import asyncio
import json
import sys
import socket
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).parent))

import server
import httpx

passed = 0
failed = 0


# ─── 工具函数 ───

def find_free_port():
    """获取一个随机可用端口"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def make_target(upstream_port, label="test-target", handler="passthrough", category="free", **overrides):
    """构造最小可用的 target 字典"""
    target = {
        "label": label,
        "listenPort": find_free_port(),
        "category": category,
        "handler": handler,
        "targetHost": "127.0.0.1",
        "targetPort": upstream_port,
        "targetProtocol": "http",
        "routePrefix": "",
        "models": [],
        "secretRef": None,
        "apikeyEnv": None,
        "apikey": None,
        "enabled": True,
    }
    target.update(overrides)
    return target


def make_request(stream=False, model="test-model"):
    """构造最小 HTTP 请求"""
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": "hi"}],
        "stream": stream
    }).encode()
    req = (
        b"POST /v1/chat/completions HTTP/1.1\r\n"
        b"Host: 127.0.0.1\r\n"
        b"Content-Type: application/json\r\n"
        b"Content-Length: " + str(len(body)).encode() + b"\r\n"
        b"\r\n" + body
    )
    return req


async def run_target(target, request_bytes, timeout=10.0):
    """
    起监听端口，把 _handle_target_request 作为 connection handler，
    client 发请求读响应
    """
    captured = {}

    async def handle(reader, writer):
        try:
            await server._handle_target_request(reader, writer, target)
        except Exception as e:
            captured["handler_exc"] = e
        finally:
            try:
                writer.close()
            except Exception:
                pass

    srv = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = srv.sockets[0].getsockname()[1]
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(request_bytes)
        await writer.drain()
        resp = await asyncio.wait_for(reader.read(), timeout)
        writer.close()
        await writer.wait_closed()
    finally:
        srv.close()
        await srv.wait_closed()
    return resp, captured


async def start_mock_upstream(handler_coro, port=None):
    """启动 mock 上游 HTTP 服务器，返回 (server, port)"""
    if port is None:
        port = find_free_port()

    async def handle(reader, writer):
        try:
            await handler_coro(reader, writer)
        except Exception:
            pass
        finally:
            try:
                writer.close()
            except Exception:
                pass

    srv = await asyncio.start_server(handle, "127.0.0.1", port)
    return srv, port


# ─── Mock 上游处理器 ───

async def mock_upstream_connect_refused(reader, writer):
    """上游拒绝连接（端口无监听）"""
    writer.close()


async def mock_upstream_accept_then_close(reader, writer):
    """接受连接后立即关闭（模拟 ConnectError）"""
    writer.close()


async def mock_upstream_send_headers_only(reader, writer):
    """发送响应头但不发 body（触发 ReadTimeout）"""
    await reader.read(1024)
    writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n")
    await writer.drain()
    await asyncio.sleep(10)


async def mock_upstream_partial_chunked_then_close(reader, writer):
    """发送部分 chunked body 后关闭（触发 RemoteProtocolError）"""
    await reader.read(1024)
    writer.write(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n")
    writer.write(b"5\r\nhello\r\n")
    await writer.drain()
    writer.close()


async def mock_upstream_200_with_error_envelope(reader, writer):
    """返回 200 但 body 嵌错误码"""
    await reader.read(1024)
    body = json.dumps({
        "code": 504,
        "message": "Upstream idle timeout exceeded",
        "metadata": {"error_type": "timeout"}
    }).encode()
    resp = (
        b"HTTP/1.1 200 OK\r\n"
        b"Content-Type: application/json\r\n"
        b"Content-Length: " + str(len(body)).encode() + b"\r\n"
        b"\r\n" + body
    )
    writer.write(resp)
    await writer.drain()
    writer.close()


async def mock_upstream_200_with_choices(reader, writer):
    """返回正常 chat completion (含 choices 和 object)"""
    await reader.read(1024)
    body = json.dumps({
        "id": "chatcmpl-123",
        "object": "chat.completion",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}}],
        "code": 200
    }).encode()
    resp = (
        b"HTTP/1.1 200 OK\r\n"
        b"Content-Type: application/json\r\n"
        b"Content-Length: " + str(len(body)).encode() + b"\r\n"
        b"\r\n" + body
    )
    writer.write(resp)
    await writer.drain()
    writer.close()


async def mock_upstream_500_with_error_envelope(reader, writer):
    """返回 500 且 body 嵌错误码"""
    await reader.read(1024)
    body = json.dumps({
        "code": 504,
        "message": "Upstream idle timeout exceeded"
    }).encode()
    resp = (
        b"HTTP/1.1 500 Internal Server Error\r\n"
        b"Content-Type: application/json\r\n"
        b"Content-Length: " + str(len(body)).encode() + b"\r\n"
        b"\r\n" + body
    )
    writer.write(resp)
    await writer.drain()
    writer.close()


async def mock_upstream_stream_then_close(reader, writer):
    """流式响应：发送 headers + 2 个 SSE chunk 后关闭（不发 [DONE]）"""
    await reader.read(1024)
    writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n")
    writer.write(b"data: {\"a\":1}\n\n")
    writer.write(b"data: {\"b\":2}\n\n")
    await writer.drain()
    writer.close()


async def mock_upstream_normal_stream(reader, writer):
    """正常完整流式响应"""
    await reader.read(1024)
    writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n")
    writer.write(b"data: {\"choices\":[{\"delta\":{\"content\":\"Hello\"}}]}\n\n")
    writer.write(b"data: {\"choices\":[{\"delta\":{\"content\":\" world\"}}]}\n\n")
    writer.write(b"data: [DONE]\n\n")
    await writer.drain()
    writer.close()


async def mock_upstream_api_sse_then_close(reader, writer):
    """/api/* 路径的 SSE 响应后断连"""
    await reader.read(1024)
    writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n")
    writer.write(b"c\r\ndata: test\n\n\r\n")
    await writer.drain()
    writer.close()


# ─── 测试用例 (每个都是 async 函数) ───

async def test_1_connect_error_502():
    """ConnectError → 502：mock 上游端口无监听"""
    global passed, failed
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            target = make_target(sock.getsockname()[1], label="test-connect-error")
            req = make_request(stream=False)
            with patch.object(server, "_UPSTREAM_RETRY_BACKOFF_BASE", 0):
                resp, captured = await run_target(target, req, timeout=5.0)

        assert b"HTTP/1.1 502" in resp, f"Expected 502, got: {resp[:200]}"
        print(f"PASS test_1_connect_error_502")
        passed += 1
    except AssertionError as e:
        print(f"FAIL test_1_connect_error_502: {e}")
        failed += 1
    except Exception as e:
        print(f"ERROR test_1_connect_error_502: {e}")
        failed += 1


async def test_2_connect_timeout_502():
    """ConnectTimeout → 502：模拟连接超时并验证重试。"""
    global passed, failed
    try:
        target = make_target(find_free_port(), label="test-connect-timeout", allowInternal=True)
        req = make_request(stream=False)
        send = AsyncMock(side_effect=httpx.ConnectTimeout("simulated connect timeout"))
        with patch.object(httpx.AsyncClient, "send", send), patch.object(server, "_UPSTREAM_RETRY_BACKOFF_BASE", 0):
            resp, captured = await run_target(target, req, timeout=5.0)

        assert b"HTTP/1.1 502" in resp, f"Expected 502, got: {resp[:200]}"
        assert send.await_count == server._UPSTREAM_MAX_RETRIES + 1, send.await_count
        print(f"PASS test_2_connect_timeout_502")
        passed += 1
    except AssertionError as e:
        print(f"FAIL test_2_connect_timeout_502: {e}")
        failed += 1
    except Exception as e:
        print(f"ERROR test_2_connect_timeout_502: {e}")
        failed += 1
async def test_3_read_timeout_504():
    """ReadTimeout → 504：mock 上游发送头但不发 body"""
    global passed, failed
    original_timeout = server._TARGET_HTTPX_TIMEOUT
    try:
        server._TARGET_HTTPX_TIMEOUT = httpx.Timeout(read=1.0, connect=1.0, write=300.0, pool=300.0)

        upstream_srv, upstream_port = await start_mock_upstream(mock_upstream_send_headers_only)
        try:
            target = make_target(upstream_port, label="test-read-timeout")
            req = make_request(stream=False)

            resp, captured = await run_target(target, req, timeout=5.0)

            assert b"HTTP/1.1 504" in resp, f"Expected 504, got: {resp[:200]}"
            print(f"PASS test_3_read_timeout_504")
            passed += 1
        finally:
            upstream_srv.close()
            await upstream_srv.wait_closed()
    except AssertionError as e:
        print(f"FAIL test_3_read_timeout_504: {e}")
        failed += 1
    except Exception as e:
        print(f"ERROR test_3_read_timeout_504: {e}")
        failed += 1
    finally:
        server._TARGET_HTTPX_TIMEOUT = original_timeout


async def test_4_remote_protocol_error_no_nameerror():
    """RemoteProtocolError 不抛 NameError：部分 chunked 后断连"""
    global passed, failed
    original_timeout = server._TARGET_HTTPX_TIMEOUT
    try:
        server._TARGET_HTTPX_TIMEOUT = httpx.Timeout(read=2.0, connect=1.0, write=300.0, pool=300.0)

        upstream_srv, upstream_port = await start_mock_upstream(mock_upstream_partial_chunked_then_close)
        try:
            target = make_target(upstream_port, label="test-remote-protocol")
            req = make_request(stream=False)

            resp, captured = await run_target(target, req, timeout=5.0)

            handler_exc = captured.get("handler_exc")
            if handler_exc:
                assert "NameError" not in type(handler_exc).__name__, f"Got NameError: {handler_exc}"
                assert "httpcore" not in str(handler_exc), f"httpcore in exception: {handler_exc}"

            assert b"HTTP/1.1 502" in resp or len(resp) == 0, f"Expected 502 or empty, got: {resp[:200]}"
            print(f"PASS test_4_remote_protocol_error_no_nameerror")
            passed += 1
        finally:
            upstream_srv.close()
            await upstream_srv.wait_closed()
    except AssertionError as e:
        print(f"FAIL test_4_remote_protocol_error_no_nameerror: {e}")
        failed += 1
    except Exception as e:
        print(f"ERROR test_4_remote_protocol_error_no_nameerror: {e}")
        failed += 1
    finally:
        server._TARGET_HTTPX_TIMEOUT = original_timeout


async def test_5_body_embedded_error_rewrite():
    """body 嵌错误码改写：上游 200 + body {"code":504,...} → 客户端 504"""
    global passed, failed
    try:
        upstream_srv, upstream_port = await start_mock_upstream(mock_upstream_200_with_error_envelope)
        try:
            target = make_target(upstream_port, label="test-body-error")
            req = make_request(stream=False)

            resp, captured = await run_target(target, req, timeout=5.0)

            assert b"HTTP/1.1 504" in resp, f"Expected 504 status, got: {resp[:200]}"
            assert b"Gateway Timeout" in resp, f"Expected 'Gateway Timeout' reason, got: {resp[:200]}"
            expected_body = json.dumps({
                "code": 504,
                "message": "Upstream idle timeout exceeded",
                "metadata": {"error_type": "timeout"}
            }).encode()
            assert expected_body in resp, f"Body not preserved: {resp}"
            print(f"PASS test_5_body_embedded_error_rewrite")
            passed += 1
        finally:
            upstream_srv.close()
            await upstream_srv.wait_closed()
    except AssertionError as e:
        print(f"FAIL test_5_body_embedded_error_rewrite: {e}")
        failed += 1
    except Exception as e:
        print(f"ERROR test_5_body_embedded_error_rewrite: {e}")
        failed += 1


async def test_6_false_positive_choices():
    """防误报：合法 choices + object → 保持 200"""
    global passed, failed
    try:
        upstream_srv, upstream_port = await start_mock_upstream(mock_upstream_200_with_choices)
        try:
            target = make_target(upstream_port, label="test-false-positive")
            req = make_request(stream=False)

            resp, captured = await run_target(target, req, timeout=5.0)

            assert b"HTTP/1.1 200" in resp, f"Expected 200, got: {resp[:200]}"
            assert b"choices" in resp and b"chat.completion" in resp, f"Body modified: {resp}"
            print(f"PASS test_6_false_positive_choices")
            passed += 1
        finally:
            upstream_srv.close()
            await upstream_srv.wait_closed()
    except AssertionError as e:
        print(f"FAIL test_6_false_positive_choices: {e}")
        failed += 1
    except Exception as e:
        print(f"ERROR test_6_false_positive_choices: {e}")
        failed += 1


async def test_7_false_positive_upstream_not_200():
    """防误报：上游 500 + body 嵌 504 → 客户端 500 (不被覆盖)"""
    global passed, failed
    try:
        upstream_srv, upstream_port = await start_mock_upstream(mock_upstream_500_with_error_envelope)
        try:
            target = make_target(upstream_port, label="test-upstream-500")
            req = make_request(stream=False)

            resp, captured = await run_target(target, req, timeout=5.0)

            assert b"HTTP/1.1 500" in resp, f"Expected 500, got: {resp[:200]}"
            print(f"PASS test_7_false_positive_upstream_not_200")
            passed += 1
        finally:
            upstream_srv.close()
            await upstream_srv.wait_closed()
    except AssertionError as e:
        print(f"FAIL test_7_false_positive_upstream_not_200: {e}")
        failed += 1
    except Exception as e:
        print(f"ERROR test_7_false_positive_upstream_not_200: {e}")
        failed += 1


async def test_8_stream_abort_after_headers_sent():
    """流中途断连 (headers 已提交) → 单次状态行 + warning"""
    global passed, failed
    original_timeout = server._TARGET_HTTPX_TIMEOUT
    try:
        server._TARGET_HTTPX_TIMEOUT = httpx.Timeout(read=2.0, connect=1.0, write=300.0, pool=300.0)

        upstream_srv, upstream_port = await start_mock_upstream(mock_upstream_stream_then_close)
        try:
            target = make_target(upstream_port, label="test-stream-abort")
            req = make_request(stream=True)

            resp, captured = await run_target(target, req, timeout=5.0)

            http_count = resp.count(b"HTTP/1.1")
            assert http_count == 1, f"Expected exactly 1 status line, got {http_count}: {resp[:500]}"

            assert b"HTTP/1.1 200" in resp, f"Expected 200 status line, got: {resp[:200]}"

            assert b"data: {\"a\":1}" in resp
            assert b"data: {\"b\":2}" in resp

            print(f"PASS test_8_stream_abort_after_headers_sent")
            passed += 1
        finally:
            upstream_srv.close()
            await upstream_srv.wait_closed()
    except AssertionError as e:
        print(f"FAIL test_8_stream_abort_after_headers_sent: {e}")
        failed += 1
    except Exception as e:
        print(f"ERROR test_8_stream_abort_after_headers_sent: {e}")
        failed += 1
    finally:
        server._TARGET_HTTPX_TIMEOUT = original_timeout


async def test_9_normal_stream_unaffected():
    """正常流不受影响"""
    global passed, failed
    try:
        upstream_srv, upstream_port = await start_mock_upstream(mock_upstream_normal_stream)
        try:
            target = make_target(upstream_port, label="test-normal-stream")
            req = make_request(stream=True)

            resp, captured = await run_target(target, req, timeout=5.0)

            http_count = resp.count(b"HTTP/1.1")
            assert http_count == 1, f"Expected exactly 1 status line, got {http_count}"

            assert b"HTTP/1.1 200" in resp

            assert b"Hello" in resp
            assert b"world" in resp
            assert b"[DONE]" in resp

            print(f"PASS test_9_normal_stream_unaffected")
            passed += 1
        finally:
            upstream_srv.close()
            await upstream_srv.wait_closed()
    except AssertionError as e:
        print(f"FAIL test_9_normal_stream_unaffected: {e}")
        failed += 1
    except Exception as e:
        print(f"ERROR test_9_normal_stream_unaffected: {e}")
        failed += 1


async def test_10_api_stream_proxy_path():
    """/api/* 流式代理路径中途断连：客户端只收到一个状态行。"""
    global passed, failed
    try:
        upstream, port = await start_mock_upstream(mock_upstream_api_sse_then_close)
        try:
            target = make_target(port, label="test-api-stream")
            request = b"GET /api/test HTTP/1.1\r\nHost: localhost\r\n\r\n"
            with patch.object(server, "_DASHBOARD_PORT", port):
                resp, captured = await run_target(target, request, timeout=5.0)
            assert not captured, captured
            assert resp.startswith(b"HTTP/1.1 200"), resp[:200]
            assert resp.count(b"HTTP/1.1") == 1, resp[:500]
            assert b"data: test\n\n" in resp, resp
        finally:
            upstream.close()
            await upstream.wait_closed()
        print("PASS test_10_api_stream_proxy_path")
        passed += 1
    except AssertionError as e:
        print(f"FAIL test_10_api_stream_proxy_path: {e}")
        failed += 1
    except Exception as e:
        print(f"ERROR test_10_api_stream_proxy_path: {e}")
        failed += 1


async def test_copilot_context_error():
    global passed, failed
    message = "Your input exceeds the context window of this model. Please adjust your input and try again."
    context_body = {"error": {"message": message, "code": "invalid_request_body"}}
    timeout_body = {"error": {"message": "Timed out reading request body. Try again, or use a smaller request size.", "code": "user_request_timeout"}}
    other_body = {"error": {"message": "Invalid request body.", "code": "invalid_request_body"}}
    cases = [
        ("copilot-enterprise", 400, context_body, "/v1/chat/completions", True, True),
        ("copilot-enterprise", 400, context_body, "/v1/responses", False, True),
        ("copilot-enterprise", 408, timeout_body, "/v1/responses", False, False),
        ("copilot-enterprise", 400, other_body, "/v1/responses", False, False),
        ("other-copilot", 400, context_body, "/v1/responses", False, True),
    ]
    try:
        for label, status, body, path, stream, should_normalize in cases:
            async def mock_error(reader, writer):
                await reader.read(1024)
                payload = json.dumps(body).encode()
                writer.write(
                    f"HTTP/1.1 {status} Error\r\nContent-Type: application/json\r\n"
                    f"Content-Length: {len(payload)}\r\nX-Request-Id: upstream-req\r\n"
                    f"X-Upstream-Custom: keep-me\r\n\r\n".encode()
                    + payload
                )
                await writer.drain()

            upstream, port = await start_mock_upstream(mock_error)
            try:
                target = make_target(port, label=label, handler="copilot", allowInternal=True,
                                     responsesModels=["test-model"])
                request = make_request(stream=stream).replace(b"/v1/chat/completions", path.encode())
                request = request.replace(b"Host: 127.0.0.1\r\n", b"Host: 127.0.0.1\r\nX-Request-Id: test-request\r\n")
                resp, captured = await run_target(target, request)
                assert not captured, captured
                headers, payload = resp.split(b"\r\n\r\n", 1)
                assert headers.startswith(f"HTTP/1.1 {status} ".encode()), headers
                assert b"x-request-id: test-request" in headers.lower(), headers
                assert headers.lower().count(b"x-request-id:") == 1, headers
                result = json.loads(payload)
                if should_normalize:
                    assert b"x-upstream-custom: keep-me" in headers.lower(), headers
                    assert result["error"] == {
                        "message": message, "code": "context_length_exceeded", "type": "invalid_request_error"
                    }, result
                else:
                    expected_code = "408_timeout" if status == 408 else "400_client_error"
                    assert result["error"]["message"] == body["error"]["message"], result
                    assert result["error"]["code"] == expected_code, result
                    assert result["error"]["param"] is None, result
            finally:
                upstream.close()
                await upstream.wait_closed()
        print("PASS test_copilot_context_error")
        passed += 1
    except Exception as e:
        print(f"FAIL test_copilot_context_error: {e}")
        failed += 1


async def test_responses_failed_and_dashboard_proxy_status():
    """Wave 3: non-stream Responses status='failed' emits non-200 OpenAI envelope; /dashboard forwards real status."""
    global passed, failed
    try:
        async def mock_responses_failed(reader, writer):
            await reader.read(4096)
            payload = json.dumps({
                "id": "resp_1",
                "status": "failed",
                "error": {"message": "Rate limit reached", "code": "rate_limit_exceeded"},
            }).encode()
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                + str(len(payload)).encode() + b"\r\n\r\n" + payload
            )
            await writer.drain()

        upstream_srv, upstream_port = await start_mock_upstream(mock_responses_failed)
        try:
            target = make_target(
                upstream_port, label="copilot-enterprise", handler="copilot",
                allowInternal=True, responsesModels=["test-model"],
            )
            req = make_request(stream=False, model="test-model").replace(
                b"Host: 127.0.0.1\r\n", b"Host: 127.0.0.1\r\nX-Request-Id: rid-resp-fail\r\n"
            )
            resp, captured = await run_target(target, req, timeout=5.0)
            assert not captured, captured
            hdrs, body = resp.split(b"\r\n\r\n", 1)
            assert hdrs.startswith(b"HTTP/1.1 429 "), hdrs
            assert b"x-request-id: rid-resp-fail" in hdrs.lower(), hdrs
            assert b"x-proxy-original-status: 200" in hdrs.lower(), hdrs
            parsed = json.loads(body)
            assert parsed["error"]["code"] == "rate_limit_exceeded", parsed
            assert parsed["error"]["param"] is None, parsed
        finally:
            upstream_srv.close()
            await upstream_srv.wait_closed()

        async def mock_dashboard_503(reader, writer):
            await reader.read(4096)
            payload = b'{"status":"unavailable"}'
            writer.write(
                b"HTTP/1.1 503 Service Unavailable\r\nContent-Type: application/json\r\nContent-Length: "
                + str(len(payload)).encode() + b"\r\n\r\n" + payload
            )
            await writer.drain()

        dash_srv, dash_port = await start_mock_upstream(mock_dashboard_503)
        try:
            target = make_target(dash_port, label="test-dash-proxy")
            req = b"GET /dashboard HTTP/1.1\r\nHost: localhost\r\n\r\n"
            with patch.object(server, "_DASHBOARD_PORT", dash_port):
                resp, captured = await run_target(target, req, timeout=5.0)
            assert not captured, captured
            hdrs, body = resp.split(b"\r\n\r\n", 1)
            assert hdrs.startswith(b"HTTP/1.1 503 Service Unavailable"), hdrs
            assert b"content-type: application/json" in hdrs.lower(), hdrs
            assert body == b'{"status":"unavailable"}', body
        finally:
            dash_srv.close()
            await dash_srv.wait_closed()

        print("PASS test_responses_failed_and_dashboard_proxy_status")
        passed += 1
    except AssertionError as e:
        print(f"FAIL test_responses_failed_and_dashboard_proxy_status: {e}")
        failed += 1
    except Exception as e:
        print(f"ERROR test_responses_failed_and_dashboard_proxy_status: {e}")
        failed += 1


async def test_responses_stream_upstream_429_returns_real_status_and_headers():
    """Upstream 429 SSE error on /responses-bridged streaming target returns 429 + headers (not 503)."""
    global passed, failed
    try:
        async def mock_responses_429_sse(reader, writer):
            await reader.read(4096)
            payload = json.dumps({
                "error": {"message": "Too many requests to responses endpoint", "type": "rate_limit_error"}
            }).encode()
            writer.write(
                b"HTTP/1.1 429 Too Many Requests\r\n"
                b"Content-Type: text/event-stream\r\n"
                b"Retry-After: 9\r\n"
                b"Content-Length: " + str(len(payload)).encode() + b"\r\n\r\n" + payload
            )
            await writer.drain()

        upstream_srv, upstream_port = await start_mock_upstream(mock_responses_429_sse)
        try:
            target = make_target(
                upstream_port,
                label="copilot-enterprise",
                handler="copilot",
                allowInternal=True,
                responsesModels=["gpt-5-codex"],
            )
            req = make_request(stream=True, model="gpt-5-codex").replace(
                b"Host: 127.0.0.1\r\n",
                b"Host: 127.0.0.1\r\nX-Request-Id: rid-resp-429-sse\r\n",
            )
            resp, captured = await run_target(target, req, timeout=5.0)
            assert not captured, captured
            hdrs, body = resp.split(b"\r\n\r\n", 1)
            hdrs_lower = hdrs.lower()
            assert hdrs.startswith(b"HTTP/1.1 429 "), hdrs
            assert b"x-request-id: rid-resp-429-sse" in hdrs_lower, hdrs
            assert b"x-proxy-origin: copilot-enterprise:" in hdrs_lower, hdrs
            assert b"retry-after: 9" in hdrs_lower, hdrs
            parsed = json.loads(body)
            assert parsed["error"]["type"] == "rate_limit_error", parsed
            assert parsed["error"]["code"] == "429_rate_limit", parsed
            assert "Too many requests to responses endpoint" in parsed["error"]["message"], parsed
        finally:
            upstream_srv.close()
            await upstream_srv.wait_closed()

        print("PASS test_responses_stream_upstream_429_returns_real_status_and_headers")
        passed += 1
    except AssertionError as e:
        print(f"FAIL test_responses_stream_upstream_429_returns_real_status_and_headers: {e}")
        failed += 1
    except Exception as e:
        print(f"ERROR test_responses_stream_upstream_429_returns_real_status_and_headers: {e}")
        failed += 1


async def test_responses_stream_upstream_429_redacts_secret_and_matches_decision():
    """Upstream 429 SSE error on /responses streaming target redacts secret and matches classify_error."""
    global passed, failed
    try:
        from gateways.errors import classify_error
        raw_payload = json.dumps({
            "error": {"message": "Rate limit with Authorization: Bearer sk-leak-test-9999 exceeded", "type": "rate_limit_error"}
        })

        async def mock_responses_429_sse_secret(reader, writer):
            await reader.read(4096)
            payload = raw_payload.encode()
            writer.write(
                b"HTTP/1.1 429 Too Many Requests\r\n"
                b"Content-Type: text/event-stream\r\n"
                b"Retry-After: 9\r\n"
                b"Content-Length: " + str(len(payload)).encode() + b"\r\n\r\n" + payload
            )
            await writer.drain()

        upstream_srv, upstream_port = await start_mock_upstream(mock_responses_429_sse_secret)
        try:
            target = make_target(
                upstream_port,
                label="copilot-enterprise-secret",
                handler="copilot",
                allowInternal=True,
                responsesModels=["gpt-5-codex"],
            )
            req = make_request(stream=True, model="gpt-5-codex").replace(
                b"Host: 127.0.0.1\r\n",
                b"Host: 127.0.0.1\r\nX-Request-Id: rid-resp-429-secret\r\n",
            )
            resp, captured = await run_target(target, req, timeout=5.0)
            assert not captured, captured
            hdrs, body = resp.split(b"\r\n\r\n", 1)
            hdrs_lower = hdrs.lower()
            assert hdrs.startswith(b"HTTP/1.1 429 "), hdrs
            assert b"x-request-id: rid-resp-429-secret" in hdrs_lower, hdrs
            assert b"x-proxy-origin: copilot-enterprise-secret:" in hdrs_lower, hdrs
            assert b"retry-after: 9" in hdrs_lower, hdrs
            
            body_text = body.decode("utf-8", errors="ignore")
            assert "sk-leak-test-9999" not in body_text, f"Secret leaked in body: {body_text}"
            
            parsed = json.loads(body)
            decision = classify_error(429, raw_payload, headers={"retry-after": "9"})
            assert "sk-leak-test-9999" not in decision.message, f"Secret leaked in classify_error message: {decision.message}"
            assert parsed["error"]["message"] == decision.message, f"Expected {decision.message}, got {parsed['error']['message']}"
        finally:
            upstream_srv.close()
            await upstream_srv.wait_closed()

        print("PASS test_responses_stream_upstream_429_redacts_secret_and_matches_decision")
        passed += 1
    except AssertionError as e:
        print(f"FAIL test_responses_stream_upstream_429_redacts_secret_and_matches_decision: {e}")
        failed += 1
    except Exception as e:
        print(f"ERROR test_responses_stream_upstream_429_redacts_secret_and_matches_decision: {e}")
        failed += 1


async def test_mutation_body_error_detection():
    """Mutation testing: 临时禁用 body 嵌错误码检测，验证测试能捕获回归"""
    global passed, failed
    original_func = server._write_response_with_status_override

    async def noop_override(writer, resp, effective_status, *, stats=None):
        await server._write_response(writer, resp, stats=stats)

    server._write_response_with_status_override = noop_override

    try:
        upstream_srv, upstream_port = await start_mock_upstream(mock_upstream_200_with_error_envelope)
        try:
            target = make_target(upstream_port, label="test-mutation")
            req = make_request(stream=False)

            resp, captured = await run_target(target, req, timeout=5.0)

            assert b"HTTP/1.1 200" in resp, f"Mutation test: expected 200 when detection disabled, got: {resp[:200]}"
            print(f"PASS test_mutation_body_error_detection (mutation detected)")
            passed += 1
        finally:
            upstream_srv.close()
            await upstream_srv.wait_closed()
    finally:
        server._write_response_with_status_override = original_func

        upstream_srv, upstream_port = await start_mock_upstream(mock_upstream_200_with_error_envelope)
        try:
            target = make_target(upstream_port, label="test-mutation-restore")
            req = make_request(stream=False)

            resp, captured = await run_target(target, req, timeout=5.0)

            assert b"HTTP/1.1 504" in resp, f"Restore test: expected 504 after restore, got: {resp[:200]}"
            print(f"PASS test_mutation_body_error_detection (restore verified)")
            passed += 1
        finally:
            upstream_srv.close()
            await upstream_srv.wait_closed()


async def test_connect_error_bumps_model_stats_err():
    global passed, failed
    upstream_port = find_free_port() # Nothing listening -> ConnectError
    label = "test-connect-err-stats"
    target = make_target(upstream_port, label=label)

    # Clear/snapshot server._MODEL_STATS and server._TARGET_STATS
    server._MODEL_STATS.pop(label, None)
    server._TARGET_STATS.pop(label, None)

    req = make_request(stream=False, model="strata")
    with patch.object(server, "_UPSTREAM_RETRY_BACKOFF_BASE", 0):
        resp, captured = await run_target(target, req, timeout=5.0)

    assert b"HTTP/1.1 502" in resp, f"Expected 502 for connection error, got: {resp[:200]}"
    
    t_stats = server._TARGET_STATS.get(label, {})
    m_stats = server._MODEL_STATS.get(label, {}).get("strata", {})

    print(f"DEBUG STATS for {label}: target={t_stats}, model=strata:{m_stats}")

    assert t_stats.get("passthroughError") == 1, f"Expected passthroughError == 1, got {t_stats}"
    assert m_stats.get("requests") == 1, f"Expected model requests == 1, got {m_stats}"
    assert m_stats.get("err") == 1, f"Expected model err == 1, got {m_stats}"

    print("PASS test_connect_error_bumps_model_stats_err")
    passed += 1


async def test_write_response_400_does_not_increment_passthrough_ok():
    """HTTP >= 400 written via _write_response must NOT increment stats['passthroughOk'] (stream & non-stream)."""
    global passed, failed

    class DummyWriter:
        def __init__(self):
            self.chunks = []
            self.closed = False

        def write(self, data):
            self.chunks.append(data)

        async def drain(self):
            pass

        def close(self):
            self.closed = True

    try:
        # 1) Non-streaming 400
        stats_nonstream = {"totalRequests": 1, "passthroughOk": 0, "passthroughError": 0}
        dummy_req = httpx.Request("POST", "http://127.0.0.1/v1/chat/completions")
        resp_400 = httpx.Response(
            400,
            headers={"content-type": "application/json"},
            content=b'{"error":{"message":"bad request"}}',
            request=dummy_req,
        )
        status, _ = await server._write_response(DummyWriter(), resp_400, stats=stats_nonstream)
        assert status == 400, status
        assert stats_nonstream["passthroughOk"] == 0, f"non-stream 400 incremented passthroughOk: {stats_nonstream}"

        # 2) Streaming 400
        stats_stream = {"totalRequests": 1, "passthroughOk": 0, "passthroughError": 0}
        resp_stream_400 = httpx.Response(
            400,
            headers={"content-type": "text/event-stream"},
            content=b'data: {"error":"bad"}\n\n',
            request=dummy_req,
        )
        status_s, _ = await server._write_response(DummyWriter(), resp_stream_400, stats=stats_stream)
        assert status_s == 400, status_s
        assert stats_stream["passthroughOk"] == 0, f"stream 400 incremented passthroughOk: {stats_stream}"

        # 3) End-to-end copilot 400 context error should not bump passthroughOk
        async def mock_ctx_400(reader, writer):
            await reader.read(1024)
            payload = json.dumps({
                "error": {
                    "message": "Your input exceeds the context window of this model.",
                    "code": "invalid_request_body",
                }
            }).encode()
            writer.write(
                b"HTTP/1.1 400 Bad Request\r\nContent-Type: application/json\r\n"
                b"Content-Length: " + str(len(payload)).encode() + b"\r\n\r\n" + payload
            )
            await writer.drain()

        upstream_srv, upstream_port = await start_mock_upstream(mock_ctx_400)
        try:
            label = "test-copilot-400-stats"
            server._TARGET_STATS.pop(label, None)
            target = make_target(upstream_port, label=label, handler="copilot", allowInternal=True)
            resp_e2e, captured = await run_target(target, make_request(stream=False), timeout=5.0)
            assert not captured, captured
            assert resp_e2e.startswith(b"HTTP/1.1 400 "), resp_e2e[:120]
            t_stats = server._TARGET_STATS.get(label, {})
            assert t_stats.get("passthroughOk") == 0, f"400 context error bumped passthroughOk: {t_stats}"
            assert t_stats.get("passthroughError") == 1, f"400 context error missing passthroughError: {t_stats}"
        finally:
            upstream_srv.close()
            await upstream_srv.wait_closed()

        print("PASS test_write_response_400_does_not_increment_passthrough_ok")
        passed += 1
    except AssertionError as e:
        print(f"FAIL test_write_response_400_does_not_increment_passthrough_ok: {e}")
        failed += 1
    except Exception as e:
        print(f"ERROR test_write_response_400_does_not_increment_passthrough_ok: {e}")
        failed += 1


async def test_secretref_target_strips_x_api_key_case_insensitively():
    """Free/paid target with secretRef must inject Bearer secret and strip client x-api-key (any case)."""
    global passed, failed
    try:
        received_headers = {}

        async def mock_capture_headers(reader, writer):
            raw = await reader.read(4096)
            head = raw.split(b"\r\n\r\n", 1)[0].decode("utf-8", "replace")
            for line in head.split("\r\n")[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    received_headers[k.strip()] = v.strip()
            payload = b'{"id":"ok","choices":[{"index":0,"message":{"role":"assistant","content":"ok"}}]}'
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                b"Content-Length: " + str(len(payload)).encode() + b"\r\n\r\n" + payload
            )
            await writer.drain()

        upstream_srv, upstream_port = await start_mock_upstream(mock_capture_headers)
        try:
            target = make_target(
                upstream_port,
                label="test-secretref-strip",
                category="free",
                handler="passthrough",
                secretRef="zen_test_token",
            )
            req = make_request(stream=False).replace(
                b"Host: 127.0.0.1\r\n",
                b"Host: 127.0.0.1\r\nX-Api-Key: dummy-client-xkey\r\nAuthorization: Bearer dummy-auth\r\n",
            )
            with patch.dict(server._SECRETS, {"zen_test_token": "real-zen-secret"}, clear=False):
                resp, captured = await run_target(target, req, timeout=5.0)
            assert not captured, captured
            assert resp.startswith(b"HTTP/1.1 200 "), resp[:120]
            ci_headers = {k.lower(): v for k, v in received_headers.items()}
            assert ci_headers.get("authorization") == "Bearer real-zen-secret", received_headers
            assert "x-api-key" not in ci_headers, f"x-api-key leaked to secretRef upstream: {received_headers}"
        finally:
            upstream_srv.close()
            await upstream_srv.wait_closed()

        print("PASS test_secretref_target_strips_x_api_key_case_insensitively")
        passed += 1
    except AssertionError as e:
        print(f"FAIL test_secretref_target_strips_x_api_key_case_insensitively: {e}")
        failed += 1
    except Exception as e:
        print(f"ERROR test_secretref_target_strips_x_api_key_case_insensitively: {e}")
        failed += 1


async def test_secretref_empty_secret_falls_back_to_client_x_api_key():
    """Non-crack secretRef target whose secret resolves empty must preserve client x-api-key passthrough."""
    global passed, failed
    try:
        received_headers = {}

        async def mock_capture_headers(reader, writer):
            raw = await reader.read(4096)
            head = raw.split(b"\r\n\r\n", 1)[0].decode("utf-8", "replace")
            for line in head.split("\r\n")[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    received_headers[k.strip()] = v.strip()
            payload = b'{"id":"ok","choices":[{"index":0,"message":{"role":"assistant","content":"ok"}}]}'
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                b"Content-Length: " + str(len(payload)).encode() + b"\r\n\r\n" + payload
            )
            await writer.drain()

        upstream_srv, upstream_port = await start_mock_upstream(mock_capture_headers)
        try:
            target = make_target(
                upstream_port,
                label="test-secretref-empty-fallback",
                category="free",
                handler="passthrough",
                secretRef="missing_zen_token",
            )
            req = make_request(stream=False).replace(
                b"Host: 127.0.0.1\r\n",
                b"Host: 127.0.0.1\r\nX-Api-Key: client-own-xkey\r\n",
            )
            with patch.dict(server._SECRETS, {}, clear=True):
                resp, captured = await run_target(target, req, timeout=5.0)
            assert not captured, captured
            assert resp.startswith(b"HTTP/1.1 200 "), resp[:120]
            ci_headers = {k.lower(): v for k, v in received_headers.items()}
            assert ci_headers.get("x-api-key") == "client-own-xkey", (
                f"expected client x-api-key passthrough when secretRef is empty: {received_headers}"
            )
        finally:
            upstream_srv.close()
            await upstream_srv.wait_closed()

        print("PASS test_secretref_empty_secret_falls_back_to_client_x_api_key")
        passed += 1
    except AssertionError as e:
        print(f"FAIL test_secretref_empty_secret_falls_back_to_client_x_api_key: {e}")
        failed += 1
    except Exception as e:
        print(f"ERROR test_secretref_empty_secret_falls_back_to_client_x_api_key: {e}")
        failed += 1


async def test_post_read_error_not_retried_and_get_retried():
    """Detail #2: POST ReadError/RemoteProtocolError 不重试；GET ReadError 仍重试。"""
    global passed, failed
    try:
        target = make_target(find_free_port(), label="test-post-no-retry", allowInternal=True)

        # 1) POST + ReadError -> 仅 send 1 次，返回 502
        send_post_read = AsyncMock(side_effect=httpx.ReadError("simulated post read error"))
        with patch.object(httpx.AsyncClient, "send", send_post_read), patch.object(server, "_UPSTREAM_RETRY_BACKOFF_BASE", 0):
            resp, captured = await run_target(target, make_request(stream=False), timeout=5.0)
        assert not captured, captured
        assert b"HTTP/1.1 502" in resp, f"Expected 502, got: {resp[:200]}"
        assert send_post_read.await_count == 1, (
            f"POST ReadError must not be retried, got await_count={send_post_read.await_count}"
        )

        # 2) POST + RemoteProtocolError -> 仅 send 1 次，返回 502
        send_post_proto = AsyncMock(side_effect=httpx.RemoteProtocolError("simulated post proto error"))
        with patch.object(httpx.AsyncClient, "send", send_post_proto), patch.object(server, "_UPSTREAM_RETRY_BACKOFF_BASE", 0):
            resp_p, captured_p = await run_target(target, make_request(stream=False), timeout=5.0)
        assert not captured_p, captured_p
        assert b"HTTP/1.1 502" in resp_p, f"Expected 502, got: {resp_p[:200]}"
        assert send_post_proto.await_count == 1, (
            f"POST RemoteProtocolError must not be retried, got await_count={send_post_proto.await_count}"
        )

        # 3) GET + ReadError -> 幂等方法仍按 _UPSTREAM_MAX_RETRIES 重试
        get_req = b"GET /v1/models HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"
        send_get_read = AsyncMock(side_effect=httpx.ReadError("simulated get read error"))
        with patch.object(httpx.AsyncClient, "send", send_get_read), patch.object(server, "_UPSTREAM_RETRY_BACKOFF_BASE", 0):
            resp_g, captured_g = await run_target(target, get_req, timeout=5.0)
        assert not captured_g, captured_g
        assert b"HTTP/1.1 502" in resp_g, f"Expected 502, got: {resp_g[:200]}"
        assert send_get_read.await_count == server._UPSTREAM_MAX_RETRIES + 1, (
            f"GET ReadError should retry, got await_count={send_get_read.await_count}"
        )

        print("PASS test_post_read_error_not_retried_and_get_retried")
        passed += 1
    except AssertionError as e:
        print(f"FAIL test_post_read_error_not_retried_and_get_retried: {e}")
        failed += 1
    except Exception as e:
        print(f"ERROR test_post_read_error_not_retried_and_get_retried: {e}")
        failed += 1


async def test_responses_convert_exception_returns_502():
    """Detail #3: _copilot_responses_to_chat_body 抛异常时返回 502，不得透传原始 Responses JSON 为 200。"""
    global passed, failed
    try:
        raw_responses_payload = {
            "id": "resp_bad_1",
            "object": "response",
            "status": "completed",
            "output": [{"type": "message", "content": [{"type": "output_text", "text": "raw"}]}],
        }

        async def mock_responses_ok(reader, writer):
            await reader.read(4096)
            payload = json.dumps(raw_responses_payload).encode()
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                + str(len(payload)).encode() + b"\r\n\r\n" + payload
            )
            await writer.drain()

        upstream_srv, upstream_port = await start_mock_upstream(mock_responses_ok)
        label = "test-resp-convert-fail"
        server._MODEL_STATS.pop(label, None)
        server._TARGET_STATS.pop(label, None)
        try:
            target = make_target(
                upstream_port,
                label=label,
                handler="copilot",
                allowInternal=True,
                responsesModels=["test-model"],
            )
            req = make_request(stream=False, model="test-model").replace(
                b"Host: 127.0.0.1\r\n", b"Host: 127.0.0.1\r\nX-Request-Id: rid-conv-err\r\n"
            )
            with patch.object(server, "_copilot_responses_to_chat_body", side_effect=RuntimeError("boom convert")):
                resp, captured = await run_target(target, req, timeout=5.0)
            assert not captured, captured
            hdrs, body = resp.split(b"\r\n\r\n", 1)
            assert hdrs.startswith(b"HTTP/1.1 502 "), f"Expected 502, got: {hdrs[:120]}"
            assert b"x-request-id: rid-conv-err" in hdrs.lower(), hdrs
            parsed = json.loads(body)
            assert parsed["error"]["code"] == "502_bad_gateway", parsed
            assert "output" not in parsed, parsed
            t_stats = server._TARGET_STATS.get(label, {})
            m_stats = server._MODEL_STATS.get(label, {}).get("test-model", {})
            assert t_stats.get("passthroughError") == 1, t_stats
            assert t_stats.get("passthroughOk") == 0, t_stats
            assert m_stats.get("err") == 1, m_stats
            assert m_stats.get("error_types", {}).get("502_bad_gateway") == 1, m_stats
        finally:
            upstream_srv.close()
            await upstream_srv.wait_closed()

        print("PASS test_responses_convert_exception_returns_502")
        passed += 1
    except AssertionError as e:
        print(f"FAIL test_responses_convert_exception_returns_502: {e}")
        failed += 1
    except Exception as e:
        print(f"ERROR test_responses_convert_exception_returns_502: {e}")
        failed += 1


# ─── 主函数 ───

async def run_all_tests():
    global passed, failed

    tests = [
        test_1_connect_error_502,
        test_2_connect_timeout_502,
        test_3_read_timeout_504,
        test_4_remote_protocol_error_no_nameerror,
        test_5_body_embedded_error_rewrite,
        test_6_false_positive_choices,
        test_7_false_positive_upstream_not_200,
        test_8_stream_abort_after_headers_sent,
        test_9_normal_stream_unaffected,
        test_10_api_stream_proxy_path,
        test_copilot_context_error,
        test_responses_failed_and_dashboard_proxy_status,
        test_responses_stream_upstream_429_returns_real_status_and_headers,
        test_responses_stream_upstream_429_redacts_secret_and_matches_decision,
        test_mutation_body_error_detection,
        test_connect_error_bumps_model_stats_err,
        test_write_response_400_does_not_increment_passthrough_ok,
        test_secretref_target_strips_x_api_key_case_insensitively,
        test_secretref_empty_secret_falls_back_to_client_x_api_key,
        test_post_read_error_not_retried_and_get_retried,
        test_responses_convert_exception_returns_502,
    ]

    for t in tests:
        try:
            await t()
        except Exception as e:
            print(f"ERROR {t.__name__}: {e}")
            failed += 1

    print(f"\n{passed}/{passed + failed} passed")
    return 1 if failed else 0


def main():
    return asyncio.run(run_all_tests())


if __name__ == "__main__":
    sys.exit(main())