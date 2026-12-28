"""Standalone audit probe for 8081 Anthropic<->OpenAI translation correctness (Task C).

Run: .venv/bin/python test_anthropic_translation_audit.py
Zero network; pure unit checks on anthropic_convert.py / anthropic_stream_convert.py.
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from anthropic_convert import (
    convert_anthropic_request_to_openai,
    convert_openai_response_to_anthropic,
)
from anthropic_stream_convert import convert_openai_sse_to_anthropic


def _sse_events(chunks, model="m"):
    """Feed OpenAI chunk dicts through converter, return list of (event_type, payload)."""
    lines = [json.dumps(c, ensure_ascii=False) for c in chunks] + ["[DONE]"]
    out = []
    for frame in convert_openai_sse_to_anthropic(lines, model):
        text = frame.decode("utf-8")
        ev_type = None
        data = None
        for line in text.splitlines():
            if line.startswith("event: "):
                ev_type = line[7:]
            elif line.startswith("data: "):
                data = json.loads(line[6:])
        assert ev_type == data["type"], (ev_type, data)
        out.append((ev_type, data))
    return out


def _usage_payload(events):
    for ev_type, data in events:
        if ev_type == "message_delta":
            return data.get("usage", {})
    return None


def item1_usage_cache_tokens():
    """(1) cached_tokens -> cache_read_input_tokens, input_tokens excludes cached."""
    oai_resp = {
        "id": "chatcmpl-1",
        "model": "gpt-x",
        "choices": [{"message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
        "usage": {
            "prompt_tokens": 120,
            "completion_tokens": 30,
            "prompt_tokens_details": {"cached_tokens": 80},
        },
    }
    resp = convert_openai_response_to_anthropic(oai_resp, "claude-x")
    assert resp["usage"] == {
        "input_tokens": 40,
        "output_tokens": 30,
        "cache_read_input_tokens": 80,
    }, f"non-stream usage: {resp['usage']}"

    # streaming: usage-only trailing chunk
    chunks = [
        {"choices": [{"delta": {"content": "hi"}, "finish_reason": None}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        {"choices": [], "usage": oai_resp["usage"]},
    ]
    events = _sse_events(chunks)
    ms = next(d for t, d in events if t == "message_start")
    assert "usage" in ms["message"] and "input_tokens" in ms["message"]["usage"], ms
    md = _usage_payload(events)
    assert md == resp["usage"], f"streaming usage: {md}"

    # streaming: usage attached to finish chunk (no trailing usage chunk)
    chunks2 = [
        {"choices": [{"delta": {"content": "hi"}, "finish_reason": "stop"}], "usage": oai_resp["usage"]},
    ]
    md2 = _usage_payload(_sse_events(chunks2))
    assert md2 == resp["usage"], f"streaming finish-chunk usage: {md2}"


def item2_parallel_tool_calls_streaming():
    """(2) Distinct tool_call.index -> distinct content_block indices, interleaved args."""
    chunks = [
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "call_a", "type": "function", "function": {"name": "alpha", "arguments": '{"a":'}},
        ]}, "finish_reason": None}]},
        {"choices": [{"delta": {"tool_calls": [
            {"index": 1, "id": "call_b", "type": "function", "function": {"name": "beta", "arguments": '{"b":'}},
        ]}, "finish_reason": None}]},
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "function": {"arguments": "1}"}},
        ]}, "finish_reason": None}]},
        {"choices": [{"delta": {"tool_calls": [
            {"index": 1, "function": {"arguments": "2}"}},
        ]}, "finish_reason": None}]},
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 10, "completion_tokens": 5}},
    ]
    events = _sse_events(chunks)
    starts = [(d["index"], d["content_block"]) for t, d in events if t == "content_block_start"]
    assert len(starts) == 2, f"expected 2 tool blocks, got {starts}"
    idx_a, blk_a = starts[0]
    idx_b, blk_b = starts[1]
    assert idx_a != idx_b, starts
    assert blk_a["type"] == "tool_use" and blk_b["type"] == "tool_use", starts
    assert {blk_a["name"], blk_b["name"]} == {"alpha", "beta"}, starts
    assert {blk_a["id"], blk_b["id"]} == {"call_a", "call_b"}, starts

    args = {}
    for t, d in events:
        if t == "content_block_delta" and d["delta"]["type"] == "input_json_delta":
            args.setdefault(d["index"], []).append(d["delta"]["partial_json"])
    parsed = {i: json.loads("".join(parts)) for i, parts in args.items()}
    assert parsed.get(idx_a) == {"a": 1} and parsed.get(idx_b) == {"b": 2}, parsed

    # Reverse start order (index 1 arrives first, arguments interleaved out of order)
    chunks_rev = [
        {"choices": [{"delta": {"tool_calls": [
            {"index": 1, "id": "call_b", "function": {"name": "beta", "arguments": '{"b":'}},
        ]}, "finish_reason": None}]},
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "call_a", "function": {"name": "alpha", "arguments": '{"a":'}},
        ]}, "finish_reason": None}]},
        {"choices": [{"delta": {"tool_calls": [
            {"index": 1, "function": {"arguments": "2}"}},
        ]}, "finish_reason": None}]},
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "function": {"arguments": "1}"}},
        ]}, "finish_reason": None}]},
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 10, "completion_tokens": 5}},
    ]
    events_rev = _sse_events(chunks_rev)
    starts_rev = [(d["index"], d["content_block"]) for t, d in events_rev if t == "content_block_start"]
    assert len(starts_rev) == 2 and starts_rev[0][0] != starts_rev[1][0], starts_rev
    assert {b["name"] for _, b in starts_rev} == {"alpha", "beta"}, starts_rev
    args_rev = {}
    for t, d in events_rev:
        if t == "content_block_delta" and d["delta"]["type"] == "input_json_delta":
            args_rev.setdefault(d["index"], []).append(d["delta"]["partial_json"])
    parsed_rev = {i: json.loads("".join(p)) for i, p in args_rev.items()}
    name_by_idx = {i: b["name"] for i, b in starts_rev}
    by_name = {name_by_idx[i]: v for i, v in parsed_rev.items()}
    assert by_name == {"alpha": {"a": 1}, "beta": {"b": 2}}, by_name


def item3_finish_reason_and_stop_sequences():
    """(3) finish_reason mapping + stop_sequences -> stop (max 4) + stop_sequence detection."""
    req = {"model": "m", "messages": [{"role": "user", "content": "hi"}],
           "stop_sequences": ["S1", "S2", "S3", "S4", "S5"]}
    oai_req = convert_anthropic_request_to_openai(req)
    assert oai_req.get("stop") == ["S1", "S2", "S3", "S4"], oai_req.get("stop")

    expected = {
        "stop": "end_turn",
        "length": "max_tokens",
        "tool_calls": "tool_use",
        "content_filter": "end_turn",
    }
    for raw_finish, want in expected.items():
        resp = convert_openai_response_to_anthropic(
            {"choices": [{"message": {"role": "assistant", "content": "x"}, "finish_reason": raw_finish}]},
            "m",
        )
        assert resp["stop_reason"] == want, f"non-stream {raw_finish}: {resp['stop_reason']} != {want}"
        events = _sse_events([
            {"choices": [{"delta": {"content": "x"}, "finish_reason": raw_finish}],
             "usage": {"prompt_tokens": 1, "completion_tokens": 1}},
        ])
        md = next(d for t, d in events if t == "message_delta")
        assert md["delta"]["stop_reason"] == want, f"stream {raw_finish}: {md['delta']['stop_reason']} != {want}"

    # stop_sequence when detectable from upstream choice.stop_sequence / finish_reason
    resp_stop = convert_openai_response_to_anthropic(
        {"choices": [{"message": {"role": "assistant", "content": "x"},
                      "finish_reason": "stop", "stop_sequence": "S2"}]},
        "m",
    )
    assert resp_stop["stop_reason"] == "stop_sequence" and resp_stop["stop_sequence"] == "S2", resp_stop

    events_stop = _sse_events([
        {"choices": [{"delta": {"content": "x"}, "finish_reason": "stop", "stop_sequence": "S2"}],
         "usage": {"prompt_tokens": 1, "completion_tokens": 1}},
    ])
    md_stop = next(d for t, d in events_stop if t == "message_delta")
    assert md_stop["delta"]["stop_reason"] == "stop_sequence", md_stop
    assert md_stop["delta"]["stop_sequence"] == "S2", md_stop


def item4_tool_choice_mapping():
    """(4) tool_choice auto/any/tool/none + disable_parallel_tool_use."""
    base = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
    cases = [
        ({"type": "auto"}, "auto"),
        ({"type": "any"}, "required"),
        ({"type": "tool", "name": "get_weather"}, {"type": "function", "function": {"name": "get_weather"}}),
        ({"type": "none"}, "none"),
    ]
    for tc, want in cases:
        out = convert_anthropic_request_to_openai({**base, "tool_choice": tc})
        assert out.get("tool_choice") == want, f"{tc}: {out.get('tool_choice')}"
        out_np = convert_anthropic_request_to_openai({
            **base, "tool_choice": {**tc, "disable_parallel_tool_use": True}
        })
        assert out_np.get("tool_choice") == want, out_np
        assert out_np.get("parallel_tool_calls") is False, f"{tc}: {out_np}"


def item5_reasoning_content_thinking_then_text():
    """(5) reasoning_content deltas -> thinking block closed before text block."""
    chunks = [
        {"choices": [{"delta": {"reasoning_content": "step1"}, "finish_reason": None}]},
        {"choices": [{"delta": {"reasoning_content": "step2"}, "finish_reason": None}]},
        {"choices": [{"delta": {"content": "answer"}, "finish_reason": None}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}],
         "usage": {"prompt_tokens": 10, "completion_tokens": 4}},
    ]
    events = _sse_events(chunks)
    starts = [(d["index"], d["content_block"]["type"]) for t, d in events if t == "content_block_start"]
    assert starts == [(0, "thinking"), (1, "text")], starts
    sequence = [(t, d.get("index")) for t, d in events]
    assert ("content_block_stop", 0) in sequence, sequence
    assert sequence.index(("content_block_stop", 0)) < sequence.index(("content_block_start", 1)), sequence
    thinking = "".join(d["delta"]["thinking"] for t, d in events
                       if t == "content_block_delta" and d["delta"].get("type") == "thinking_delta")
    text = "".join(d["delta"]["text"] for t, d in events
                   if t == "content_block_delta" and d["delta"].get("type") == "text_delta")
    assert thinking == "step1step2", thinking
    assert text == "answer", text


ITEMS = [
    (1, "usage cache tokens", item1_usage_cache_tokens),
    (2, "parallel tool_calls streaming", item2_parallel_tool_calls_streaming),
    (3, "finish_reason + stop_sequences", item3_finish_reason_and_stop_sequences),
    (4, "tool_choice mapping", item4_tool_choice_mapping),
    (5, "reasoning_content -> thinking", item5_reasoning_content_thinking_then_text),
]


def main():
    passed, failed = 0, 0
    for num, label, fn in ITEMS:
        try:
            fn()
        except Exception as exc:
            failed += 1
            print(f"FAIL ({num}) {label}: {type(exc).__name__}: {exc}")
        else:
            passed += 1
            print(f"PASS ({num}) {label}")
    print(f"\n{passed}/5 passed, {failed}/5 failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
