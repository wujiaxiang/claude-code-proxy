"""
OpenAI SSE → Anthropic SSE 流式转换回归测试（移植 LiteLLM 测试思路）

参考 LiteLLM tests/llm_translation/test_anthropic_completion.py 的
`streaming_format_tests` 事件序列断言模式 + 边界用例：
- 文本流式：message_start → content_block_start → delta* → stop → message_delta → message_stop
- thinking 块切换（reasoning_content → thinking，再切回 text）
- 工具调用（tool_calls → tool_use 块 + input_json_delta 分片）
- 并行工具（新 function.name = 新块）
- usage 合并（choices=[] 的 usage 专帧并入 message_delta）
- 块切换重发（触发 chunk 的 delta 不丢）
- finish_reason 映射（stop/length/tool_calls/function_call）

纯脚本式（无 pytest），.venv/bin/python test_anthropic_stream_convert.py 直接跑。
"""

import json
import sys

sys.path.insert(0, __file__.rsplit("/", 1)[0])

from anthropic_stream_convert import (  # noqa: E402
    OpenAIStreamToAnthropicConverter,
    convert_openai_sse_to_anthropic,
)

passed = 0
failed = 0


def _events(data_lines):
    """转换并返回 [(event_type, payload_dict), ...] 事件列表。"""
    out = []
    for b in convert_openai_sse_to_anthropic(data_lines, "test-model"):
        text = b.decode("utf-8")
        etype = text.split("\n")[0].replace("event: ", "").strip()
        payload = {}
        for line in text.split("\n"):
            if line.startswith("data: "):
                try:
                    payload = json.loads(line[6:])
                except json.JSONDecodeError:
                    payload = {}
        out.append((etype, payload))
    return out


def _oai_chunks(chunk_dicts):
    """构造 OpenAI SSE data 行（每个 dict 一个 chunk + [DONE]）。"""
    return [json.dumps(c) for c in chunk_dicts] + ["[DONE]"]


def test_text_stream_sequence():
    """S1: 文本流式完整事件序列。"""
    chunks = [
        {"choices": [{"delta": {"role": "assistant"}, "finish_reason": None}]},  # role-only opener，应被吞
        {"choices": [{"delta": {"content": "Hello"}, "finish_reason": None}]},
        {"choices": [{"delta": {"content": " world"}, "finish_reason": None}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 5}},
    ]
    events = _events(_oai_chunks(chunks))
    types = [t for t, _ in events]
    assert types == [
        "message_start", "content_block_start", "content_block_delta",
        "content_block_delta", "content_block_stop", "message_delta", "message_stop",
    ], f"文本事件序列错误: {types}"
    # message_start 结构（不伪造 0 缓存键）
    msg = events[0][1]["message"]
    assert msg["role"] == "assistant" and msg["content"] == [] and msg["model"] == "test-model"
    assert msg["usage"] == {"input_tokens": 0, "output_tokens": 0}, msg["usage"]
    # content_block_start 体为空（LiteLLM 约定）
    assert events[1][1]["content_block"] == {"type": "text", "text": ""}
    # delta 内容
    assert events[2][1]["delta"] == {"type": "text_delta", "text": "Hello"}
    assert events[3][1]["delta"] == {"type": "text_delta", "text": " world"}
    # message_delta：stop → end_turn + usage 合并（cache 扣除）
    md = events[5][1]
    assert md["delta"]["stop_reason"] == "end_turn"
    assert md["usage"]["input_tokens"] == 10
    assert md["usage"]["output_tokens"] == 5
    print("PASS test_text_stream_sequence")


def test_thinking_block_switch():
    """S2: thinking（reasoning_content）→ text 块切换。"""
    chunks = [
        {"choices": [{"delta": {"reasoning_content": "思考中"}, "finish_reason": None}]},
        {"choices": [{"delta": {"reasoning_content": "继续"}, "finish_reason": None}]},
        {"choices": [{"delta": {"content": "答案"}, "finish_reason": None}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
    ]
    events = _events(_oai_chunks(chunks))
    types = [t for t, _ in events]
    # thinking 块 + text 块，各含 start/stop，块切换在中间
    assert types.count("content_block_start") == 2, types
    assert types.count("content_block_stop") == 2, types
    # 第一块是 thinking
    cb1 = events[1][1]["content_block"]
    assert cb1["type"] == "thinking", f"第一块应为 thinking: {cb1}"
    # thinking delta
    assert events[2][1]["delta"]["type"] == "thinking_delta"
    # 第二块是 text（切换后重发触发 chunk 的 delta——首 token 不丢）
    cb2_types = [e[1]["content_block"]["type"] for e in events if e[0] == "content_block_start"]
    assert cb2_types == ["thinking", "text"], cb2_types
    print("PASS test_thinking_block_switch")


def test_tool_use_conversion():
    """S3: 工具调用 → tool_use 块 + input_json_delta 分片。"""
    chunks = [
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_1",
                                                "function": {"name": "get_weather", "arguments": ""}}]},
                      "finish_reason": None}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": '{"city": "SH"}'}}]},
                      "finish_reason": None}]},
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
    ]
    events = _events(_oai_chunks(chunks))
    types = [t for t, _ in events]
    cb = events[1][1]["content_block"]
    assert cb["type"] == "tool_use", f"应为 tool_use 块: {cb}"
    assert cb["name"] == "get_weather"
    assert cb["id"] == "call_1"
    # 第二个 chunk 的 arguments 走 input_json_delta
    deltas = [e[1]["delta"] for e in events if e[0] == "content_block_delta"]
    assert deltas and deltas[0]["type"] == "input_json_delta", deltas
    assert deltas[0]["partial_json"] == '{"city": "SH"}'
    # finish_reason=tool_calls → stop_reason=tool_use
    md = [e[1] for e in events if e[0] == "message_delta"][0]
    assert md["delta"]["stop_reason"] == "tool_use", md
    print("PASS test_tool_use_conversion")


def test_parallel_tools_new_block():
    """S4: 并行工具——新 function.name 出现即开新块。"""
    chunks = [
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_1",
                                                "function": {"name": "get_weather", "arguments": ""}}]},
                      "finish_reason": None}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": '{"city": "A"}'}}]},
                      "finish_reason": None}]},
        # 新 tool name → 新块
        {"choices": [{"delta": {"tool_calls": [{"index": 1, "id": "call_2",
                                                "function": {"name": "get_time", "arguments": ""}}]},
                      "finish_reason": None}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 1, "function": {"arguments": '{"tz": "UTC"}'}}]},
                      "finish_reason": None}]},
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
    ]
    events = _events(_oai_chunks(chunks))
    starts = [e[1]["content_block"] for e in events if e[0] == "content_block_start"]
    assert len(starts) == 2, f"应有 2 个 tool_use 块: {[s['name'] for s in starts]}"
    assert [s["name"] for s in starts] == ["get_weather", "get_time"], starts
    # 两个块的 index 递增
    idxs = [e[1]["index"] for e in events if e[0] == "content_block_start"]
    assert idxs == [0, 1], idxs
    print("PASS test_parallel_tools_new_block")


def test_usage_merge():
    """S5: usage 专帧（choices=[]）并入 message_delta（cache 扣除）。"""
    chunks = [
        {"choices": [{"delta": {"content": "hi"}, "finish_reason": None}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        {"choices": [], "usage": {"prompt_tokens": 100, "completion_tokens": 20,
                                   "prompt_tokens_details": {"cached_tokens": 30}}},
    ]
    events = _events(_oai_chunks(chunks))
    md = [e[1] for e in events if e[0] == "message_delta"][0]
    # input_tokens = prompt_tokens - cache_read = 100 - 30 = 70
    assert md["usage"]["input_tokens"] == 70, md["usage"]
    assert md["usage"]["output_tokens"] == 20
    assert md["usage"]["cache_read_input_tokens"] == 30
    # message_delta 之后只有 message_stop
    types = [t for t, _ in events]
    md_idx = types.index("message_delta")
    assert types[md_idx + 1:] == ["message_stop"], types
    print("PASS test_usage_merge")


def test_block_switch_reemit():
    """S6: 块切换重发触发 chunk 的 delta（首 token 不丢）。"""
    chunks = [
        {"choices": [{"delta": {"reasoning_content": "想"}, "finish_reason": None}]},
        # thinking → text 切换：触发 chunk 带 content，必须重发
        {"choices": [{"delta": {"content": "第一"}, "finish_reason": None}]},
        {"choices": [{"delta": {"content": "字"}, "finish_reason": None}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
    ]
    events = _events(_oai_chunks(chunks))
    text_deltas = [e[1]["delta"]["text"] for e in events
                   if e[0] == "content_block_delta" and e[1]["delta"].get("type") == "text_delta"]
    assert text_deltas == ["第一", "字"], f"切换后首 token 丢失: {text_deltas}"
    print("PASS test_block_switch_reemit")


def test_finish_reason_mapping():
    """S7: finish_reason 映射（stop/length/incomplete/tool_calls/function_call/content_filter）。"""
    from anthropic_stream_convert import _FINISH_MAP
    assert _FINISH_MAP["stop"] == "end_turn"
    assert _FINISH_MAP["length"] == "max_tokens"
    assert _FINISH_MAP["incomplete"] == "max_tokens"
    assert _FINISH_MAP["tool_calls"] == "tool_use"
    assert _FINISH_MAP["function_call"] == "tool_use"  # LiteLLM 漏映射，补上
    assert _FINISH_MAP["content_filter"] == "end_turn"

    ev_inc = _events(_oai_chunks([{"choices": [{"delta": {"content": "x"}, "finish_reason": "incomplete"}]}]))
    assert [e[1] for e in ev_inc if e[0] == "message_delta"][0]["delta"]["stop_reason"] == "max_tokens"
    ev_cf = _events(_oai_chunks([{"choices": [{"delta": {"content": "x"}, "finish_reason": "content_filter"}]}]))
    assert [e[1] for e in ev_cf if e[0] == "message_delta"][0]["delta"]["stop_reason"] == "end_turn"
    print("PASS test_finish_reason_mapping")


def test_midstream_error_emits_error_and_suppresses_message_stop():
    """S8: 流中 chunk['error'] 先关闭打开的块，发 event: error 并抑制 message_stop。"""
    chunks = [
        {"choices": [{"delta": {"content": "partial"}, "finish_reason": None}]},
        {"error": {"type": "overloaded_error", "message": "upstream overloaded"}},
        {"choices": [{"delta": {"content": "ignored"}, "finish_reason": "stop"}]},
    ]
    events = _events(_oai_chunks(chunks))
    types = [t for t, _ in events]
    assert types == [
        "message_start",
        "content_block_start",
        "content_block_delta",
        "content_block_stop",
        "error",
    ], f"错误事件序列异常: {types}"
    err_payload = events[-1][1]
    assert err_payload == {
        "type": "error",
        "error": {"type": "overloaded_error", "message": "upstream overloaded"},
    }, err_payload
    assert "message_stop" not in types

    # 顶层 choices=[] + 字符串 error 同样不静默丢弃
    events_str = _events(_oai_chunks([{"choices": [], "error": "bad gateway"}]))
    types_str = [t for t, _ in events_str]
    assert types_str == ["message_start", "error"], types_str
    assert events_str[-1][1] == {
        "type": "error",
        "error": {"type": "api_error", "message": "bad gateway"},
    }
    print("PASS test_midstream_error_emits_error_and_suppresses_message_stop")


def test_usage_deepseek_aliases_and_without_held():
    """S9: prompt_cache_hit_tokens / cache_creation_input_tokens 与先于 finish_reason 到达的 usage。"""
    # 1) usage 先于 finish_reason（此时 self.held 尚未设置），finish_reason 不带 usage，EOF 由 finish() 吐出
    chunks_pre = [
        {"choices": [{"delta": {"content": "hi"}, "finish_reason": None}],
         "usage": {
             "prompt_tokens": 500,
             "completion_tokens": 30,
             "prompt_cache_hit_tokens": 300,
             "prompt_tokens_details": {"cache_creation_input_tokens": 50},
         }},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
    ]
    events_pre = _events(_oai_chunks(chunks_pre))
    md_pre = [e[1] for e in events_pre if e[0] == "message_delta"][0]
    assert md_pre["usage"] == {
        "input_tokens": 150,
        "output_tokens": 30,
        "cache_read_input_tokens": 300,
        "cache_creation_input_tokens": 50,
    }, md_pre["usage"]

    # 2) choices=[] 的 usage 帧先于 finish_reason 到达（无 self.held），之后 finish_reason 无 usage
    chunks_early_empty = [
        {"choices": [{"delta": {"content": "ok"}, "finish_reason": None}]},
        {"choices": [], "usage": {"prompt_tokens": 120, "completion_tokens": 10, "prompt_cache_hit_tokens": 80}},
        {"choices": [{"delta": {}, "finish_reason": "length"}]},
    ]
    events_early = _events(_oai_chunks(chunks_early_empty))
    md_early = [e[1] for e in events_early if e[0] == "message_delta"][0]
    assert md_early["delta"]["stop_reason"] == "max_tokens"
    assert md_early["usage"] == {
        "input_tokens": 40,
        "output_tokens": 10,
        "cache_read_input_tokens": 80,
    }, md_early["usage"]

    # 3) 缓存为 0 时不生成伪造 0 缓存键
    chunks_no_cache = [
        {"choices": [{"delta": {"content": "x"}, "finish_reason": None}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}],
         "usage": {"prompt_tokens": 20, "completion_tokens": 5, "prompt_tokens_details": {"cached_tokens": 0}}},
    ]
    events_nc = _events(_oai_chunks(chunks_no_cache))
    md_nc = [e[1] for e in events_nc if e[0] == "message_delta"][0]
    assert md_nc["usage"] == {"input_tokens": 20, "output_tokens": 5}, md_nc["usage"]
    print("PASS test_usage_deepseek_aliases_and_without_held")


def test_c4_delta_processed_before_finish_reason():
    """C4: 同一 chunk 同时携带 delta 与 finish_reason 时，尾部 token 与 '}' 不得丢失。"""
    chunks_text = [
        {"choices": [{"delta": {"content": "Hello"}, "finish_reason": None}]},
        {"choices": [{"delta": {"content": " world!"}, "finish_reason": "stop"}]},
    ]
    events_text = _events(_oai_chunks(chunks_text))
    texts = [
        e[1]["delta"]["text"]
        for e in events_text
        if e[0] == "content_block_delta" and e[1]["delta"].get("type") == "text_delta"
    ]
    assert "".join(texts) == "Hello world!", f"尾部 text token 丢失: {texts}"

    chunks_tool = [
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "fn", "arguments": '{"a": 1'}}]}, "finish_reason": None}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "}"}}]}, "finish_reason": "tool_calls"}]},
    ]
    events_tool = _events(_oai_chunks(chunks_tool))
    args = "".join(
        e[1]["delta"]["partial_json"]
        for e in events_tool
        if e[0] == "content_block_delta" and e[1]["delta"].get("type") == "input_json_delta"
    )
    assert args == '{"a": 1}', f"尾部闭合大括号丢失: {args!r}"
    print("PASS test_c4_delta_processed_before_finish_reason")


def test_c5_interleaved_tools_repeated_name_and_delayed_name():
    """C5: 交错 index 0,1,0,1、重复 function.name、与首片无 name 次片补 name 均正确序列输出。"""
    chunks = [
        # index 0 chunk 1: id only, delayed name
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_a"}]}, "finish_reason": None}]},
        # index 1 starts arriving while index 0 is active -> buffered
        {"choices": [{"delta": {"tool_calls": [{"index": 1, "id": "call_b", "function": {"name": "tool_b", "arguments": '{"b":'}}]}, "finish_reason": None}]},
        # index 0 chunk 2: name arrives + partial args
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"name": "tool_a", "arguments": '{"a":'}}]}, "finish_reason": None}]},
        # index 1 more args
        {"choices": [{"delta": {"tool_calls": [{"index": 1, "function": {"name": "tool_b", "arguments": "2}"}}]}, "finish_reason": None}]},
        # index 0 repeated function.name on argument chunk -> must NOT open a new block
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"name": "tool_a", "arguments": "1}"}}]}, "finish_reason": None}]},
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
    ]
    events = _events(_oai_chunks(chunks))
    starts = [(e[1]["index"], e[1]["content_block"]) for e in events if e[0] == "content_block_start"]
    assert len(starts) == 2, f"应恰好 2 个 tool_use 块（重复 name 不得开新块）: {starts}"
    assert starts[0] == (0, {"type": "tool_use", "id": "call_a", "name": "tool_a", "input": {}})
    assert starts[1] == (1, {"type": "tool_use", "id": "call_b", "name": "tool_b", "input": {}})

    by_idx = {0: "", 1: ""}
    for et, p in events:
        if et == "content_block_delta" and p["delta"].get("type") == "input_json_delta":
            by_idx[p["index"]] += p["delta"]["partial_json"]
    assert by_idx[0] == '{"a":1}', by_idx
    assert by_idx[1] == '{"b":2}', by_idx
    print("PASS test_c5_interleaved_tools_repeated_name_and_delayed_name")


def test_c6_same_chunk_reasoning_text_and_thinking_blocks_signature():
    """C6: 同 chunk reasoning_content+content 与 thinking_blocks(thinking+signature) 不丢不重，start 体恒为空。"""
    chunks = [
        {
            "choices": [{
                "delta": {
                    "thinking_blocks": [{"type": "thinking", "thinking": "step1", "signature": "sig_1"}],
                },
                "finish_reason": None,
            }]
        },
        # signature-only item missing type="thinking" stays inside thinking block
        {
            "choices": [{
                "delta": {
                    "thinking_blocks": [{"signature": "sig_2"}],
                },
                "finish_reason": None,
            }]
        },
        # same chunk reasoning_content + content
        {
            "choices": [{
                "delta": {
                    "reasoning_content": "step2",
                    "content": "final answer",
                },
                "finish_reason": "stop",
            }]
        },
    ]
    events = _events(_oai_chunks(chunks))
    starts = [e[1]["content_block"] for e in events if e[0] == "content_block_start"]
    assert starts == [
        {"type": "thinking", "thinking": "", "signature": ""},
        {"type": "text", "text": ""},
    ], f"start 体必须恒为空且 signature-only 不重开块: {starts}"

    deltas = [e[1]["delta"] for e in events if e[0] == "content_block_delta"]
    assert deltas == [
        {"type": "thinking_delta", "thinking": "step1"},
        {"type": "signature_delta", "signature": "sig_1"},
        {"type": "signature_delta", "signature": "sig_2"},
        {"type": "thinking_delta", "thinking": "step2"},
        {"type": "text_delta", "text": "final answer"},
    ], deltas
    print("PASS test_c6_same_chunk_reasoning_text_and_thinking_blocks_signature")


def test_m6_abrupt_eof_emits_message_delta_and_stop():
    """M6: 无 finish_reason 且无 usage 的意外 EOF 仍关闭块、排空工具并吐出 message_delta + message_stop。"""
    data_lines = [
        json.dumps({"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "t1", "arguments": '{"k":'}}]}, "finish_reason": None}]}),
        json.dumps({"choices": [{"delta": {"tool_calls": [{"index": 1, "id": "c2", "function": {"name": "t2", "arguments": '{"m":1}'}}]}, "finish_reason": None}]}),
    ]
    events = _events(data_lines)
    types = [t for t, _ in events]
    assert types == [
        "message_start",
        "content_block_start",
        "content_block_delta",
        "content_block_stop",
        "content_block_start",
        "content_block_delta",
        "content_block_stop",
        "message_delta",
        "message_stop",
    ], f"EOF 事件序列异常: {types}"
    md = [p for t, p in events if t == "message_delta"][0]
    assert md["delta"]["stop_reason"] == "end_turn"
    assert md["usage"] == {"input_tokens": 0, "output_tokens": 0}
    print("PASS test_m6_abrupt_eof_emits_message_delta_and_stop")


def test_reused_or_omitted_tool_index_emits_separate_blocks():
    """Reused index=0 / omitted index with distinct id or new function.name emits separate tool_use blocks."""
    # Case 1: sequential tool calls reusing index=0 with distinct ids (and continuation chunk without id)
    chunks_reused_id = [
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_1", "function": {"name": "get_weather", "arguments": '{"city":'}}]}, "finish_reason": None}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": '"SH"}'}}]}, "finish_reason": None}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_2", "function": {"name": "get_time", "arguments": '{"tz":'}}]}, "finish_reason": None}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": '"UTC"}'}}]}, "finish_reason": None}]},
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
    ]
    events1 = _events(_oai_chunks(chunks_reused_id))
    starts1 = [(e[1]["index"], e[1]["content_block"]) for e in events1 if e[0] == "content_block_start"]
    assert starts1 == [
        (0, {"type": "tool_use", "id": "call_1", "name": "get_weather", "input": {}}),
        (1, {"type": "tool_use", "id": "call_2", "name": "get_time", "input": {}}),
    ], starts1
    args_by_idx1 = {0: "", 1: ""}
    for et, p in events1:
        if et == "content_block_delta" and p["delta"].get("type") == "input_json_delta":
            args_by_idx1[p["index"]] += p["delta"]["partial_json"]
    assert args_by_idx1 == {0: '{"city":"SH"}', 1: '{"tz":"UTC"}'}, args_by_idx1

    # Case 2: omitted index in same/subsequent chunks, and new function.name without id after args started
    chunks_omitted_idx = [
        {"choices": [{"delta": {"tool_calls": [
            {"id": "call_a", "function": {"name": "fn_a", "arguments": '{"a":1}'}},
            {"id": "call_b", "function": {"name": "fn_b", "arguments": '{"b":2}'}},
        ]}, "finish_reason": None}]},
        {"choices": [{"delta": {"tool_calls": [
            {"function": {"name": "fn_c", "arguments": '{"c":3}'}},
        ]}, "finish_reason": "tool_calls"}]},
    ]
    events2 = _events(_oai_chunks(chunks_omitted_idx))
    starts2 = [(e[1]["index"], e[1]["content_block"]) for e in events2 if e[0] == "content_block_start"]
    assert [s[0] for s in starts2] == [0, 1, 2], starts2
    assert [s[1]["name"] for s in starts2] == ["fn_a", "fn_b", "fn_c"], starts2
    assert starts2[0][1]["id"] == "call_a"
    assert starts2[1][1]["id"] == "call_b"
    assert starts2[2][1]["id"] and starts2[2][1]["id"] not in ("call_a", "call_b")
    args_by_idx2 = {0: "", 1: "", 2: ""}
    for et, p in events2:
        if et == "content_block_delta" and p["delta"].get("type") == "input_json_delta":
            args_by_idx2[p["index"]] += p["delta"]["partial_json"]
    assert args_by_idx2 == {0: '{"a":1}', 1: '{"b":2}', 2: '{"c":3}'}, args_by_idx2

    # Case 3: interleaved index=0 / index=1 with repeated same id & same name still accumulates cleanly
    chunks_interleaved_same_id = [
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c0", "function": {"name": "t0", "arguments": '{"x":'}}]}, "finish_reason": None}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 1, "id": "c1", "function": {"name": "t1", "arguments": '{"y":'}}]}, "finish_reason": None}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c0", "function": {"name": "t0", "arguments": "1}"}}]}, "finish_reason": None}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 1, "id": "c1", "function": {"name": "t1", "arguments": "2}"}}]}, "finish_reason": "tool_calls"}]},
    ]
    events3 = _events(_oai_chunks(chunks_interleaved_same_id))
    starts3 = [(e[1]["index"], e[1]["content_block"]) for e in events3 if e[0] == "content_block_start"]
    assert starts3 == [
        (0, {"type": "tool_use", "id": "c0", "name": "t0", "input": {}}),
        (1, {"type": "tool_use", "id": "c1", "name": "t1", "input": {}}),
    ], starts3
    args_by_idx3 = {0: "", 1: ""}
    for et, p in events3:
        if et == "content_block_delta" and p["delta"].get("type") == "input_json_delta":
            args_by_idx3[p["index"]] += p["delta"]["partial_json"]
    assert args_by_idx3 == {0: '{"x":1}', 1: '{"y":2}'}, args_by_idx3
    print("PASS test_reused_or_omitted_tool_index_emits_separate_blocks")


def test_midstream_context_length_error_prefixed_without_double_prefix():
    """High #4: mid-stream context_length_exceeded/phrase error gets 'prompt is too long: ' prefix without double prefix."""
    chunks_code = [
        {"choices": [{"delta": {"content": "partial"}, "finish_reason": None}]},
        {"error": {"type": "invalid_request_error", "code": "context_length_exceeded", "message": "maximum context length is 128000 tokens"}},
    ]
    events_code = _events(_oai_chunks(chunks_code))
    assert [t for t, _ in events_code] == [
        "message_start",
        "content_block_start",
        "content_block_delta",
        "content_block_stop",
        "error",
    ], events_code
    assert events_code[-1][1] == {
        "type": "error",
        "error": {
            "type": "invalid_request_error",
            "code": "context_length_exceeded",
            "message": "prompt is too long: maximum context length is 128000 tokens",
        },
    }, events_code[-1][1]

    chunks_phrase = [
        {"error": {"message": "Your input exceeds the context window of this model. Bearer sk-secret123"}},
    ]
    events_phrase = _events(_oai_chunks(chunks_phrase))
    err_phrase = events_phrase[-1][1]["error"]
    assert err_phrase["message"].startswith("prompt is too long: Your input exceeds the context window"), err_phrase
    assert "sk-secret123" not in err_phrase["message"], err_phrase
    assert "[REDACTED]" in err_phrase["message"], err_phrase

    chunks_already = [
        {"error": {"code": "context_length_exceeded", "message": "Prompt is too long: 210000 > 200000"}},
    ]
    events_already = _events(_oai_chunks(chunks_already))
    err_already = events_already[-1][1]["error"]
    assert err_already["message"] == "Prompt is too long: 210000 > 200000", err_already
    assert err_already["message"].lower().count("prompt is too long") == 1
    assert err_already.get("code") == "context_length_exceeded"
    print("PASS test_midstream_context_length_error_prefixed_without_double_prefix")


def test_trailing_partial_usage_preserves_earlier_input_and_cache_tokens():
    """Medium #10: trailing partial usage merges onto self.last_usage & finish_reason without inline usage carries last_usage."""
    # Case 1: earlier prompt+cache usage, finish_reason without usage, then trailing choices=[] with completion_tokens only
    chunks_partial = [
        {
            "choices": [{"delta": {"content": "hi"}, "finish_reason": None}],
            "usage": {
                "prompt_tokens": 500,
                "prompt_tokens_details": {"cached_tokens": 300, "cache_creation_input_tokens": 50},
            },
        },
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        {"choices": [], "usage": {"completion_tokens": 30}},
    ]
    events_partial = _events(_oai_chunks(chunks_partial))
    md_partial = [e[1] for e in events_partial if e[0] == "message_delta"]
    assert len(md_partial) == 1, md_partial
    assert md_partial[0]["usage"] == {
        "input_tokens": 150,
        "output_tokens": 30,
        "cache_read_input_tokens": 300,
        "cache_creation_input_tokens": 50,
    }, md_partial[0]["usage"]

    # Case 2: finish_reason frame without inline usage still populates held['usage'] from self.last_usage
    conv = OpenAIStreamToAnthropicConverter("test-model")
    conv.start()
    conv.feed_data_line(json.dumps({
        "choices": [{"delta": {"content": "ok"}, "finish_reason": None}],
        "usage": {
            "prompt_tokens": 400,
            "completion_tokens": 12,
            "prompt_tokens_details": {"cached_tokens": 100},
        },
    }))
    conv.feed_data_line(json.dumps({"choices": [{"delta": {}, "finish_reason": "stop"}]}))
    assert conv.held is not None
    assert conv.held["usage"] == {
        "input_tokens": 300,
        "output_tokens": 12,
        "cache_read_input_tokens": 100,
    }, conv.held["usage"]
    print("PASS test_trailing_partial_usage_preserves_earlier_input_and_cache_tokens")


def test_l15_nonstring_tool_arguments_json_dumps():
    """Low #15: non-string dict function.arguments must serialize with json.dumps(..., ensure_ascii=False)."""
    chunks = [
        {
            "choices": [{
                "delta": {
                    "tool_calls": [{
                        "index": 0,
                        "id": "call_dict",
                        "function": {"name": "weather", "arguments": {"city": "上海", "days": 3}},
                    }]
                },
                "finish_reason": "tool_calls",
            }]
        }
    ]
    events = _events(_oai_chunks(chunks))
    partials = [
        e[1]["delta"]["partial_json"]
        for e in events
        if e[0] == "content_block_delta" and e[1]["delta"].get("type") == "input_json_delta"
    ]
    joined = "".join(partials)
    assert json.loads(joined) == {"city": "上海", "days": 3}, joined
    assert "上海" in joined, joined
    print("PASS test_l15_nonstring_tool_arguments_json_dumps")


def test_l15_text_delta_mid_tool_does_not_drop_remaining_args():
    """Low #15: text delta arriving mid-tool must not drop remaining args for active or buffered tools."""
    chunks = [
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "search", "arguments": '{"q":'}}]}, "finish_reason": None}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 1, "id": "c2", "function": {"name": "fetch", "arguments": '{"url":'}}]}, "finish_reason": None}]},
        # Mid-tool text delta arrives before remaining tool arguments!
        {"choices": [{"delta": {"content": "checking..."}, "finish_reason": None}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": '"python"}'}}]}, "finish_reason": None}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 1, "function": {"arguments": '"https://example.com"}'}}]}, "finish_reason": "tool_calls"}]},
    ]
    events = _events(_oai_chunks(chunks))

    open_blocks = set()
    by_idx = {}
    tool_names = {}
    texts = []
    for et, payload in events:
        if et == "content_block_start":
            idx = payload["index"]
            assert idx not in open_blocks, f"Overlapping open block {idx}: {events}"
            open_blocks.add(idx)
            cb = payload["content_block"]
            if cb["type"] == "tool_use":
                tool_names[idx] = cb["name"]
                by_idx[idx] = ""
        elif et == "content_block_delta":
            idx = payload["index"]
            assert idx in open_blocks, f"Delta for non-open block {idx}: {events}"
            d = payload["delta"]
            if d["type"] == "input_json_delta":
                by_idx[idx] += d["partial_json"]
            elif d["type"] == "text_delta":
                texts.append(d["text"])
        elif et == "content_block_stop":
            idx = payload["index"]
            assert idx in open_blocks
            open_blocks.remove(idx)

    assert not open_blocks, open_blocks
    parsed = {tool_names[idx]: json.loads(raw) for idx, raw in by_idx.items()}
    assert parsed == {"search": {"q": "python"}, "fetch": {"url": "https://example.com"}}, parsed
    assert "".join(texts) == "checking...", texts
    print("PASS test_l15_text_delta_mid_tool_does_not_drop_remaining_args")


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        try:
            t()
            globals()["passed"] += 1
        except AssertionError as e:
            globals()["failed"] += 1
            print(f"FAIL {t.__name__}: {e}")
        except Exception as e:
            globals()["failed"] += 1
            print(f"ERROR {t.__name__}: {e}")
    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
