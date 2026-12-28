"""
Regression tests for anthropic_convert.py and gateways/translate.py (C1-C3, C6, H2-H6, H9-H10, M1-M5, M7).

Runnable both standalone (`.venv/bin/python test_anthropic_convert.py`) and via pytest.
"""

import json
import sys
import traceback
from pathlib import Path

from pydantic import BaseModel

sys.path.insert(0, str(Path(__file__).parent))

from anthropic_convert import (  # noqa: E402
    convert_anthropic_request_to_openai,
    convert_openai_response_to_anthropic,
)
from gateways.translate import (  # noqa: E402
    _estimate_messages_tokens,
    _extract_text_from_content,
)
from gateways.copilot import _copilot_chat_to_responses_body  # noqa: E402
from gateways.open_go import open_go_chat_to_responses  # noqa: E402


def test_c2_system_in_messages_and_list_blocks():
    req = {
        "model": "claude-sonnet-4-6",
        "system": [{"type": "text", "text": "Part A"}, {"type": "text", "text": "Part B"}],
        "messages": [
            {"role": "system", "content": [{"type": "text", "text": "Extra sys"}]},
            {"role": "user", "content": "hi"},
        ],
    }
    oai = convert_anthropic_request_to_openai(req, target_profile={"supportsUser": True})
    assert "system" not in oai, f"Must not emit top-level system: {oai}"
    assert oai["messages"][0] == {"role": "system", "content": "Part A\n\nPart B"}
    assert oai["messages"][1] == {"role": "system", "content": "Extra sys"}
    assert oai["messages"][2] == {"role": "user", "content": "hi"}


def test_c3_images_documents_and_unknown_blocks():
    req = {
        "model": "claude-sonnet-4-6",
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Look at this:"},
                    {
                        "type": "image",
                        "source": {"type": "base64", "media_type": "image/png", "data": "QUJD"},
                    },
                    {"type": "image", "source": None},
                    {"type": "image", "source": {"type": "url", "url": "https://example.com/a.jpg"}},
                    {"type": "document", "source": {"type": "text", "data": "doc body"}},
                    {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": "AAAA"}},
                    {"type": "redacted_thinking", "data": "opaque"},
                    {"type": "server_tool_use", "id": "srv_1", "name": "web_search", "input": {}},
                ],
            },
            {"role": "user", "content": [{"type": "text", "text": "plain only"}]},
        ],
    }
    oai = convert_anthropic_request_to_openai(req, target_profile={"supportsUser": True})
    mm = oai["messages"][0]
    assert mm["role"] == "user"
    assert isinstance(mm["content"], list)
    assert mm["content"] == [
        {"type": "text", "text": "Look at this:"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,QUJD"}},
        {"type": "image_url", "image_url": {"url": "https://example.com/a.jpg"}},
        {"type": "text", "text": "doc body"},
        {"type": "text", "text": "[Unsupported document (application/pdf) omitted]"},
    ]
    # Text-only message remains plain string
    assert oai["messages"][1] == {"role": "user", "content": "plain only"}


def test_h2_m1_m2_tool_result_errors_images_and_empty_text():
    req = {
        "model": "claude-sonnet-4-6",
        "messages": [
            {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "call_1", "name": "screenshot", "input": {"q": "你好"}},
                    {"type": "tool_use", "id": "call_2", "name": "fail_fn", "input": {}},
                    {"type": "tool_use", "id": "call_3", "name": "already_prefixed", "input": {}},
                    {"type": "tool_use", "id": "call_4", "name": "dict_fn", "input": {}},
                ],
            },
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": ""},  # empty text block must be skipped
                    {
                        "type": "tool_result",
                        "tool_use_id": "call_1",
                        "content": [
                            {"type": "text", "text": "captured"},
                            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "XYZ"}},
                        ],
                    },
                    {"type": "tool_result", "tool_use_id": "call_2", "is_error": True, "content": None},
                    {"type": "tool_result", "tool_use_id": "call_3", "is_error": True, "content": "[Tool Error] boom"},
                    {"type": "tool_result", "tool_use_id": "call_4", "content": {"k": "值"}},
                ],
            },
            {
                "role": "user",
                "content": [{"type": "text", "text": ""}],
            },
        ],
    }
    oai = convert_anthropic_request_to_openai(req, target_profile={"supportsUser": True})
    msgs = oai["messages"]
    # assistant tool_calls with no text -> content=None, ensure_ascii=False preserved
    asst = msgs[0]
    assert asst["role"] == "assistant"
    assert asst["content"] is None
    assert '"你好"' in asst["tool_calls"][0]["function"]["arguments"]

    # tool messages right after assistant tool_calls
    assert msgs[1] == {"role": "tool", "tool_call_id": "call_1", "content": "captured"}
    assert msgs[2] == {"role": "tool", "tool_call_id": "call_2", "content": "[Tool Error] "}
    assert msgs[3] == {"role": "tool", "tool_call_id": "call_3", "content": "[Tool Error] boom"}
    assert msgs[4] == {"role": "tool", "tool_call_id": "call_4", "content": '{"k": "值"}'}

    # trailing user message with screenshot from tool_result referencing call_1
    assert msgs[5]["role"] == "user"
    assert isinstance(msgs[5]["content"], list)
    assert "call_1" in msgs[5]["content"][0]["text"]
    assert msgs[5]["content"][1] == {"type": "image_url", "image_url": {"url": "data:image/png;base64,XYZ"}}

    # empty-only user message emitted nothing
    assert len(msgs) == 6


def test_m4_strip_reasoning_content_profile():
    req = {
        "model": "claude-sonnet-4-6",
        "messages": [
            {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "secret chain"},
                    {"type": "text", "text": "hello"},
                ],
            }
        ],
    }
    kept = convert_anthropic_request_to_openai(req)
    assert kept["messages"][0]["reasoning_content"] == "secret chain"

    stripped = convert_anthropic_request_to_openai(req, target_profile={"stripReasoningContent": True})
    assert "reasoning_content" not in stripped["messages"][0]


def test_h3_h4_h5_h6_h9_h10_l2_request_options():
    # Reasoning active -> effort clamped to maxEffort=high, temperature stripped, top_p kept unless stripTopPOnReasoning
    req = {
        "model": "claude-opus-4-6",
        "max_tokens": 1024,
        "temperature": 0.7,
        "top_p": 0.9,
        "top_k": 40,
        "stop_sequences": ["s1", "s2", "s3", "s4", "s5"],
        "stream": True,
        "output_config": {
            "effort": "max",
            "format": {
                "type": "json_schema",
                "schema": {"type": "object", "properties": {"ok": {"type": "boolean"}}},
            },
        },
        "tools": [
            {"name": "bash_20250124"},
            {"name": "empty_schema", "input_schema": {}},
        ],
        "tool_choice": {"type": "auto", "disable_parallel_tool_use": True},
        "metadata": {"user_id": "user-123"},
        "messages": [{"role": "user", "content": "hi"}],
    }
    oai = convert_anthropic_request_to_openai(req, target_profile={"supportsUser": True})
    assert oai["reasoning_effort"] == "high"
    assert "temperature" not in oai
    assert oai["top_p"] == 0.9
    assert "top_k" not in oai
    assert oai["stop"] == ["s1", "s2", "s3", "s4"]
    assert oai["stream"] is True
    assert oai["stream_options"] == {"include_usage": True}
    assert oai["tools"][0]["function"]["parameters"] == {"type": "object", "properties": {}}
    assert oai["tools"][1]["function"]["parameters"] == {"type": "object", "properties": {}}
    assert oai["tool_choice"] == "auto"
    assert oai["parallel_tool_calls"] is False
    assert oai["response_format"] == {
        "type": "json_schema",
        "json_schema": {
            "name": "response_schema",
            "schema": {"type": "object", "properties": {"ok": {"type": "boolean"}}},
        },
    }
    assert oai["user"] == "user-123"

    # Profile overrides: maxEffort=max, supportsTopK=True, stripTopPOnReasoning=True, supportsStreamOptions=False
    oai_prof = convert_anthropic_request_to_openai(
        req,
        target_profile={
            "maxEffort": "max",
            "supportsTopK": True,
            "stripTopPOnReasoning": True,
            "supportsStreamOptions": False,
        },
    )
    assert oai_prof["reasoning_effort"] == "max"
    assert "temperature" not in oai_prof
    assert "top_p" not in oai_prof
    assert oai_prof["top_k"] == 40
    assert "stream_options" not in oai_prof

    # thinking disabled -> effort="none"; temperature preserved unless model_is_reasoning=True
    disabled_req = {
        "model": "claude-sonnet-4-6",
        "temperature": 0.3,
        "top_p": 0.8,
        "thinking": {"type": "disabled"},
        "messages": [{"role": "user", "content": "hi"}],
    }
    oai_dis = convert_anthropic_request_to_openai(disabled_req)
    assert oai_dis["reasoning_effort"] == "none"
    assert oai_dis["temperature"] == 0.3

    oai_dis_no_none = convert_anthropic_request_to_openai(
        disabled_req,
        target_profile={"supportsEffortNone": False, "stripTopPOnReasoning": True},
        model_is_reasoning=True,
    )
    assert "reasoning_effort" not in oai_dis_no_none
    assert "temperature" not in oai_dis_no_none
    assert "top_p" not in oai_dis_no_none


def test_c1_m7_response_tool_calls_order_and_finish_reason():
    resp = convert_openai_response_to_anthropic(
        {
            "id": "chatcmpl-99",
            "model": "gpt-5",
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "reasoning_content": "plan first",
                        "tool_calls": [
                            {"id": "tc_empty", "type": "function", "function": {"name": "a", "arguments": ""}},
                            {"id": "tc_dict", "type": "function", "function": {"name": "b", "arguments": '{"x": 1}'}},
                            {"id": "tc_list", "type": "function", "function": {"name": "c", "arguments": "[1, 2]"}},
                            {"id": "tc_bad", "type": "function", "function": {"name": "d", "arguments": "{bad"}},
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": None,
        },
        "claude-sonnet-4-6",
    )
    assert resp["stop_reason"] == "tool_use"
    assert resp["usage"] == {"input_tokens": 0, "output_tokens": 0}
    assert [b["type"] for b in resp["content"]] == ["thinking", "tool_use", "tool_use", "tool_use", "tool_use"]
    assert resp["content"][0] == {"type": "thinking", "thinking": "plan first", "signature": ""}
    assert resp["content"][1]["input"] == {}
    assert resp["content"][2]["input"] == {"x": 1}
    assert resp["content"][3]["input"] == {"value": [1, 2]}
    assert resp["content"][4]["input"] == {"_raw": "{bad"}

    # Strict order when content is list with function fallback + text + reasoning_content
    resp2 = convert_openai_response_to_anthropic(
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "reasoning_content": "think",
                        "content": [
                            {"type": "function", "id": "f1", "function": {"name": "fn1", "arguments": '{"a": 2}'}},
                            {"type": "text", "text": "hello"},
                        ],
                    },
                    "finish_reason": "unknown_reason",
                }
            ],
            "usage": {
                "prompt_tokens": 100,
                "completion_tokens": 20,
                "prompt_tokens_details": {"cached_tokens": 25},
            },
        },
        "claude-sonnet-4-6",
    )
    assert [b["type"] for b in resp2["content"]] == ["thinking", "text", "tool_use"]
    assert resp2["stop_reason"] == "end_turn"
    assert resp2["usage"] == {"input_tokens": 75, "output_tokens": 20, "cache_read_input_tokens": 25}


def test_c6_translate_pydantic_blocks_images_and_thinking():
    class TextBlock(BaseModel):
        type: str = "text"
        text: str

    class ThinkingBlock(BaseModel):
        type: str = "thinking"
        thinking: str

    class ImageBlock(BaseModel):
        type: str = "image"
        source: dict

    class ToolUseBlock(BaseModel):
        type: str = "tool_use"
        id: str
        name: str
        input: dict

    class Msg(BaseModel):
        role: str
        content: list

    raw_blocks = [
        {"type": "thinking", "thinking": "step one reasoning"},
        {"type": "text", "text": "hello world"},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "QUJD"}},
        {"type": "tool_use", "id": "t1", "name": "read", "input": {"path": "/a"}},
    ]
    model_blocks = [
        ThinkingBlock(thinking="step one reasoning"),
        TextBlock(text="hello world"),
        ImageBlock(source={"type": "base64", "media_type": "image/png", "data": "QUJD"}),
        ToolUseBlock(id="t1", name="read", input={"path": "/a"}),
    ]

    assert _extract_text_from_content(model_blocks) == _extract_text_from_content(raw_blocks)
    assert "step one reasoning" in _extract_text_from_content(model_blocks)

    tok_raw = _estimate_messages_tokens([{"role": "user", "content": raw_blocks}], model="claude-sonnet-4-6")
    tok_model = _estimate_messages_tokens([Msg(role="user", content=model_blocks)], model="claude-sonnet-4-6")
    assert tok_raw == tok_model
    assert tok_model >= 765, f"Image block should contribute ~765 tokens, got {tok_model}"


def test_metadata_user_id_dropped_by_default_and_bounded_when_enabled():
    long_user_id = "x" * 176

    # 1. Default conversion (target_profile=None) with 176-char metadata.user_id does NOT emit "user"
    req_default = {
        "model": "claude-sonnet-4-6",
        "metadata": {"user_id": long_user_id},
        "messages": [{"role": "user", "content": "hi"}],
    }
    out_default = convert_anthropic_request_to_openai(req_default)
    assert "user" not in out_default

    # 2. Opt-in target_profile={"supportsUser": True} with 176-char metadata.user_id emits non-empty string "user" with len <= 64
    out_optin = convert_anthropic_request_to_openai(req_default, target_profile={"supportsUser": True})
    assert "user" in out_optin
    assert len(out_optin["user"]) <= 64

    # 3. _copilot_chat_to_responses_body with "user": "x"*176 produces "user" with len <= 64
    copilot_req = {
        "model": "gpt-6-luna",
        "messages": [{"role": "user", "content": "hi"}],
        "user": long_user_id,
    }
    copilot_out = _copilot_chat_to_responses_body(copilot_req)
    assert "user" in copilot_out
    assert len(copilot_out["user"]) <= 64

    # 4. open_go_chat_to_responses omits "user"
    open_go_req = {
        "model": "muse-spark-1.2",
        "messages": [{"role": "user", "content": "hi"}],
        "user": "user-123",
    }
    open_go_out = open_go_chat_to_responses(open_go_req)
    assert "user" not in open_go_out


def test_h6_image_mime_document_and_pruning():
    import logging

    records = []

    class _CapHandler(logging.Handler):
        def emit(self, record):
            records.append(record)

    cap = _CapHandler(logging.WARNING)
    root_logger = logging.getLogger()
    root_logger.addHandler(cap)
    try:
        # 1. Non-image MIME in base64 image block + tool_result image + url/base64 document blocks
        req_mime = {
            "model": "claude-sonnet-4-6",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "check"},
                        {"type": "image", "source": {"type": "base64", "media_type": "application/pdf", "data": "QUJD"}},
                        {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": "AAAA"}},
                        {"type": "document", "source": {"type": "url", "url": "https://example.com/spec.pdf"}},
                    ],
                },
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "tu_1",
                            "content": [
                                {"type": "text", "text": "ok"},
                                {"type": "image", "source": {"type": "base64", "media_type": "text/plain", "data": "QUJD"}},
                            ],
                        }
                    ],
                },
            ],
        }
        out_mime = convert_anthropic_request_to_openai(req_mime)
        u0_content = out_mime["messages"][0]["content"]
        assert "data:application/pdf" not in str(u0_content), u0_content
        assert "[Unsupported media type: application/pdf omitted]" in u0_content
        assert "[Unsupported document (application/pdf) omitted]" in u0_content
        assert "[Unsupported document (url) omitted]" in u0_content
        assert out_mime["messages"][1] == {
            "role": "tool",
            "tool_call_id": "tu_1",
            "content": "ok\n[Unsupported media type: text/plain omitted]",
        }
        assert len(out_mime["messages"]) == 2, f"Non-image tool_result must not create trailing user image: {out_mime['messages']}"
        assert len(records) >= 4, f"Expected warning logs for unsupported mime/document, got {len(records)}"
    finally:
        root_logger.removeHandler(cap)

    # 2. Multi-image request WITHOUT maxImages / maxImageBytes stays untouched
    req_multi = {
        "model": "claude-sonnet-4-6",
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}},
                    {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "BBBB"}},
                ],
            },
            {"role": "assistant", "content": "ok"},
            {
                "role": "user",
                "content": [
                    {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "A" * 100}},
                    {"type": "image", "source": {"type": "url", "url": "https://example.com/4.png"}},
                ],
            },
        ],
    }
    untouched = convert_anthropic_request_to_openai(req_multi)
    untouched_imgs = [
        p["image_url"]["url"]
        for m in untouched["messages"]
        if isinstance(m.get("content"), list)
        for p in m["content"]
        if isinstance(p, dict) and p.get("type") == "image_url"
    ]
    assert len(untouched_imgs) == 4, untouched_imgs

    # 3. maxImages=2 + maxImageBytes=10 prunes oversized base64 first, then keeps newest 2
    pruned = convert_anthropic_request_to_openai(
        req_multi,
        target_profile={"maxImages": 2, "maxImageBytes": 10},
    )
    pruned_imgs = [
        p["image_url"]["url"]
        for m in pruned["messages"]
        if isinstance(m.get("content"), list)
        for p in m["content"]
        if isinstance(p, dict) and p.get("type") == "image_url"
    ]
    assert pruned_imgs == ["data:image/png;base64,BBBB", "https://example.com/4.png"], pruned_imgs
    msg0_texts = [p["text"] for p in pruned["messages"][0]["content"] if p.get("type") == "text"]
    msg2_texts = [p["text"] for p in pruned["messages"][2]["content"] if p.get("type") == "text"]
    assert any("Older image omitted" in t and "2" in t for t in msg0_texts), msg0_texts
    assert any("Oversized image omitted" in t for t in msg2_texts), msg2_texts


def test_m8_nonstream_thinking_signature_preservation():
    # Plain reasoning_content -> signature=""
    r1 = convert_openai_response_to_anthropic(
        {
            "choices": [{
                "message": {"role": "assistant", "reasoning_content": "step1", "content": "ok"},
                "finish_reason": "stop",
            }]
        },
        "claude-sonnet-4-6",
    )
    assert r1["content"][0] == {"type": "thinking", "thinking": "step1", "signature": ""}, r1["content"]

    # Upstream reasoning dict preserves signature
    r2 = convert_openai_response_to_anthropic(
        {
            "choices": [{
                "message": {
                    "role": "assistant",
                    "reasoning_content": {"thinking": "deep", "signature": "sig_xyz"},
                    "content": "ok",
                },
                "finish_reason": "stop",
            }]
        },
        "claude-sonnet-4-6",
    )
    assert r2["content"][0] == {"type": "thinking", "thinking": "deep", "signature": "sig_xyz"}, r2["content"]

    # Upstream thinking_blocks preserves signature
    r3 = convert_openai_response_to_anthropic(
        {
            "choices": [{
                "message": {
                    "role": "assistant",
                    "thinking_blocks": [{"type": "thinking", "thinking": "tb_step", "signature": "sig_tb"}],
                    "content": "ok",
                },
                "finish_reason": "stop",
            }]
        },
        "claude-sonnet-4-6",
    )
    assert r3["content"][0] == {"type": "thinking", "thinking": "tb_step", "signature": "sig_tb"}, r3["content"]


def test_m13_max_completion_tokens_vs_max_tokens():
    base_req = {
        "model": "claude-sonnet-4-6",
        "max_tokens": 1234,
        "messages": [{"role": "user", "content": "hi"}],
    }
    # Non-reasoning default -> max_tokens
    non_reason = convert_anthropic_request_to_openai(base_req)
    assert non_reason["max_tokens"] == 1234
    assert "max_completion_tokens" not in non_reason

    # Opt-in via profile useMaxCompletionTokens=True -> max_completion_tokens
    prof_optin = convert_anthropic_request_to_openai(base_req, target_profile={"useMaxCompletionTokens": True})
    assert prof_optin["max_completion_tokens"] == 1234
    assert "max_tokens" not in prof_optin

    # model_is_reasoning=True -> max_completion_tokens
    model_reason = convert_anthropic_request_to_openai(base_req, model_is_reasoning=True)
    assert model_reason["max_completion_tokens"] == 1234
    assert "max_tokens" not in model_reason

    # Active thinking/effort -> max_completion_tokens
    effort_req = {**base_req, "thinking": {"type": "enabled", "budget_tokens": 2048}}
    effort_out = convert_anthropic_request_to_openai(effort_req)
    assert effort_out["max_completion_tokens"] == 1234
    assert "max_tokens" not in effort_out


def test_l14_finish_reason_and_malformed_tool_args_warning():
    import logging

    r_inc = convert_openai_response_to_anthropic(
        {"choices": [{"message": {"role": "assistant", "content": "cut"}, "finish_reason": "incomplete"}]},
        "claude-sonnet-4-6",
    )
    assert r_inc["stop_reason"] == "max_tokens", r_inc

    r_cf = convert_openai_response_to_anthropic(
        {"choices": [{"message": {"role": "assistant", "content": ""}, "finish_reason": "content_filter"}]},
        "claude-sonnet-4-6",
    )
    assert r_cf["stop_reason"] == "end_turn", r_cf

    records = []

    class _CapHandler(logging.Handler):
        def emit(self, record):
            records.append(record)

    cap = _CapHandler(logging.WARNING)
    root_logger = logging.getLogger()
    root_logger.addHandler(cap)
    try:
        r_bad = convert_openai_response_to_anthropic(
            {
                "choices": [{
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {"id": "tc1", "type": "function", "function": {"name": "fn", "arguments": "{bad"}},
                        ],
                    },
                    "finish_reason": "tool_calls",
                }]
            },
            "claude-sonnet-4-6",
        )
        assert r_bad["content"][0]["input"] == {"_raw": "{bad"}
        assert any("_raw" in r.getMessage() or "malformed" in r.getMessage().lower() for r in records), records
    finally:
        root_logger.removeHandler(cap)


def test_l17_tool_result_unrecognized_dict_serialized():
    req = {
        "model": "claude-sonnet-4-6",
        "messages": [
            {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": "call_x", "name": "search", "input": {}}],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "call_x",
                        "content": [
                            {"type": "text", "text": "found:"},
                            {"type": "tool_reference", "tool_name": "grep"},
                            {"custom_key": "值"},
                        ],
                    }
                ],
            },
        ],
    }
    oai = convert_anthropic_request_to_openai(req)
    tool_msg = oai["messages"][1]
    assert tool_msg["role"] == "tool"
    assert "found:" in tool_msg["content"]
    assert '"tool_reference"' in tool_msg["content"], tool_msg["content"]
    assert '"grep"' in tool_msg["content"], tool_msg["content"]
    assert '"custom_key": "值"' in tool_msg["content"], tool_msg["content"]


def main():
    passed = 0
    failed = 0
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        try:
            t()
            passed += 1
            print(f"PASS {t.__name__}")
        except Exception as e:
            failed += 1
            print(f"FAIL {t.__name__}: {e}")
            traceback.print_exc()
    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
