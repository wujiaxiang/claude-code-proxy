"""
test_thinking.py — 统一 thinking/reasoning effort 规范化与各网关集成测试。

用法:
  .venv/bin/python test_thinking.py
  .venv/bin/pytest test_thinking.py
"""

import asyncio
import contextlib
import importlib
import json
import sys
import types
import warnings
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from anthropic_convert import (  # noqa: E402
    convert_anthropic_request_to_openai,
    convert_openai_response_to_anthropic,
)
from gateways.copilot import _copilot_chat_to_responses_body  # noqa: E402
from gateways.open_go import open_go_chat_to_responses  # noqa: E402
from gateways.thinking import (  # noqa: E402
    EFFORT_LEVELS,
    apply_effort_to_openai_body,
    clamp_effort,
    extract_anthropic_effort,
    extract_openai_effort,
    normalize_effort,
    resolve_header_effort,
)


def test_normalize_effort():
    assert EFFORT_LEVELS == ("none", "minimal", "low", "medium", "high", "xhigh", "max")
    for lvl in EFFORT_LEVELS:
        assert normalize_effort(lvl) == lvl
        assert normalize_effort(f"  {lvl.upper()} \t") == lvl
    assert normalize_effort("") is None
    assert normalize_effort("extreme") is None
    assert normalize_effort(None) is None
    assert normalize_effort(3) is None
    assert normalize_effort(True) is None
    assert normalize_effort({"effort": "high"}) is None


def test_clamp_effort():
    assert clamp_effort("xhigh", "high") == "high"
    assert clamp_effort("max", "high") == "high"
    assert clamp_effort("HIGH", "high") == "high"
    for low_lvl in ("none", "minimal", "low", "medium", "high"):
        assert clamp_effort(low_lvl, "high") == low_lvl
    assert clamp_effort("high", "low") == "low"
    assert clamp_effort("minimal", "none") == "none"
    assert clamp_effort("medium", "max") == "medium"


def test_resolve_header_effort():
    assert resolve_header_effort({"X-Reasoning-Effort": " HIGH "}) == "high"
    assert resolve_header_effort({"x-thinking-effort": "medium"}) == "medium"
    # x-reasoning-effort takes precedence over x-thinking-effort
    assert resolve_header_effort({
        "x-thinking-effort": "low",
        "X-Reasoning-Effort": "xhigh",
    }) == "xhigh"
    # invalid x-reasoning-effort falls back to x-thinking-effort
    assert resolve_header_effort({
        "x-reasoning-effort": "unknown",
        "x-thinking-effort": "minimal",
    }) == "minimal"
    assert resolve_header_effort({"x-other": "high"}) is None


def test_extract_openai_effort():
    assert extract_openai_effort({"reasoning_effort": "HIGH"}) == "high"
    assert extract_openai_effort({"reasoning": {"effort": "xhigh"}}) == "xhigh"
    # reasoning_effort takes precedence over reasoning.effort
    assert extract_openai_effort({
        "reasoning_effort": "low",
        "reasoning": {"effort": "max"},
    }) == "low"
    assert extract_openai_effort({"reasoning_effort": "invalid", "reasoning": {"effort": "medium"}}) == "medium"
    assert extract_openai_effort({}) is None


def test_extract_anthropic_effort():
    # 1. output_config.effort takes top precedence
    assert extract_anthropic_effort({
        "output_config": {"effort": "MAX"},
        "thinking": {"type": "disabled"},
    }) == "max"
    # 2. thinking disabled / enabled=False
    assert extract_anthropic_effort({"thinking": {"type": "disabled"}}) == "none"
    assert extract_anthropic_effort({"thinking": {"enabled": False}}) == "none"
    # adaptive -> medium
    assert extract_anthropic_effort({"thinking": {"type": "adaptive"}}) == "medium"
    # enabled + budget_tokens tiers
    assert extract_anthropic_effort({"thinking": {"type": "enabled", "budget_tokens": 0}}) == "none"
    assert extract_anthropic_effort({"thinking": {"type": "enabled", "budget_tokens": 1024}}) == "low"
    assert extract_anthropic_effort({"thinking": {"type": "enabled", "budget_tokens": 2047}}) == "low"
    assert extract_anthropic_effort({"thinking": {"type": "enabled", "budget_tokens": 2048}}) == "medium"
    assert extract_anthropic_effort({"thinking": {"type": "enabled", "budget_tokens": 8191}}) == "medium"
    assert extract_anthropic_effort({"thinking": {"type": "enabled", "budget_tokens": 8192}}) == "high"
    assert extract_anthropic_effort({"thinking": {"type": "enabled", "budget_tokens": 24575}}) == "high"
    assert extract_anthropic_effort({"thinking": {"type": "enabled", "budget_tokens": 24576}}) == "max"
    assert extract_anthropic_effort({"thinking": {"type": "enabled", "budget_tokens": 50000}}) == "max"
    assert extract_anthropic_effort({"thinking": {"type": "enabled"}}) == "medium"
    assert extract_anthropic_effort({"thinking": {"enabled": True, "budget_tokens": 1500}}) == "low"
    # bool is not treated as int budget_tokens
    assert extract_anthropic_effort({"thinking": {"type": "enabled", "budget_tokens": True}}) == "medium"
    # 3. fallback to OpenAI fields
    assert extract_anthropic_effort({"reasoning_effort": "minimal"}) == "minimal"
    assert extract_anthropic_effort({"reasoning": {"effort": "xhigh"}}) == "xhigh"
    assert extract_anthropic_effort({"model": "claude-sonnet-4-5"}) is None


def test_apply_effort_to_openai_body():
    body1 = {"model": "gpt-5"}
    apply_effort_to_openai_body(body1, "HIGH")
    assert body1 == {"model": "gpt-5", "reasoning_effort": "high"}

    body2 = {"model": "gpt-5", "reasoning_effort": "low", "reasoning": {"effort": "low", "summary": "auto"}}
    apply_effort_to_openai_body(body2, "xhigh")
    assert body2["reasoning_effort"] == "xhigh"
    assert body2["reasoning"] == {"effort": "xhigh", "summary": "auto"}

    body3 = {"model": "gpt-5", "reasoning_effort": "low"}
    apply_effort_to_openai_body(body3, "bogus")
    assert body3["reasoning_effort"] == "low"


def test_anthropic_convert_effort_and_thinking_replay():
    # output_config.effort -> reasoning_effort
    oai = convert_anthropic_request_to_openai({
        "model": "claude-opus-4-6",
        "max_tokens": 2048,
        "output_config": {"effort": "high"},
        "messages": [{"role": "user", "content": "hi"}],
    })
    assert oai["reasoning_effort"] == "high"

    # thinking adaptive -> medium; thinking replay preserved
    oai2 = convert_anthropic_request_to_openai({
        "model": "claude-sonnet-4-6",
        "max_tokens": 2048,
        "thinking": {"type": "adaptive"},
        "messages": [
            {"role": "user", "content": "1+1?"},
            {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "1+1 equals 2"},
                    {"type": "text", "text": "2"},
                ],
            },
            {"role": "user", "content": "thanks"},
        ],
    })
    assert oai2["reasoning_effort"] == "medium"
    assert oai2["messages"][1]["reasoning_content"] == "1+1 equals 2"
    assert oai2["messages"][1]["content"] == "2"

    # no effort/thinking -> no reasoning_effort key
    oai3 = convert_anthropic_request_to_openai({
        "model": "claude-haiku-4-5",
        "max_tokens": 512,
        "messages": [{"role": "user", "content": "hi"}],
    })
    assert "reasoning_effort" not in oai3

    # response reasoning_content -> thinking block intact
    anth = convert_openai_response_to_anthropic({
        "id": "chatcmpl-1",
        "model": "deepseek",
        "choices": [{
            "message": {
                "role": "assistant",
                "content": "answer",
                "reasoning_content": "step by step",
            },
            "finish_reason": "stop",
        }],
    }, "claude-sonnet-4-6")
    assert anth["content"][0] == {"type": "thinking", "thinking": "step by step", "signature": ""}
    assert anth["content"][1] == {"type": "text", "text": "answer"}


def test_open_go_clamps_xhigh_and_max_to_high():
    for high_val in ("xhigh", "max"):
        out1 = open_go_chat_to_responses({
            "model": "muse-spark-1.2-contributor",
            "messages": [{"role": "user", "content": "hi"}],
            "reasoning_effort": high_val,
        })
        assert out1["reasoning"]["effort"] == "high", f"{high_val} must clamp to high"

        out2 = open_go_chat_to_responses({
            "model": "muse-spark-1.2-contributor",
            "messages": [{"role": "user", "content": "hi"}],
            "reasoning": {"effort": high_val, "summary": "auto"},
        })
        assert out2["reasoning"] == {"effort": "high", "summary": "auto"}

    for allowed in ("none", "minimal", "low", "medium", "high"):
        out3 = open_go_chat_to_responses({
            "model": "muse-spark-1.2-contributor",
            "messages": [{"role": "user", "content": "hi"}],
            "reasoning_effort": allowed,
        })
        assert out3["reasoning"]["effort"] == allowed


def test_copilot_responses_reasoning_preservation_and_precedence():
    # reasoning.effort preserved when reasoning_effort absent + extra fields like summary preserved
    out1 = _copilot_chat_to_responses_body({
        "model": "gpt-5.3-codex",
        "messages": [{"role": "user", "content": "hi"}],
        "reasoning": {"effort": "medium", "summary": "auto"},
    })
    assert out1["reasoning"] == {"effort": "medium", "summary": "auto"}

    # reasoning_effort takes precedence over reasoning.effort while keeping summary
    out2 = _copilot_chat_to_responses_body({
        "model": "gpt-5.3-codex",
        "messages": [{"role": "user", "content": "hi"}],
        "reasoning_effort": "high",
        "reasoning": {"effort": "low", "summary": "concise"},
    })
    assert out2["reasoning"] == {"effort": "high", "summary": "concise"}

    # reasoning_effort alone
    out3 = _copilot_chat_to_responses_body({
        "model": "gpt-5.3-codex",
        "messages": [{"role": "user", "content": "hi"}],
        "reasoning_effort": "xhigh",
    })
    assert out3["reasoning"] == {"effort": "xhigh"}


def test_http_adapter_send_fn_effort_precedence():
    from gateways.aggregator.engine import AggregatorEngine

    @contextlib.contextmanager
    def _stub_adapter(fake_client):
        stub = types.ModuleType("server")
        async def fake_get_http_client():
            return fake_client
        async def fake_write_error_response(writer, status, message):
            pass
        async def fake_write_response(writer, resp, stats=None, **_kw):
            pass
        stub.get_http_client = fake_get_http_client
        stub.logger = types.SimpleNamespace(
            info=lambda *a, **k: None,
            warning=lambda *a, **k: None,
            debug=lambda *a, **k: None,
            error=lambda *a, **k: None,
            exception=lambda *a, **k: None,
        )
        stub._PROXY_STRIP_RESP_HEADERS = {"connection", "keep-alive", "transfer-encoding", "content-length"}
        stub._TARGET_STATS = {}
        stub._AGGREGATOR_ENGINE = None
        stub._write_error_response = fake_write_error_response
        stub._write_response = fake_write_response

        saved_srv = sys.modules.get("server")
        saved_adapter = sys.modules.pop("gateways.aggregator.http_adapter", None)
        sys.modules["server"] = stub
        try:
            adapter = importlib.import_module("gateways.aggregator.http_adapter")
            yield adapter, stub
        finally:
            sys.modules.pop("gateways.aggregator.http_adapter", None)
            if saved_adapter is not None:
                sys.modules["gateways.aggregator.http_adapter"] = saved_adapter
            if saved_srv is None:
                sys.modules.pop("server", None)
            else:
                sys.modules["server"] = saved_srv

    class FakeHttpResp:
        def __init__(self, status_code=200, payload=b'{"ok":true}'):
            self.status_code = status_code
            self.reason_phrase = "OK"
            self.headers = {"content-type": "application/json"}
            self._payload = payload
            self.closed = False

        async def aread(self):
            return self._payload

        async def aclose(self):
            self.closed = True

    class FakeWriter:
        def __init__(self):
            self.buf = bytearray()
            self.closed = False

        def write(self, data):
            self.buf.extend(data)

        async def drain(self):
            pass

        def is_closing(self):
            return self.closed

        def close(self):
            self.closed = True

    sent_bodies = []
    next_resps = []

    class FakeClient:
        def build_request(self, method, url, headers=None, content=None):
            sent_bodies.append(json.loads(content.decode("utf-8")))
            return (method, url, headers, content)

        async def send(self, req, stream=True):
            return next_resps.pop(0)

    target = {
        "label": "aggregator",
        "listenPort": 8080,
        "category": "aggregate",
        "handler": "aggregator",
        "poolDefaults": {"defaultRetries": 1, "fallbackRetries": 1},
        "quotaErrorPatterns": ["insufficient credit"],
        "virtualModels": {
            "agg:variant": {
                "defaultPool": [{"port": 8082, "model": "m1", "variant": "low"}],
                "fallbackPool": [],
            },
            "agg:med": {
                "defaultPool": [{"port": 8082, "model": "m1", "variant": "medium"}],
                "fallbackPool": [],
            },
            "agg:plain": {
                "defaultPool": [{"port": 8082, "model": "m1"}],
                "fallbackPool": [],
            },
            "agg:retry": {
                "defaultPool": [{"port": 8082, "model": "m1", "variant": "high"}],
                "fallbackPool": [{"port": 8083, "model": "m2"}],
            },
        },
    }

    async def run():
        with _stub_adapter(FakeClient()) as (adapter, stub):
            stub._AGGREGATOR_ENGINE = AggregatorEngine(target)

            # 1. Header > member.variant > client body; syncs reasoning.effort without losing summary
            next_resps.append(FakeHttpResp())
            await adapter._handle_aggregate_request(
                None, FakeWriter(), target, "POST", "/v1/chat/completions", "/v1/chat/completions",
                {"X-Reasoning-Effort": "high"},
                json.dumps({
                    "model": "agg:variant",
                    "messages": [{"role": "user", "content": "hi"}],
                    "reasoning_effort": "minimal",
                    "reasoning": {"effort": "minimal", "summary": "auto"},
                }).encode(),
            )
            assert sent_bodies[-1]["reasoning_effort"] == "high"
            assert sent_bodies[-1]["reasoning"] == {"effort": "high", "summary": "auto"}

            # 2. x-thinking-effort header also overrides member.variant
            next_resps.append(FakeHttpResp())
            await adapter._handle_aggregate_request(
                None, FakeWriter(), target, "POST", "/v1/chat/completions", "/v1/chat/completions",
                {"x-thinking-effort": "max"},
                json.dumps({
                    "model": "agg:variant",
                    "messages": [{"role": "user", "content": "hi"}],
                }).encode(),
            )
            assert sent_bodies[-1]["reasoning_effort"] == "max"

            # 3. No header -> member.variant overrides client body & syncs reasoning.effort
            next_resps.append(FakeHttpResp())
            await adapter._handle_aggregate_request(
                None, FakeWriter(), target, "POST", "/v1/chat/completions", "/v1/chat/completions",
                {},
                json.dumps({
                    "model": "agg:med",
                    "messages": [{"role": "user", "content": "hi"}],
                    "reasoning_effort": "low",
                    "reasoning": {"effort": "low", "summary": "concise"},
                }).encode(),
            )
            assert sent_bodies[-1]["reasoning_effort"] == "medium"
            assert sent_bodies[-1]["reasoning"] == {"effort": "medium", "summary": "concise"}

            # 4. Neither header nor member.variant -> client body preserved untouched
            next_resps.append(FakeHttpResp())
            await adapter._handle_aggregate_request(
                None, FakeWriter(), target, "POST", "/v1/chat/completions", "/v1/chat/completions",
                {},
                json.dumps({
                    "model": "agg:plain",
                    "messages": [{"role": "user", "content": "hi"}],
                    "reasoning_effort": "xhigh",
                    "reasoning": {"effort": "xhigh", "summary": "auto"},
                }).encode(),
            )
            assert sent_bodies[-1]["reasoning_effort"] == "xhigh"
            assert sent_bodies[-1]["reasoning"] == {"effort": "xhigh", "summary": "auto"}

            # 5. Neither header nor member.variant and no effort in body -> body stays without reasoning_effort
            next_resps.append(FakeHttpResp())
            await adapter._handle_aggregate_request(
                None, FakeWriter(), target, "POST", "/v1/chat/completions", "/v1/chat/completions",
                {},
                json.dumps({
                    "model": "agg:plain",
                    "messages": [{"role": "user", "content": "hi"}],
                }).encode(),
            )
            assert "reasoning_effort" not in sent_bodies[-1]
            assert "reasoning" not in sent_bodies[-1]

            # 6. Retry/fallback from variant='high' member to variant=None fallback does not mutate original body reasoning
            next_resps.extend([FakeHttpResp(402, b"insufficient credit"), FakeHttpResp(200, b'{"ok":true}')])
            await adapter._handle_aggregate_request(
                None, FakeWriter(), target, "POST", "/v1/chat/completions", "/v1/chat/completions",
                {},
                json.dumps({
                    "model": "agg:retry",
                    "messages": [{"role": "user", "content": "hi"}],
                    "reasoning": {"effort": "low", "summary": "auto"},
                }).encode(),
            )
            assert sent_bodies[-2]["reasoning"] == {"effort": "high", "summary": "auto"}
            assert sent_bodies[-1]["reasoning"] == {"effort": "low", "summary": "auto"}

    asyncio.run(run())


def test_server_thinking_config_and_messages_request_output_config_no_pydantic_warning():
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        import server as _srv

        tc_adaptive = _srv.ThinkingConfig(type="adaptive")
        assert tc_adaptive.enabled is True
        tc_enabled = _srv.ThinkingConfig(type="enabled", budget_tokens=1024)
        assert tc_enabled.enabled is True
        tc_disabled = _srv.ThinkingConfig(type="disabled")
        assert tc_disabled.enabled is False

        req = _srv.MessagesRequest(
            model="claude-opus-4-6",
            max_tokens=1024,
            messages=[{"role": "user", "content": "hi"}],
            thinking={"type": "adaptive"},
            output_config={"effort": "high"},
        )
        assert req.output_config == {"effort": "high"}
        assert req.thinking is not None and req.thinking.enabled is True

    pydantic_warnings = [
        w for w in caught
        if "pydantic" in str(w.category.__name__).lower()
        or "model_validator" in str(w.message)
    ]
    assert not pydantic_warnings, f"Unexpected Pydantic warnings: {[str(w.message) for w in pydantic_warnings]}"


def test_server_create_message_header_effort_and_incremental_stream():
    from messages_test_helpers import FakeResponse, _call_content, _req, run_case, run_case_events

    # 1. chat translation branch: x-reasoning-effort overrides output_config + incremental streaming
    chat_cfg = {
        "modelDefaults": {"defaultPort": 8082},
        "models": [
            {
                "name": "think-chat-test",
                "target": {"port": 18099, "model": "gpt-5", "protocol": "openai"},
            }
        ],
    }
    sse_chunks = [
        b'data: {"choices":[{"delta":{"reasoning_content":"step 1"}}]}\n\n',
        b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n',
        b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n',
    ]
    resp1 = FakeResponse(200, chunks=sse_chunks)
    status, hdrs, events, calls, _ = run_case_events(
        [resp1],
        _req("think-chat-test", stream=True, output_config={"effort": "low"}),
        models_cfg=chat_cfg,
        headers={"x-reasoning-effort": "xhigh"},
    )
    assert status == 200
    assert "text/event-stream" in hdrs.get("content-type", "")
    assert resp1.closed is True
    fwd1 = json.loads(_call_content(calls[0]))
    # Header effort now flows through convert_anthropic_request_to_openai; with no target
    # messagesProfile.maxEffort override, default maxEffort="high" clamps "xhigh" -> "high".
    assert fwd1["reasoning_effort"] == "high"
    raw1 = b"".join(events).decode("utf-8")
    assert "event: message_start" in raw1
    assert '"thinking_delta"' in raw1 and "step 1" in raw1
    assert '"text_delta"' in raw1 and "hello" in raw1
    assert "event: message_stop" in raw1

    # 2. chat translation branch streaming error (>=400) closes resp and maps error
    err_resp = FakeResponse(429, body=b'{"error":{"message":"ResourceExhausted: quota exceeded"}}')
    st_err, _, raw_err, _, _ = run_case(
        [err_resp],
        _req("think-chat-test", stream=True),
        models_cfg=chat_cfg,
    )
    assert st_err == 429
    assert err_resp.closed is True
    assert json.loads(raw_err)["error"]["type"] == "rate_limit_error"

    # 3. messages passthrough branch: x-reasoning-effort sets output_config.effort preserving other fields,
    #    and capability gating strips output_config when supportsThinking=False
    msg_cfg = {
        "modelDefaults": {"defaultPort": 8082},
        "models": [
            {
                "name": "think-msg-test",
                "target": {"port": 18095, "model": "claude-opus-4-6", "protocol": "messages"},
            }
        ],
    }
    resp_ok = FakeResponse(200, body=b'{"type":"message","content":[]}')
    st_msg1, _, _, calls_msg1, _ = run_case(
        [resp_ok],
        _req("think-msg-test", output_config={"effort": "low", "format": {"type": "json_schema"}}),
        models_cfg=msg_cfg,
        models_targets=[{"listenPort": 18095, "messagesProfile": {"supportsThinking": True}}],
        headers={"X-Reasoning-Effort": "high"},
    )
    assert st_msg1 == 200
    assert resp_ok.closed is True
    fwd_msg1 = json.loads(_call_content(calls_msg1[0]))
    assert fwd_msg1["output_config"] == {"effort": "high", "format": {"type": "json_schema"}}

    resp_ok2 = FakeResponse(200, body=b'{"type":"message","content":[]}')
    st_msg2, _, _, calls_msg2, _ = run_case(
        [resp_ok2],
        _req("think-msg-test", output_config={"effort": "low"}),
        models_cfg=msg_cfg,
        models_targets=[{"listenPort": 18095, "messagesProfile": {"supportsThinking": False}}],
        headers={"X-Reasoning-Effort": "high"},
    )
    assert st_msg2 == 200
    assert resp_ok2.closed is True
    fwd_msg2 = json.loads(_call_content(calls_msg2[0]))
    assert "output_config" not in fwd_msg2


def main() -> int:
    tests = [
        test_normalize_effort,
        test_clamp_effort,
        test_resolve_header_effort,
        test_extract_openai_effort,
        test_extract_anthropic_effort,
        test_apply_effort_to_openai_body,
        test_anthropic_convert_effort_and_thinking_replay,
        test_open_go_clamps_xhigh_and_max_to_high,
        test_copilot_responses_reasoning_preservation_and_precedence,
        test_http_adapter_send_fn_effort_precedence,
        test_server_thinking_config_and_messages_request_output_config_no_pydantic_warning,
        test_server_create_message_header_effort_and_incremental_stream,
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
            failed += 1
    print(f"\n{passed}/{passed + failed} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
