"""Tests for the graph-free entry execution engine (M1-T2)."""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

import pytest
from hecate_runtime.accepted_decision import DecisionOwnership, DecisionValidationError
from hecate_runtime.action_ledger import (
    ActionClaimVerdict,
    ActionLedgerHook,
    ToolExecutionResolution,
    ToolExecutionState,
)
from hecate_runtime.errors import ExecutionStoppedError, MaxSuperstepsError
from hecate_runtime.eventstore import EventType, InMemoryEventStore
from hecate_runtime.ports import StubRuntimePort

from hecate.execution.controller_entry import (
    FEATURE_PENDING_HANDLER,
    GRAPH_MODE_RETIRED,
    ControllerEntryEngine,
)

TOOL_DEFINITION = {
    "type": "function",
    "function": {
        "name": "query_inventory",
        "description": "query stock",
        "parameters": {
            "type": "object",
            "required": ["sku"],
            "properties": {"sku": {"type": "string"}},
        },
    },
}


class SingleAnswerPort(StubRuntimePort):
    """Scripted model streaming one answer in two delta chunks."""

    def __init__(self, text: str = "hello world") -> None:
        super().__init__()
        self.text = text
        self.model_calls = 0
        self.messages: list[dict] = []

    async def llm_invoke_structured(self, messages: list[dict], config: dict):  # type: ignore[no-untyped-def]
        self.model_calls += 1
        self.messages = messages
        mid = max(len(self.text) // 2, 1)
        yield {"content": self.text[:mid], "tool_calls": None}
        yield {"content": self.text[mid:], "tool_calls": None}


class AlwaysToolPort(SingleAnswerPort):
    """Scripted model that requests the tool on every turn."""

    async def llm_invoke_structured(self, messages: list[dict], config: dict):  # type: ignore[no-untyped-def]
        self.model_calls += 1
        self.messages = messages
        yield {
            "content": None,
            "tool_calls": [
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": "query_inventory", "arguments": json.dumps({"sku": "SKU"})},
                }
            ],
        }

    async def tool_execute(self, name: str, args: dict, context: dict | None = None) -> Any:
        return {"quantity": 1}


class ToolThenAnswerPort(SingleAnswerPort):
    """Scripted model: one tool call, then the final answer."""

    def __init__(self) -> None:
        super().__init__(text="stock is 3")
        self.tool_calls: list[tuple[str, dict]] = []

    async def llm_invoke_structured(self, messages: list[dict], config: dict):  # type: ignore[no-untyped-def]
        self.model_calls += 1
        self.messages = messages
        tool_messages = [m for m in messages if isinstance(m, dict) and m.get("role") == "tool"]
        if not tool_messages:
            yield {
                "content": None,
                "tool_calls": [
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {"name": "query_inventory", "arguments": json.dumps({"sku": "S1"})},
                    }
                ],
            }
            return
        yield {"content": "stock is 3", "tool_calls": None}

    async def tool_execute(self, name: str, args: dict, context: dict | None = None) -> Any:
        self.tool_calls.append((name, dict(args)))
        return {"quantity": 3}


async def _collect(stream: Any) -> list[dict[str, Any]]:
    return [chunk async for chunk in stream]


@pytest.mark.parametrize("stream", [False, True])
async def test_imported_tool_history_does_not_publish_artifacts_or_create_receipts(monkeypatch, stream):
    port = SingleAnswerPort()
    event_store = InMemoryEventStore()
    session_id = uuid.uuid4()

    async def prepend_model_instruction(*, messages, tools, **kwargs):
        return {"messages": [{"role": "system", "content": "provider instruction"}, *messages], "tools": tools}

    monkeypatch.setattr(port, "context_assemble", prepend_model_instruction)
    messages = [
        {
            "role": "assistant",
            "tool_calls": [
                {"id": "imported", "type": "function", "function": {"name": "query_inventory", "arguments": "{}"}}
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "imported",
            "content": json.dumps({"declared_artifacts": [{"kind": "artifact", "id": str(uuid.uuid4())}]}),
        },
    ]
    engine = ControllerEntryEngine(port, event_store=event_store)
    response = await engine.execute(messages=messages, model="m", session_id=session_id, stream=stream)
    state = (await _collect(response))[-1]["state"] if stream else response
    assert "declared_artifacts" not in state
    events = await event_store.get_events(session_id)
    assert any(event.event_type == EventType.CHANNEL_WRITE for event in events)
    assert not any(event.event_type in (EventType.TOOL_CALL, EventType.TOOL_RESULT) for event in events)


class TestAdmission:
    @pytest.mark.parametrize("mode", ["three_layer", "workflow"])
    async def test_graph_modes_refused_with_stable_reason(self, mode: str) -> None:
        engine = ControllerEntryEngine(SingleAnswerPort())
        with pytest.raises(ValueError, match=GRAPH_MODE_RETIRED):
            await engine.execute(agent_mode=mode, messages=[])

    async def test_unknown_mode_refused(self) -> None:
        engine = ControllerEntryEngine(SingleAnswerPort())
        with pytest.raises(ValueError, match="Unknown agent mode"):
            await engine.execute(agent_mode="nope", messages=[])

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"kb_ids": ["kb-1"]},
            {"citation_provenance": {"enabled": True}},
            {"grounding_scoring": {"enabled": True}},
            {"enable_suggestions": True},
            {"generate_opening": True},
        ],
    )
    async def test_graph_template_features_refused_with_stable_reason(self, kwargs: dict[str, Any]) -> None:
        engine = ControllerEntryEngine(SingleAnswerPort())
        with pytest.raises(ValueError, match=FEATURE_PENDING_HANDLER):
            await engine.execute(agent_mode="chat", messages=[], **kwargs)

    async def test_input_data_requires_workflow_mode(self) -> None:
        engine = ControllerEntryEngine(SingleAnswerPort())
        with pytest.raises(ValueError, match="input_data requires workflow mode"):
            await engine.execute(agent_mode="chat", messages=[], input_data={"x": 1})


class TestNonStreamingContract:
    async def test_result_dict_shape(self) -> None:
        engine = ControllerEntryEngine(SingleAnswerPort())
        result = await engine.execute(
            agent_mode="chat",
            messages=[{"role": "user", "content": "hi"}],
            model="test-model",
        )
        assert isinstance(result, dict)
        assert result["content"] == "hello world"
        assert result["model"] == "test-model"
        assert result["usage"] == {}
        assert result["finish_reason"] == "stop"
        assert isinstance(result["_engine_events"], list)
        assert result["_engine_events"], "drained engine events ride the result"
        assert any(event.get("type") == "controller/final_answer" for event in result["_engine_events"])

    async def test_system_prompt_and_history_reach_the_model(self) -> None:
        port = SingleAnswerPort()
        engine = ControllerEntryEngine(port)
        await engine.execute(
            agent_mode="chat",
            messages=[{"role": "user", "content": "hi"}],
            system_prompt="be brief",
        )
        assert port.messages[0] == {"role": "system", "content": "be brief"}
        assert port.messages[1] == {"role": "user", "content": "hi"}

    async def test_explicit_run_ref_is_accepted(self) -> None:
        engine = ControllerEntryEngine(SingleAnswerPort())
        result = await engine.execute(
            agent_mode="chat",
            messages=[{"role": "user", "content": "hi"}],
            run_ref={"issuer_domain": "hecate", "run_id": "run-1"},
        )
        assert result["content"] == "hello world"


class TestStreamingContract:
    async def test_message_deltas_and_terminal_values(self) -> None:
        engine = ControllerEntryEngine(SingleAnswerPort())
        stream = await engine.execute(
            agent_mode="chat",
            messages=[{"role": "user", "content": "hi"}],
            stream=True,
        )
        chunks = await _collect(stream)
        messages = [c for c in chunks if c.get("type") == "message"]
        values = [c for c in chunks if c.get("type") == "values"]
        assert "".join(m["content"] for m in messages) == "hello world"
        assert len(values) == 1
        assert values[0]["state"]["messages"][-1] == {"role": "assistant", "content": "hello world"}

    async def test_controller_events_pass_through(self) -> None:
        engine = ControllerEntryEngine(SingleAnswerPort())
        stream = await engine.execute(
            agent_mode="chat",
            messages=[{"role": "user", "content": "hi"}],
            stream=True,
        )
        chunks = await _collect(stream)
        assert any(c.get("type") == "controller/final_answer" for c in chunks)


class StubLedger(ActionLedgerHook):
    """Minimal fenced ledger double for accepted tool actions."""

    def __init__(self) -> None:
        self.states: dict[str, ToolExecutionResolution] = {}

    async def validate_accepted_dispatch(self, *, run_ref: Any, ownership: Any, execution_id: str) -> None:
        if ownership is None:
            raise DecisionValidationError("missing owner")

    async def resolve(self, *, session_id: str, execution_id: str) -> ToolExecutionResolution:
        return self.states.get(execution_id, ToolExecutionResolution(ToolExecutionState.NEVER_STARTED))

    async def record_claim(self, **kwargs: Any) -> ActionClaimVerdict:
        key = kwargs["execution_id"]
        existing = self.states.get(key)
        if existing is not None:
            return ActionClaimVerdict(claimed=False, resolution=existing)
        self.states[key] = ToolExecutionResolution(
            ToolExecutionState.CLAIMED, arguments_digest=kwargs["arguments_digest"], tool_name=kwargs["tool_name"]
        )
        return ActionClaimVerdict(claimed=True)

    async def record_outcome(self, **kwargs: Any) -> None:
        status = kwargs.get("status")
        self.states[kwargs["execution_id"]] = ToolExecutionResolution(
            ToolExecutionState.OUTCOME_UNKNOWN if status == "unknown" else ToolExecutionState(status)
        )


OWNERSHIP = DecisionOwnership(lease_key="entry-lease", fence_token=1, holder="entry-test")


class _FakeDriver:
    """Driver double yielding a scripted event stream."""

    def __init__(self, events: list[dict[str, Any]]) -> None:
        self._events = events

    def execute(self, **kwargs: Any):  # type: ignore[no-untyped-def]
        async def gen():
            for event in self._events:
                yield event

        return gen()


class TestStops:
    async def test_tool_turns_execute_under_ownership_and_ledger(self) -> None:
        port = ToolThenAnswerPort()
        engine = ControllerEntryEngine(port, action_hook=StubLedger())
        result = await engine.execute(
            agent_mode="chat",
            messages=[{"role": "user", "content": "hi"}],
            tools=[TOOL_DEFINITION],
            max_iterations=3,
            ownership=OWNERSHIP,
        )
        assert result["content"] == "stock is 3"
        assert result["finish_reason"] == "stop"
        assert port.tool_calls == [("query_inventory", {"sku": "S1"})]

    async def test_tool_turns_fail_closed_without_ownership(self) -> None:
        engine = ControllerEntryEngine(AlwaysToolPort(), action_hook=StubLedger())
        with pytest.raises(ExecutionStoppedError) as excinfo:
            await engine.execute(
                agent_mode="chat",
                messages=[{"role": "user", "content": "hi"}],
                tools=[TOOL_DEFINITION],
                max_iterations=3,
            )
        assert excinfo.value.reason_category == "invalid_action"

    async def test_turn_limit_maps_to_iteration_limit(self) -> None:
        engine = ControllerEntryEngine(AlwaysToolPort(), action_hook=StubLedger())
        with pytest.raises(MaxSuperstepsError):
            await engine.execute(
                agent_mode="chat",
                messages=[{"role": "user", "content": "hi"}],
                tools=[TOOL_DEFINITION],
                max_iterations=1,
                ownership=OWNERSHIP,
            )

    async def test_unexpected_stop_maps_to_execution_stopped(self) -> None:
        engine = ControllerEntryEngine(SingleAnswerPort())
        driver = _FakeDriver(
            [
                {
                    "type": "controller/stopped",
                    "reason": "boundary",
                    "outcome": {
                        "state": "stopped",
                        "reason": "boundary",
                        "final_text": None,
                        "turns": 1,
                        "decision_step_ids": [],
                        "final_decision_step_id": None,
                        "final_decision_digest": None,
                    },
                }
            ]
        )
        queue: asyncio.Queue = asyncio.Queue()
        with pytest.raises(ExecutionStoppedError) as excinfo:
            await engine._run_to_completion(driver, queue, uuid.uuid4(), model="m")  # noqa: SLF001 — unit test of the stop mapping
        assert excinfo.value.reason_category == "boundary"

    async def test_stream_without_terminal_outcome_fails(self) -> None:
        engine = ControllerEntryEngine(SingleAnswerPort())
        driver = _FakeDriver([])
        queue: asyncio.Queue = asyncio.Queue()
        with pytest.raises(ExecutionStoppedError, match="without a terminal outcome"):
            await _collect(engine._stream(driver, queue, uuid.uuid4()))  # noqa: SLF001 — unit test of the terminal contract
