"""
OpenAI SSE → Anthropic SSE 流式转换（借鉴 LiteLLM，零依赖）

背景
----
8081 /v1/messages 把 Anthropic 请求翻译成 OpenAI 格式转发本地端口后，
流式响应需要译回 Anthropic SSE 事件序列。LiteLLM 用
`AnthropicStreamWrapper`（litellm/llms/anthropic/experimental_pass_through/
adapters/streaming_iterator.py）处理该转换——本模块移植其核心状态机，
去除 LiteLLM 的 compaction / applied_edits / 多 provider 分支，只保留
OpenAI→Anthropic 纯转换语义。

事件序列（Anthropic 标准）
----------------------------
    message_start → content_block_start → content_block_delta* →
    content_block_stop → message_delta(usage) → message_stop

关键边界（LiteLLM 踩坑沉淀，勿删勿改）：
1. content_block_start 的 body 恒为空（text:""/input:{}/thinking:""），
   内容全部走 delta——因此块切换时必须重发触发 chunk 自身的 delta，
   否则丢首 token / 丢整个 arguments blob。
2. 空白 delta（无 content/tool_calls/reasoning_content）必须吞掉，
   否则空 delta 会被误分类成 text_delta 打进 thinking 块 → 严格 SDK 崩溃。
3. message_delta 在 finish_reason 出现时先 hold，等末尾 usage chunk
   （choices=[]）到达后合并再发——Anthropic 不允许 message_delta 之后
   再有事件，而 usage 晚一个 chunk。
4. 并行工具调用：tool_use→tool_use 不是 no-op——新 function.name 出现
   即开新块（arguments 分片不带 name，续当前块）。
5. finish_reason 映射：stop→end_turn / length→max_tokens / tool_calls→tool_use
   （LiteLLM 漏了 function_call→tool_use，补上）；空串/None 视为未结束。
6. usage：Anthropic 的 input_tokens 不含缓存 token，OpenAI 的 prompt_tokens
   含——需减去 cache_read，否则 Claude Code 上下文计费双算。

输入约定：喂重组后的完整 SSE data 行（_SseLineBuffer 已重组，勿喂半截帧）。
"""

from __future__ import annotations

import json
import uuid
from typing import Any, Iterable, Iterator

from gateways.errors import _BEARER_RE, _SK_TOKEN_RE, _has_context_length_phrase
from gateways.usage import NormalizedUsage, normalize_usage, to_anthropic_usage

_FINISH_MAP = {
    "stop": "end_turn",
    "length": "max_tokens",
    "incomplete": "max_tokens",
    "tool_calls": "tool_use",
    "function_call": "tool_use",  # LiteLLM 漏映射，补上
    "content_filter": "end_turn",
    "stop_sequence": "stop_sequence",
}

# Anthropic delta 类型 → 载荷字段名（_has_content 用）
_PAYLOAD_FIELD = {
    "text_delta": "text",
    "input_json_delta": "partial_json",
    "thinking_delta": "thinking",
    "signature_delta": "signature",
}


def _sse(ev: dict) -> bytes:
    """Anthropic SSE 帧：event: + data: 两行都要（客户端按 event 名分派）。"""
    payload = json.dumps(ev, ensure_ascii=False)
    return f"event: {ev['type']}\ndata: {payload}\n\n".encode("utf-8")


def _extract_events(delta: dict) -> list[tuple[str, dict, dict]]:
    """Extract canonical (block_type, start_block, delta_payload) tuples from an OpenAI delta.

    Canonical order: thinking -> signature -> text -> tool_use.
    Every content_block_start body is strictly empty (text="", thinking="", signature="", input={}).
    """
    events: list[tuple[str, dict, dict]] = []

    rc = delta.get("reasoning_content")
    if isinstance(rc, str) and rc:
        events.append((
            "thinking",
            {"type": "thinking", "thinking": "", "signature": ""},
            {"type": "thinking_delta", "thinking": rc},
        ))

    for tb in delta.get("thinking_blocks") or []:
        if not isinstance(tb, dict):
            continue
        th = tb.get("thinking")
        sig = tb.get("signature")
        th_str = str(th) if th else ""
        sig_str = str(sig) if sig else ""
        # Avoid duplicating text if both reasoning_content and thinking_blocks carry identical text
        if th_str and th_str != rc and (tb.get("type") == "thinking" or "thinking" in tb):
            events.append((
                "thinking",
                {"type": "thinking", "thinking": "", "signature": ""},
                {"type": "thinking_delta", "thinking": th_str},
            ))
        if sig_str:
            events.append((
                "thinking",
                {"type": "thinking", "thinking": "", "signature": ""},
                {"type": "signature_delta", "signature": sig_str},
            ))

    content = delta.get("content")
    if isinstance(content, str) and content:
        events.append((
            "text",
            {"type": "text", "text": ""},
            {"type": "text_delta", "text": content},
        ))

    for tc in delta.get("tool_calls") or []:
        if not isinstance(tc, dict):
            continue
        raw_idx = tc.get("index", 0)
        tc_index = raw_idx if isinstance(raw_idx, int) and not isinstance(raw_idx, bool) else 0
        fn = tc.get("function") or {}
        tc_id = str(tc.get("id") or "")
        tc_name = str(fn.get("name") or "") if isinstance(fn, dict) else ""
        raw_args = fn.get("arguments") if isinstance(fn, dict) else None
        if isinstance(raw_args, str):
            tc_args = raw_args
        elif raw_args is None:
            tc_args = ""
        else:
            tc_args = json.dumps(raw_args, ensure_ascii=False)
        if not (tc_id or tc_name or tc_args):
            continue
        events.append((
            "tool_use",
            {
                "type": "tool_use",
                "index": tc_index,
                "id": tc_id,
                "name": tc_name,
                "input": {},
            },
            {"type": "input_json_delta", "partial_json": tc_args},
        ))

    return events


def _has_content(d: dict) -> bool:
    """delta 是否携带有效载荷（空 delta 必须过滤，避免错误类型混入块）。"""
    field = _PAYLOAD_FIELD.get(str(d.get("type") or ""))
    return bool(field and d.get(field))


def _merge_usage(
    prev: NormalizedUsage | None, parsed: NormalizedUsage, raw: dict[str, Any]
) -> NormalizedUsage:
    """Merge non-None / explicitly present usage fields onto prev without wiping earlier counts."""
    if prev is None:
        return parsed
    ptd = raw.get("prompt_tokens_details") if isinstance(raw.get("prompt_tokens_details"), dict) else {}
    ctd = raw.get("completion_tokens_details") if isinstance(raw.get("completion_tokens_details"), dict) else {}
    has_cr = any(
        isinstance(v, int) and not isinstance(v, bool)
        for v in (ptd.get("cached_tokens"), raw.get("prompt_cache_hit_tokens"))
    )
    has_cc = any(
        isinstance(v, int) and not isinstance(v, bool)
        for v in (ptd.get("cache_creation"), ptd.get("cache_creation_input_tokens"))
    )
    has_rsn = (
        isinstance(ctd.get("reasoning_tokens"), int)
        and not isinstance(ctd.get("reasoning_tokens"), bool)
    )
    return NormalizedUsage(
        input_total=parsed.input_total if parsed.input_total is not None else prev.input_total,
        output_total=parsed.output_total if parsed.output_total is not None else prev.output_total,
        cache_read=parsed.cache_read if has_cr else prev.cache_read,
        cache_creation=parsed.cache_creation if has_cc else prev.cache_creation,
        reasoning=parsed.reasoning if has_rsn else prev.reasoning,
    )


class OpenAIStreamToAnthropicConverter:
    """Incremental stateful OpenAI to Anthropic stream converter."""

    def __init__(self, model: str) -> None:
        self.model = model
        self.idx = 0
        self.cur_type: str | None = None
        self.cur_start: dict | None = None
        self.started = False
        self.closed = False
        self.held: dict | None = None
        self.emitted_final = False
        self.done = False
        self.last_usage: NormalizedUsage | None = None
        self.emitted_error = False
        self._tool_states: dict[int, dict[str, Any]] = {}
        self._active_tc_index: int | None = None
        self._raw_tc_map: dict[int, int] = {}
        self._next_tc_key: int = 0
        self._pending_non_tool: list[tuple[str, dict, dict]] = []

    def start(self) -> list[bytes]:
        """Emits message_start frame once."""
        return [_sse({
            "type": "message_start",
            "message": {
                "id": f"msg_{uuid.uuid4().hex}",
                "type": "message",
                "role": "assistant",
                "content": [],
                "model": self.model,
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 0, "output_tokens": 0},
            },
        })]

    def _open_block(self, out: list[bytes], btype: str, start_block: dict) -> None:
        """Close any open block if needed, advance index, and emit content_block_start."""
        if self.started:
            if not self.closed:
                out.append(_sse({"type": "content_block_stop", "index": self.idx}))
                self.closed = True
            self.idx += 1
        self.started = True
        self.closed = False
        self.cur_type = btype
        self.cur_start = start_block
        out.append(_sse({
            "type": "content_block_start",
            "index": self.idx,
            "content_block": start_block,
        }))

    def _close_current_block(self, out: list[bytes]) -> None:
        """Emit content_block_stop for the currently open block, if any."""
        if self.started and not self.closed:
            out.append(_sse({"type": "content_block_stop", "index": self.idx}))
            self.closed = True
        if self._active_tc_index is not None:
            st = self._tool_states.get(self._active_tc_index)
            if st is not None and st["started"]:
                st["closed"] = True
            self._active_tc_index = None
        self.cur_type = None

    def _start_tool_state(self, out: list[bytes], tc_index: int, st: dict[str, Any]) -> None:
        """Emit content_block_start and flush buffered args for a tool_use state."""
        tool_id = st["id"] or f"toolu_{uuid.uuid4().hex[:24]}"
        st["id"] = tool_id
        start_block = {
            "type": "tool_use",
            "id": tool_id,
            "name": st["name"],
            "input": {},
        }
        self._open_block(out, "tool_use", start_block)
        st["started"] = True
        st["block_idx"] = self.idx
        for pj in st["args_buf"]:
            if pj:
                out.append(_sse({
                    "type": "content_block_delta",
                    "index": self.idx,
                    "delta": {"type": "input_json_delta", "partial_json": pj},
                }))
        st["args_buf"].clear()

    def _drain_buffered_tools(self, out: list[bytes]) -> None:
        """Close active tool (if any) and emit any pending buffered tool states sequentially."""
        if self._active_tc_index is not None:
            active_st = self._tool_states.get(self._active_tc_index)
            if active_st is not None and not active_st["started"] and (
                active_st["id"] or active_st["name"] or active_st["args_buf"]
            ):
                self._start_tool_state(out, self._active_tc_index, active_st)
            self._close_current_block(out)

        for tc_idx in sorted(self._tool_states):
            st = self._tool_states[tc_idx]
            if st["closed"]:
                continue
            if not st["started"]:
                if not (st["id"] or st["name"] or st["args_buf"]):
                    st["closed"] = True
                    continue
                self._start_tool_state(out, tc_idx, st)
            if self.started and not self.closed:
                out.append(_sse({"type": "content_block_stop", "index": self.idx}))
                self.closed = True
            st["closed"] = True
        self._active_tc_index = None
        self.cur_type = None

    def _close_and_drain_all(self, out: list[bytes]) -> None:
        """Close any currently open block, drain buffered tools, and flush pending non-tool deltas."""
        self._close_current_block(out)
        self._drain_buffered_tools(out)
        if self._pending_non_tool:
            pending = self._pending_non_tool
            self._pending_non_tool = []
            for pbtype, pbstart, padelta in pending:
                self._process_event(out, pbtype, pbstart, padelta)
            self._close_current_block(out)

    def _process_event(self, out: list[bytes], btype: str, bstart: dict, adelta: dict) -> None:
        """Route a single extracted event through the incremental block state machine."""
        if btype == "tool_use":
            raw_tc_index = bstart.get("index", 0)
            tc_id = bstart.get("id") or ""
            tc_name = bstart.get("name") or ""
            tc_args = adelta.get("partial_json") or ""

            tc_key = self._raw_tc_map.get(raw_tc_index)
            existing = self._tool_states.get(tc_key) if tc_key is not None else None
            if existing is not None:
                # Reused/omitted index with a new tool id, a different function name, or after closing -> new block
                is_new_tool = (
                    bool(tc_id and existing["id"] and tc_id != existing["id"])
                    or bool(
                        tc_name
                        and existing["name"]
                        and tc_name != existing["name"]
                        and (existing["has_args"] or existing["started"])
                    )
                    or bool(existing["closed"] and (tc_id or tc_name))
                )
                if is_new_tool:
                    if self._active_tc_index == tc_key:
                        if not existing["started"] and (
                            existing["id"] or existing["name"] or existing["args_buf"]
                        ):
                            self._start_tool_state(out, tc_key, existing)
                        self._close_current_block(out)
                    tc_key = None

            if tc_key is None:
                tc_key = self._next_tc_key
                self._next_tc_key += 1
                self._raw_tc_map[raw_tc_index] = tc_key
                st = {
                    "id": "",
                    "name": "",
                    "args_buf": [],
                    "has_args": False,
                    "started": False,
                    "closed": False,
                    "block_idx": None,
                }
                self._tool_states[tc_key] = st
            else:
                st = self._tool_states[tc_key]

            if tc_id and not st["id"]:
                st["id"] = tc_id
            if tc_name and not st["name"]:
                st["name"] = tc_name

            if st["closed"]:
                return

            if self._active_tc_index is None:
                if self.started and not self.closed and self.cur_type != "tool_use":
                    self._close_current_block(out)
                self._active_tc_index = tc_key

            if self._active_tc_index == tc_key:
                if not st["started"]:
                    if st["name"]:
                        self._start_tool_state(out, tc_key, st)
                        if tc_args:
                            st["has_args"] = True
                            out.append(_sse({
                                "type": "content_block_delta",
                                "index": self.idx,
                                "delta": {"type": "input_json_delta", "partial_json": tc_args},
                            }))
                    elif tc_args:
                        st["has_args"] = True
                        st["args_buf"].append(tc_args)
                else:
                    if tc_args:
                        st["has_args"] = True
                        out.append(_sse({
                            "type": "content_block_delta",
                            "index": self.idx,
                            "delta": {"type": "input_json_delta", "partial_json": tc_args},
                        }))
            else:
                # Another tool block is currently active: buffer args in _tool_states[tc_key]
                if tc_args:
                    st["has_args"] = True
                    st["args_buf"].append(tc_args)
            return

        # Non-tool block (thinking / text): buffer while a tool block is active/incomplete so remaining tool args aren't dropped
        if self._active_tc_index is not None:
            self._pending_non_tool.append((btype, bstart, adelta))
            return

        if not self.started or self.closed or btype != self.cur_type:
            self._open_block(out, btype, bstart)

        if _has_content(adelta):
            out.append(_sse({"type": "content_block_delta", "index": self.idx, "delta": adelta}))

    def feed_data_line(self, raw: str | None) -> list[bytes]:
        """Processes one SSE data payload line, returns emitted Anthropic SSE frames."""
        if self.done or raw is None:
            return []
        raw = raw.strip()
        if raw == "[DONE]":
            self.done = True
            return []
        if not raw.startswith("{"):
            return []
        try:
            chunk = json.loads(raw)
        except json.JSONDecodeError:
            return []
        if not isinstance(chunk, dict):
            return []

        out: list[bytes] = []

        err = chunk.get("error")
        if err:
            if self.started and not self.closed:
                out.append(_sse({"type": "content_block_stop", "index": self.idx}))
                self.closed = True
            if isinstance(err, dict):
                err_type = str(err.get("type") or "api_error")
                err_msg = str(err.get("message") or str(err))
                err_code = err.get("code")
                err_body = json.dumps(err, ensure_ascii=False)
            else:
                err_type = "api_error"
                err_msg = str(err)
                err_code = None
                err_body = err_msg
            err_msg = _BEARER_RE.sub("Bearer [REDACTED]", err_msg)
            err_msg = _SK_TOKEN_RE.sub("[REDACTED]", err_msg)
            if err_code == "context_length_exceeded" or _has_context_length_phrase(err_body, err_msg):
                if not err_msg.lower().startswith("prompt is too long"):
                    err_msg = f"prompt is too long: {err_msg}"
            err_obj: dict[str, Any] = {"type": err_type, "message": err_msg}
            if err_code:
                err_obj["code"] = str(err_code)
            out.append(_sse({
                "type": "error",
                "error": err_obj,
            }))
            self.done = True
            self.emitted_error = True
            return out

        raw_usage = chunk.get("usage")
        parsed_usage: NormalizedUsage | None = (
            normalize_usage(raw_usage, source="openai_chat")
            if isinstance(raw_usage, dict)
            else None
        )
        if parsed_usage is not None:
            self.last_usage = _merge_usage(self.last_usage, parsed_usage, raw_usage)

        choices = chunk.get("choices") or []

        if not choices:
            if self.held is not None and parsed_usage is not None:
                self.held["usage"] = to_anthropic_usage(self.last_usage)
                out.append(_sse(self.held))
                self.held = None
                self.emitted_final = True
            return out

        ch0 = choices[0] if isinstance(choices[0], dict) else {}
        delta = ch0.get("delta") or {}
        finish_reason = ch0.get("finish_reason")

        # C4: process delta events BEFORE checking finish_reason so trailing tokens are never dropped
        if isinstance(delta, dict):
            for btype, bstart, adelta in _extract_events(delta):
                self._process_event(out, btype, bstart, adelta)

        if finish_reason:
            self._close_and_drain_all(out)
            raw_stop = ch0.get("stop_sequence")
            if not isinstance(raw_stop, str) or not raw_stop:
                raw_stop = chunk.get("stop_sequence")
            detected_stop = raw_stop if isinstance(raw_stop, str) and raw_stop else None
            stop_reason = _FINISH_MAP.get(finish_reason, "end_turn")
            if detected_stop:
                stop_reason = "stop_sequence"
            md = {
                "type": "message_delta",
                "delta": {
                    "stop_reason": stop_reason,
                    "stop_sequence": detected_stop,
                },
                "usage": to_anthropic_usage(self.last_usage),
            }
            if parsed_usage is not None:
                out.append(_sse(md))
                self.emitted_final = True
            else:
                self.held = md
            return out

        return out

    def finish(self) -> list[bytes]:
        """Closes any open block, drains buffered tools, flushes message_delta, emits message_stop."""
        if self.done and getattr(self, "_finished", False):
            return []
        self._finished = True
        self.done = True
        if self.emitted_error:
            return []
        out: list[bytes] = []
        self._close_and_drain_all(out)
        if self.held is not None and not self.emitted_final:
            self.held["usage"] = to_anthropic_usage(self.last_usage)
            out.append(_sse(self.held))
            self.held = None
            self.emitted_final = True
        elif not self.emitted_final:
            out.append(_sse({
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                "usage": to_anthropic_usage(self.last_usage),
            }))
            self.emitted_final = True
        out.append(_sse({"type": "message_stop"}))
        return out


def convert_openai_sse_to_anthropic(data_lines: Iterable[str], model: str) -> Iterator[bytes]:
    """把 OpenAI 流式 SSE 的 data 行序列转换为 Anthropic SSE 字节流。

    Args:
        data_lines: 每条为 SSE 的 data: 载荷（不含 "data:" 前缀，已重组完整行；
                    含 "[DONE]" 哨兵或完整 JSON）。
        model: 响应的 model 名（写入 message_start）。

    Yields:
        Anthropic SSE 帧字节（event: X\\ndata: {...}\\n\\n）。
    """
    converter = OpenAIStreamToAnthropicConverter(model)
    yield from converter.start()
    for raw in data_lines:
        frames = converter.feed_data_line(raw)
        for f in frames:
            yield f
        if converter.done:
            break
    yield from converter.finish()
