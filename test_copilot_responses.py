"""
test_copilot_responses.py — Batch 1 protocol translation tests for gateways/copilot.py.

Usage:
  .venv/bin/python test_copilot_responses.py
"""
import asyncio
import contextlib
import hashlib
import json
import sys
import traceback
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from gateways.copilot import (  # noqa: E402
    _copilot_chat_to_responses_body,
    _copilot_responses_to_chat_body,
    _write_copilot_responses_stream,
)


@contextlib.contextmanager
def _stub_server_logger():
    saved = sys.modules.get("server")
    stub = types.ModuleType("server")
    stub.logger = types.SimpleNamespace(
        info=lambda *a, **k: None,
        warning=lambda *a, **k: None,
        debug=lambda *a, **k: None,
        error=lambda *a, **k: None,
    )
    sys.modules["server"] = stub
    try:
        yield
    finally:
        if saved is None:
            sys.modules.pop("server", None)
        else:
            sys.modules["server"] = saved


class _FakeWriter:
    def __init__(self):
        self.buf = bytearray()

    def write(self, data: bytes) -> None:
        self.buf.extend(data)

    async def drain(self) -> None:
        pass


class _FakeSseResp:
    def __init__(self, lines: list[str]):
        self._lines = lines

    async def aiter_lines(self):
        for line in self._lines:
            yield line


def _parse_sse_frames(raw: bytes) -> tuple[list[dict], bool]:
    text = raw.decode("utf-8")
    frames = []
    done = False
    for seg in text.strip().split("\n\n"):
        if not seg.startswith("data: "):
            continue
        payload = seg[6:]
        if payload == "[DONE]":
            done = True
            continue
        frames.append(json.loads(payload))
    return frames, done


def test_multipart_content_and_images():
    data_uri = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAAB"
    out = _copilot_chat_to_responses_body({
        "model": "gpt-5.3-codex",
        "messages": [
            {
                "role": "system",
                "content": [{"type": "text", "text": "Be concise."}],
            },
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "What is in this screenshot?"},
                    {"type": "image_url", "image_url": {"url": data_uri, "detail": "high"}},
                    {"type": "image_url", "image_url": "https://example.com/a.png"},
                ],
            },
            {
                "role": "assistant",
                "content": [{"type": "text", "text": "I see an error."}],
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "inspect", "arguments": "{}"},
                    }
                ],
            },
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "Done."},
                    {"type": "output_text", "text": "Already output."},
                    123,
                    {"type": "custom_part", "foo": 456},
                ],
            },
            {
                "role": "user",
                "content": [
                    {"type": "input_text", "text": "Already input."},
                    {"type": "input_image", "image_url": "https://example.com/b.png"},
                    {"type": "custom_part", "foo": 123},
                ],
            },
        ],
    })

    assert out["instructions"] == "Be concise."
    inp = out["input"]
    assert inp[0] == {
        "type": "message",
        "role": "user",
        "content": [
            {"type": "input_text", "text": "What is in this screenshot?"},
            {"type": "input_image", "image_url": data_uri, "detail": "high"},
            {"type": "input_image", "image_url": "https://example.com/a.png"},
        ],
    }, inp[0]
    assert inp[1] == {
        "type": "message",
        "role": "assistant",
        "content": [{"type": "output_text", "text": "I see an error."}],
    }, inp[1]
    assert inp[2]["type"] == "function_call"
    assert inp[3] == {
        "type": "message",
        "role": "assistant",
        "content": [
            {"type": "output_text", "text": "Done."},
            {"type": "output_text", "text": "Already output."},
            {"type": "output_text", "text": "123"},
            {"type": "output_text", "text": json.dumps({"type": "custom_part", "foo": 456}, ensure_ascii=False)},
        ],
    }, inp[3]
    assert inp[4] == {
        "type": "message",
        "role": "user",
        "content": [
            {"type": "input_text", "text": "Already input."},
            {"type": "input_image", "image_url": "https://example.com/b.png"},
            {"type": "input_text", "text": json.dumps({"type": "custom_part", "foo": 123}, ensure_ascii=False)},
        ],
    }, inp[4]


def test_strip_chat_only_params_and_metadata():
    long_user = "u" * 100
    out = _copilot_chat_to_responses_body({
        "model": "gpt-5.4-mini",
        "messages": [{"role": "user", "content": "hi"}],
        "temperature": 0.4,
        "top_p": 0.9,
        "top_logprobs": 3,
        "user": long_user,
        "stop": ["\n\n"],
        "frequency_penalty": 0.5,
        "presence_penalty": 0.2,
        "logprobs": True,
        "seed": 42,
        "metadata": {i: i * 10 for i in range(20)},
    })

    for stripped in ("stop", "frequency_penalty", "presence_penalty", "logprobs", "seed"):
        assert stripped not in out, f"{stripped} must be stripped"

    assert out["temperature"] == 0.4
    assert out["top_p"] == 0.9
    assert out["top_logprobs"] == 3
    assert out["user"] == hashlib.sha256(long_user.encode("utf-8")).hexdigest()
    assert len(out["user"]) == 64

    assert isinstance(out["metadata"], dict)
    assert len(out["metadata"]) == 16
    assert all(isinstance(k, str) and isinstance(v, str) for k, v in out["metadata"].items())
    assert out["metadata"]["0"] == "0"

    # Invalid or empty metadata is omitted
    out_empty_meta = _copilot_chat_to_responses_body({
        "model": "gpt-5.4-mini",
        "messages": [{"role": "user", "content": "hi"}],
        "metadata": {},
    })
    assert "metadata" not in out_empty_meta

    out_bad_meta = _copilot_chat_to_responses_body({
        "model": "gpt-5.4-mini",
        "messages": [{"role": "user", "content": "hi"}],
        "metadata": ["not", "a", "dict"],
    })
    assert "metadata" not in out_bad_meta

    # Key > 64 chars and value > 512 chars are truncated to OpenAI Responses limits
    out_trunc_meta = _copilot_chat_to_responses_body({
        "model": "gpt-5.4-mini",
        "messages": [{"role": "user", "content": "hi"}],
        "metadata": {"k" * 80: "v" * 600},
    })
    assert out_trunc_meta["metadata"] == {"k" * 64: "v" * 512}, out_trunc_meta["metadata"]


def test_max_output_tokens_zero_and_floor():
    # max_tokens=0 must not be treated as falsy; clamped to 16
    out_zero = _copilot_chat_to_responses_body({
        "model": "gpt-5.4-mini",
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 0,
        "max_completion_tokens": 500,
    })
    assert out_zero["max_output_tokens"] == 16, out_zero

    out_small = _copilot_chat_to_responses_body({
        "model": "gpt-5.4-mini",
        "messages": [{"role": "user", "content": "hi"}],
        "max_completion_tokens": 5,
    })
    assert out_small["max_output_tokens"] == 16, out_small

    out_exact = _copilot_chat_to_responses_body({
        "model": "gpt-5.4-mini",
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 16,
    })
    assert out_exact["max_output_tokens"] == 16

    out_large = _copilot_chat_to_responses_body({
        "model": "gpt-5.4-mini",
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 1024,
    })
    assert out_large["max_output_tokens"] == 1024

    out_none = _copilot_chat_to_responses_body({
        "model": "gpt-5.4-mini",
        "messages": [{"role": "user", "content": "hi"}],
    })
    assert "max_output_tokens" not in out_none


def test_strip_sampling_on_reasoning():
    # Active reasoning effort strips temperature and top_p
    out_active = _copilot_chat_to_responses_body({
        "model": "gpt-5.3-codex",
        "messages": [{"role": "user", "content": "hi"}],
        "reasoning_effort": "high",
        "temperature": 0.7,
        "top_p": 0.95,
    })
    assert out_active["reasoning"] == {"effort": "high"}
    assert "temperature" not in out_active
    assert "top_p" not in out_active

    # xhigh stays xhigh (no clamping in copilot.py) and strips sampling
    out_xhigh = _copilot_chat_to_responses_body({
        "model": "gpt-6-terra",
        "messages": [{"role": "user", "content": "hi"}],
        "reasoning": {"effort": "xhigh", "summary": "auto"},
        "temperature": 0.2,
        "top_p": 0.5,
    })
    assert out_xhigh["reasoning"] == {"effort": "xhigh", "summary": "auto"}
    assert "temperature" not in out_xhigh
    assert "top_p" not in out_xhigh

    # effort='none' preserves temperature and top_p
    out_none_effort = _copilot_chat_to_responses_body({
        "model": "gpt-5.3-codex",
        "messages": [{"role": "user", "content": "hi"}],
        "reasoning_effort": "none",
        "temperature": 0.7,
        "top_p": 0.95,
    })
    assert out_none_effort["reasoning"] == {"effort": "none"}
    assert out_none_effort["temperature"] == 0.7
    assert out_none_effort["top_p"] == 0.95

    # reasoning dict without effort preserves temperature and top_p
    out_no_effort = _copilot_chat_to_responses_body({
        "model": "gpt-5.3-codex",
        "messages": [{"role": "user", "content": "hi"}],
        "reasoning": {"summary": "auto"},
        "temperature": 0.6,
        "top_p": 0.8,
    })
    assert out_no_effort["temperature"] == 0.6
    assert out_no_effort["top_p"] == 0.8


def test_stream_incomplete_cancelled_and_error():
    async def run():
        with _stub_server_logger():
            # 1) response.incomplete -> finish_reason="length" + usage
            w_inc = _FakeWriter()
            r_inc = _FakeSseResp([
                f"data: {json.dumps({'type': 'response.created'})}",
                f"data: {json.dumps({'type': 'response.output_text.delta', 'delta': 'partial'})}",
                f"data: {json.dumps({'type': 'response.incomplete', 'response': {'status': 'incomplete', 'incomplete_details': {'reason': 'max_output_tokens'}, 'usage': {'input_tokens': 100, 'output_tokens': 16}}})}",
            ])
            ok_inc = await _write_copilot_responses_stream(w_inc, r_inc, "gpt-5.3-codex", "copilot")
            assert ok_inc is True
            frames_inc, done_inc = _parse_sse_frames(w_inc.buf)
            assert done_inc is True
            assert frames_inc[-1]["choices"][0]["finish_reason"] == "length", frames_inc[-1]
            assert frames_inc[-1]["usage"] == {
                "prompt_tokens": 100,
                "completion_tokens": 16,
                "total_tokens": 116,
            }, frames_inc[-1]

            # 2) response.incomplete with content_filter -> finish_reason="content_filter"
            w_cf = _FakeWriter()
            r_cf = _FakeSseResp([
                f"data: {json.dumps({'type': 'response.created'})}",
                f"data: {json.dumps({'type': 'response.incomplete', 'response': {'status': 'incomplete', 'incomplete_details': {'reason': 'content_filter'}}})}",
            ])
            ok_cf = await _write_copilot_responses_stream(w_cf, r_cf, "gpt-5.3-codex", "copilot")
            assert ok_cf is True
            frames_cf, done_cf = _parse_sse_frames(w_cf.buf)
            assert done_cf is True
            assert frames_cf[-1]["choices"][0]["finish_reason"] == "content_filter", frames_cf[-1]

            # 3) response.cancelled -> finish_reason="stop" + usage
            w_can = _FakeWriter()
            r_can = _FakeSseResp([
                f"data: {json.dumps({'type': 'response.created'})}",
                f"data: {json.dumps({'type': 'response.output_text.delta', 'delta': 'hi'})}",
                f"data: {json.dumps({'type': 'response.cancelled', 'response': {'status': 'cancelled', 'usage': {'input_tokens': 50, 'output_tokens': 5}}})}",
            ])
            ok_can = await _write_copilot_responses_stream(w_can, r_can, "gpt-5.3-codex", "copilot")
            assert ok_can is True
            frames_can, done_can = _parse_sse_frames(w_can.buf)
            assert done_can is True
            assert frames_can[-1]["choices"][0]["finish_reason"] == "stop", frames_can[-1]
            assert frames_can[-1]["usage"] == {
                "prompt_tokens": 50,
                "completion_tokens": 5,
                "total_tokens": 55,
            }, frames_can[-1]

            # 4) top-level type=="error" -> OpenAI error frame + [DONE], returns False
            w_err = _FakeWriter()
            r_err = _FakeSseResp([
                f"data: {json.dumps({'type': 'response.created'})}",
                f"data: {json.dumps({'type': 'error', 'code': 'rate_limit_exceeded', 'message': 'Too fast'})}",
            ])
            ok_err = await _write_copilot_responses_stream(w_err, r_err, "gpt-5.3-codex", "copilot")
            assert ok_err is False
            frames_err, done_err = _parse_sse_frames(w_err.buf)
            assert done_err is True
            assert not any(
                f.get("choices", [{}])[0].get("finish_reason") is not None
                for f in frames_err if "choices" in f
            ), frames_err
            assert any(
                "error" in f and f["error"]["code"] == "rate_limit_exceeded" and "Too fast" in f["error"]["message"]
                for f in frames_err
            ), frames_err

    asyncio.run(run())


def test_stream_function_call_arguments_done_and_output_item_done():
    def _collect_tool_args(frames: list[dict]) -> dict[int, dict]:
        acc: dict[int, dict] = {}
        for f in frames:
            for ch in f.get("choices", []):
                for tc in ch.get("delta", {}).get("tool_calls", []):
                    idx = tc["index"]
                    entry = acc.setdefault(idx, {"id": None, "name": "", "arguments": ""})
                    if tc.get("id"):
                        entry["id"] = tc["id"]
                    fn = tc.get("function", {})
                    if fn.get("name"):
                        entry["name"] += fn["name"]
                    if fn.get("arguments"):
                        entry["arguments"] += fn["arguments"]
        return acc

    async def run():
        with _stub_server_logger():
            # Case A: deltas WERE sent -> .done and output_item.done must NOT duplicate arguments
            w_a = _FakeWriter()
            args_a = json.dumps({"a": 1}, separators=(",", ":"))
            r_a = _FakeSseResp([
                f"data: {json.dumps({'type': 'response.created'})}",
                f"data: {json.dumps({'type': 'response.output_item.added', 'output_index': 0, 'item': {'id': 'fc_0', 'call_id': 'call_0', 'type': 'function_call', 'name': 'read', 'arguments': ''}})}",
                "data: " + json.dumps({"type": "response.function_call_arguments.delta", "output_index": 0, "item_id": "enc_1", "delta": args_a[:5]}),
                "data: " + json.dumps({"type": "response.function_call_arguments.delta", "output_index": 0, "item_id": "enc_2", "delta": args_a[5:]}),
                "data: " + json.dumps({"type": "response.function_call_arguments.done", "output_index": 0, "item_id": "enc_3", "call_id": "call_0", "arguments": args_a}),
                "data: " + json.dumps({"type": "response.output_item.done", "output_index": 0, "item": {"id": "enc_4", "call_id": "call_0", "type": "function_call", "name": "read", "arguments": args_a}}),
                f"data: {json.dumps({'type': 'response.completed', 'response': {'status': 'completed'}})}",
            ])
            ok_a = await _write_copilot_responses_stream(w_a, r_a, "gpt-5.3-codex", "copilot")
            assert ok_a is True
            frames_a, _ = _parse_sse_frames(w_a.buf)
            tools_a = _collect_tool_args(frames_a)
            assert tools_a[0]["arguments"] == '{"a":1}', tools_a
            assert frames_a[-1]["choices"][0]["finish_reason"] == "tool_calls"

            # Case B: deltas omitted, only function_call_arguments.done + output_item.done
            w_b = _FakeWriter()
            args_b = json.dumps({"b": 2}, separators=(",", ":"))
            r_b = _FakeSseResp([
                f"data: {json.dumps({'type': 'response.created'})}",
                f"data: {json.dumps({'type': 'response.output_item.added', 'output_index': 0, 'item': {'id': 'fc_1', 'call_id': 'call_1', 'type': 'function_call', 'name': 'write', 'arguments': ''}})}",
                "data: " + json.dumps({"type": "response.function_call_arguments.done", "output_index": 0, "item_id": "fc_1", "call_id": "call_1", "arguments": args_b}),
                "data: " + json.dumps({"type": "response.output_item.done", "output_index": 0, "item": {"id": "fc_1", "call_id": "call_1", "type": "function_call", "name": "write", "arguments": args_b}}),
                f"data: {json.dumps({'type': 'response.completed', 'response': {'status': 'completed'}})}",
            ])
            ok_b = await _write_copilot_responses_stream(w_b, r_b, "gpt-5.3-codex", "copilot")
            assert ok_b is True
            frames_b, _ = _parse_sse_frames(w_b.buf)
            tools_b = _collect_tool_args(frames_b)
            assert tools_b[0]["arguments"] == '{"b":2}', tools_b
            assert tools_b[0]["id"] == "call_1"
            assert tools_b[0]["name"] == "write"
            assert frames_b[-1]["choices"][0]["finish_reason"] == "tool_calls"

            # Case C: deltas and .arguments.done both omitted, only output_item.done (no output_item.added either)
            w_c = _FakeWriter()
            args_c = json.dumps({"c": 3}, separators=(",", ":"))
            r_c = _FakeSseResp([
                f"data: {json.dumps({'type': 'response.created'})}",
                "data: " + json.dumps({"type": "response.output_item.done", "output_index": 0, "item": {"id": "fc_2", "call_id": "call_2", "type": "function_call", "name": "glob", "arguments": args_c}}),
                f"data: {json.dumps({'type': 'response.completed', 'response': {'status': 'completed'}})}",
            ])
            ok_c = await _write_copilot_responses_stream(w_c, r_c, "gpt-5.3-codex", "copilot")
            assert ok_c is True
            frames_c, _ = _parse_sse_frames(w_c.buf)
            tools_c = _collect_tool_args(frames_c)
            assert tools_c[0]["id"] == "call_2", tools_c
            assert tools_c[0]["name"] == "glob", tools_c
            assert tools_c[0]["arguments"] == '{"c":3}', tools_c
            assert frames_c[-1]["choices"][0]["finish_reason"] == "tool_calls"

    asyncio.run(run())


def test_parallel_tool_calls_and_response_format():
    # parallel_tool_calls boolean forwarding (True/False), non-bool ignored
    out_ptc_false = _copilot_chat_to_responses_body({
        "model": "gpt-5.3-codex",
        "messages": [{"role": "user", "content": "hi"}],
        "parallel_tool_calls": False,
        "response_format": {"type": "text"},
    })
    assert out_ptc_false.get("parallel_tool_calls") is False, out_ptc_false
    assert out_ptc_false.get("text") == {"format": {"type": "text"}}, out_ptc_false

    out_ptc_true = _copilot_chat_to_responses_body({
        "model": "gpt-5.3-codex",
        "messages": [{"role": "user", "content": "hi"}],
        "parallel_tool_calls": True,
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": "answer_schema",
                "description": "Structured answer",
                "strict": True,
                "schema": {"type": "object", "properties": {"ok": {"type": "boolean"}}},
            },
        },
    })
    assert out_ptc_true.get("parallel_tool_calls") is True, out_ptc_true
    assert out_ptc_true.get("text") == {
        "format": {
            "type": "json_schema",
            "name": "answer_schema",
            "schema": {"type": "object", "properties": {"ok": {"type": "boolean"}}},
            "strict": True,
            "description": "Structured answer",
        }
    }, out_ptc_true

    # Non-bool parallel_tool_calls / strict and non-str description are ignored
    out_invalid = _copilot_chat_to_responses_body({
        "model": "gpt-5.3-codex",
        "messages": [{"role": "user", "content": "hi"}],
        "parallel_tool_calls": "yes",
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": "s",
                "schema": {},
                "strict": "true",
                "description": 123,
            },
        },
    })
    assert "parallel_tool_calls" not in out_invalid, out_invalid
    assert out_invalid["text"]["format"] == {"type": "json_schema", "name": "s", "schema": {}}, out_invalid


def test_reasoning_summary_nonstream_and_stream():
    # Non-streaming: reasoning item summary -> message["reasoning_content"]
    chat = _copilot_responses_to_chat_body({
        "status": "completed",
        "output": [
            {
                "type": "reasoning",
                "id": "rs_1",
                "summary": [
                    {"type": "summary_text", "text": "Step 1: inspect."},
                    {"type": "summary_text", "text": "Step 2: reply."},
                ],
            },
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "Final answer."}],
            },
        ],
    }, "gpt-5.3-codex")
    msg = chat["choices"][0]["message"]
    assert msg.get("reasoning_content") == "Step 1: inspect.\nStep 2: reply.", msg
    assert msg.get("content") == "Final answer.", msg

    # Empty reasoning summary does not populate reasoning_content
    chat_empty = _copilot_responses_to_chat_body({
        "status": "completed",
        "output": [
            {"type": "reasoning", "id": "rs_2", "summary": []},
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Hi"}]},
        ],
    }, "gpt-5.3-codex")
    assert "reasoning_content" not in chat_empty["choices"][0]["message"]

    # Streaming: response.reasoning_summary_text.delta -> {"reasoning_content": delta}
    async def run():
        with _stub_server_logger():
            w = _FakeWriter()
            resp = _FakeSseResp([
                f"data: {json.dumps({'type': 'response.created'})}",
                f"data: {json.dumps({'type': 'response.reasoning_summary_text.delta', 'delta': 'Think 1 '})}",
                f"data: {json.dumps({'type': 'response.reasoning_summary_text.delta', 'delta': 'Think 2'})}",
                f"data: {json.dumps({'type': 'response.output_text.delta', 'delta': 'Done.'})}",
                f"data: {json.dumps({'type': 'response.completed', 'response': {'status': 'completed'}})}",
            ])
            ok = await _write_copilot_responses_stream(w, resp, "gpt-5.3-codex", "copilot")
            assert ok is True
            frames, done = _parse_sse_frames(w.buf)
            assert done is True
            reasoning_deltas = [
                f["choices"][0]["delta"].get("reasoning_content")
                for f in frames
                if "choices" in f and "reasoning_content" in f["choices"][0].get("delta", {})
            ]
            assert reasoning_deltas == ["Think 1 ", "Think 2"], frames

    asyncio.run(run())


def test_stream_tool_index_isolation_without_output_item_added():
    def _collect_tools(frames: list[dict]) -> dict[int, dict]:
        acc: dict[int, dict] = {}
        for f in frames:
            for ch in f.get("choices", []):
                for tc in ch.get("delta", {}).get("tool_calls", []):
                    idx = tc["index"]
                    entry = acc.setdefault(idx, {"id": None, "name": "", "arguments": ""})
                    if tc.get("id"):
                        entry["id"] = tc["id"]
                    fn = tc.get("function", {})
                    if fn.get("name"):
                        entry["name"] += fn["name"]
                    if fn.get("arguments"):
                        entry["arguments"] += fn["arguments"]
        return acc

    async def run():
        with _stub_server_logger():
            # 1) Interleaved .delta without output_item.added and without output_index
            w1 = _FakeWriter()
            r1 = _FakeSseResp([
                f"data: {json.dumps({'type': 'response.created'})}",
                "data: " + json.dumps({"type": "response.function_call_arguments.delta", "call_id": "call_a", "item_id": "fc_a", "delta": '{"a":'}),
                "data: " + json.dumps({"type": "response.function_call_arguments.delta", "call_id": "call_b", "item_id": "fc_b", "delta": '{"b":'}),
                "data: " + json.dumps({"type": "response.function_call_arguments.delta", "call_id": "call_a", "item_id": "fc_a", "delta": "1}"}),
                "data: " + json.dumps({"type": "response.function_call_arguments.delta", "call_id": "call_b", "item_id": "fc_b", "delta": "2}"}),
                "data: " + json.dumps({"type": "response.function_call_arguments.done", "call_id": "call_a", "item_id": "fc_a", "arguments": '{"a":1}'}),
                "data: " + json.dumps({"type": "response.function_call_arguments.done", "call_id": "call_b", "item_id": "fc_b", "arguments": '{"b":2}'}),
                f"data: {json.dumps({'type': 'response.completed', 'response': {'status': 'completed'}})}",
            ])
            ok1 = await _write_copilot_responses_stream(w1, r1, "gpt-5.3-codex", "copilot")
            assert ok1 is True
            frames1, _ = _parse_sse_frames(w1.buf)
            tools1 = _collect_tools(frames1)
            assert set(tools1.keys()) == {0, 1}, tools1
            assert tools1[0]["id"] == "call_a" and tools1[0]["arguments"] == '{"a":1}', tools1
            assert tools1[1]["id"] == "call_b" and tools1[1]["arguments"] == '{"b":2}', tools1

            # 2) Tool 0 via output_item.added (index 0), Tool 1 via .done without output_item.added or output_index
            w2 = _FakeWriter()
            r2 = _FakeSseResp([
                f"data: {json.dumps({'type': 'response.created'})}",
                f"data: {json.dumps({'type': 'response.output_item.added', 'output_index': 0, 'item': {'id': 'fc_0', 'call_id': 'call_0', 'type': 'function_call', 'name': 't0', 'arguments': ''}})}",
                "data: " + json.dumps({"type": "response.function_call_arguments.done", "output_index": 0, "call_id": "call_0", "item_id": "fc_0", "arguments": '{"x":0}'}),
                "data: " + json.dumps({"type": "response.function_call_arguments.done", "call_id": "call_1", "item_id": "fc_1", "name": "t1", "arguments": '{"y":1}'}),
                f"data: {json.dumps({'type': 'response.completed', 'response': {'status': 'completed'}})}",
            ])
            ok2 = await _write_copilot_responses_stream(w2, r2, "gpt-5.3-codex", "copilot")
            assert ok2 is True
            frames2, _ = _parse_sse_frames(w2.buf)
            tools2 = _collect_tools(frames2)
            assert set(tools2.keys()) == {0, 1}, tools2
            assert tools2[0]["id"] == "call_0" and tools2[0]["arguments"] == '{"x":0}', tools2
            assert tools2[1]["id"] == "call_1" and tools2[1]["name"] == "t1" and tools2[1]["arguments"] == '{"y":1}', tools2

            # 3) Distinct item_id only (no call_id, no output_index)
            w3 = _FakeWriter()
            r3 = _FakeSseResp([
                f"data: {json.dumps({'type': 'response.created'})}",
                "data: " + json.dumps({"type": "response.function_call_arguments.delta", "item_id": "item_x", "delta": '{"k":1}'}),
                "data: " + json.dumps({"type": "response.function_call_arguments.delta", "item_id": "item_y", "delta": '{"m":2}'}),
                f"data: {json.dumps({'type': 'response.completed', 'response': {'status': 'completed'}})}",
            ])
            ok3 = await _write_copilot_responses_stream(w3, r3, "gpt-5.3-codex", "copilot")
            assert ok3 is True
            frames3, _ = _parse_sse_frames(w3.buf)
            tools3 = _collect_tools(frames3)
            assert set(tools3.keys()) == {0, 1}, tools3
            assert tools3[0]["arguments"] == '{"k":1}', tools3
            assert tools3[1]["arguments"] == '{"m":2}', tools3

    asyncio.run(run())


def main() -> int:
    tests = [
        test_multipart_content_and_images,
        test_strip_chat_only_params_and_metadata,
        test_max_output_tokens_zero_and_floor,
        test_strip_sampling_on_reasoning,
        test_stream_incomplete_cancelled_and_error,
        test_stream_function_call_arguments_done_and_output_item_done,
        test_parallel_tool_calls_and_response_format,
        test_reasoning_summary_nonstream_and_stream,
        test_stream_tool_index_isolation_without_output_item_added,
    ]
    passed = 0
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"PASS {fn.__name__}")
            passed += 1
        except Exception as exc:
            print(f"FAIL {fn.__name__}: {exc}")
            traceback.print_exc()
            failed += 1
    print(f"\n{passed}/{passed + failed} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
