"""
Anthropic ↔ OpenAI 协议转换（最小可用集，给 8081 /v1/messages FastAPI 路由 models[] 映射分支用）

只支持 copilot provider 路径实际需要的映射，不做完整兼容。

刻意不合并说明
----------------
本模块的 convert_anthropic_request_to_openai / convert_openai_response_to_anthropic
与 gateways/translate.py 的 _convert_oai_to_anthropic 都做 Anthropic↔OpenAI 互转，
但两者调用形状根本不同，故**刻意不合并**（non-merge）：

- 调用形状不同：本模块是 raw dict 对（无 request 对象、无 LiteLLM 参与），
  直接服务 server.py `create_message` 的「分支 A」——即 models[] 命中本地端口时的
  直发路径。而 gateways/translate.py:_convert_oai_to_anthropic(oai_data, request, original_model)
  需要 Pydantic request 对象，服务 LiteLLM / provider-strategy 管道（「分支 C」）。
- 不合并理由：强行合并会让「简单隔离的 dict→dict 转换路径」与复杂的
  LiteLLM/provider 机制耦合，引入双向依赖与回归风险，DRY 收益远小于此代价。
- 交叉引用：若未来需要统一 Anthropic 反向转换，请先看
  gateways/translate.py:_convert_oai_to_anthropic（按名搜索定位），
  确认其输入契约（request 对象 / LiteLLM 上下文）后再评估，勿盲目合并本模块。
"""

import hashlib
import json
import logging
import time
import uuid

from anthropic_stream_convert import _FINISH_MAP
from gateways.thinking import clamp_effort, extract_anthropic_effort
from gateways.usage import normalize_usage, to_anthropic_usage

logger = logging.getLogger(__name__)


def _extract_image_or_placeholder(block: dict) -> tuple[str | None, str | None]:
    """Extract (image_url, placeholder_text) from an Anthropic image block; validate image/* MIME."""
    source = block.get("source")
    if not isinstance(source, dict):
        return None, None
    src_type = source.get("type")
    if src_type == "base64":
        data = source.get("data")
        if not data:
            return None, None
        raw_media = source.get("media_type")
        if raw_media is None or (isinstance(raw_media, str) and not raw_media.strip()):
            media = "image/jpeg"
        elif not isinstance(raw_media, str):
            logger.warning("Unsupported non-string image media_type=%r omitted", raw_media)
            return None, f"[Unsupported media type: {raw_media} omitted]"
        else:
            media = raw_media.strip()
            if not media.lower().startswith("image/"):
                logger.warning("Unsupported image media_type=%r omitted", media)
                return None, f"[Unsupported media type: {media} omitted]"
        return f"data:{media};base64,{data}", None
    if src_type == "url":
        url = source.get("url")
        return (url, None) if url else (None, None)
    return None, None


def _extract_image_url(block: dict) -> str | None:
    """Extract OpenAI image_url string from an Anthropic image block; guard null/invalid source."""
    url, _ = _extract_image_or_placeholder(block)
    return url


def _estimate_base64_bytes(b64_str: str) -> int:
    """Estimate decoded byte length of a base64 payload without failing on whitespace/padding."""
    s = "".join(b64_str.split())
    if not s:
        return 0
    pad = 2 if s.endswith("==") else (1 if s.endswith("=") else 0)
    return max(0, (len(s) * 3) // 4 - pad)


def _prune_images(
    messages: list[dict],
    max_images: object,
    max_image_bytes: object,
) -> None:
    """Prune oversized base64 images and older images beyond maxImages when configured on target_profile."""
    limit_count = (
        max_images
        if isinstance(max_images, int) and not isinstance(max_images, bool) and max_images >= 0
        else None
    )
    limit_bytes = (
        max_image_bytes
        if isinstance(max_image_bytes, int) and not isinstance(max_image_bytes, bool) and max_image_bytes >= 0
        else None
    )
    if limit_count is None and limit_bytes is None:
        return

    if limit_bytes is not None:
        for msg in messages:
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            for idx, part in enumerate(content):
                if not (isinstance(part, dict) and part.get("type") == "image_url"):
                    continue
                img_obj = part.get("image_url")
                url = img_obj.get("url") if isinstance(img_obj, dict) else None
                if isinstance(url, str) and url.startswith("data:") and ";base64," in url:
                    b64 = url.split(";base64,", 1)[1]
                    est_bytes = _estimate_base64_bytes(b64)
                    if est_bytes > limit_bytes:
                        logger.warning(
                            "Dropping oversized base64 image (%d bytes > maxImageBytes=%d)",
                            est_bytes,
                            limit_bytes,
                        )
                        content[idx] = {
                            "type": "text",
                            "text": f"[Oversized image omitted ({est_bytes} bytes > {limit_bytes})]",
                        }

    if limit_count is not None:
        surviving: list[tuple[list, int]] = []
        for msg in messages:
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            for idx, part in enumerate(content):
                if isinstance(part, dict) and part.get("type") == "image_url":
                    surviving.append((content, idx))
        if len(surviving) > limit_count:
            drop_count = len(surviving) - limit_count
            for content_list, idx in surviving[:drop_count]:
                content_list[idx] = {
                    "type": "text",
                    "text": f"[Older image omitted (limit: {limit_count})]",
                }
            logger.warning("Pruned %d older image(s) to enforce maxImages=%d", drop_count, limit_count)


def _extract_document_text(block: dict) -> str:
    """Extract nested text from an Anthropic document block, or emit descriptive placeholder."""
    source = block.get("source")
    if isinstance(source, dict):
        src_type = source.get("type")
        if src_type == "text":
            data = source.get("data")
            if isinstance(data, str) and data:
                return data
        elif src_type == "content":
            sc = source.get("content")
            if isinstance(sc, str) and sc:
                return sc
            if isinstance(sc, list):
                bits = [
                    b.get("text", "")
                    for b in sc
                    if isinstance(b, dict) and b.get("type") == "text" and b.get("text")
                ]
                if bits:
                    return "\n".join(bits)
        elif src_type in ("base64", "url"):
            media_type = source.get("media_type")
            label = media_type.strip() if isinstance(media_type, str) and media_type.strip() else str(src_type)
            logger.warning("Unsupported document block omitted (source_type=%s, media_type=%s)", src_type, media_type)
            return f"[Unsupported document ({label}) omitted]"
    return "[Document]"


def _extract_system_text(content: object) -> str:
    """Extract plain text from Anthropic system field or system-role message content."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                t = block.get("text")
                if isinstance(t, str) and t:
                    parts.append(t)
            elif isinstance(block, str) and block:
                parts.append(block)
        return "\n\n".join(parts)
    if content is None:
        return ""
    return str(content)


def _parse_tool_arguments(raw_args: object) -> dict:
    """Defensively parse OpenAI tool_call arguments into an Anthropic tool_use input dict."""
    if isinstance(raw_args, dict):
        return raw_args
    if raw_args is None:
        return {}
    if isinstance(raw_args, str):
        if not raw_args.strip():
            return {}
        try:
            parsed = json.loads(raw_args)
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            logger.warning("Malformed JSON tool arguments wrapped in _raw (%s): %r", exc, raw_args[:200])
            return {"_raw": raw_args}
        return parsed if isinstance(parsed, dict) else {"value": parsed}
    return {"value": raw_args}


def convert_anthropic_request_to_openai(
    anthropic_body: dict,
    *,
    target_profile: dict | None = None,
    model_is_reasoning: bool = False,
) -> dict:
    """Anthropic /v1/messages 请求体 → OpenAI /v1/chat/completions 请求体

    消息循环借鉴 LiteLLM（litellm/llms/anthropic/experimental_pass_through/
    adapters/transformation.py）的 bucket 架构：一条 Anthropic 消息可能产生
    多条 OpenAI 消息（tool_result 独立成 role:"tool"），flush 顺序
    tool 消息在前、user 消息在后。assistant 的 tool_use → 顶层 tool_calls。
    """
    # ── token-saver：翻译前压缩超长 tool_result（默认关闭；旁路优化，异常不影响主链路）──
    # compress_tool_results 就地修改 messages，只缩短 tool_result 文本、不改结构，
    # 因此下面的翻译逻辑直接读压缩后的内容即可（刻意不 deepcopy body）。
    try:
        import server as _srv  # 模块属性访问：_TOKEN_SAVER_CFG 是热重载可变全局
        if _srv._TOKEN_SAVER_CFG.get("enabled"):
            from gateways.rtk import compress_tool_results, format_rtk_log
            _rtk = compress_tool_results(anthropic_body.get("messages"))
            if _rtk.get("compressed"):
                _log = format_rtk_log(_rtk.get("stats") or {})
                if _log:
                    _srv.logger.info(_log)
    except Exception:
        pass  # token-saver 是旁路优化：任何异常都静默跳过，绝不破坏请求

    profile = target_profile or {}
    strip_reasoning = profile.get("stripReasoningContent") is True
    messages: list[dict] = []

    # C2: system prompt goes into canonical messages[0] (never non-standard top-level system)
    system_out = _extract_system_text(anthropic_body.get("system"))

    # conversation messages（bucket 架构：tool 消息独立，user 内容合并）
    for msg in anthropic_body.get("messages", []):
        if not isinstance(msg, dict):
            continue
        role = msg.get("role", "user")
        content = msg.get("content", "")
        if role == "system":
            sys_text = _extract_system_text(content)
            if sys_text:
                messages.append({"role": "system", "content": sys_text})
        elif role == "assistant":
            # assistant：text 块合并成纯字符串 + thinking → reasoning_content + tool_use → 顶层 tool_calls
            text_parts: list[str] = []
            reasoning_parts: list[str] = []
            tool_calls: list[dict] = []
            if isinstance(content, str):
                if content:
                    text_parts.append(content)
            elif isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type")
                    if btype == "text":
                        t = block.get("text")
                        if isinstance(t, str) and t:
                            text_parts.append(t)
                    elif btype == "thinking":
                        # Anthropic thinking → OpenAI reasoning_content（多轮回传，避免上游 thinking 模式 400）
                        th = block.get("thinking")
                        if isinstance(th, str) and th:
                            reasoning_parts.append(th)
                    elif btype == "tool_use":
                        # Anthropic tool_use → OpenAI tool_calls（顶层字段）
                        raw_input = block.get("input")
                        args_obj = raw_input if raw_input is not None else {}
                        arguments = (
                            args_obj
                            if isinstance(args_obj, str)
                            else json.dumps(args_obj, ensure_ascii=False)
                        )
                        tool_calls.append({
                            "id": str(block.get("id", "")),
                            "type": "function",
                            "function": {
                                "name": str(block.get("name", "")),
                                "arguments": arguments,
                            },
                        })
                    # redacted_thinking / server_tool_use / unknown blocks skipped safely
            assistant_msg: dict[str, object] = {"role": "assistant"}
            joined_text = "".join(text_parts)
            if joined_text:
                assistant_msg["content"] = joined_text
            elif tool_calls:
                assistant_msg["content"] = None
            else:
                assistant_msg["content"] = ""
            if reasoning_parts and not strip_reasoning:
                assistant_msg["reasoning_content"] = "\n".join(reasoning_parts)
            if tool_calls:
                assistant_msg["tool_calls"] = tool_calls
            messages.append(assistant_msg)
        elif role == "user" and isinstance(content, list):
            # user 消息：text/image 合并到 user content，tool_result 独立成 role:"tool"
            tool_messages: list[dict] = []
            tool_image_parts: list[dict] = []
            user_parts: list[dict] = []
            has_user_image = False
            for block in content:
                if isinstance(block, dict):
                    btype = block.get("type")
                    if btype == "text":
                        t = block.get("text")
                        if isinstance(t, str) and t:
                            user_parts.append({"type": "text", "text": t})
                    elif btype == "image":
                        url, placeholder = _extract_image_or_placeholder(block)
                        if url:
                            has_user_image = True
                            user_parts.append({"type": "image_url", "image_url": {"url": url}})
                        elif placeholder:
                            user_parts.append({"type": "text", "text": placeholder})
                    elif btype == "document":
                        doc_text = _extract_document_text(block)
                        if doc_text:
                            user_parts.append({"type": "text", "text": doc_text})
                    elif btype == "tool_result":
                        tid = str(block.get("tool_use_id") or "")
                        tr_content = block.get("content")
                        tr_images: list[dict] = []
                        if tr_content is None:
                            tr_text = ""
                        elif isinstance(tr_content, dict):
                            tr_text = json.dumps(tr_content, ensure_ascii=False)
                        elif isinstance(tr_content, list):
                            text_bits: list[str] = []
                            for c in tr_content:
                                if isinstance(c, str):
                                    if c:
                                        text_bits.append(c)
                                elif isinstance(c, dict):
                                    ct = c.get("type")
                                    if ct == "text":
                                        tx = c.get("text")
                                        if isinstance(tx, str) and tx:
                                            text_bits.append(tx)
                                    elif ct == "image":
                                        url, placeholder = _extract_image_or_placeholder(c)
                                        if url:
                                            tr_images.append({"type": "image_url", "image_url": {"url": url}})
                                        elif placeholder:
                                            text_bits.append(placeholder)
                                    elif ct == "document":
                                        text_bits.append(_extract_document_text(c))
                                    else:
                                        text_bits.append(json.dumps(c, ensure_ascii=False))
                            tr_text = "\n".join(text_bits)
                        else:
                            tr_text = str(tr_content)
                        if block.get("is_error") is True and not tr_text.startswith("[Tool Error] "):
                            tr_text = f"[Tool Error] {tr_text}"
                        tool_messages.append({
                            "role": "tool",
                            "tool_call_id": tid,
                            "content": tr_text,
                        })
                        if tr_images:
                            tool_image_parts.append({
                                "type": "text",
                                "text": f"Image from tool_result ({tid}):",
                            })
                            tool_image_parts.extend(tr_images)
                    # redacted_thinking / unknown blocks skipped safely
                elif isinstance(block, str) and block:
                    user_parts.append({"type": "text", "text": block})
            # flush 顺序：tool 消息在前，trailing user（含 tool_result 图片 / user 文本与图片）在后
            messages.extend(tool_messages)
            if tool_image_parts or has_user_image:
                messages.append({"role": "user", "content": tool_image_parts + user_parts})
            elif user_parts:
                text_only = "\n".join(p["text"] for p in user_parts)
                if text_only:
                    messages.append({"role": "user", "content": text_only})
        else:
            # user 字符串 或其他
            if content is None:
                messages.append({"role": role, "content": ""})
            elif isinstance(content, str):
                messages.append({"role": role, "content": content})
            else:
                messages.append({"role": role, "content": str(content)})

    if system_out:
        messages.insert(0, {"role": "system", "content": system_out})

    _prune_images(messages, profile.get("maxImages"), profile.get("maxImageBytes"))

    openai_req: dict = {
        "model": anthropic_body.get("model", "claude-sonnet-5"),
        "messages": messages,
    }

    effort = extract_anthropic_effort(anthropic_body)
    if effort is not None:
        max_level = profile.get("maxEffort") or "high"
        clamped = clamp_effort(effort, max_level)
        if not (clamped == "none" and profile.get("supportsEffortNone") is False):
            openai_req["reasoning_effort"] = clamped

    is_reasoning = (effort not in (None, "none")) or (model_is_reasoning is True)
    token_limit = anthropic_body.get("max_tokens", 4096)
    if is_reasoning or profile.get("useMaxCompletionTokens") is True:
        openai_req["max_completion_tokens"] = token_limit
    else:
        openai_req["max_tokens"] = token_limit

    # optional fields
    if anthropic_body.get("temperature") is not None and not is_reasoning:
        openai_req["temperature"] = anthropic_body["temperature"]
    if anthropic_body.get("top_p") is not None:
        if not (is_reasoning and profile.get("stripTopPOnReasoning", False)):
            openai_req["top_p"] = anthropic_body["top_p"]
    if anthropic_body.get("top_k") is not None and profile.get("supportsTopK") is True:
        openai_req["top_k"] = anthropic_body["top_k"]

    # stop_sequences → stop（OpenAI 参数名，最多 4 条）
    stop_seq = anthropic_body.get("stop_sequences")
    if stop_seq:
        if isinstance(stop_seq, list):
            capped = stop_seq[:4]
            if capped:
                openai_req["stop"] = capped
        else:
            openai_req["stop"] = stop_seq

    # stream
    if anthropic_body.get("stream"):
        openai_req["stream"] = True
        if profile.get("supportsStreamOptions", True) is not False:
            openai_req["stream_options"] = {"include_usage": True}

    # tools（Anthropic tools[{name,description,input_schema}] → OpenAI tools）
    tools = anthropic_body.get("tools")
    if tools:
        openai_tools = []
        for t in tools:
            if not isinstance(t, dict):
                continue
            function_chunk: dict = {"name": t.get("name", "")}
            if t.get("description"):
                function_chunk["description"] = t["description"]
            schema = t.get("input_schema")
            if schema and isinstance(schema, dict):
                function_chunk["parameters"] = schema
            else:
                function_chunk["parameters"] = {"type": "object", "properties": {}}
            openai_tools.append({"type": "function", "function": function_chunk})
        if openai_tools:
            openai_req["tools"] = openai_tools

    # tool_choice 映射
    tool_choice = anthropic_body.get("tool_choice")
    if tool_choice and isinstance(tool_choice, dict):
        tc_type = tool_choice.get("type")
        if tc_type == "auto":
            openai_req["tool_choice"] = "auto"
        elif tc_type == "none":
            openai_req["tool_choice"] = "none"
        elif tc_type == "any":
            openai_req["tool_choice"] = "required"
        elif tc_type == "tool" and tool_choice.get("name"):
            openai_req["tool_choice"] = {
                "type": "function", "function": {"name": tool_choice["name"]}
            }
        if tool_choice.get("disable_parallel_tool_use") is True:
            openai_req["parallel_tool_calls"] = False

    # output_config.format → OpenAI response_format
    output_cfg = anthropic_body.get("output_config")
    if isinstance(output_cfg, dict):
        fmt = output_cfg.get("format")
        if isinstance(fmt, dict):
            fmt_type = fmt.get("type")
            if fmt_type == "json_schema":
                if isinstance(fmt.get("json_schema"), dict):
                    openai_req["response_format"] = fmt
                else:
                    js_payload: dict = {
                        "name": fmt.get("name") or "response_schema",
                        "schema": fmt.get("schema") or {},
                    }
                    if "strict" in fmt:
                        js_payload["strict"] = fmt["strict"]
                    if "description" in fmt:
                        js_payload["description"] = fmt["description"]
                    openai_req["response_format"] = {
                        "type": "json_schema",
                        "json_schema": js_payload,
                    }
            elif fmt_type:
                openai_req["response_format"] = dict(fmt)

    # metadata.user_id → user (only when target profile opts in; hash if > 64 chars)
    if profile.get("supportsUser") is True:
        metadata = anthropic_body.get("metadata")
        if isinstance(metadata, dict):
            user_id = metadata.get("user_id")
            if isinstance(user_id, str) and user_id:
                openai_req["user"] = (
                    hashlib.sha256(user_id.encode("utf-8")).hexdigest()
                    if len(user_id) > 64
                    else user_id
                )

    return openai_req


def convert_openai_response_to_anthropic(openai_data: dict, original_model: str) -> dict:
    """OpenAI /v1/chat/completions 非流式响应 → Anthropic /v1/messages 响应"""
    choices = openai_data.get("choices") or [{}]
    choice = choices[0] if isinstance(choices[0], dict) else {}
    message = choice.get("message") or {}
    content = message.get("content")

    # build Anthropic content blocks in strict order: thinking → text → tool_use
    thinking_blocks: list[dict] = []
    text_blocks: list[dict] = []
    tool_use_blocks: list[dict] = []

    # reasoning_content（DeepSeek 思考链）→ thinking 块必须放在最前面，且逐字回填
    reasoning_content = message.get("reasoning_content")
    raw_thinking_blocks = message.get("thinking_blocks")
    msg_sig = message.get("signature") or message.get("reasoning_signature")
    emitted_thinking_texts: set[str] = set()

    if isinstance(reasoning_content, dict):
        th = reasoning_content.get("thinking") or reasoning_content.get("text") or ""
        sig = reasoning_content.get("signature") or (msg_sig if isinstance(msg_sig, str) else "") or ""
        if th or sig:
            th_str = str(th)
            thinking_blocks.append({"type": "thinking", "thinking": th_str, "signature": str(sig)})
            if th_str:
                emitted_thinking_texts.add(th_str)
    elif isinstance(reasoning_content, str) and reasoning_content:
        sig = msg_sig if isinstance(msg_sig, str) else ""
        if not sig and isinstance(raw_thinking_blocks, list):
            for tb in raw_thinking_blocks:
                if isinstance(tb, dict) and (tb.get("thinking") or tb.get("text")) == reasoning_content and tb.get("signature"):
                    sig = str(tb["signature"])
                    break
        thinking_blocks.append({"type": "thinking", "thinking": reasoning_content, "signature": sig})
        emitted_thinking_texts.add(reasoning_content)

    if isinstance(raw_thinking_blocks, list):
        for tb in raw_thinking_blocks:
            if not isinstance(tb, dict):
                continue
            th = tb.get("thinking") or tb.get("text") or ""
            sig = tb.get("signature") or ""
            th_str = str(th) if th else ""
            sig_str = str(sig) if sig else ""
            if th_str and th_str in emitted_thinking_texts:
                continue
            if th_str or sig_str:
                thinking_blocks.append({"type": "thinking", "thinking": th_str, "signature": sig_str})
                if th_str:
                    emitted_thinking_texts.add(th_str)

    if not thinking_blocks and isinstance(message.get("reasoning"), dict):
        r_dict = message["reasoning"]
        th = r_dict.get("thinking") or r_dict.get("text") or ""
        sig = r_dict.get("signature") or (msg_sig if isinstance(msg_sig, str) else "") or ""
        if th or sig:
            thinking_blocks.append({"type": "thinking", "thinking": str(th), "signature": str(sig)})

    if isinstance(content, str):
        if content:
            text_blocks.append({"type": "text", "text": content})
    elif isinstance(content, list):
        for item in content:
            if not isinstance(item, dict):
                continue
            itype = item.get("type")
            if itype == "text":
                t = item.get("text", "")
                if t:
                    text_blocks.append({"type": "text", "text": t})
            elif itype == "function":
                fn = item.get("function") or {}
                tool_use_blocks.append({
                    "type": "tool_use",
                    "id": item.get("id") or f"toolu_{uuid.uuid4().hex[:12]}",
                    "name": (fn.get("name") if isinstance(fn, dict) else "") or "",
                    "input": _parse_tool_arguments(
                        fn.get("arguments") if isinstance(fn, dict) else None
                    ),
                })

    for tc in message.get("tool_calls") or []:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") or {}
        tool_use_blocks.append({
            "type": "tool_use",
            "id": tc.get("id") or f"toolu_{uuid.uuid4().hex[:12]}",
            "name": (fn.get("name") if isinstance(fn, dict) else "") or "",
            "input": _parse_tool_arguments(
                fn.get("arguments") if isinstance(fn, dict) else None
            ),
        })

    content_blocks = thinking_blocks + text_blocks + tool_use_blocks

    raw_usage = openai_data.get("usage")
    usage = to_anthropic_usage(normalize_usage(raw_usage, source="openai_chat"))
    raw_finish = choice.get("finish_reason")
    stop_reason = (
        _FINISH_MAP.get(raw_finish, "end_turn")
        if isinstance(raw_finish, str) and raw_finish
        else None
    )
    raw_stop = choice.get("stop_sequence")
    if not isinstance(raw_stop, str) or not raw_stop:
        raw_stop = openai_data.get("stop_sequence")
    stop_sequence = raw_stop if isinstance(raw_stop, str) and raw_stop else None
    if stop_sequence:
        stop_reason = "stop_sequence"
    return {
        "id": openai_data.get("id", f"msg_{uuid.uuid4().hex[:12]}"),
        "type": "message",
        "role": "assistant",
        "model": openai_data.get("model", original_model),
        "content": content_blocks,
        "stop_reason": stop_reason,
        "stop_sequence": stop_sequence,
        "usage": usage,
    }
