"""Interactive entry migration to the Deep Agents harness (M2-T1c-2).

The ``EntryExecutionService`` keeps its correlation and terminal-projection
contract unchanged while the execution engine swaps: a gate-on workspace
with a tool surface runs the autonomous conversation on the real Deep
Agents backend (the old controller provably stays out), streaming keeps the
message/values chunk contract, and a plain conversation without tools keeps
the controller engine. The model and tool capabilities are scripted at the
shared ``RuntimePort`` seam.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from hecate_runtime.ports import StubRuntimePort

from hecate.execution.controller_entry import ControllerEntryEngine
from hecate.execution.entry_service import CorrelationInput, EntryExecutionService
from hecate.models.feature_flag import FeatureFlagModel

WS = uuid.UUID("00000000-0000-0000-0000-00000000aa10")

HARNESS_FLAG_KEY = "deepagents_harness_enabled"

TOOL_DEFINITION = {
    "type": "function",
    "function": {
        "name": "lookup_order",
        "description": "look up an order",
        "parameters": {
            "type": "object",
            "required": ["order_id"],
            "properties": {"order_id": {"type": "string"}},
        },
    },
}


class ScriptedEntryPort(StubRuntimePort):
    """One tool proposal turn, then the final answer after the tool result."""

    def __init__(self) -> None:
        super().__init__()
        self.model_calls = 0
        self.tool_calls: list[tuple[str, dict]] = []
        self.streamed_chunks: list[str] = []

    async def llm_invoke_structured(self, messages: list[dict], config: dict):
        self.model_calls += 1
        tool_messages = [m for m in messages if isinstance(m, dict) and m.get("role") == "tool"]
        if not tool_messages:
            self.streamed_chunks.append("正在查询")
            yield {"content": "正在查询", "tool_calls": None}
            yield {
                "content": None,
                "tool_calls": [
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {
                            "name": "lookup_order",
                            "arguments": json.dumps({"order_id": "A-1"}),
                        },
                    }
                ],
            }
            return
        yield {"content": "订单 A-1 已发货。", "tool_calls": None}

    async def tool_execute(self, name, args, context=None):
        self.tool_calls.append((name, dict(args)))
        return {"status": "shipped"}


@pytest.fixture
def scripted_port() -> ScriptedEntryPort:
    return ScriptedEntryPort()


@pytest.fixture
async def gate_workspace(db_session):
    from hecate.models.workspace import WorkspaceModel

    await db_session.run_sync(
        lambda session: session.add(WorkspaceModel(id=WS, org_id=WS, name="ws", slug=f"ws-{WS.hex}"))
    )
    db_session.add(
        FeatureFlagModel(
            key=HARNESS_FLAG_KEY,
            status="active",
            enabled=True,
            targeting_rules={},
            description="test harness entry gate",
        )
    )
    await db_session.flush()
    return WS


def _forbid_agent_controller(monkeypatch: Any) -> None:
    from hecate_runtime.agent_controller import AgentController

    def _refuse(self, *args: Any, **kwargs: Any) -> None:
        raise AssertionError("AgentController was constructed on a migrated harness entry")

    monkeypatch.setattr(AgentController, "__init__", _refuse, raising=False)


def _flag(enabled: bool) -> FeatureFlagModel:
    return FeatureFlagModel(
        key=HARNESS_FLAG_KEY,
        status="active",
        enabled=enabled,
        targeting_rules={},
        description="test harness entry gate",
    )


async def test_tool_chat_executes_on_the_harness(db_session, gate_workspace, scripted_port, monkeypatch) -> None:
    """Gate on: the tool-driven conversation runs on Deep Agents, never the controller."""
    _forbid_agent_controller(monkeypatch)
    entry = EntryExecutionService(port=scripted_port, entry_name="test-chat", db=db_session)
    outcome = await entry.execute(
        correlation=CorrelationInput(workspace_id=gate_workspace),
        agent_mode="chat",
        messages=[{"role": "user", "content": "订单 A-1 到哪了？"}],
        model="test-model",
        tools=[TOOL_DEFINITION],
        stream=False,
        max_iterations=4,
    )
    assert scripted_port.tool_calls == [("lookup_order", {"order_id": "A-1"})]
    result = outcome.result
    assert result["content"] == "订单 A-1 已发货。"
    assert result["finish_reason"] == "stop"
    assert scripted_port.model_calls == 2


async def test_streamed_tool_chat_keeps_chunk_contract(db_session, gate_workspace, scripted_port, monkeypatch) -> None:
    """C02: message deltas stream in order and the terminal values view closes the run."""
    _forbid_agent_controller(monkeypatch)
    entry = EntryExecutionService(port=scripted_port, entry_name="test-chat", db=db_session)
    outcome = await entry.execute(
        correlation=CorrelationInput(workspace_id=gate_workspace),
        agent_mode="chat",
        messages=[{"role": "user", "content": "订单 A-1 到哪了？"}],
        model="test-model",
        tools=[TOOL_DEFINITION],
        stream=True,
        max_iterations=4,
    )
    chunks = [chunk async for chunk in outcome.result]
    message_chunks = [chunk for chunk in chunks if chunk.get("type") == "message"]
    values_chunks = [chunk for chunk in chunks if chunk.get("type") == "values"]
    assert message_chunks, chunks
    assert message_chunks[0]["content"] == "正在查询"
    assert values_chunks and values_chunks[0]["state"]["messages"]
    assert scripted_port.tool_calls == [("lookup_order", {"order_id": "A-1"})]


async def test_plain_chat_without_tools_keeps_controller(db_session, gate_workspace, monkeypatch) -> None:
    """C15: model passthrough never enters the harness — the controller engine stays."""
    from hecate.execution.controller_entry import ControllerEntryEngine

    calls: list[str] = []
    real_execute = ControllerEntryEngine.execute

    class RecordingEngine(ControllerEntryEngine):
        async def execute(self, **kwargs: Any) -> Any:
            calls.append("controller")
            return {"content": "plain answer", "finish_reason": "stop"}

    monkeypatch.setattr("hecate.execution.controller_entry.ControllerEntryEngine", RecordingEngine, raising=False)
    entry = EntryExecutionService(port=StubRuntimePort(), entry_name="test-chat", db=db_session)
    outcome = await entry.execute(
        correlation=CorrelationInput(workspace_id=gate_workspace),
        agent_mode="chat",
        messages=[{"role": "user", "content": "hello"}],
        model="test-model",
        tools=None,
        stream=False,
    )
    assert calls == ["controller"]
    assert outcome.result["content"] == "plain answer"
    assert real_execute is not None


async def test_gate_off_keeps_controller_for_tool_chat(db_session, monkeypatch) -> None:
    """Gate off: even tool-driven chat stays on the controller engine."""
    from hecate.models.workspace import WorkspaceModel

    ws = uuid.UUID("00000000-0000-0000-0000-00000000aa20")
    db_session.add(WorkspaceModel(id=ws, org_id=ws, name="ws-off", slug=f"ws-{ws.hex}"))
    db_session.add(_flag(enabled=False))
    await db_session.flush()

    calls: list[str] = []

    class RecordingEngine(ControllerEntryEngine):
        async def execute(self, **kwargs: Any) -> Any:
            calls.append("controller")
            return {"content": "controller answer", "finish_reason": "stop"}

    from hecate.execution import controller_entry as controller_module

    monkeypatch.setattr(controller_module, "ControllerEntryEngine", RecordingEngine, raising=False)
    entry = EntryExecutionService(port=StubRuntimePort(), entry_name="test-chat", db=db_session)
    outcome = await entry.execute(
        correlation=CorrelationInput(workspace_id=ws),
        agent_mode="chat",
        messages=[{"role": "user", "content": "订单 A-1 到哪了？"}],
        model="test-model",
        tools=[TOOL_DEFINITION],
        stream=False,
    )
    assert calls == ["controller"]
    assert outcome.result["content"] == "controller answer"


async def test_overlapping_streams_keep_session_identity_and_history(
    db_session, gate_workspace, scripted_port, monkeypatch
) -> None:
    """Streams opened on one service keep their own input and session writes."""
    _forbid_agent_controller(monkeypatch)
    saved: list[tuple[uuid.UUID, list[dict[str, Any]]]] = []

    async def save_chat_state(self, session_uuid, tee, final_text, **kwargs):
        saved.append((session_uuid, self._conversation_from(tee, final_text)))

    monkeypatch.setattr(ControllerEntryEngine, "_persist_chat_state", save_chat_state)
    entry = EntryExecutionService(port=scripted_port, entry_name="test-chat", db=db_session)
    first, second = uuid.uuid4(), uuid.uuid4()

    async def open_stream(session_id, message):
        return await entry.execute(
            correlation=CorrelationInput(workspace_id=gate_workspace, session_id=session_id),
            messages=[{"role": "user", "content": message}],
            tools=[TOOL_DEFINITION],
            stream=True,
        )

    first_stream = await open_stream(first, "first question")
    second_stream = await open_stream(second, "second question")
    for stream in (first_stream, second_stream):
        assert [chunk async for chunk in stream.result]

    assert [session_id for session_id, _ in saved] == [first, second]
    for (_, conversation), message in zip(saved, ("first question", "second question"), strict=True):
        assert conversation[0] == {"role": "user", "content": message}
        assert sum(m.get("content") == "订单 A-1 已发货。" for m in conversation) == 1
