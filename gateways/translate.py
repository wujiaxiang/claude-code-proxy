# 翻译层模块（从 server.py 拆分，零行为变化）
# 8081 legacy 单端口模式大清理后，本模块只保留 token 估算族（count_tokens /
# 目标端口 usage 估算依赖）；LiteLLM 翻译链与 provider 策略已随分支 C 一并删除。
# 对 server 的共享依赖（logger 等）一律用函数内延迟导入 `from server import X`。
import json
from typing import Any, Dict, List, Optional

# 本地 token 估算（tiktoken）— 上游部分网关不返回 usage，需自行估算
import tiktoken as _tiktoken

# 缓存 tokenizer 实例（每个 encoding 只加载一次）
_TIKTOKEN_CACHE: Dict[str, "_tiktoken.Encoding"] = {}


def _get_tokenizer(model_name: str) -> "_tiktoken.Encoding":
    """根据模型名选合适的 tokenizer。

    透传模型（DeepSeek/GLM/Kimi/MiniMax）以及 Claude 都用 cl100k_base 做近似估算——
    这是经验上最接近的通用 tokenizer，估算误差通常在 ±10% 内，足够给 Claude Code 显示用量。
    """
    cache_key = "cl100k_base"
    if cache_key not in _TIKTOKEN_CACHE:
        try:
            _TIKTOKEN_CACHE[cache_key] = _tiktoken.get_encoding(cache_key)
        except Exception as _e:
            try:
                from server import logger
                logger.warning(f"Failed to load tiktoken encoding {cache_key}: {_e}")
            except Exception:
                pass
            _TIKTOKEN_CACHE[cache_key] = None  # type: ignore
    return _TIKTOKEN_CACHE[cache_key]


def _block_as_dict(block: Any) -> Optional[Dict[str, Any]]:
    """将 dict 或 Pydantic BaseModel 内容块转为普通 dict；非块对象返回 None。"""
    if isinstance(block, dict):
        return block
    if hasattr(block, "model_dump"):
        try:
            dumped = block.model_dump()
            if isinstance(dumped, dict):
                return dumped
        except Exception:
            pass
    if hasattr(block, "dict"):
        try:
            dumped = block.dict()
            if isinstance(dumped, dict):
                return dumped
        except Exception:
            pass
    if hasattr(block, "type"):
        d: Dict[str, Any] = {"type": getattr(block, "type", None)}
        for attr in ("text", "thinking", "name", "input", "content", "source"):
            if hasattr(block, attr):
                d[attr] = getattr(block, attr)
        return d
    return None


def _count_images_in_content(content: Any) -> int:
    """统计 content（含嵌套 tool_result 与 Pydantic BaseModel 块）中的 image 块数量。"""
    if content is None or isinstance(content, str):
        return 0
    if isinstance(content, list):
        count = 0
        for block in content:
            b = _block_as_dict(block)
            if b is None:
                continue
            t = b.get("type")
            if t == "image":
                count += 1
            elif t == "tool_result":
                count += _count_images_in_content(b.get("content"))
        return count
    b = _block_as_dict(content)
    if b is not None:
        t = b.get("type")
        if t == "image":
            return 1
        if t == "tool_result":
            return _count_images_in_content(b.get("content"))
    return 0


_IMAGE_TOKEN_ESTIMATE = 765


def _extract_text_from_content(content: Any) -> str:
    """从 messages 的 content 字段（可能是 str / list[dict | BaseModel]）抽出纯文本用于估算。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
                continue
            b = _block_as_dict(block)
            if b is None:
                continue
            t = b.get("type")
            if t == "text":
                text_val = b.get("text")
                if text_val:
                    parts.append(str(text_val))
            elif t == "thinking":
                thinking_val = b.get("thinking")
                if thinking_val:
                    parts.append(str(thinking_val))
            elif t == "tool_use":
                # 工具调用：序列化 input + name
                try:
                    parts.append(str(b.get("name") or ""))
                    parts.append(json.dumps(b.get("input") or {}, ensure_ascii=False))
                except Exception:
                    pass
            elif t == "tool_result":
                # 工具结果：递归抽 text
                parts.append(_extract_text_from_content(b.get("content", "")))
        return "\n".join(parts)
    b = _block_as_dict(content)
    if b is not None:
        return _extract_text_from_content([b])
    try:
        return json.dumps(content, ensure_ascii=False)
    except Exception:
        return str(content)


def _estimate_messages_tokens(messages: List[Any], model: str = "", system: Any = None, tools: Optional[List[Any]] = None) -> int:
    """估算 Anthropic/OpenAI messages 的输入 token 数。

    估算规则（参考 OpenAI 官方公式）：
        tokens = sum(每条 message: 4 + role + text) + 3 (priming)
    system / tools / image 单独累加（每张 image 按 765 tokens 估算）。
    """
    enc = _get_tokenizer(model)
    if enc is None:
        # fallback：粗略按 4 字符 / token 估算
        total_chars = 0
        image_tokens = 0
        for m in messages:
            m_content = getattr(m, "content", None) if not isinstance(m, dict) else m.get("content")
            total_chars += len(_extract_text_from_content(m_content))
            image_tokens += _count_images_in_content(m_content) * _IMAGE_TOKEN_ESTIMATE
        if system:
            total_chars += len(_extract_text_from_content(system))
        return max(1, total_chars // 4 + image_tokens)

    total = 3  # priming
    if system:
        sys_text = _extract_text_from_content(system)
        total += 4 + len(enc.encode(sys_text))
    if tools:
        for tool in tools:
            try:
                # tool 可能是 Pydantic 对象或 dict
                if hasattr(tool, "model_dump"):
                    tool_dict = tool.model_dump()
                elif hasattr(tool, "dict"):
                    tool_dict = tool.dict()
                else:
                    tool_dict = tool
                total += 4 + len(enc.encode(json.dumps(tool_dict, ensure_ascii=False)))
            except Exception:
                pass
    for m in messages:
        # m 可能是 dict 或 Pydantic Message
        if isinstance(m, dict):
            role = m.get("role", "") or ""
            content = m.get("content")
        else:
            role = getattr(m, "role", "") or ""
            content = getattr(m, "content", None)
        text = _extract_text_from_content(content)
        img_count = _count_images_in_content(content)
        total += 4 + len(enc.encode(str(role))) + len(enc.encode(text)) + img_count * _IMAGE_TOKEN_ESTIMATE
    return total


def _estimate_text_tokens(text: str, model: str = "") -> int:
    """估算单段文本的 token 数（用于 output_tokens）。"""
    if not text:
        return 0
    enc = _get_tokenizer(model)
    if enc is None:
        return max(1, len(text) // 4)
    return len(enc.encode(text))
