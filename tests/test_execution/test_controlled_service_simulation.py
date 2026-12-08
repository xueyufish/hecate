"""S05 controlled-service-simulation baseline (M1-T5a) — real dispatch chain.

A non-idempotent controlled service performs its real write exactly once,
then the response is lost (the receipt never lands). The service is wired
into the REAL platform dispatch entry (TaskControlService → DurableWorker →
PlatformTaskDispatcher → EntryExecutionService → ToolCallExecutor → the
fenced SQL action ledger); recovery goes through the worker's real
stale-running re-dispatch. With independent counters (the business write
boundary and the attempt rows), the acceptance holds:

- downstream actual writes == 1 and dispatch attempts == 1,
- the task view and the ledger view BOTH converge to
  ``pending_reconciliation`` automatically (no manual state seeding),
- the action is explicitly labeled ``controlled_service_simulation``.

The tool is unregistered in the side-effect classifier, so it carries the
most conservative class (never auto-retry) — exactly the non-idempotent
controlled-service posture. Provider boundary is stubbed only
(``hecate_llm.service.llm_service``), tools run through the real gateway.
"""

from __future__ import annotations

import asyncio
import uuid
from contextlib import suppress
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

from hecate.execution.task_control import TaskControlService
from hecate.models.agent_version import AgentVersionModel
from hecate.models.run import RunModel
from hecate.models.tool import ToolModel
from tests.test_execution.conftest import HARNESS_OWNER as OWNER
from tests.test_execution.conftest import HARNESS_WS as WS

TOOL_NAME = "controlled_service_simulation_write"
SIMULATION_LABEL = "controlled_service_simulation"


class ScriptedLLM:
    """Provider-boundary double: controlled write first, final answer after."""

    def _saw_tool(self, messages: list[dict]) -> bool:
        return any(isinstance(m, dict) and m.get("role") == "tool" for m in messages)

    def _stream_delta(self, call_id: str = "c1"):
        return SimpleNamespace(
            index=0,
            id=call_id,
            type="function",
            function=SimpleNamespace(name=TOOL_NAME, arguments='{"order_ref": "S-1"}'),
        )

    async def chat(self, *, messages, model=None, tools=None, **_kwargs):
        if self._saw_tool(messages):
            return SimpleNamespace(
                content="final answer",
                model=model or "stub-model",
                tool_calls=None,
                finish_reason="stop",
                usage={"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
            )
        return SimpleNamespace(
            content="",
            model=model or "stub-model",
            tool_calls=[
                {"id": "c1", "type": "function", "function": {"name": TOOL_NAME, "arguments": '{"order_ref": "S-1"}'}}
            ],
            finish_reason="tool_calls",
            usage={"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
        )

    async def chat_stream(self, *, messages, model=None, tools=None, **_kwargs):
        if self._saw_tool(messages):
            for token in ("final", " answer"):
                yield {"content": token, "tool_calls": None}
            yield {"content": "", "finish_reason": "stop", "tool_calls": None}
        else:
            yield {"content": "", "tool_calls": [self._stream_delta()]}
            yield {"content": None, "tool_calls": None}


class ControlledServiceSimulation:
    """The downstream business write boundary — an independent counter."""

    def __init__(self) -> None:
        self.writes: list[dict] = []
        self.write_committed = asyncio.Event()
        self.response_available = asyncio.Event()

    async def execute(self, name: str, args: dict, context: Any = None) -> str:
        self.writes.append(dict(args or {}))
        self.write_committed.set()
        await self.response_available.wait()
        return f"written:{len(self.writes)}"

    @property
    def write_count(self) -> int:
        return len(self.writes)


@pytest.fixture
def llm_stub(monkeypatch: pytest.MonkeyPatch) -> ScriptedLLM:
    stub = ScriptedLLM()
    import hecate_llm.service as llm_module

    monkeypatch.setattr(llm_module, "llm_service", stub)
    return stub


@pytest.fixture
def service_simulation(monkeypatch: pytest.MonkeyPatch) -> ControlledServiceSimulation:
    """Swap the builtin executor behind the real ToolRegistry with the
    controlled service; the tool stays unregistered in the side-effect
    classifier (conservative recovery class)."""
    from hecate.tools.tool.builtin import BUILTIN_TOOL_DEFINITIONS
    from hecate.tools.tool.registry import ToolRegistry

    monkeypatch.setitem(
        BUILTIN_TOOL_DEFINITIONS,
        TOOL_NAME,
        {
            # The dispatch risk stays low so no approval binding is required;
            # the LEDGER side-effect class comes from the (unregistered)
            # name classifier and stays conservative — never auto-retry.
            "risk_level": "LOW",
            "approval_required": False,
            "parameters": {
                "type": "object",
                "properties": {"order_ref": {"type": "string"}},
                "required": ["order_ref"],
            },
            "returns": {"type": "string"},
        },
    )
    simulation = ControlledServiceSimulation()

    def _build(db, skill_ref_manifest=None, *, workspace_id=None):
        registry = ToolRegistry(db=db, builtin_executor=simulation, workspace_id=workspace_id)
        registry._builtin_names = {TOOL_NAME}
        return registry

    import hecate.core.composition.entry_assembly as entry_assembly

    monkeypatch.setattr(entry_assembly, "build_tool_registry", _build)
    return simulation


@pytest.fixture
async def simulation_agent(harness):
    """Give the harness agent a version declaring the controlled tool."""
    async with harness["session_factory"]() as db:
        db.add(
            ToolModel(
                name=TOOL_NAME,
                description="Controlled service simulation: one real write, receipt may drop",
                parameters={
                    "type": "object",
                    "properties": {"order_ref": {"type": "string"}},
                    "required": ["order_ref"],
                },
                source="builtin",
                workspace_id=WS,
            )
        )
        agent_id = harness["agent_id"]
        version = AgentVersionModel(
            agent_id=agent_id,
            version=2,
            config_snapshot={"model": "stub-model", "tools": [TOOL_NAME]},
            content_hash="e" * 64,
        )
        db.add(version)
        await db.commit()

    from hecate.models.agent_deployment import AgentDeploymentModel

    async with harness["session_factory"]() as db:
        deployment = (
            (await db.execute(select(AgentDeploymentModel).where(AgentDeploymentModel.agent_id == agent_id)))
            .scalars()
            .first()
        )
        deployment.agent_version_id = version.id
        await db.commit()

    from hecate.core.composition.entry_assembly import load_agent_tools

    async with harness["session_factory"]() as db:
        resolved = await load_agent_tools(db, [TOOL_NAME], workspace_id=WS)
    assert resolved, f"tool {TOOL_NAME!r} not resolvable for workspace {WS}"


def _platform_dispatcher(harness):
    from hecate.execution.task_dispatcher import PlatformTaskDispatcher

    return PlatformTaskDispatcher(harness["store"], harness["session_factory"])


async def _submit(harness, goal: str):
    import hecate.execution.task_control as task_control_module

    original_spawn = task_control_module._spawn_background
    task_control_module._spawn_background = lambda coro: coro.close()
    try:
        async with harness["session_factory"]() as db:
            return await TaskControlService(
                db,
                store=harness["store"],
                recorder=harness["store"],
                backend="postgres",
                ledger_source="core",
                session_factory=harness["session_factory"],
            ).submit(
                workspace_id=WS,
                user_id=OWNER,
                goal=goal,
                agent_id=harness["agent_id"],
                input={"messages": [{"role": "user", "content": "go"}]},
            )
    finally:
        task_control_module._spawn_background = original_spawn


async def _run_rows(harness, task_id: uuid.UUID) -> list[RunModel]:
    async with harness["session_factory"]() as db:
        return list(
            (await db.execute(select(RunModel).where(RunModel.task_id == task_id).order_by(RunModel.attempt_no)))
            .scalars()
            .all()
        )


async def _crash_after_write(harness, service_simulation, task_ref, monkeypatch):
    """Interrupt dispatch after the downstream write and before its response."""
    from hecate_durable.worker import DurableWorker

    import hecate.execution.task_control as task_control_module

    monkeypatch.setattr(task_control_module, "_spawn_background", lambda coro: coro.close())
    worker = DurableWorker(harness["store"], _platform_dispatcher(harness), leases=harness["store"].leases)
    dispatch = asyncio.create_task(worker.dispatch_once(task_ref))
    try:
        await asyncio.wait_for(service_simulation.write_committed.wait(), 30)
    finally:
        dispatch.cancel()
        with suppress(asyncio.CancelledError):
            await dispatch


@pytest.mark.asyncio
async def test_real_dispatch_receipt_loss_converges_automatically(
    harness, llm_stub, service_simulation, simulation_agent, monkeypatch
):
    result = await _submit(harness, f"{SIMULATION_LABEL}: write once, lose the receipt")
    task_ref = result.task_ref
    await _crash_after_write(harness, service_simulation, task_ref, monkeypatch)

    assert service_simulation.write_count == 1, service_simulation.writes
    # Let any replay return promptly so a regression fails the write-count
    # assertion instead of blocking on the synthetic service.
    service_simulation.response_available.set()

    # REAL re-delivery: stale-running recovery re-dispatches through the
    # worker; the conservative gate must stop the attempt by itself.
    harness["clock"].advance(300.0)
    from hecate_durable.worker import DurableWorker

    worker = DurableWorker(harness["store"], _platform_dispatcher(harness), leases=harness["store"].leases)
    await worker.reconcile()

    # Independent counters: the downstream write and the dispatch attempt
    # are each exactly one — the undecided non-idempotent action is never
    # redone and no fresh attempt is minted.
    assert service_simulation.write_count == 1, "recovery never re-executes the undecided write"
    runs = await _run_rows(harness, uuid.UUID(task_ref.id))
    assert len(runs) == 1, "conservative recovery must not mint a new attempt"

    # The durable task converged AUTOMATICALLY (the dispatcher wrote it).
    state = harness["store"].get_task_state(task_ref)
    assert state.lifecycle_state.value == "reconciliation_required", state.extra

    # The ledger view: the undecided action waits for reconciliation.
    run_ref = __import__("hecate_durable.contracts.references", fromlist=["run_ref"]).run_ref("hecate", str(runs[0].id))
    actions = harness["store"].list_run_actions(run_ref)
    assert actions, "the controlled write must be on the run's ledger"
    entry = actions[0]
    assert entry["pending_reconciliation"] is True
    intent_name = (entry.get("intent") or {}).get("action_name", "")
    assert intent_name == TOOL_NAME and TOOL_NAME.startswith(SIMULATION_LABEL)

    # The task view converges to the same facts — no manual seeding.
    async with harness["session_factory"]() as db:
        view_service = TaskControlService(
            db,
            store=harness["store"],
            recorder=harness["store"],
            backend="postgres",
            ledger_source="core",
            session_factory=harness["session_factory"],
        )
        view = await view_service.pending_reconciliation(WS)
    task_entries = [t for t in view["tasks"] if t["task_ref"]["id"] == task_ref.id]
    assert task_entries, "the simulated task must appear in the reconciliation view"
    action_entries = [
        a for a in view["actions"] if a.get("intent", {}).get("action_name", "").startswith(SIMULATION_LABEL)
    ]
    assert action_entries, "the simulated action must appear in the reconciliation view"
    assert all(a["pending_reconciliation"] is True for a in action_entries)

    # The service stays at exactly one real write after full recovery.
    assert service_simulation.write_count == 1
