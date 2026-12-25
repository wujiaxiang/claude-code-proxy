"""HTTP 转发引擎核心工具（从 server.py 下沉，行为零变化）。

包含：统一 HTTP 请求解析、请求追踪 ID 解析、错误响应回写、SSE 行缓冲重组、
流式/非流式响应写出、状态码覆盖写出、HTTP 状态码原因短语映射。

跨模块约定：
- 对 server 的共享依赖（logger / _PROXY_STRIP_RESP_HEADERS）一律**函数内延迟导入**
  `from server import X`，避免循环依赖（server.py 顶部有 __main__ 别名保护）。
- 本模块被 server.py 顶层 re-export（`from server_http import ...`），保证
  server.py 内部及 gateways/* 的 `from server import _write_response` 继续有效。
"""

import asyncio
import json
import uuid
from urllib.parse import urlparse


_MAX_REQUEST_BODY_BYTES = 64 * 1024 * 1024


async def _parse_http_request(reader):
    """统一 HTTP 请求解析。
    返回 (method, path, raw_path, headers, body)，请求无效时全返回 None。
    """
    from server import logger  # 延迟导入，避免循环依赖
    try:
        req_line = await asyncio.wait_for(reader.readline(), timeout=30)
        if not req_line:
            return None, None, None, None, None
        parts = req_line.decode("utf-8", errors="replace").strip().split(" ", 2)
        method = parts[0] if len(parts) > 0 else "GET"
        raw_path = parts[1] if len(parts) > 1 else "/"

        headers = {}
        while True:
            line = await asyncio.wait_for(reader.readline(), timeout=10)
            line_str = line.decode("utf-8", errors="replace").strip()
            if not line_str:
                break
            if ":" in line_str:
                k, v = line_str.split(":", 1)
                headers[k.strip().lower()] = v.strip()

        content_len_raw = headers.get("content-length")
        content_len = 0
        if content_len_raw is not None:
            try:
                content_len = int(content_len_raw)
            except ValueError:
                logger.warning(f"_parse_http_request: invalid content-length: {content_len_raw!r}")
                return None, None, None, None, None
            if content_len < 0:
                logger.warning(f"_parse_http_request: negative content-length: {content_len}")
                return None, None, None, None, None
            if content_len > _MAX_REQUEST_BODY_BYTES:
                logger.warning(f"_parse_http_request: content-length exceeds max ({content_len} > {_MAX_REQUEST_BODY_BYTES})")
                return None, None, None, None, None

        body = b""
        if content_len > 0:
            # reader.read(n) 可能返回少于 n 字节，必须循环读满
            while len(body) < content_len:
                remaining = content_len - len(body)
                chunk = await asyncio.wait_for(reader.read(remaining), timeout=30)
                if not chunk:
                    break
                body += chunk
            if len(body) > _MAX_REQUEST_BODY_BYTES:
                logger.warning(f"_parse_http_request: read body exceeds max ({len(body)} > {_MAX_REQUEST_BODY_BYTES})")
                return None, None, None, None, None
        elif headers.get("transfer-encoding", "").lower() == "chunked":
            # 处理分块编码（OpenCode 等客户端可能使用）
            while True:
                line = await asyncio.wait_for(reader.readline(), timeout=30)
                if not line:
                    logger.warning("_parse_http_request: EOF mid-chunked body")
                    return None, None, None, None, None
                chunk_size_str = line.decode("utf-8", errors="replace").strip()
                if not chunk_size_str:
                    continue
                try:
                    chunk_size = int(chunk_size_str, 16)
                except ValueError:
                    break
                if chunk_size < 0:
                    logger.warning(f"_parse_http_request: negative chunked size: {chunk_size}")
                    return None, None, None, None, None
                if chunk_size == 0:
                    break
                if len(body) + chunk_size > _MAX_REQUEST_BODY_BYTES:
                    logger.warning(f"_parse_http_request: chunked size exceeds max ({len(body) + chunk_size} > {_MAX_REQUEST_BODY_BYTES})")
                    return None, None, None, None, None
                # reader.read(n) 同上的问题，必须循环读满
                chunk_data = b""
                while len(chunk_data) < chunk_size:
                    remaining = chunk_size - len(chunk_data)
                    part = await asyncio.wait_for(reader.read(remaining), timeout=30)
                    if not part:
                        break
                    chunk_data += part
                if len(body) + len(chunk_data) > _MAX_REQUEST_BODY_BYTES:
                    logger.warning(f"_parse_http_request: chunked body exceeds max ({len(body) + len(chunk_data)} > {_MAX_REQUEST_BODY_BYTES})")
                    return None, None, None, None, None
                body += chunk_data
                await asyncio.wait_for(reader.readline(), timeout=10)  # 吃掉 \r\n

        parsed = urlparse(raw_path)
        return method, parsed.path, raw_path, headers, body
    except asyncio.TimeoutError:
        logger.warning("_parse_http_request timeout reading request")
        return None, None, None, None, None


def _get_or_create_request_id(headers) -> str:
    """从请求头大小写不敏感读取 x-request-id 或 x-correlation-id；缺失则生成 req_<12位hex>。"""
    if headers:
        items = headers.items() if hasattr(headers, "items") else headers
        corr_id = None
        for k, v in items:
            kl = str(k).lower()
            val = str(v).strip() if v is not None else ""
            if not val:
                continue
            if kl == "x-request-id":
                return val
            if kl == "x-correlation-id" and corr_id is None:
                corr_id = val
        if corr_id:
            return corr_id
    return f"req_{uuid.uuid4().hex[:12]}"


async def _write_error_response(
    writer,
    status,
    message,
    *,
    content_type="application/json",
    retry_after=None,
    error_type=None,
    error_code=None,
    protocol="openai",
    request_id=None,
    origin=None,
    original_status=None,
):
    """统一错误响应回写（支持 OpenAI / Anthropic 原生信封与追踪头），带日志。"""
    from server import logger  # 延迟导入，避免循环依赖
    if protocol == "anthropic":
        envelope = {
            "type": "error",
            "error": {
                "type": error_type or "api_error",
                "message": message,
            },
        }
    else:
        envelope = {
            "error": {
                "message": message,
                "type": error_type or "api_error",
                "code": error_code or "proxy_error",
                "param": None,
            }
        }
    body_bytes = json.dumps(envelope, ensure_ascii=False).encode("utf-8")
    status_text = _get_status_reason(status)
    header_lines = (
        f"HTTP/1.1 {status} {status_text}\r\n"
        f"Content-Type: {content_type}\r\n"
        f"Content-Length: {len(body_bytes)}\r\n"
    )
    if request_id:
        header_lines += f"X-Request-Id: {request_id}\r\n"
    if origin:
        header_lines += f"X-Proxy-Origin: {origin}\r\n"
    if original_status is not None and original_status != status:
        header_lines += f"X-Proxy-Original-Status: {original_status}\r\n"
    if error_code:
        header_lines += f"X-Proxy-Error-Class: {error_code}\r\n"
    if retry_after is not None:
        header_lines += f"Retry-After: {retry_after}\r\n"
    header_lines += "\r\n"
    logger.warning(f"_write_error_response: {status} — {message}")
    try:
        writer.write(header_lines.encode("utf-8") + body_bytes)
        await writer.drain()
    except Exception:
        pass
    try:
        writer.close()
    except Exception:
        pass


class _SseLineBuffer:
    """SSE 行缓冲：按 \\n 切完整行，处理跨 TCP chunk 粘包，干净处理 \\r\\n。

    背景：SSE 帧可能被 TCP 任意切断（一个 data: {...} JSON 跨两个 chunk）。
    纯字节透传时无所谓，但一旦要逐帧改写就必须先重组成完整行，否则会切坏 JSON。
    默认保持字节透传，可选 `normalize_crlf=True` 在切行时把 \\r\\n 归一为 \\n
    并在 flush 时清理末尾 \\r。
    """
    __slots__ = ("_buf", "_normalize_crlf")

    def __init__(self, *, normalize_crlf: bool = False):
        self._buf = b""
        self._normalize_crlf = normalize_crlf

    @staticmethod
    def rstrip_cr(line: bytes) -> bytes:
        """将行尾 \\r\\n 归一为 \\n，或清理无 \\n 尾行的末尾 \\r。"""
        if line.endswith(b"\r\n"):
            return line[:-2] + b"\n"
        return line.rstrip(b"\r")

    def feed(self, chunk: bytes) -> list:
        """喂入原始字节，返回本次能切出的完整行（每行含末尾 \\n）。不完整的尾部留在缓冲区。"""
        if chunk:
            self._buf += chunk
        lines = []
        while True:
            idx = self._buf.find(b"\n")
            if idx == -1:
                break
            line = self._buf[:idx + 1]
            self._buf = self._buf[idx + 1:]
            if self._normalize_crlf and line.endswith(b"\r\n"):
                line = line[:-2] + b"\n"
            lines.append(line)
        return lines

    def flush(self) -> bytes:
        """流结束时吐出残留（无末尾 \\n 的最后一行）。正常 SSE 不应有残留，防御性处理。"""
        rest, self._buf = self._buf, b""
        if self._normalize_crlf:
            return rest.rstrip(b"\r")
        return rest


async def _write_response(
    writer,
    resp,
    *,
    stats=None,
    write_state=None,
    log_sse=False,
    _label="",
    normalize_sse=False,
    normalize_finish_reason=True,
    extra_headers: dict[str, str] | None = None,
):
    """统一从 httpx 响应回写到 writer。
    自动区分流式/非流式，非 200 自动记录日志。
    返回 (status_code, body_bytes) — body_bytes=None 表示流式已写完。
    write_state: 可选的可变字典，用于跟踪 headers_sent 状态（流式场景下避免二次写状态行）
    log_sse / _label / normalize_sse / normalize_finish_reason: 保留兼容参数（已退化为纯透传）。
    extra_headers: 可选额外响应头 dict（覆盖上游同名头且不产生重复键）。
    """
    from server import (
        logger,
        _PROXY_STRIP_RESP_HEADERS,
    )
    status, body_bytes, is_stream = None, None, False
    _extra_items = [(str(k), str(v)) for k, v in (extra_headers or {}).items() if v is not None]
    _strip_names = set(_PROXY_STRIP_RESP_HEADERS) | {k.lower() for k, _ in _extra_items}
    try:
        status = resp.status_code
        reason = resp.reason_phrase or "OK"
        content_type = resp.headers.get("content-type", "")
        is_stream = "text/event-stream" in content_type

        # ── 日志：非 200 记录响应前 300 字符 ──
        if status >= 400:
            logger.warning(f"[{resp.url.host if hasattr(resp, 'url') else 'upstream'}] "
                           f"HTTP {status} {reason} | content-type: {content_type}")

        if is_stream:
            writer.write(f"HTTP/1.1 {status} {reason}\r\n".encode())
            for k, v in resp.headers.items():
                if k.lower() not in _strip_names:
                    writer.write(f"{k}: {v}\r\n".encode())
            for k, v in _extra_items:
                writer.write(f"{k}: {v}\r\n".encode())
            writer.write(b"\r\n")
            # 标记 headers 已写入（流式场景：状态行+headers 已发送到 writer 缓冲区）
            if write_state is not None:
                write_state["headers_sent"] = True
            async for chunk in resp.aiter_bytes():
                writer.write(chunk)
                await writer.drain()
            if stats and status < 400:
                stats["passthroughOk"] += 1
            return status, None

        body_bytes = await resp.aread()
        body_text = body_bytes.decode("utf-8", errors="replace")
        if status >= 400:
            logger.warning(f"[{resp.url.host if hasattr(resp, 'url') else 'upstream'}] "
                           f"HTTP {status} body: {body_text[:300]}")

        resp_headers = "".join(
            f"{k}: {v}\r\n" for k, v in resp.headers.items()
            if k.lower() not in _strip_names
        ) + "".join(
            f"{k}: {v}\r\n" for k, v in _extra_items
        )
        writer.write(f"HTTP/1.1 {status} {reason}\r\n{resp_headers}Content-Length: {len(body_bytes)}\r\n\r\n".encode())
        writer.write(body_bytes)
        await writer.drain()
        if stats and status < 400:
            stats["passthroughOk"] += 1
        return status, body_bytes
    except Exception:
        if status is not None and status >= 400 and body_bytes:
            logger.exception(f"Error writing {status} response to client")
        raise
    finally:
        try:
            writer.close()
        except Exception:
            pass
        # 释放上游连接：流式响应在客户端中途断开时未消费完，不 aclose 会泄漏
        # 连接池槽位（对端关闭后变 CLOSE-WAIT，累积占满 max_connections →
        # 全池 PoolTimeout 瘫痪，见 2026-09-07 聚合网关 503 事故）。
        # 非流式 aread() 已释放，aclose 幂等无害；fake/测试对象无 aclose 静默跳过。
        aclose = getattr(resp, "aclose", None)
        if aclose is not None:
            try:
                await aclose()
            except Exception:
                pass


# HTTP 标准状态码 → 原因短语映射（用于状态行改写，覆盖 400-599 常见码）
_HTTP_STATUS_REASON = {
    400: "Bad Request",
    401: "Unauthorized",
    402: "Payment Required",
    403: "Forbidden",
    404: "Not Found",
    405: "Method Not Allowed",
    406: "Not Acceptable",
    407: "Proxy Authentication Required",
    408: "Request Timeout",
    409: "Conflict",
    410: "Gone",
    411: "Length Required",
    412: "Precondition Failed",
    413: "Payload Too Large",
    414: "URI Too Long",
    415: "Unsupported Media Type",
    416: "Range Not Satisfiable",
    417: "Expectation Failed",
    418: "I'm a teapot",
    421: "Misdirected Request",
    422: "Unprocessable Entity",
    423: "Locked",
    424: "Failed Dependency",
    425: "Too Early",
    426: "Upgrade Required",
    428: "Precondition Required",
    429: "Too Many Requests",
    431: "Request Header Fields Too Large",
    451: "Unavailable For Legal Reasons",
    500: "Internal Server Error",
    501: "Not Implemented",
    502: "Bad Gateway",
    503: "Service Unavailable",
    504: "Gateway Timeout",
    505: "HTTP Version Not Supported",
    506: "Variant Also Negotiates",
    507: "Insufficient Storage",
    508: "Loop Detected",
    510: "Not Extended",
    511: "Network Authentication Required",
    524: "Origin Timeout",
    529: "Overloaded",
}


def _get_status_reason(status: int) -> str:
    """获取 HTTP 状态码对应的标准原因短语，未知码返回 'Unknown Status'。"""
    return _HTTP_STATUS_REASON.get(status, "Unknown Status")


async def _write_response_with_status_override(writer, resp, effective_status: int, *, stats=None, extra_headers: dict[str, str] | None = None):
    """
    非流式响应状态码改写：保持上游原始 body 字节完全一致，仅改写状态行。
    用于检测到"上游 200 但 body 嵌错误码"的场景。
    """
    from server import (
        logger,
        _PROXY_STRIP_RESP_HEADERS,
    )
    _extra_items = [(str(k), str(v)) for k, v in (extra_headers or {}).items() if v is not None]
    _strip_names = set(_PROXY_STRIP_RESP_HEADERS) | {k.lower() for k, _ in _extra_items}
    try:
        # 复用 _write_response 的头部剥离与额外头合并逻辑
        resp_headers = "".join(
            f"{k}: {v}\r\n" for k, v in resp.headers.items()
            if k.lower() not in _strip_names
        )
        for k, v in _extra_items:
            resp_headers += f"{k}: {v}\r\n"
        # 读取原始 body 字节（resp 已在调用方 aread() 过，这里直接用 resp.content 或重新 aread）
        # 注意：调用方已执行 await resp.aread()，所以 resp.content 可用
        body_bytes = resp.content if hasattr(resp, "content") and resp.content is not None else await resp.aread()

        reason = _get_status_reason(effective_status)
        # 写状态行 + 头部 + Content-Length + body（body 字节级保持原样）
        writer.write(f"HTTP/1.1 {effective_status} {reason}\r\n{resp_headers}Content-Length: {len(body_bytes)}\r\n\r\n".encode())
        writer.write(body_bytes)
        await writer.drain()
        if stats:
            stats["passthroughError"] += 1
        return effective_status, body_bytes
    except Exception:
        logger.exception(f"Error writing status-overridden response ({effective_status}) to client")
        raise
    finally:
        try:
            aclose = getattr(resp, "aclose", None)
            if aclose is not None:
                await aclose()
        except Exception:
            pass
        try:
            writer.close()
        except Exception:
            pass


