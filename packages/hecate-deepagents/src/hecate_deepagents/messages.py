"""Bidirectional message conversion between platform dicts and LangChain.

Platform messages follow the OpenAI chat shape already used across Hecate
(``role``/``content``/``tool_calls``/``tool_call_id`` dicts); the Deep Agents
harness consumes LangChain message objects. Conversions are pure: the caller's
list and the message dicts inside it are never mutated.
"""

from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage, ToolMessage


class MessageConversionError(ValueError):
    """A platform message cannot be represented in the harness message model."""

    def __init__(self, message: str, *, index: int | None = None) -> None:
        suffix = f" (message index {index})" if index is not None else ""
        super().__init__(f"{message}{suffix}")
        self.index = index


@dataclass(frozen=True)
class ToolCallView:
    """Normalized view of one structured tool proposal."""

    id: str
    name: str
    arguments: str
    """Raw JSON argument string, preserved verbatim for round-trips."""

    def parsed_arguments(self) -> dict[str, Any]:
        """Parse the JSON argument payload into a keyword dict."""
        return _parse_arguments(self.arguments)


def parse_tool_calls(payload: list[dict[str, Any]] | None) -> list[ToolCallView]:
    """Normalize OpenAI-shaped ``tool_calls`` entries into views."""
    if not payload:
        return []
    views: list[ToolCallView] = []
    for entry in payload:
        function = entry.get("function") or {}
        name = function.get("name") or entry.get("name") or ""
        arguments = function.get("arguments", entry.get("arguments", ""))
        if not isinstance(arguments, str):
            arguments = json.dumps(arguments, ensure_ascii=False)
        call_id = entry.get("id") or ""
        if not name:
            raise MessageConversionError("tool call is missing a function name")
        views.append(ToolCallView(id=str(call_id), name=str(name), arguments=str(arguments)))
    return views


def to_platform_message(message: AnyMessage, *, include_metadata: bool = True) -> dict[str, Any]:
    """Convert one LangChain message into a platform dict (never mutates input)."""
    if isinstance(message, AIMessage):
        out: dict[str, Any] = {"role": "assistant", "content": _text_of(message)}
        calls = [
            {
                "id": call.get("id") or "",
                "type": "function",
                "function": {
                    "name": call.get("name") or "",
                    "arguments": json.dumps(call.get("args") or {}, ensure_ascii=False),
                },
            }
            for call in (message.tool_calls or [])
        ]
        if calls:
            out["tool_calls"] = calls
        if include_metadata:
            if "finish_reason" in message.response_metadata:
                out["finish_reason"] = message.response_metadata["finish_reason"]
            usage = message.additional_kwargs.get("hecate_usage")
            if isinstance(usage, dict):
                out["usage"] = deepcopy(usage)
            elif message.usage_metadata is not None:
                out["usage"] = {
                    "prompt_tokens": message.usage_metadata["input_tokens"],
                    "completion_tokens": message.usage_metadata["output_tokens"],
                    "total_tokens": message.usage_metadata["total_tokens"],
                }
        return out
    if isinstance(message, ToolMessage):
        result = {"role": "tool", "tool_call_id": message.tool_call_id, "content": _text_of(message)}
        if include_metadata and message.status == "error":
            result["status"] = "error"
        return result
    if isinstance(message, SystemMessage):
        return {"role": "system", "content": _text_of(message)}
    if isinstance(message, HumanMessage):
        return {"role": "user", "content": _text_of(message)}
    raise MessageConversionError(f"unsupported LangChain message type {type(message).__name__}")


def to_platform_messages(messages: list[AnyMessage], *, include_metadata: bool = True) -> list[dict[str, Any]]:
    """Convert a LangChain message list into platform dicts."""
    return [to_platform_message(message, include_metadata=include_metadata) for message in messages]


def to_langchain_message(payload: dict[str, Any], *, index: int | None = None) -> AnyMessage:
    """Convert one platform message dict into a LangChain message.

    Raises:
        MessageConversionError: The role is unknown, a tool message lacks its
            ``tool_call_id``, or an assistant tool call carries malformed
            arguments.
    """
    role = payload.get("role")
    content = payload.get("content")
    if role == "system":
        return SystemMessage(content="" if content is None else str(content))
    if role == "user":
        return HumanMessage(content="" if content is None else str(content))
    if role == "assistant":
        calls = []
        for position, call in enumerate(parse_tool_calls(payload.get("tool_calls")) or []):
            try:
                args = call.parsed_arguments()
            except MessageConversionError as error:
                raise MessageConversionError(str(error), index=index) from error
            calls.append(
                {
                    "name": call.name,
                    "args": args,
                    "id": call.id or f"call_{index}_{position}",
                    "type": "tool_call",
                }
            )
        metadata = {"finish_reason": payload["finish_reason"]} if "finish_reason" in payload else {}
        usage = payload.get("usage")
        usage = deepcopy(usage) if isinstance(usage, dict) else None
        return AIMessage(
            content="" if content is None else str(content),
            tool_calls=calls,
            response_metadata=metadata,
            usage_metadata=to_usage_metadata(usage),
            additional_kwargs={"hecate_usage": usage} if usage else {},
        )
    if role == "tool":
        call_id = payload.get("tool_call_id")
        if not call_id:
            raise MessageConversionError("tool message is missing 'tool_call_id'", index=index)
        return ToolMessage(
            content="" if content is None else str(content),
            tool_call_id=str(call_id),
            status="error" if payload.get("status") == "error" else "success",
        )
    raise MessageConversionError(f"unsupported platform message role {role!r}", index=index)


def to_langchain_messages(messages: list[dict[str, Any]]) -> list[AnyMessage]:
    """Convert platform message dicts into LangChain messages (input untouched)."""
    return [to_langchain_message(message, index=index) for index, message in enumerate(messages)]


def to_usage_metadata(usage: dict[str, Any] | None) -> dict[str, int] | None:
    """Map the host's token counts to the model framework's usage metadata."""
    if not usage:
        return None
    input_tokens = int(usage.get("prompt_tokens") or 0)
    output_tokens = int(usage.get("completion_tokens") or 0)
    total_tokens = usage.get("total_tokens")
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": int(total_tokens) if total_tokens is not None else input_tokens + output_tokens,
    }


def _parse_arguments(arguments: str) -> dict[str, Any]:
    if arguments is None or arguments == "":
        return {}
    try:
        parsed = json.loads(arguments)
    except json.JSONDecodeError as error:
        raise MessageConversionError(f"tool call arguments are not valid JSON: {error.msg}") from error
    if not isinstance(parsed, dict):
        raise MessageConversionError("tool call arguments must decode to a JSON object")
    return parsed


def _text_of(message: AnyMessage) -> str:
    content = message.content
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
        return "".join(parts)
    return str(content)
