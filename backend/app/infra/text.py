"""Unified text, JSON, and token usage extraction for LangChain messages and dicts."""
from __future__ import annotations

import json
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, ToolMessage


def extract_message_text(message: BaseMessage | dict[str, Any] | Any) -> str:
    """Extract human-readable text blocks from a LangChain BaseMessage or dict."""
    if isinstance(message, BaseMessage):
        content = message.content
    elif isinstance(message, dict):
        content = message.get("content", "")
    else:
        content = getattr(message, "content", "")

    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                if block.get("type") == "text" and block.get("text"):
                    parts.append(str(block["text"]))
            elif getattr(block, "type", None) == "text":
                parts.append(str(getattr(block, "text", "")))
        return "\n".join(p for p in parts if p)
    return str(content) if content is not None else ""


def message_role(message: BaseMessage | dict[str, Any]) -> str:
    if isinstance(message, AIMessage):
        return "assistant"
    if isinstance(message, BaseMessage):
        mapping = {"human": "user", "ai": "assistant", "tool": "tool", "system": "system"}
        return mapping.get(message.type, message.type)
    return str(message.get("role", "unknown"))


def render_message_for_transcript(message: BaseMessage | dict[str, Any]) -> str:
    """Render text, tool_calls, and tool results clearly for evaluation/summarization."""
    parts: list[str] = []
    text = extract_message_text(message).strip()
    if text:
        parts.append(text)

    if isinstance(message, AIMessage) and message.tool_calls:
        for tc in message.tool_calls:
            args_json = json.dumps(tc.get("args", {}), ensure_ascii=False)
            parts.append(f"[tool_use {tc.get('name')} {args_json}]")
    elif isinstance(message, ToolMessage):
        parts.append(f"[tool_result ({message.name or message.tool_call_id}) {text}]")
        if text and parts[0] == text:
            parts.pop(0)
    return "\n".join(parts)


def strip_markdown_fence(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if lines:
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        return "\n".join(lines).strip()
    return stripped


def extract_json_array(text: str) -> list[Any]:
    """Extract the first valid JSON array from raw or fenced LLM output."""
    cleaned = strip_markdown_fence(text)
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, list):
            return parsed
    except json.JSONDecodeError:
        pass
    decoder = json.JSONDecoder()
    for idx, ch in enumerate(cleaned):
        if ch != "[":
            continue
        try:
            value, _ = decoder.raw_decode(cleaned[idx:])
        except json.JSONDecodeError:
            continue
        if isinstance(value, list):
            return value
    return []


def extract_json_object(text: str) -> dict[str, Any]:
    """Extract the first valid JSON object from raw or fenced LLM output."""
    cleaned = strip_markdown_fence(text)
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    decoder = json.JSONDecoder()
    for idx, ch in enumerate(cleaned):
        if ch != "{":
            continue
        try:
            value, _ = decoder.raw_decode(cleaned[idx:])
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    raise ValueError("No valid JSON object found in model output")


def extract_token_usage(message: BaseMessage | Any) -> int:
    """Extract total tokens from LangChain AIMessage.usage_metadata or response_metadata."""
    usage = getattr(message, "usage_metadata", None)
    if isinstance(usage, dict):
        if "total_tokens" in usage and usage["total_tokens"] is not None:
            return int(usage["total_tokens"])
        return int(usage.get("input_tokens", 0) or 0) + int(usage.get("output_tokens", 0) or 0)
    resp_meta = getattr(message, "response_metadata", None) or {}
    token_usage = resp_meta.get("usage") or resp_meta.get("token_usage") or {}
    if isinstance(token_usage, dict):
        return int(token_usage.get("input_tokens", 0) or token_usage.get("prompt_tokens", 0) or 0) + int(
            token_usage.get("output_tokens", 0) or token_usage.get("completion_tokens", 0) or 0
        )
    return 0
