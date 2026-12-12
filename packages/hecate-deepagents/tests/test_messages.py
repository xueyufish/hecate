"""Platform message <-> LangChain message conversion."""

from __future__ import annotations

import json

import pytest
from hecate_deepagents.messages import (
    MessageConversionError,
    parse_tool_calls,
    to_langchain_messages,
    to_platform_message,
    to_platform_messages,
)
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage


def test_roles_convert_to_langchain_types() -> None:
    messages = to_langchain_messages(
        [
            {"role": "system", "content": "You are terse."},
            {"role": "user", "content": "你好"},
            {"role": "assistant", "content": "Hi"},
        ]
    )
    assert isinstance(messages[0], SystemMessage)
    assert isinstance(messages[1], HumanMessage)
    assert isinstance(messages[2], AIMessage)
    assert messages[1].content == "你好"


def test_assistant_tool_calls_convert_with_parsed_arguments() -> None:
    messages = to_langchain_messages(
        [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {"name": "lookup_order", "arguments": '{"order_id": "A-1"}'},
                    },
                    {
                        "id": "call-2",
                        "type": "function",
                        "function": {"name": "query_inventory", "arguments": '{"sku": "S-9"}'},
                    },
                ],
            }
        ]
    )
    message = messages[0]
    assert isinstance(message, AIMessage)
    assert [call["id"] for call in message.tool_calls] == ["call-1", "call-2"]
    assert message.tool_calls[0]["args"] == {"order_id": "A-1"}
    assert message.tool_calls[1]["args"] == {"sku": "S-9"}


def test_tool_message_requires_call_id() -> None:
    with pytest.raises(MessageConversionError, match="tool_call_id"):
        to_langchain_messages([{"role": "tool", "content": "result"}])


def test_invalid_tool_arguments_are_rejected() -> None:
    with pytest.raises(MessageConversionError, match="not valid JSON"):
        to_langchain_messages(
            [
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{"id": "c", "type": "function", "function": {"name": "t", "arguments": "{broken"}}],
                }
            ]
        )


def test_non_object_tool_arguments_are_rejected() -> None:
    with pytest.raises(MessageConversionError, match="JSON object"):
        to_langchain_messages(
            [
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{"id": "c", "type": "function", "function": {"name": "t", "arguments": "[1,2]"}}],
                }
            ]
        )


def test_conversion_does_not_mutate_input() -> None:
    original = {
        "role": "assistant",
        "content": "x",
        "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "t", "arguments": '{"a": 1}'}}],
    }
    snapshot = json.dumps(original, ensure_ascii=False)
    to_langchain_messages([original])
    assert json.dumps(original, ensure_ascii=False) == snapshot


def test_round_trip_preserves_messages() -> None:
    platform = [
        {"role": "system", "content": "Be precise."},
        {"role": "user", "content": "订单 A-1 到哪了？"},
        {
            "role": "assistant",
            "content": "查询中",
            "tool_calls": [
                {
                    "id": "call-9",
                    "type": "function",
                    "function": {"name": "lookup_order", "arguments": '{"order_id": "A-1"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call-9", "content": '{"status": "shipped"}'},
    ]
    round_tripped = to_platform_messages(to_langchain_messages(platform))
    assert round_tripped[0] == platform[0]
    assert round_tripped[1] == platform[1]
    assert round_tripped[2]["role"] == "assistant"
    assert round_tripped[2]["content"] == "查询中"
    call = round_tripped[2]["tool_calls"][0]
    assert call["function"]["name"] == "lookup_order"
    assert json.loads(call["function"]["arguments"]) == {"order_id": "A-1"}
    assert round_tripped[3] == {"role": "tool", "tool_call_id": "call-9", "content": '{"status": "shipped"}'}


def test_empty_text_with_tool_proposals_is_preserved() -> None:
    message = to_langchain_messages(
        [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": "c", "type": "function", "function": {"name": "t", "arguments": "{}"}}],
            }
        ]
    )[0]
    assert isinstance(message, AIMessage)
    assert message.content == ""
    assert message.tool_calls[0]["args"] == {}


def test_parse_tool_calls_keeps_arguments_verbatim() -> None:
    view = parse_tool_calls(
        [{"id": "c1", "type": "function", "function": {"name": "t", "arguments": '{"a": "中文", "n": 2}'}}]
    )[0]
    assert view.id == "c1"
    assert view.name == "t"
    assert view.arguments == '{"a": "中文", "n": 2}'
    assert view.parsed_arguments() == {"a": "中文", "n": 2}


def test_assistant_metadata_round_trips_without_entering_provider_history() -> None:
    payload = {
        "role": "assistant",
        "content": "done",
        "finish_reason": "stop",
        "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
    }
    message = to_langchain_messages([payload])[0]
    assert isinstance(message, AIMessage)
    assert message.usage_metadata == {"input_tokens": 3, "output_tokens": 4, "total_tokens": 7}
    assert to_platform_message(message) == payload
    assert to_platform_message(message, include_metadata=False) == {"role": "assistant", "content": "done"}


def test_tool_message_maps_back_with_call_id() -> None:
    platform = to_platform_message(ToolMessage(content="done", tool_call_id="call-3", name="lookup_order"))
    assert platform == {"role": "tool", "tool_call_id": "call-3", "content": "done"}


def test_unknown_role_is_rejected() -> None:
    with pytest.raises(MessageConversionError, match="role"):
        to_langchain_messages([{"role": "wizard", "content": "x"}])
