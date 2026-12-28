# Copilot 网关模块（从 server.py 拆分，零行为变化）
# 此处符号原样剪切自 server.py，逻辑/参数/返回值/常量/正则均未改动。
#
# 覆盖两部分：
#   1. Copilot Responses API 桥接（/chat/completions ↔ /responses 双向转换）
#   2. Provider 策略（模型名映射 + LiteLLM 请求装配）
#
# 注：COPILOT_GHE_TOKEN 仍留在 server.py —— 它是热重载可变全局
# （_load_vendor_targets/_reload_targets/_refresh_secrets 里 global 重赋值），
# import 绑定的是快照会丢失热更新，因此一律在函数内延迟导入取实时值。
# 原 COPILOT_API_BASE / COPILOT_INTEGRATION_ID / COPILOT_{BIG,MEDIUM,SMALL}_MODEL
# 已函数化（_copilot_api_base()/_copilot_integration_id()/_copilot_*_model()），
# 每次调用从 copilot target 实时推导。
import hashlib
import json
import time
import uuid
from typing import Dict, List, Optional

from gateways.errors import classify_error
from gateways.thinking import extract_openai_effort
from gateways.usage import normalize_usage, to_openai_usage


# ══════════════════════════════════════════════════════════════════════════════
# Copilot Responses API 桥接（/chat/completions ↔ /responses 双向转换）
# 上游部分模型（gpt-5.6-terra/gpt-5.6-luna/gpt-5.3-codex/gpt-5.4-mini/
# mai-code-1-flash-picker）只支持 /responses 协议，不支持 /chat/completions。
# 网关按 targets.json 的 responsesModels 列表判定，把客户端的标准 OpenAI
# chat.completions 请求转换为 Responses API 格式转发，再把响应转回 chat 格式。
# ══════════════════════════════════════════════════════════════════════════════

_RESPONSES_FINISH_REASON_MAP = {
    "completed": "stop",
    "incomplete": "length",
    "max_output_tokens": "length",
    "content_filter": "content_filter",
    "cancelled": "stop",
}


class ResponsesUpstreamFailedError(RuntimeError):
    """Raised when an upstream /responses payload reports status='failed' on HTTP 200."""

    def __init__(
        self,
        message: str,
        *,
        http_status: int = 502,
        error_type: str = "api_error",
        error_code: str = "502_bad_gateway",
        error: Optional[dict] = None,
    ) -> None:
        super().__init__(message)
        self.http_status = http_status
        self.error_type = error_type
        self.error_code = error_code
        self.error = error or {
            "message": message,
            "type": error_type,
            "code": error_code,
            "param": None,
        }


def _classify_responses_failed(err: object) -> tuple[int, dict]:
    """Classify a Responses API error payload into (http_status, openai_error_dict)."""
    err_dict = err if isinstance(err, dict) else ({"message": str(err)} if err else {})
    raw_msg = str(err_dict.get("message") or "").strip() or "upstream response failed"
    body_for_classify = json.dumps(
        {"error": err_dict if err_dict else {"message": raw_msg}},
        ensure_ascii=False,
    )
    decision = classify_error(502, body_for_classify)
    err_type = str(err_dict.get("type") or decision.error_type)
    err_code = str(err_dict.get("code") or decision.error_code)
    msg = decision.message or raw_msg
    return decision.http_status, {
        "message": msg,
        "type": err_type,
        "code": err_code,
        "param": None,
    }


def copilot_responses_error_payload(resp: dict) -> Optional[dict]:
    """Return an OpenAI error envelope when a Responses payload has status=='failed', else None."""
    if not isinstance(resp, dict) or resp.get("status") != "failed":
        return None
    _, err_obj = _classify_responses_failed(resp.get("error"))
    return {"error": err_obj}


def _copilot_context_error(body_text: str) -> Optional[bytes]:
    """Normalize the specific GHE context-window rejection without changing other errors."""
    try:
        body = json.loads(body_text)
    except (TypeError, ValueError):
        return None
    if not isinstance(body, dict) or not isinstance(body.get("error"), dict):
        return None
    error = body["error"]
    if (
        error.get("code") != "invalid_request_body"
        or error.get("message") != "Your input exceeds the context window of this model. Please adjust your input and try again."
    ):
        return None
    error["type"] = "invalid_request_error"
    error["code"] = "context_length_exceeded"
    return json.dumps(body, ensure_ascii=False).encode("utf-8")


def _openai_content_to_responses(content, role: str):
    """Convert OpenAI chat message content (str or list) to Responses API content."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return "" if content is None else json.dumps(content, ensure_ascii=False)
    is_assistant = role == "assistant"
    parts: list[dict] = []
    for part in content:
        if isinstance(part, str):
            parts.append({"type": "output_text" if is_assistant else "input_text", "text": part})
            continue
        if not isinstance(part, dict):
            parts.append({"type": "output_text" if is_assistant else "input_text", "text": json.dumps(part, ensure_ascii=False)})
            continue
        ptype = part.get("type")
        if ptype in ("input_text", "input_image", "output_text"):
            parts.append(dict(part))
        elif ptype == "text":
            txt = part.get("text", "")
            if not isinstance(txt, str):
                txt = "" if txt is None else str(txt)
            parts.append({"type": "output_text" if is_assistant else "input_text", "text": txt})
        elif ptype == "image_url" and not is_assistant:
            img = part.get("image_url")
            detail = part.get("detail")
            url_str = None
            if isinstance(img, str):
                url_str = img
            elif isinstance(img, dict):
                url_str = img.get("url")
                if img.get("detail") is not None:
                    detail = img.get("detail")
            if isinstance(url_str, str) and url_str:
                item: dict = {"type": "input_image", "image_url": url_str}
                if detail:
                    item["detail"] = detail
                parts.append(item)
            else:
                parts.append({"type": "input_text", "text": json.dumps(part, ensure_ascii=False)})
        else:
            parts.append({"type": "output_text" if is_assistant else "input_text", "text": json.dumps(part, ensure_ascii=False)})
    return parts


def _copilot_chat_to_responses_body(body: dict) -> dict:
    """OpenAI chat.completions 请求体 → OpenAI Responses API 请求体。

    关键差异（依据 OpenAI 官方迁移指南 + VS Code Copilot 实现）：
      messages → input（system 提炼为顶层 instructions；
                   tool 消息 → function_call_output；
                   assistant 的 tool_calls 拆成平铺 function_call item，
                   不能保留 chat 格式的 tool_calls 字段，否则上游 400
                   "Unknown parameter: 'input[i].tool_calls'"）
      max_tokens/max_completion_tokens → max_output_tokens
      tools 从 {function:{...}} 嵌套 → 扁平 {name, description, parameters}
      tool_choice 指定函数 → {type:function, name}
      response_format → text.format
      reasoning_effort → reasoning.effort
      注入 store=false（代理无状态转发，避免上游存储对话）
    """
    out: dict = {}
    if body.get("model"):
        out["model"] = body["model"]

    # ── messages → input ──
    input_msgs = []
    system_parts = []
    for m in body.get("messages", []) or []:
        role = m.get("role", "")
        if role in ("system", "developer"):
            c = m.get("content", "")
            if isinstance(c, str):
                system_parts.append(c)
            elif isinstance(c, list):
                for part in c:
                    if isinstance(part, dict) and part.get("type") in ("text", "input_text", "output_text"):
                        system_parts.append(part.get("text", ""))
            continue
        if role == "tool":
            input_msgs.append({
                "type": "function_call_output",
                "call_id": m.get("tool_call_id", ""),
                "output": m.get("content", "") if isinstance(m.get("content"), str) else json.dumps(m.get("content", ""), ensure_ascii=False),
            })
        elif role == "assistant" and m.get("tool_calls"):
            # 文本部分 → 独立 message item
            content = m.get("content")
            if content:
                input_msgs.append({
                    "type": "message",
                    "role": "assistant",
                    "content": _openai_content_to_responses(content, "assistant"),
                })
            # 每个 tool_call → 平铺 function_call item（Responses API 标准）
            for c in m["tool_calls"]:
                fn = c.get("function", {}) or {}
                input_msgs.append({
                    "type": "function_call",
                    "call_id": c.get("id", ""),
                    "name": fn.get("name", ""),
                    "arguments": fn.get("arguments", "{}"),
                })
        else:
            content = m.get("content", "")
            am: dict = {
                "type": "message",
                "role": role,
                "content": _openai_content_to_responses(content, role),
            }
            if m.get("name"):
                am["name"] = m["name"]
            input_msgs.append(am)
    if system_parts:
        out["instructions"] = "\n\n".join(system_parts)
    if input_msgs:
        out["input"] = input_msgs

    # ── 输出上限 ──
    mt = body.get("max_tokens")
    if mt is None:
        mt = body.get("max_completion_tokens")
    if mt is not None:
        if isinstance(mt, int) and not isinstance(mt, bool) and mt < 16:
            mt = 16
        out["max_output_tokens"] = mt

    if "stream" in body:
        out["stream"] = bool(body["stream"])

    # 代理无状态转发：显式关闭上游对话存储（Responses API 默认 store=true）
    out["store"] = False

    # ── 采样参数（仅保留 Responses 支持字段；user 上限 64 字符）──
    for k in ("temperature", "top_p", "user", "top_logprobs"):
        v = body.get(k)
        if v is not None:
            if k == "user" and isinstance(v, str) and len(v) > 64:
                v = hashlib.sha256(v.encode("utf-8")).hexdigest()
            out[k] = v

    meta = body.get("metadata")
    if isinstance(meta, dict) and meta:
        clean_meta: dict[str, str] = {}
        for mk, mv in meta.items():
            if len(clean_meta) >= 16:
                break
            clean_meta[str(mk)[:64]] = str(mv)[:512]
        if clean_meta:
            out["metadata"] = clean_meta

    # ── tools 扁平化：{type,function:{name,...}} → {type,name,description,parameters} ──
    if body.get("tools"):
        flat_tools = []
        for t in body["tools"]:
            fn = t.get("function", {}) or {}
            ft: dict = {
                "type": "function",
                "name": fn.get("name", ""),
                "description": fn.get("description", ""),
                "parameters": fn.get("parameters", {}),
            }
            if fn.get("strict") is not None:
                ft["strict"] = fn["strict"]
            flat_tools.append(ft)
        out["tools"] = flat_tools

    # ── tool_choice ──
    if body.get("tool_choice") is not None:
        tc = body["tool_choice"]
        if isinstance(tc, dict) and tc.get("function"):
            out["tool_choice"] = {"type": "function", "name": tc["function"].get("name", "")}
        else:
            out["tool_choice"] = tc

    # ── parallel_tool_calls ──
    if isinstance(body.get("parallel_tool_calls"), bool):
        out["parallel_tool_calls"] = body["parallel_tool_calls"]

    # ── reasoning_effort / reasoning.effort → reasoning ──
    reasoning_in = body.get("reasoning")
    effort = extract_openai_effort(body)
    if isinstance(reasoning_in, dict) or effort is not None:
        reasoning_out = dict(reasoning_in) if isinstance(reasoning_in, dict) else {}
        if effort is not None:
            reasoning_out["effort"] = effort
        if reasoning_out:
            out["reasoning"] = reasoning_out
    if isinstance(out.get("reasoning"), dict) and out["reasoning"].get("effort") not in (None, "", "none"):
        out.pop("temperature", None)
        out.pop("top_p", None)

    # ── response_format → text.format ──
    if isinstance(body.get("response_format"), dict):
        rf = body["response_format"]
        ftype = rf.get("type", "text")
        if ftype == "text":
            out["text"] = {"format": {"type": "text"}}
        elif ftype == "json_object":
            out["text"] = {"format": {"type": "json_object"}}
        elif ftype == "json_schema":
            js = rf.get("json_schema", {}) or {}
            fmt: dict = {
                "type": "json_schema",
                "name": js.get("name", "schema"),
                "schema": js.get("schema", {}),
            }
            if isinstance(js.get("strict"), bool):
                fmt["strict"] = js["strict"]
            if isinstance(js.get("description"), str):
                fmt["description"] = js["description"]
            out["text"] = {"format": fmt}
    return out


def _copilot_responses_to_chat_body(resp: dict, model: str) -> dict:
    """OpenAI Responses API 响应体 → OpenAI chat.completions 响应体。"""
    if isinstance(resp, dict) and resp.get("status") == "failed":
        http_status, err_obj = _classify_responses_failed(resp.get("error"))
        raise ResponsesUpstreamFailedError(
            err_obj["message"],
            http_status=http_status,
            error_type=err_obj["type"],
            error_code=err_obj["code"],
            error=err_obj,
        )

    content_parts: List[str] = []
    reasoning_parts: List[str] = []
    tool_calls: List[dict] = []
    for item in resp.get("output", []) or []:
        t = item.get("type")
        if t == "message":
            for part in item.get("content", []) or []:
                if part.get("type") == "output_text":
                    content_parts.append(part.get("text", ""))
                elif part.get("type") == "refusal":
                    content_parts.append(part.get("refusal", ""))
        elif t == "reasoning":
            for part in item.get("summary", []) or []:
                if isinstance(part, dict):
                    if part.get("type") in (None, "summary_text", "text") and part.get("text"):
                        reasoning_parts.append(part["text"])
                elif isinstance(part, str) and part:
                    reasoning_parts.append(part)
        elif t == "function_call":
            tool_calls.append({
                "id": item.get("call_id") or item.get("id") or f"call_{uuid.uuid4().hex[:12]}",
                "type": "function",
                "function": {
                    "name": item.get("name", ""),
                    "arguments": item.get("arguments") or "{}",
                },
            })

    content = "".join(content_parts) or None
    message: dict = {"role": "assistant", "content": content}
    if reasoning_parts:
        message["reasoning_content"] = "\n".join(reasoning_parts)
    if tool_calls:
        message["tool_calls"] = tool_calls

    status = resp.get("status", "completed")
    has_tool = any((item.get("type") == "function_call") for item in resp.get("output", []) or [])
    if has_tool and status == "completed":
        finish_reason = "tool_calls"
    elif status == "incomplete":
        details = resp.get("incomplete_details") or {}
        reason = details.get("reason") if isinstance(details, dict) else None
        finish_reason = _RESPONSES_FINISH_REASON_MAP.get(reason) or _RESPONSES_FINISH_REASON_MAP.get("incomplete", "length")
    else:
        finish_reason = _RESPONSES_FINISH_REASON_MAP.get(status, "stop")
    usage = to_openai_usage(normalize_usage(resp.get("usage"), source="openai_responses"))
    out: dict = {
        "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{
            "index": 0,
            "message": message,
            "finish_reason": finish_reason,
        }],
    }
    if usage is not None:
        out["usage"] = usage
    return out


class _ClientDisconnected(Exception):
    """客户端已断开（流式转发中 TCP 关闭），用于静默收尾。"""


def _copilot_responses_usage_to_chat(usage: Optional[dict]) -> Optional[dict]:
    """Responses usage → chat usage（流式 completed 事件用；缺失或无效返回 None）。"""
    return to_openai_usage(normalize_usage(usage, source="openai_responses"))


def _copilot_stream_chunk(model: str, delta: dict, finish_reason=None, usage: Optional[dict] = None) -> dict:
    """构造 OpenAI chat.completion.chunk。"""
    chunk: dict = {
        "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    if usage is not None:
        chunk["usage"] = usage
    return chunk


async def _write_copilot_responses_stream(writer, resp, model: str, label: str) -> bool:
    """上游 /responses SSE 事件流 → OpenAI chat.completions SSE，写回客户端。

    事件映射：
      response.created                          → 首 chunk（role: assistant）
      response.output_item.added (function_call)→ tool_call 首 chunk（id/name/index=output_index）
      response.output_text.delta                → content chunk
      response.refusal.delta                    → content chunk（拒绝内容）
      response.function_call_arguments.delta    → tool_calls arguments chunk（index=output_index）
      response.completed                        → usage chunk + [DONE]（返回 True）
      response.failed                           → 记日志 + OpenAI error SSE 帧 + [DONE]（返回 False）

    定位依据：上游 function_call 的 item_id 是每次 delta 都不同的加密密文，
    不能用作 tool_call 归组 key；必须用稳定的 output_index（VS Code Copilot
    官方实现同样用 chunk.output_index 管理 toolCallInfo）。出现过 tool_call 时
    结束 finish_reason 应为 "tool_calls"（chat 协议语义）。
    """
    from server import logger
    started = False
    saw_tool_call = False
    seen_items: Dict[int, str] = {}   # output_index → call_id
    call_to_index: Dict[str, int] = {}
    item_to_index: Dict[str, int] = {}
    emitted_arg_keys: set[tuple] = set()

    def _resolve_oidx(ev_obj: dict, call_id: str = "", item_id: str = "") -> int:
        oidx = ev_obj.get("output_index")
        if oidx is not None:
            return oidx
        if call_id and call_id in call_to_index:
            return call_to_index[call_id]
        if item_id and item_id in item_to_index:
            return item_to_index[item_id]
        if call_id or item_id:
            used = set(seen_items.keys()) | set(call_to_index.values()) | set(item_to_index.values())
            return max(used, default=-1) + 1
        return 0

    def _arg_keys(ev_obj: dict, oidx: int, call_id: str = "", item_id: str = "") -> list[tuple]:
        keys: list[tuple] = []
        if (
            ev_obj.get("output_index") is not None
            or (call_id and call_id in call_to_index)
            or (item_id and item_id in item_to_index)
            or (not call_id and not item_id)
        ):
            keys.append(("idx", oidx))
        cid = call_id or seen_items.get(oidx, "")
        if cid:
            keys.append(("call", cid))
        if item_id:
            keys.append(("item", item_id))
        return keys

    async def _send_error_and_finish(err: object) -> bool:
        _, err_obj = _classify_responses_failed(err)
        logger.warning(f"[{label}] responses failed: {err_obj['message'][:200]}")
        err_frame = f"data: {json.dumps({'error': err_obj}, ensure_ascii=False)}\n\n".encode("utf-8")
        try:
            writer.write(err_frame)
            writer.write(b"data: [DONE]\n\n")
            await writer.drain()
        except (RuntimeError, ConnectionResetError, BrokenPipeError):
            raise _ClientDisconnected()
        return False

    async def _send(chunk: dict):
        try:
            writer.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode())
            await writer.drain()
        except (RuntimeError, ConnectionResetError, BrokenPipeError):
            # 客户端已断开（超时/取消）：静默收尾，不冒泡触发外层 503
            raise _ClientDisconnected()

    try:
        async for raw in resp.aiter_lines():
            line = raw.strip()
            if not line.startswith("data:"):
                continue
            data_str = line[5:].strip()
            if not data_str:
                continue
            try:
                ev = json.loads(data_str)
            except Exception:
                continue
            etype = ev.get("type", "")

            if etype == "response.created":
                if not started:
                    started = True
                    await _send(_copilot_stream_chunk(model, {"role": "assistant", "content": ""}))

            elif etype == "response.output_item.added":
                item = ev.get("item", {}) or {}
                if item.get("type") == "function_call":
                    saw_tool_call = True
                    call_id = item.get("call_id") or ""
                    item_id = item.get("id") or ""
                    oidx = _resolve_oidx(ev, call_id, item_id)
                    if oidx not in seen_items:
                        seen_items[oidx] = call_id or item_id or f"call_{uuid.uuid4().hex[:12]}"
                    if call_id:
                        call_to_index[call_id] = oidx
                    if item_id:
                        item_to_index[item_id] = oidx
                    await _send(_copilot_stream_chunk(model, {
                        "tool_calls": [{
                            "index": oidx,
                            "id": seen_items[oidx],
                            "type": "function",
                            "function": {"name": item.get("name", ""), "arguments": ""},
                        }],
                    }))

            elif etype == "response.reasoning_summary_text.delta":
                d = ev.get("delta")
                if d:
                    await _send(_copilot_stream_chunk(model, {"reasoning_content": d}))

            elif etype == "response.output_text.delta":
                d = ev.get("delta")
                if d:
                    await _send(_copilot_stream_chunk(model, {"content": d}))

            elif etype == "response.refusal.delta":
                d = ev.get("delta")
                if d:
                    await _send(_copilot_stream_chunk(model, {"content": d}))

            elif etype == "response.function_call_arguments.delta":
                d = ev.get("delta")
                if d:
                    saw_tool_call = True
                    call_id = ev.get("call_id") or ""
                    item_id = ev.get("item_id") or ""
                    oidx = _resolve_oidx(ev, call_id, item_id)
                    first_for_idx = oidx not in seen_items
                    if first_for_idx:
                        seen_items[oidx] = call_id or item_id or f"call_{uuid.uuid4().hex[:12]}"
                    if call_id:
                        call_to_index[call_id] = oidx
                    if item_id:
                        item_to_index[item_id] = oidx
                    emitted_arg_keys.update(_arg_keys(ev, oidx, call_id, item_id))
                    if first_for_idx:
                        tc = {
                            "index": oidx,
                            "id": seen_items[oidx],
                            "type": "function",
                            "function": {"name": ev.get("name", ""), "arguments": d},
                        }
                    else:
                        tc = {"index": oidx, "function": {"arguments": d}}
                    await _send(_copilot_stream_chunk(model, {"tool_calls": [tc]}))

            elif etype == "response.function_call_arguments.done":
                args = ev.get("arguments")
                if args:
                    saw_tool_call = True
                    call_id = ev.get("call_id") or ""
                    item_id = ev.get("item_id") or ""
                    oidx = _resolve_oidx(ev, call_id, item_id)
                    if call_id:
                        call_to_index[call_id] = oidx
                    if item_id:
                        item_to_index[item_id] = oidx
                    keys = _arg_keys(ev, oidx, call_id, item_id)
                    if not any(k in emitted_arg_keys for k in keys):
                        emitted_arg_keys.update(keys)
                        if oidx not in seen_items:
                            seen_items[oidx] = call_id or item_id or f"call_{uuid.uuid4().hex[:12]}"
                            tc = {
                                "index": oidx,
                                "id": seen_items[oidx],
                                "type": "function",
                                "function": {"name": ev.get("name", ""), "arguments": args},
                            }
                        else:
                            tc = {"index": oidx, "function": {"arguments": args}}
                        await _send(_copilot_stream_chunk(model, {"tool_calls": [tc]}))

            elif etype == "response.output_item.done":
                item = ev.get("item", {}) or {}
                if item.get("type") == "function_call":
                    saw_tool_call = True
                    call_id = item.get("call_id") or ""
                    item_id = item.get("id") or ""
                    oidx = _resolve_oidx(ev, call_id, item_id)
                    if call_id:
                        call_to_index[call_id] = oidx
                    if item_id:
                        item_to_index[item_id] = oidx
                    args = item.get("arguments") or ""
                    keys = _arg_keys(ev, oidx, call_id, item_id)
                    already_emitted = any(k in emitted_arg_keys for k in keys)
                    if oidx not in seen_items:
                        seen_items[oidx] = call_id or item_id or f"call_{uuid.uuid4().hex[:12]}"
                        if args:
                            emitted_arg_keys.update(keys)
                        await _send(_copilot_stream_chunk(model, {
                            "tool_calls": [{
                                "index": oidx,
                                "id": seen_items[oidx],
                                "type": "function",
                                "function": {"name": item.get("name", ""), "arguments": args},
                            }],
                        }))
                    elif args and not already_emitted:
                        emitted_arg_keys.update(keys)
                        await _send(_copilot_stream_chunk(model, {
                            "tool_calls": [{"index": oidx, "function": {"arguments": args}}],
                        }))

            elif etype in ("response.completed", "response.incomplete", "response.cancelled"):
                r = ev.get("response", {}) or {}
                default_status = etype.split(".", 1)[1]
                status = r.get("status") or default_status
                if saw_tool_call and status == "completed":
                    finish = "tool_calls"
                elif etype == "response.incomplete" or status == "incomplete":
                    details = r.get("incomplete_details") or {}
                    reason = details.get("reason") if isinstance(details, dict) else None
                    finish = _RESPONSES_FINISH_REASON_MAP.get(reason) or _RESPONSES_FINISH_REASON_MAP.get(status, "length")
                else:
                    finish = _RESPONSES_FINISH_REASON_MAP.get(status, "stop")
                usage = _copilot_responses_usage_to_chat(r.get("usage"))
                await _send(_copilot_stream_chunk(model, {}, finish_reason=finish, usage=usage))
                writer.write(b"data: [DONE]\n\n")
                await writer.drain()
                return True

            elif etype == "response.failed":
                r = ev.get("response", {}) or {}
                err = r.get("error") or ev.get("error")
                return await _send_error_and_finish(err)

            elif etype == "error":
                err = ev.get("error")
                if not err:
                    err = {k: ev[k] for k in ("message", "code", "param") if ev.get(k) is not None}
                return await _send_error_and_finish(err)

        # 流未正常结束（无 completed/failed）→ 补 finish + [DONE]
        if not started:
            await _send(_copilot_stream_chunk(model, {"role": "assistant", "content": ""}))
        await _send(_copilot_stream_chunk(model, {}, finish_reason=("tool_calls" if saw_tool_call else "stop")))
        writer.write(b"data: [DONE]\n\n")
        await writer.drain()
        return True
    except _ClientDisconnected:
        # 客户端已断开（HTTP 200 头已发出），静默收尾，不写 503
        logger.debug(f"[{label}] responses stream: client disconnected")
        return False
    except Exception as exc:
        logger.warning(f"[{label}] responses stream conversion failed: {exc}", exc_info=True)
        try:
            writer.write(b"data: [DONE]\n\n")
            await writer.drain()
        except Exception:
            logger.debug(f"[{label}] responses stream: failed to write final [DONE]", exc_info=True)
        return False


def _copilot_model_name(anthropic_model: str) -> str:
    """把 Anthropic 模型名映射到 Copilot 企业可用模型名"""
    from server import _copilot_big_model, _copilot_medium_model, _copilot_small_model
    m = anthropic_model.lower()
    # 去掉 provider 前缀
    for prefix in ("anthropic/", "openai/", "copilot/"):
        if m.startswith(prefix):
            m = m[len(prefix):]
    if "opus" in m:
        return _copilot_big_model()
    if "sonnet" in m:
        return _copilot_medium_model()
    if "haiku" in m:
        return _copilot_small_model()
    # 如果已经是 copilot 的模型名（如 claude-sonnet-4.6），直接使用
    return m


def _is_claude_family_model(model_name: str) -> bool:
    m = (model_name or "").lower()
    for prefix in ("anthropic/", "openai/", "copilot/", "gemini/"):
        if m.startswith(prefix):
            m = m[len(prefix):]
            break
    return m.startswith("claude-") or "claude" in m
