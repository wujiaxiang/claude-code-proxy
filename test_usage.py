"""
三协议规范化 usage 模块 (gateways/usage.py) 单测。

覆盖 openai_chat / openai_responses / anthropic 归一化、bool/None/非 int 防护、
以及 to_openai_usage / to_anthropic_usage 转换（无伪造零键）。

用法:
  .venv/bin/python test_usage.py
  .venv/bin/python -m pytest -q test_usage.py
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
import types

from anthropic_convert import convert_openai_response_to_anthropic
from gateways.copilot import (
    ResponsesUpstreamFailedError,
    _copilot_responses_to_chat_body,
    _write_copilot_responses_stream,
    copilot_responses_error_payload,
)
from gateways.usage import (
    NormalizedUsage,
    normalize_usage,
    to_anthropic_usage,
    to_openai_usage,
)


def test_normalize_invalid_or_empty_returns_none():
    assert normalize_usage(None, source="openai_chat") is None
    assert normalize_usage([], source="openai_responses") is None
    assert normalize_usage("usage", source="anthropic") is None
    assert normalize_usage({}, source="openai_chat") is None
    assert normalize_usage({}, source="openai_responses") is None
    assert normalize_usage({}, source="anthropic") is None
    assert normalize_usage({"total_tokens": 100}, source="openai_chat") is None
    assert normalize_usage(
        {"prompt_tokens": True, "completion_tokens": "50"}, source="openai_chat"
    ) is None
    assert normalize_usage(
        {"input_tokens": False, "output_tokens": None}, source="openai_responses"
    ) is None
    assert normalize_usage(
        {"input_tokens": 12.5, "output_tokens": True}, source="anthropic"
    ) is None


def test_normalize_openai_chat_variants():
    u = normalize_usage(
        {
            "prompt_tokens": 1200,
            "completion_tokens": 300,
            "total_tokens": 1500,
            "prompt_tokens_details": {"cached_tokens": 800, "cache_creation": 100},
            "completion_tokens_details": {"reasoning_tokens": 120},
        },
        source="openai_chat",
    )
    assert u == NormalizedUsage(
        input_total=1200,
        output_total=300,
        cache_read=800,
        cache_creation=100,
        reasoning=120,
    )

    # DeepSeek prompt_cache_hit_tokens + cache_creation_input_tokens + input_tokens/output_tokens fallbacks
    u2 = normalize_usage(
        {
            "input_tokens": 500,
            "output_tokens": 50,
            "prompt_cache_hit_tokens": 400,
            "prompt_tokens_details": {"cache_creation_input_tokens": 60},
        },
        source="openai_chat",
    )
    assert u2 == NormalizedUsage(
        input_total=500,
        output_total=50,
        cache_read=400,
        cache_creation=60,
        reasoning=0,
    )

    # Explicit zeros are preserved (not treated as missing)
    u_zero = normalize_usage({"prompt_tokens": 0, "completion_tokens": 0}, source="openai_chat")
    assert u_zero == NormalizedUsage(input_total=0, output_total=0)


def test_normalize_openai_responses():
    u = normalize_usage(
        {
            "input_tokens": 900,
            "output_tokens": 250,
            "input_tokens_details": {"cached_tokens": 600},
            "output_tokens_details": {"reasoning_tokens": 80},
        },
        source="openai_responses",
    )
    assert u == NormalizedUsage(
        input_total=900,
        output_total=250,
        cache_read=600,
        cache_creation=0,
        reasoning=80,
    )


def test_normalize_openai_responses_cache_creation():
    # 1) cache_creation_input_tokens inside input_tokens_details subtracted cleanly
    u_details = normalize_usage(
        {
            "input_tokens": 1000,
            "output_tokens": 50,
            "input_tokens_details": {"cached_tokens": 600, "cache_creation_input_tokens": 150},
        },
        source="openai_responses",
    )
    assert u_details == NormalizedUsage(
        input_total=1000,
        output_total=50,
        cache_read=600,
        cache_creation=150,
        reasoning=0,
    )
    assert to_anthropic_usage(u_details) == {
        "input_tokens": 250,
        "output_tokens": 50,
        "cache_read_input_tokens": 600,
        "cache_creation_input_tokens": 150,
    }

    # 2) top-level + input_tokens_details both present -> no double-counting
    u_both = normalize_usage(
        {
            "input_tokens": 1000,
            "output_tokens": 50,
            "cache_creation_input_tokens": 150,
            "input_tokens_details": {"cached_tokens": 600, "cache_creation_input_tokens": 150},
        },
        source="openai_responses",
    )
    assert u_both == NormalizedUsage(
        input_total=1000,
        output_total=50,
        cache_read=600,
        cache_creation=150,
        reasoning=0,
    )
    assert to_anthropic_usage(u_both) == {
        "input_tokens": 250,
        "output_tokens": 50,
        "cache_read_input_tokens": 600,
        "cache_creation_input_tokens": 150,
    }

    # 3) top-level cache_creation_input_tokens only
    u_top = normalize_usage(
        {
            "input_tokens": 500,
            "output_tokens": 20,
            "cache_creation_input_tokens": 100,
        },
        source="openai_responses",
    )
    assert u_top == NormalizedUsage(
        input_total=500,
        output_total=20,
        cache_read=0,
        cache_creation=100,
        reasoning=0,
    )
    assert to_anthropic_usage(u_top) == {
        "input_tokens": 400,
        "output_tokens": 20,
        "cache_creation_input_tokens": 100,
    }


def test_normalize_anthropic():
    u = normalize_usage(
        {
            "input_tokens": 100,
            "output_tokens": 50,
            "cache_read_input_tokens": 400,
            "cache_creation_input_tokens": 200,
        },
        source="anthropic",
    )
    assert u == NormalizedUsage(
        input_total=700,
        output_total=50,
        cache_read=400,
        cache_creation=200,
        reasoning=0,
    )

    # Partial message_delta with output_tokens only
    u_delta = normalize_usage({"output_tokens": 42}, source="anthropic")
    assert u_delta == NormalizedUsage(input_total=0, output_total=42)


def test_bool_and_non_int_fields_safely_ignored():
    u = normalize_usage(
        {
            "prompt_tokens": 100,
            "completion_tokens": 20,
            "prompt_tokens_details": {"cached_tokens": True, "cache_creation": "bad"},
            "completion_tokens_details": {"reasoning_tokens": False},
        },
        source="openai_chat",
    )
    assert u == NormalizedUsage(input_total=100, output_total=20, cache_read=0, cache_creation=0, reasoning=0)


def test_to_openai_usage():
    assert to_openai_usage(None) is None

    plain = NormalizedUsage(input_total=100, output_total=25)
    assert to_openai_usage(plain) == {
        "prompt_tokens": 100,
        "completion_tokens": 25,
        "total_tokens": 125,
    }

    rich = NormalizedUsage(input_total=700, output_total=50, cache_read=400, cache_creation=200, reasoning=30)
    assert to_openai_usage(rich) == {
        "prompt_tokens": 700,
        "completion_tokens": 50,
        "total_tokens": 750,
        "prompt_tokens_details": {"cached_tokens": 400, "cache_creation": 200},
        "completion_tokens_details": {"reasoning_tokens": 30},
    }


def test_to_anthropic_usage_and_roundtrip():
    assert to_anthropic_usage(None) == {"input_tokens": 0, "output_tokens": 0}

    plain = NormalizedUsage(input_total=100, output_total=25)
    assert to_anthropic_usage(plain) == {"input_tokens": 100, "output_tokens": 25}

    rich = NormalizedUsage(input_total=700, output_total=50, cache_read=400, cache_creation=200)
    assert to_anthropic_usage(rich) == {
        "input_tokens": 100,
        "output_tokens": 50,
        "cache_read_input_tokens": 400,
        "cache_creation_input_tokens": 200,
    }

    # Clamp input_tokens at 0 if cache exceeds input_total
    weird = NormalizedUsage(input_total=50, output_total=10, cache_read=100)
    assert to_anthropic_usage(weird) == {
        "input_tokens": 0,
        "output_tokens": 10,
        "cache_read_input_tokens": 100,
    }


def test_anthropic_convert_response_usage_and_finish_reason():
    # DeepSeek aliases + cache subtraction + reasoning_content preservation
    out = convert_openai_response_to_anthropic(
        {
            "id": "chatcmpl-ds",
            "model": "deepseek-chat",
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": "done",
                    "reasoning_content": "thought",
                },
                "finish_reason": "stop",
            }],
            "usage": {
                "prompt_tokens": 1000,
                "completion_tokens": 50,
                "prompt_cache_hit_tokens": 600,
                "prompt_tokens_details": {"cache_creation_input_tokens": 100},
            },
        },
        "claude-sonnet-4-6",
    )
    assert out["stop_reason"] == "end_turn"
    assert out["content"] == [
        {"type": "thinking", "thinking": "thought", "signature": ""},
        {"type": "text", "text": "done"},
    ]
    assert out["usage"] == {
        "input_tokens": 300,
        "output_tokens": 50,
        "cache_read_input_tokens": 600,
        "cache_creation_input_tokens": 100,
    }

    # "usage": null + finish_reason="tool_calls" -> safe minimal usage & tool_use stop_reason
    out_null = convert_openai_response_to_anthropic(
        {
            "choices": [{"message": {"role": "assistant", "content": ""}, "finish_reason": "tool_calls"}],
            "usage": None,
        },
        "claude-sonnet-4-6",
    )
    assert out_null["stop_reason"] == "tool_use"
    assert out_null["usage"] == {"input_tokens": 0, "output_tokens": 0}

    # Unknown / None finish_reason preserved safely
    out_none = convert_openai_response_to_anthropic(
        {"choices": [{"message": {"content": "x"}, "finish_reason": None}]},
        "claude-sonnet-4-6",
    )
    assert out_none["stop_reason"] is None
    out_unknown = convert_openai_response_to_anthropic(
        {"choices": [{"message": {"content": "x"}, "finish_reason": "custom_stop"}]},
        "claude-sonnet-4-6",
    )
    assert out_unknown["stop_reason"] == "end_turn"


def test_copilot_responses_to_chat_usage_and_failed_status():
    ok_body = _copilot_responses_to_chat_body(
        {
            "status": "completed",
            "output": [{"type": "message", "content": [{"type": "output_text", "text": "hi"}]}],
            "usage": {
                "input_tokens": 900,
                "output_tokens": 250,
                "input_tokens_details": {"cached_tokens": 600},
                "output_tokens_details": {"reasoning_tokens": 80},
            },
        },
        "gpt-5.3-codex",
    )
    assert ok_body["choices"][0]["finish_reason"] == "stop"
    assert ok_body["usage"] == {
        "prompt_tokens": 900,
        "completion_tokens": 250,
        "total_tokens": 1150,
        "prompt_tokens_details": {"cached_tokens": 600},
        "completion_tokens_details": {"reasoning_tokens": 80},
    }

    no_usage_body = _copilot_responses_to_chat_body(
        {
            "status": "completed",
            "output": [{"type": "message", "content": [{"type": "output_text", "text": "hi"}]}],
        },
        "gpt-5.3-codex",
    )
    assert "usage" not in no_usage_body

    failed_resp = {
        "status": "failed",
        "error": {"code": "rate_limit_exceeded", "message": "Too many requests"},
    }
    err_payload = copilot_responses_error_payload(failed_resp)
    assert err_payload is not None
    assert err_payload["error"]["code"] == "rate_limit_exceeded"
    assert err_payload["error"]["type"] == "rate_limit_error"
    assert copilot_responses_error_payload({"status": "completed"}) is None

    try:
        _copilot_responses_to_chat_body(failed_resp, "gpt-5.3-codex")
        raise AssertionError("expected ResponsesUpstreamFailedError")
    except ResponsesUpstreamFailedError as exc:
        assert exc.http_status == 429
        assert exc.error_type == "rate_limit_error"
        assert exc.error_code == "rate_limit_exceeded"
        assert "Too many requests" in str(exc)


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


def test_copilot_responses_stream_failed_and_completed_usage():
    async def run():
        with _stub_server_logger():
            # 1) response.failed emits OpenAI SSE error frame (no finish_reason) and returns False
            w_fail = _FakeWriter()
            r_fail = _FakeSseResp([
                f"data: {json.dumps({'type': 'response.created'})}",
                f"data: {json.dumps({'type': 'response.failed', 'response': {'status': 'failed', 'error': {'code': 'server_error', 'message': 'upstream boom'}}})}",
            ])
            ok_fail = await _write_copilot_responses_stream(w_fail, r_fail, "gpt-5.3-codex", "copilot")
            assert ok_fail is False
            raw_fail = w_fail.buf.decode("utf-8")
            assert '"finish_reason":"stop"' not in raw_fail.replace(" ", "")
            assert '"finish_reason":"tool_calls"' not in raw_fail.replace(" ", "")
            frames_fail = [
                json.loads(seg[6:])
                for seg in raw_fail.strip().split("\n\n")
                if seg.startswith("data: ") and seg[6:] != "[DONE]"
            ]
            assert any(
                "error" in f and f["error"]["message"] == "upstream boom" and f["error"]["code"] == "server_error"
                for f in frames_fail
            ), frames_fail
            assert raw_fail.strip().endswith("data: [DONE]")

            # 2) response.completed without usage omits usage; with usage preserves details and returns True
            w_ok = _FakeWriter()
            r_ok = _FakeSseResp([
                f"data: {json.dumps({'type': 'response.created'})}",
                f"data: {json.dumps({'type': 'response.output_text.delta', 'delta': 'ok'})}",
                f"data: {json.dumps({'type': 'response.completed', 'response': {'status': 'completed'}})}",
            ])
            ok_clean = await _write_copilot_responses_stream(w_ok, r_ok, "gpt-5.3-codex", "copilot")
            assert ok_clean is True
            frames_ok = [
                json.loads(seg[6:])
                for seg in w_ok.buf.decode("utf-8").strip().split("\n\n")
                if seg.startswith("data: ") and seg[6:] != "[DONE]"
            ]
            assert "usage" not in frames_ok[-1], frames_ok[-1]

            # 3) response.completed with usage preserves cached_tokens & reasoning_tokens
            w_rich = _FakeWriter()
            r_rich = _FakeSseResp([
                f"data: {json.dumps({'type': 'response.created'})}",
                f"data: {json.dumps({'type': 'response.output_text.delta', 'delta': 'hi'})}",
                f"data: {json.dumps({'type': 'response.completed', 'response': {'status': 'completed', 'usage': {'input_tokens': 300, 'output_tokens': 40, 'input_tokens_details': {'cached_tokens': 120}, 'output_tokens_details': {'reasoning_tokens': 15}}}})}",
            ])
            ok_rich = await _write_copilot_responses_stream(w_rich, r_rich, "gpt-5.3-codex", "copilot")
            assert ok_rich is True
            frames_rich = [
                json.loads(seg[6:])
                for seg in w_rich.buf.decode("utf-8").strip().split("\n\n")
                if seg.startswith("data: ") and seg[6:] != "[DONE]"
            ]
            assert frames_rich[-1]["usage"] == {
                "prompt_tokens": 300,
                "completion_tokens": 40,
                "total_tokens": 340,
                "prompt_tokens_details": {"cached_tokens": 120},
                "completion_tokens_details": {"reasoning_tokens": 15},
            }, frames_rich[-1]

    asyncio.run(run())


def main() -> int:
    tests = [
        test_normalize_invalid_or_empty_returns_none,
        test_normalize_openai_chat_variants,
        test_normalize_openai_responses,
        test_normalize_openai_responses_cache_creation,
        test_normalize_anthropic,
        test_bool_and_non_int_fields_safely_ignored,
        test_to_openai_usage,
        test_to_anthropic_usage_and_roundtrip,
        test_anthropic_convert_response_usage_and_finish_reason,
        test_copilot_responses_to_chat_usage_and_failed_status,
        test_copilot_responses_stream_failed_and_completed_usage,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"PASS {fn.__name__}")
        except Exception as exc:
            print(f"FAIL {fn.__name__}: {exc}")
            failed += 1
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
