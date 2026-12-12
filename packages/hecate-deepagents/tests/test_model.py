"""Managed chat model: aggregation, streaming, binding, and error semantics."""

from __future__ import annotations

import asyncio
import json

import pytest
from _stubs import scripted_stream, tool_call
from hecate_deepagents.model import HecateManagedChatModel, ManagedModelError
from hecate_deepagents.tools import ToolBridge, ToolDefinition
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

LOOKUP = ToolDefinition(
    name="lookup_order",
    description="Look up an order",
    parameters={"type": "object", "properties": {"order_id": {"type": "string"}}, "required": ["order_id"]},
)


def _model(model_turns) -> HecateManagedChatModel:
    async def stream(messages, config):
        for chunk in model_turns:
            yield chunk

    return HecateManagedChatModel(model_id="hecate/gpt-test", stream_callback=stream)


def test_aggregated_generation_carries_content_tool_calls_usage_and_finish_reason() -> None:
    model = _model(
        scripted_stream(
            content="查看中",
            tool_calls=[tool_call("c1", "lookup_order", {"order_id": "A-1"})],
            usage={"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
            finish_reason="tool_calls",
        )
    )
    result = asyncio.run(model._agenerate([HumanMessage(content="订单?")], None))
    message = result.generations[0].message
    assert isinstance(message, AIMessage)
    assert message.content == "查看中"
    assert message.tool_calls[0]["name"] == "lookup_order"
    assert message.tool_calls[0]["args"] == {"order_id": "A-1"}
    assert message.tool_calls[0]["id"] == "c1"
    assert message.usage_metadata == {"input_tokens": 11, "output_tokens": 7, "total_tokens": 18}
    assert message.response_metadata["finish_reason"] == "tool_calls"


def test_plain_answer_generation_has_no_tool_calls() -> None:
    model = _model(
        scripted_stream(content="已发货", usage={"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7})
    )
    message = asyncio.run(model._agenerate([HumanMessage(content="hi")], None)).generations[0].message
    assert message.content == "已发货"
    assert message.tool_calls == []


def test_streaming_yields_deltas_then_terminal_chunk() -> None:
    model = _model(
        scripted_stream(
            content="abc",
            tool_calls=[tool_call("c9", "lookup_order", {"order_id": "B-2"})],
            usage={"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
        )
    )

    async def collect():
        return [chunk async for chunk in model._astream([HumanMessage(content="go")], None)]

    chunks = asyncio.run(collect())
    texts = [chunk.message.text for chunk in chunks if chunk.message.text]
    assert texts == ["abc"]
    terminal = chunks[-1].message
    assert terminal.tool_call_chunks[0]["name"] == "lookup_order"
    assert json.loads(terminal.tool_call_chunks[0]["args"]) == {"order_id": "B-2"}
    assert terminal.usage_metadata["total_tokens"] == 7
    assert terminal.response_metadata["finish_reason"] == "stop"


def test_bind_tools_converts_to_openai_schemas_for_the_host() -> None:
    captured: dict = {}

    async def stream(messages, config):
        captured.update(config)
        yield {"content": "ok", "tool_calls": None}

    async def noop_executor(name, arguments):
        return {}

    model = HecateManagedChatModel(model_id="hecate/gpt-test", stream_callback=stream)
    bound = model.bind_tools([ToolBridge([LOOKUP], noop_executor).langchain_tools()[0]])
    asyncio.run(bound.ainvoke([HumanMessage(content="go")]))
    tools = captured["tools"]
    assert tools == [
        {
            "type": "function",
            "function": {
                "name": "lookup_order",
                "description": "Look up an order",
                "parameters": LOOKUP.parameters,
            },
        }
    ]


def test_unbound_calls_pass_no_tools() -> None:
    captured: dict = {}

    async def stream(messages, config):
        captured.update(config)
        yield {"content": "ok", "tool_calls": None}

    model = HecateManagedChatModel(model_id="m", stream_callback=stream)
    asyncio.run(model.ainvoke([HumanMessage(content="go")]))
    assert captured["tools"] is None


def test_malformed_tool_arguments_fail_the_call() -> None:
    model = _model(
        [
            {"content": None, "tool_calls": None, "usage": None},
            {
                "content": None,
                "tool_calls": [{"id": "c", "type": "function", "function": {"name": "t", "arguments": "{oops"}}],
                "finish_reason": "tool_calls",
            },
        ]
    )
    with pytest.raises(ManagedModelError, match="malformed tool arguments"):
        asyncio.run(model._agenerate([HumanMessage(content="go")], None))


def test_host_errors_surface_as_managed_model_error() -> None:
    async def broken(messages, config):
        raise ConnectionError("gateway down")
        yield  # pragma: no cover

    model = HecateManagedChatModel(model_id="m", stream_callback=broken)
    with pytest.raises(ManagedModelError, match="gateway down"):
        asyncio.run(model.ainvoke([HumanMessage(content="go")]))


def test_sync_generation_inside_a_loop_is_rejected() -> None:
    model = _model(scripted_stream(content="x"))

    async def call_sync():
        model._generate([HumanMessage(content="go")], None)

    with pytest.raises(ManagedModelError, match="synchronous"):
        asyncio.run(call_sync())


def test_conversation_reaches_host_as_platform_messages() -> None:
    seen: dict = {}

    async def stream(messages, config):
        seen["messages"] = [dict(m) for m in messages]
        yield {"content": "ok", "tool_calls": None}

    model = HecateManagedChatModel(model_id="m", stream_callback=stream)
    asyncio.run(model.ainvoke([SystemMessage(content="sys"), HumanMessage(content="订单 A-1")]))
    assert seen["messages"][0] == {"role": "system", "content": "sys"}
    assert seen["messages"][1] == {"role": "user", "content": "订单 A-1"}
