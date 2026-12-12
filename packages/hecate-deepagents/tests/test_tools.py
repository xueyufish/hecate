"""Controlled tool bridge: schema pass-through, validation, and isolation."""

from __future__ import annotations

import json

import pytest
from _stubs import RecordingExecutor
from hecate_deepagents.tools import (
    ToolArgumentError,
    ToolBridge,
    ToolDefinition,
    ToolNotAuthorizedError,
    invoke_controlled_tool,
)
from langchain_core.utils.function_calling import convert_to_openai_tool

LOOKUP = ToolDefinition(
    name="lookup_order",
    description="Look up an order by id",
    parameters={"type": "object", "properties": {"order_id": {"type": "string"}}, "required": ["order_id"]},
)
METADATA = ToolDefinition(
    name="get_document_metadata",
    description="Read document metadata",
    parameters={"type": "object", "properties": {"doc_id": {"type": "string"}}, "required": ["doc_id"]},
)


def test_definitions_map_to_openai_schemas() -> None:
    bridge = ToolBridge([LOOKUP, METADATA], RecordingExecutor())
    schemas = bridge.model_tool_schemas()
    assert schemas == [definition.to_openai_schema() for definition in (LOOKUP, METADATA)]
    assert schemas[0]["function"]["name"] == "lookup_order"
    assert schemas[0]["function"]["parameters"] == LOOKUP.parameters


def test_langchain_tools_convert_through_the_framework() -> None:
    bridge = ToolBridge([LOOKUP], RecordingExecutor())
    converted = [convert_to_openai_tool(tool) for tool in bridge.langchain_tools()]
    assert converted == bridge.model_tool_schemas()


def test_duplicate_definitions_are_rejected() -> None:
    with pytest.raises(ValueError, match="duplicate"):
        ToolBridge([LOOKUP, LOOKUP], RecordingExecutor())


async def test_invalid_arguments_never_reach_the_executor() -> None:
    executor = RecordingExecutor()
    ToolBridge([LOOKUP], executor)
    with pytest.raises(ToolArgumentError, match="order_id"):
        await invoke_controlled_tool(LOOKUP, executor, {"wrong": "key"})
    with pytest.raises(ToolArgumentError, match="order_id"):
        await invoke_controlled_tool(LOOKUP, executor, {})
    assert executor.dispatches == []


async def test_unknown_extra_arguments_are_rejected() -> None:
    executor = RecordingExecutor()
    with pytest.raises(ToolArgumentError):
        await invoke_controlled_tool(LOOKUP, executor, {"order_id": "A-1", "injected": True})
    assert executor.dispatches == []


async def test_happy_path_serializes_results() -> None:
    executor = RecordingExecutor(results={"lookup_order": {"status": "shipped"}})
    result = await invoke_controlled_tool(LOOKUP, executor, {"order_id": "A-1"})
    assert result == json.dumps({"status": "shipped"}, ensure_ascii=False)
    assert executor.dispatches == [("lookup_order", {"order_id": "A-1"})]


async def test_executor_errors_propagate() -> None:
    executor = RecordingExecutor(error_on="lookup_order")
    with pytest.raises(RuntimeError, match="exploded"):
        await invoke_controlled_tool(LOOKUP, executor, {"order_id": "A-1"})


async def test_string_results_pass_through_unchanged() -> None:
    executor = RecordingExecutor(results={"lookup_order": "plain text"})
    assert await invoke_controlled_tool(LOOKUP, executor, {"order_id": "A-1"}) == "plain text"


def test_unregistered_names_are_rejected_without_dispatch() -> None:
    executor = RecordingExecutor()
    bridge = ToolBridge([LOOKUP], executor)
    with pytest.raises(ToolNotAuthorizedError, match="shell_exec"):
        bridge.reject_unregistered("shell_exec")
    assert executor.dispatches == []
    bridge.reject_unregistered("lookup_order")  # authorized: no raise


def test_allowed_names_subset_is_respected() -> None:
    bridge = ToolBridge([LOOKUP, METADATA], RecordingExecutor(), allowed_names=frozenset({"lookup_order"}))
    assert bridge.allowed_names == {"lookup_order"}
    assert set(bridge.definitions) == {"lookup_order"}
    assert [tool.name for tool in bridge.langchain_tools()] == ["lookup_order"]
    assert bridge.model_tool_schemas() == [LOOKUP.to_openai_schema()]


def test_empty_allowlist_registers_no_tools() -> None:
    bridge = ToolBridge([LOOKUP], RecordingExecutor(), allowed_names=frozenset())
    assert bridge.allowed_names == frozenset()
    assert bridge.langchain_tools() == []
    assert bridge.model_tool_schemas() == []
