"""Event conversion and sequence-stamped collection."""

from __future__ import annotations

import asyncio

from hecate_deepagents.events import (
    RunEventCollector,
    final_text_of,
    text_delta_event,
    tool_proposal_event,
    tool_result_event,
    usage_event,
)
from langchain_core.messages import AIMessage, ToolMessage


def test_text_delta_event_shape() -> None:
    assert text_delta_event("你好") == {"type": "text_delta", "text": "你好"}


def test_tool_proposal_event_normalizes_calls() -> None:
    event = tool_proposal_event(
        [
            {"id": "c1", "type": "function", "function": {"name": "lookup_order", "arguments": '{"order_id": "A-1"}'}},
            {"id": "c2", "type": "function", "function": {"name": "query_inventory", "arguments": "{}"}},
        ]
    )
    assert event == {
        "type": "tool_proposal",
        "calls": [
            {"id": "c1", "name": "lookup_order", "arguments": '{"order_id": "A-1"}'},
            {"id": "c2", "name": "query_inventory", "arguments": "{}"},
        ],
    }


def test_tool_proposal_without_calls_is_none() -> None:
    assert tool_proposal_event(None) is None
    assert tool_proposal_event([]) is None


def test_tool_result_event_marks_errors() -> None:
    ok = tool_result_event(ToolMessage(content='{"ok": true}', tool_call_id="c1", name="lookup_order"))
    assert ok is not None
    assert ok == {
        "type": "tool_result",
        "tool_call_id": "c1",
        "tool_name": "lookup_order",
        "content": '{"ok": true}',
        "is_error": False,
    }
    failed = ToolMessage(content="boom", tool_call_id="c2", name="t", status="error")
    failed_event = tool_result_event(failed)
    assert failed_event is not None
    assert failed_event["is_error"] is True


def test_usage_event_copies_payload() -> None:
    usage = {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}
    event = usage_event(usage)
    assert event == {"type": "usage", "usage": usage}
    event["usage"]["prompt_tokens"] = 99
    assert usage["prompt_tokens"] == 3


def test_final_text_skips_tool_call_messages() -> None:
    messages = [
        AIMessage(content="中间步骤", tool_calls=[{"name": "t", "args": {}, "id": "c1", "type": "tool_call"}]),
        ToolMessage(content="结果", tool_call_id="c1"),
        AIMessage(content="最终答复"),
    ]
    assert final_text_of(messages) == "最终答复"


def test_final_text_is_none_when_run_ends_on_tool_calls() -> None:
    messages = [AIMessage(content="", tool_calls=[{"name": "t", "args": {}, "id": "c1", "type": "tool_call"}])]
    assert final_text_of(messages) is None


def test_collector_stamps_monotonic_sequences() -> None:
    collector = RunEventCollector()
    first = collector.emit(text_delta_event("a"))
    second = collector.emit(text_delta_event("b"))
    assert first["sequence"] == 1
    assert second["sequence"] == 2
    assert collector.events == [first, second]


def test_collector_replays_then_streams_live() -> None:
    collector = RunEventCollector()
    collector.emit(text_delta_event("early"))
    queue = collector.listen()
    collector.emit(text_delta_event("late"))
    collector.close()

    async def drain():
        items: list[dict] = []
        while True:
            item = await queue.get()
            if item is None:
                return items
            items.append(item)

    drained = asyncio.run(drain())
    assert [event["text"] for event in drained] == ["early", "late"]


def test_collector_supports_multiple_subscribers() -> None:
    collector = RunEventCollector()
    first = collector.listen()
    second = collector.listen()
    collector.emit(text_delta_event("fan-out"))
    collector.close()
    assert first.qsize() == 2 and second.qsize() == 2
    assert collector._listeners == []  # noqa: SLF001 — closed subscriptions detach
