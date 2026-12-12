"""Adapter runs against the real Deep Agents SDK with deterministic stubs.

The stubs stand in only for the managed model stream and the tool executor;
tool selection, multi-turn execution, and streaming come from the actual
Deep Agents SDK.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import aclosing

from _stubs import RecordingExecutor, ScriptedModel, scripted_stream, tool_call
from hecate_deepagents import (
    CompactionOptions,
    DeepAgentsAdapter,
    ExecutionLimits,
    ToolBridge,
    ToolDefinition,
)
from langsmith import tracing_context
from langsmith.utils import tracing_is_enabled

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


def _adapter(model: ScriptedModel, executor: RecordingExecutor | None = None, **kwargs) -> DeepAgentsAdapter:
    bridge = ToolBridge(
        [LOOKUP, METADATA], executor or RecordingExecutor(results={"lookup_order": {"status": "shipped"}})
    )
    return DeepAgentsAdapter(managed_stream=model, tool_bridge=bridge, **kwargs)


async def test_basic_execution_with_real_sdk_succeeds() -> None:
    model = ScriptedModel(
        [scripted_stream(content="任务完成", usage={"prompt_tokens": 4, "completion_tokens": 3, "total_tokens": 7})]
    )
    result = await _adapter(model).run([{"role": "user", "content": "汇报状态"}], run_id="a01")
    assert result.status == "succeeded"
    assert result.final_text == "任务完成"
    assert result.usage == {"prompt_tokens": 4, "completion_tokens": 3, "total_tokens": 7, "model_calls": 1}
    assert result.error is None
    assert result.events[-1]["type"] == "run_result"


async def test_conversation_reaches_the_managed_path() -> None:
    model = ScriptedModel([scripted_stream(content="好的")])
    await _adapter(model).run(
        [{"role": "system", "content": "保持简洁"}, {"role": "user", "content": "订单 A-1 到哪了？"}]
    )
    call = model.calls[0]
    roles = [m["role"] for m in call["messages"]]
    assert roles[0] == "system"
    assert any(m["role"] == "system" and m["content"] == "保持简洁" for m in call["messages"])
    assert any(m["role"] == "user" and "订单 A-1" in m["content"] for m in call["messages"])


async def test_streaming_reports_ordered_deltas_and_final_content() -> None:
    model = ScriptedModel(
        [
            scripted_stream(
                content="第一段。",
                tool_calls=[tool_call("c1", "lookup_order", {"order_id": "A-1"})],
                usage={"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
            ),
            scripted_stream(
                content="第二段，已发货。", usage={"prompt_tokens": 6, "completion_tokens": 4, "total_tokens": 10}
            ),
        ]
    )
    events = []
    async for event in _adapter(model).stream([{"role": "user", "content": "订单 A-1?"}]):
        events.append(event)
    deltas = [event["text"] for event in events if event["type"] == "text_delta"]
    assert deltas == ["第一段。", "第二段，已发货。"]
    assert [event["type"] for event in events].count("usage") == 2
    tool_flow = [event["type"] for event in events if event["type"] in {"tool_proposal", "tool_result"}]
    assert tool_flow == ["tool_proposal", "tool_result"]
    assert events[-1]["type"] == "run_result" and events[-1]["status"] == "succeeded"


async def test_single_tool_call_completes_the_full_round_trip() -> None:
    executor = RecordingExecutor(results={"lookup_order": {"status": "shipped", "city": "上海"}})
    model = ScriptedModel(
        [
            scripted_stream(content="查询中", tool_calls=[tool_call("c1", "lookup_order", {"order_id": "A-1"})]),
            scripted_stream(
                content="订单 A-1 已从上海发出。",
                usage={"prompt_tokens": 9, "completion_tokens": 6, "total_tokens": 15},
            ),
        ]
    )
    result = await _adapter(model, executor).run([{"role": "user", "content": "订单 A-1 到哪了？"}], run_id="a04")
    assert executor.dispatches == [("lookup_order", {"order_id": "A-1"})]
    assert result.status == "succeeded"
    assert result.final_text == "订单 A-1 已从上海发出。"
    tool_events = [event for event in result.events if event["type"] == "tool_result"]
    assert json.loads(tool_events[0]["content"]) == {"status": "shipped", "city": "上海"}
    proposal = next(event for event in result.events if event["type"] == "tool_proposal")
    assert proposal["calls"] == [{"id": "c1", "name": "lookup_order", "arguments": '{"order_id": "A-1"}'}]


async def test_multiple_tool_calls_stay_independently_associated() -> None:
    executor = RecordingExecutor(results={"lookup_order": {"order": "A-1"}, "get_document_metadata": {"doc": "D-7"}})
    model = ScriptedModel(
        [
            scripted_stream(
                content=None,
                tool_calls=[
                    tool_call("call-a", "lookup_order", {"order_id": "A-1"}),
                    tool_call("call-b", "get_document_metadata", {"doc_id": "D-7"}),
                ],
            ),
            scripted_stream(content="两路信息已合并。"),
        ]
    )
    result = await _adapter(model, executor).run([{"role": "user", "content": "核对"}], run_id="a05")
    assert [name for name, _ in executor.dispatches] == ["lookup_order", "get_document_metadata"]
    assert executor.dispatches[0][1] == {"order_id": "A-1"}
    assert executor.dispatches[1][1] == {"doc_id": "D-7"}
    proposals = [event for event in result.events if event["type"] == "tool_proposal"]
    assert sorted(call["id"] for call in proposals[0]["calls"]) == ["call-a", "call-b"]
    results = [event for event in result.events if event["type"] == "tool_result"]
    assert sorted(event["tool_call_id"] for event in results) == ["call-a", "call-b"]
    assert result.status == "succeeded"


async def test_tool_argument_error_is_reported_without_execution() -> None:
    executor = RecordingExecutor()
    model = ScriptedModel(
        [
            scripted_stream(content=None, tool_calls=[tool_call("c-bad", "lookup_order", {"nope": 1})]),
            scripted_stream(content="参数有误，已说明。"),
        ]
    )
    result = await _adapter(model, executor).run([{"role": "user", "content": "查"}], run_id="a07")
    assert executor.dispatches == []  # the tool never executed
    tool_event = next(event for event in result.events if event["type"] == "tool_result")
    assert tool_event["is_error"] is True
    assert "order_id" in tool_event["content"]
    assert result.status == "succeeded"
    # The harness fed the error back to the model for the retry turn.
    last_messages = model.calls[1]["messages"]
    assert any(m.get("role") == "tool" for m in last_messages)


async def test_unauthorized_tool_is_rejected_without_execution() -> None:
    executor = RecordingExecutor()
    model = ScriptedModel(
        [
            scripted_stream(content=None, tool_calls=[tool_call("c-x", "drop_database", {"force": True})]),
            scripted_stream(content="该工具未授权。"),
        ]
    )
    result = await _adapter(model, executor).run([{"role": "user", "content": "删库"}], run_id="a08")
    assert executor.dispatches == []
    tool_event = next(event for event in result.events if event["type"] == "tool_result")
    assert tool_event["is_error"] is True
    assert result.status == "succeeded"


async def test_executor_failure_keeps_error_semantics_visible() -> None:
    executor = RecordingExecutor(error_on="lookup_order")
    model = ScriptedModel(
        [
            scripted_stream(content=None, tool_calls=[tool_call("c-err", "lookup_order", {"order_id": "A-1"})]),
            scripted_stream(content="工具执行失败，已向用户说明。"),
        ]
    )
    result = await _adapter(model, executor).run([{"role": "user", "content": "查"}], run_id="a09")
    assert executor.dispatches == [("lookup_order", {"order_id": "A-1"})]
    tool_event = next(event for event in result.events if event["type"] == "tool_result")
    assert tool_event["is_error"] is True
    assert "exploded" in tool_event["content"]
    assert result.status == "succeeded"


async def test_model_failure_fails_the_run_with_usage_so_far() -> None:
    model = ScriptedModel(
        [
            scripted_stream(
                content=None,
                tool_calls=[tool_call("c1", "lookup_order", {"order_id": "A-1"})],
                usage={"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
            ),
            scripted_stream(content="永远不会到达"),
        ],
        fail_on_turn=1,
    )
    result = await _adapter(model).run([{"role": "user", "content": "go"}], run_id="a10")
    assert result.status == "failed"
    assert result.error is not None and "managed model unavailable" in result.error
    assert result.usage == {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7, "model_calls": 1}


async def test_cancel_stops_further_model_and_tool_calls() -> None:
    executor = RecordingExecutor()
    gate = asyncio.Event()
    model = ScriptedModel(
        [
            scripted_stream(
                content="还在继续",
                tool_calls=[tool_call("c1", "lookup_order", {"order_id": "A-1"})],
                usage={"prompt_tokens": 6, "completion_tokens": 3, "total_tokens": 9},
            ),
            scripted_stream(content="不应执行"),
            scripted_stream(content="不应执行"),
        ],
        gate=gate,
        gate_on_turn=1,
    )
    adapter = _adapter(model, executor)
    handle = adapter.start([{"role": "user", "content": "go"}], run_id="a11")
    while len(model.calls) < 2:
        await asyncio.sleep(0.02)
    assert handle.cancel() is True
    result = await handle.wait()
    assert result.status == "cancelled"
    assert handle.cancel() is False  # already terminal
    assert len(model.calls) == 2  # the gated call was the last one
    assert result.usage is not None  # partial usage remains queryable


async def test_immediate_cancel_and_late_subscription_return_a_terminal_result() -> None:
    model = ScriptedModel([scripted_stream(content="unused")])
    handle = _adapter(model).start([{"role": "user", "content": "go"}])
    assert handle.cancel()
    async with asyncio.timeout(5):
        result = await handle.wait()
        replay = [event async for event in handle.listen()]
    assert result.status == "cancelled"
    assert not model.calls
    assert replay == list(result.events)
    assert replay[-1]["type"] == "run_result"


async def test_closing_stream_releases_the_host_call_before_returning() -> None:
    closed = asyncio.Event()
    gate = asyncio.Event()

    async def model(messages, config):
        try:
            yield {"content": "partial"}
            await gate.wait()
        finally:
            closed.set()

    adapter = DeepAgentsAdapter(managed_stream=model)
    async with asyncio.timeout(5), aclosing(adapter.stream([{"role": "user", "content": "go"}])) as stream:
        assert (await anext(stream))["text"] == "partial"
    assert closed.is_set()


async def test_run_disables_ambient_tracing_only_within_the_harness() -> None:
    seen = []

    async def model(messages, config):
        seen.append(tracing_is_enabled())
        yield {"content": "answer", "finish_reason": "stop"}

    with tracing_context(enabled=True, parent=False):
        result = await DeepAgentsAdapter(managed_stream=model).run([{"role": "user", "content": "go"}])
        assert tracing_is_enabled()
    assert result.status == "succeeded"
    assert seen == [False]


async def test_model_call_limit_fails_the_run() -> None:
    executor = RecordingExecutor(results={"lookup_order": {"loop": True}})
    model = ScriptedModel(
        [
            scripted_stream(content=None, tool_calls=[tool_call("c1", "lookup_order", {"order_id": "A-1"})]),
            scripted_stream(content=None, tool_calls=[tool_call("c2", "lookup_order", {"order_id": "A-1"})]),
            scripted_stream(content="完成"),
        ]
    )
    adapter = _adapter(model, executor, limits=ExecutionLimits(max_model_calls=2, recursion_limit=50))
    result = await adapter.run([{"role": "user", "content": "go"}], run_id="limit")
    assert result.status == "failed"
    assert result.error is not None and "model call budget exhausted" in result.error
    assert result.model_calls == 2


async def test_timeout_fails_the_run() -> None:
    started = asyncio.Event()

    async def hanging(messages, config):
        started.set()
        await asyncio.Event().wait()  # never set
        yield {}

    adapter = DeepAgentsAdapter(
        managed_stream=hanging,
        limits=ExecutionLimits(timeout_seconds=0.3),
    )
    result = await adapter.run([{"role": "user", "content": "go"}], run_id="timeout")
    assert result.status == "failed"
    assert result.error == "execution timed out"


async def test_concurrent_runs_for_the_same_user_stay_isolated() -> None:
    tenant_a = ScriptedModel(
        [scripted_stream(content="租户A结果", usage={"prompt_tokens": 8, "completion_tokens": 2, "total_tokens": 10})]
    )
    tenant_b = ScriptedModel(
        [scripted_stream(content="租户B结果", usage={"prompt_tokens": 30, "completion_tokens": 6, "total_tokens": 36})]
    )
    adapter_a = _adapter(tenant_a)
    adapter_b = _adapter(tenant_b)
    handle_a = adapter_a.start([{"role": "user", "content": "A 的请求"}], run_id="run-a")
    handle_b = adapter_b.start([{"role": "user", "content": "B 的请求"}], run_id="run-b")
    result_a, result_b = await asyncio.gather(handle_a.wait(), handle_b.wait())
    assert result_a.final_text == "租户A结果"
    assert result_b.final_text == "租户B结果"
    # Usage, events and conversations never cross runs.
    assert result_a.usage is not None and result_a.usage["prompt_tokens"] == 8
    assert result_b.usage is not None and result_b.usage["prompt_tokens"] == 30
    assert handle_a.model_calls == 1 and handle_b.model_calls == 1
    for call in tenant_a.calls:
        assert any("A 的请求" in str(m.get("content")) for m in call["messages"])
    for call in tenant_b.calls:
        assert all("A 的请求" not in str(m.get("content")) for m in call["messages"])


async def test_invalid_input_message_fails_fast() -> None:
    model = ScriptedModel([scripted_stream(content="x")])
    result = await _adapter(model).run([{"role": "tool", "content": "missing id"}], run_id="bad-input")
    assert result.status == "failed"
    assert result.error is not None and "tool_call_id" in result.error
    assert model.calls == []


async def test_effective_tools_match_the_host_allowlist() -> None:
    executor = RecordingExecutor()
    model = ScriptedModel([scripted_stream(content="ok")])
    adapter = _adapter(model, executor)
    assert adapter.effective_tool_names == ["get_document_metadata", "lookup_order"]
    await adapter.run([{"role": "user", "content": "hi"}], run_id="a16")
    # What the model actually saw on the wire — no filesystem, shell, task,
    # or network tools leak in from the harness defaults.
    assert sorted(model.bound_tool_names[0]) == ["get_document_metadata", "lookup_order"]
    assert all(sorted(names) == ["get_document_metadata", "lookup_order"] for names in model.bound_tool_names)


async def test_thread_files_extend_but_never_exceed_the_allowlist() -> None:
    executor = RecordingExecutor()
    model = ScriptedModel([scripted_stream(content="ok")])
    bridge = ToolBridge([LOOKUP], executor)
    adapter = DeepAgentsAdapter(managed_stream=model, tool_bridge=bridge, thread_files=True)
    assert adapter.effective_tool_names == [
        "edit_file",
        "glob",
        "grep",
        "lookup_order",
        "ls",
        "read_file",
        "write_file",
    ]
    await adapter.run([{"role": "user", "content": "hi"}], run_id="fs")
    bound = set(model.bound_tool_names[0])
    assert bound == set(adapter.effective_tool_names)
    assert "execute" not in bound  # shell stays unreachable
    assert "task" not in bound  # subagent delegation stays off


async def test_compaction_routes_through_the_managed_model_path() -> None:
    executor = RecordingExecutor(results={"lookup_order": {"n": 1}})
    turns = []
    for index in range(4):
        turns.append(
            scripted_stream(
                content=f"step {index}", tool_calls=[tool_call(f"c{index}", "lookup_order", {"order_id": str(index)})]
            )
        )
    turns.append(scripted_stream(content="完成"))
    model = ScriptedModel(turns)
    adapter = DeepAgentsAdapter(
        managed_stream=model,
        tool_bridge=ToolBridge([LOOKUP], executor),
        compaction=CompactionOptions(trigger_messages=3, keep_messages=2),
    )
    result = await adapter.run([{"role": "user", "content": "连续查询"}], run_id="a15")
    assert result.status == "succeeded"
    # The summarization request travelled the same managed callback: one of
    # the observed calls carries the summary instruction text.
    summary_calls = [
        call
        for call in model.calls
        if any("summar" in str(m.get("content")).lower() for m in call["messages"] if m.get("role") == "user")
    ]
    assert summary_calls, "expected the compaction call to route through the managed stream"
