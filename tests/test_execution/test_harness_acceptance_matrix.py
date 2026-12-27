"""Additional M2-T1c acceptance scenarios (review rework P1 items).

Worker-death takeover of a RUNNING harness record, deadline-frozen
resume, readonly timer-wait park and wake, the real approval decision
surface (approve dispatches once / reject fails with zero dispatch), and
the end-cloud handoff shape: disconnect, server-side supplement,
controlled write exactly once, result inbox delivery. Reuses the
deterministic harness environment from ``test_harness_platform_migration``.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from hecate_durable.storage.lease import task_dispatch_lease_key
from hecate_runtime.tool_access import RuleAction, ToolRule
from sqlalchemy import select

from hecate.contracts.execution.durable import ControlCommandKind, TaskLifecycleState
from hecate.execution.approval_decision import ApprovalDecisionService
from hecate.execution.task_control import TASK_USER_INPUT_SCHEMA_REF, TaskControlService, task_ref_of
from hecate.models.run import RunModel
from tests.test_execution.test_harness_platform_migration import (  # noqa: F401
    ORG,
    OWNER,
    TOOL_DEFINITION,
    WS,
    ScriptedLoopPort,
    _drive_once,
    _service_for,
    _submit,
    _wait_terminal,
    harness_env,
)

WRITE_DEFINITION = {
    "type": "function",
    "function": {
        "name": "ship_order",
        "description": "ship an order (business write)",
        "parameters": {
            "type": "object",
            "required": ["order_id"],
            "properties": {"order_id": {"type": "string"}, "destination": {"type": "string"}},
        },
    },
}


class MultiToolPort(ScriptedLoopPort):
    """Scripted model turns across multiple tools, indexed by call order."""

    def __init__(self, *, turns: list[list[dict[str, Any]]], tool_results: dict[str, Any] | None = None) -> None:
        super().__init__(final_text="")
        self._turns = turns
        self._tool_results = tool_results or {}
        self.calls = 0
        self.model_configs: list[dict[str, Any]] = []

    async def llm_invoke_structured(self, messages: list[dict], config: dict):
        self.model_calls += 1
        self.model_configs.append(dict(config))
        self.messages_seen.append([dict(message) for message in messages])
        index = min(self.calls, len(self._turns) - 1)
        self.calls += 1
        for chunk in self._turns[index]:
            yield chunk

    async def tool_execute(self, name, args, context=None):
        self.tool_calls.append((name, dict(args)))
        return dict(self._tool_results.get(name) or {"ok": True})


class TaskKeyedPort(MultiToolPort):
    """Per-task scripts keyed by each task's own first user message.

    Two interleaved same-user tasks consume their OWN scripted turns —
    one task's lifecycle can never consume another's script, so any
    cross-task bleed shows up as a wrong per-task call count.
    """

    def __init__(
        self, *, scripts: dict[str, list[list[dict[str, Any]]]], tool_results: dict[str, Any] | None = None
    ) -> None:
        super().__init__(turns=[], tool_results=tool_results)
        self._scripts = scripts
        self.task_calls: dict[str, int] = {}

    async def llm_invoke_structured(self, messages: list[dict], config: dict):
        self.model_calls += 1
        self.messages_seen.append([dict(message) for message in messages])
        key = next(
            str(message.get("content"))
            for message in messages
            if message.get("role") == "user" and str(message.get("content", "")).startswith("task-")
        )
        index = self.task_calls.get(key, 0)
        self.task_calls[key] = index + 1
        turns = self._scripts[key]
        for chunk in turns[min(index, len(turns) - 1)]:
            yield chunk


def _turn(
    text: str | None = None, tool_call: dict[str, Any] | None = None, *, usage: dict[str, int] | None = None
) -> list[dict[str, Any]]:
    chunks: list[dict[str, Any]] = []
    if text is not None:
        chunks.append({"content": text, "tool_calls": None})
    if tool_call is not None:
        chunks.append({"content": None, "tool_calls": [tool_call]})
    terminal = {"content": None, "tool_calls": None, "finish_reason": "stop" if text else "tool_calls"}
    if usage is not None:
        terminal["usage"] = usage
    chunks.append(terminal)
    return chunks


def _call(call_id: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
    }


def _patch_multi_tools(env, port: MultiToolPort, *, definitions: list[dict[str, Any]], ask_tools: list[str]) -> None:
    """Patch the composition seams for the multi-tool scripts."""
    from tests.test_execution.test_harness_platform_migration import _ScriptedAssembly

    assembly = _ScriptedAssembly(port)

    def _patch() -> None:
        assembly.patch()
        import hecate.core.composition.entry_assembly as entry_assembly
        import hecate.core.composition.guardrail_platform as guardrail_platform

        async def _load_tools(db, tool_names, *, workspace_id=None):
            return list(definitions)

        entry_assembly.load_agent_tools = _load_tools

        async def _guardrails(*args: Any, **kwargs: Any) -> Any:
            return SimpleNamespace(
                rules=[ToolRule(action=RuleAction.ASK, pattern=name) for name in ask_tools],
                access_policy=None,
                approval_callback=None,
                middleware_chains=None,
                denial_tracker=None,
            )

        guardrail_platform.assemble_guardrails = _guardrails

    _patch()
    env["cleanups"].append(assembly.unpatch)


def _write_and_query_port() -> MultiToolPort:
    return MultiToolPort(
        turns=[
            _turn(tool_call=_call("c1", "query_inventory", {"sku": "S-1"})),
            _turn(tool_call=_call("c2", "ship_order", {"order_id": "A-1"})),
            _turn(text=json.dumps({"answer": "shipped"})),
        ],
        tool_results={"query_inventory": {"quantity": 3}, "ship_order": {"shipment_id": "SHP-1"}},
    )


def _both_tools() -> list[dict[str, Any]]:
    return [TOOL_DEFINITION, WRITE_DEFINITION]


async def _wake_with_input(env, worker, task_uuid: uuid.UUID, wait: dict[str, Any], payload: dict[str, Any]) -> None:
    async with env["session_factory"]() as db:
        service = TaskControlService(
            db,
            store=env["suite"].store,
            recorder=env["suite"].recorder,
            backend="postgres",
            ledger_source="core",
            session_factory=env["session_factory"],
            dispatcher=None,
            worker=worker,
        )
        await service.issue_command(
            workspace_id=WS,
            task_id=task_uuid,
            kind=ControlCommandKind.PROVIDE_INPUT,
            issuer="test",
            payload=payload,
            payload_schema_ref=TASK_USER_INPUT_SCHEMA_REF,
            detail_ns={"wait_token": wait.get("wait_token")},
        )


async def test_worker_exit_mid_running_takes_over_and_completes(harness_env, monkeypatch):  # noqa: F811 — imported pytest fixture -> None:
    """A RUNNING record whose lease died is taken over by a fresh worker."""
    started = asyncio.Event()
    release = asyncio.Event()

    class BlockingPort(ScriptedLoopPort):
        async def llm_invoke_structured(self, messages: list[dict], config: dict):
            self.model_calls += 1
            if self.model_calls == 1 and not release.is_set():
                started.set()
                await release.wait()
            tool_messages = [m for m in messages if isinstance(m, dict) and m.get("role") == "tool"]
            if not tool_messages:
                yield {
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call-1",
                            "type": "function",
                            "function": {
                                "name": "query_inventory",
                                "arguments": json.dumps(self.tool_arguments),
                            },
                        }
                    ],
                }
                return
            yield {"content": json.dumps({"answer": "taken over"}), "tool_calls": None}

    port = BlockingPort(final_text="")
    worker_a = await _service_for(harness_env, port=port, monkeypatch=monkeypatch)
    task_uuid = await _submit(harness_env, worker_a)
    await asyncio.wait_for(started.wait(), timeout=15)
    t_ref = task_ref_of(task_uuid)
    record = await asyncio.to_thread(harness_env["store"].get_task_state, t_ref)
    assert record.lifecycle_state is TaskLifecycleState.RUNNING

    from hecate_durable.storage.harness_checkpoints import attach_harness_run_record_store

    records = attach_harness_run_record_store(harness_env["store"])
    task_input = await asyncio.to_thread(harness_env["store"].get_task_input, t_ref)
    platform_run_id = (task_input or {}).get("platform_run_id")
    durable = records.load_by_idempotency_key_sync(
        f"harness:{WS}:{t_ref.issuer_domain}:{t_ref.id}:{platform_run_id}", str(WS)
    )
    assert durable is not None and durable["state"] == "running"
    assert isinstance(durable["detail"].get("harness_worker_fence"), int)

    # Worker A dies: the in-memory run is gone and the lease is released.
    holder = worker_a._claim_holder()
    harness_env["store"].leases.release(task_dispatch_lease_key(t_ref.issuer_domain, t_ref.id), holder)
    release.set()
    # A fresh worker generation takes the run over: its lease re-acquire
    # bumps the fencing token strictly past the recorded creation fence.
    worker_b = await _service_for(harness_env, port=port, monkeypatch=monkeypatch)
    await worker_b.dispatch_once(t_ref)
    record = await _wait_terminal(harness_env, task_uuid)
    assert record.lifecycle_state is TaskLifecycleState.SUCCEEDED, record.extra
    result = (record.extra or {}).get("result") or {}
    assert result["content"] == json.dumps({"answer": "taken over"})
    # One governed dispatch across both generations: no duplicate write.
    assert port.tool_calls == [("query_inventory", {"sku": "MODEL-CHOSEN"})]


async def test_deadline_resume_keeps_frozen_binding(harness_env, monkeypatch):  # noqa: F811 — imported pytest fixture -> None:
    """A deadline-bearing resume assembles the identical frozen binding."""
    port = ScriptedLoopPort(
        final_text="done before the deadline",
        tool_result={
            "status": "input_required",
            "contract": {"fields": ["destination"], "prompt": "Where?"},
        },
        require_tool_result_fields=["Berlin"],
    )
    worker = await _service_for(harness_env, port=port, monkeypatch=monkeypatch)
    deadline = (datetime.now(UTC) + timedelta(minutes=30)).isoformat()
    task_uuid = await _submit(harness_env, worker, controller={"max_turns": 4, "deadline": deadline})
    record = await _wait_terminal(harness_env, task_uuid, waiting_ok=True)
    assert record.lifecycle_state is TaskLifecycleState.WAITING_INPUT
    wait = (record.extra or {}).get("wait") or {}
    async with harness_env["session_factory"]() as db:
        run = (await db.execute(select(RunModel).where(RunModel.workspace_id == WS))).scalar_one()
        binding = (run.execution_snapshot or {}).get("harness_binding") or {}
    assert binding.get("deadline") == deadline
    await _wake_with_input(harness_env, worker, task_uuid, wait, {"destination": "Berlin"})
    await _drive_once(harness_env, worker, task_uuid)
    record = await _wait_terminal(harness_env, task_uuid)
    assert record.lifecycle_state is TaskLifecycleState.SUCCEEDED, record.extra


@pytest.mark.parametrize(
    ("opt_in", "tool_name", "parks"),
    [(True, "web_search", True), (False, "web_search", False), (True, "ship_order", False)],
)
async def test_timer_wait_parks_only_for_opted_in_readonly_tools(
    harness_env,  # noqa: F811
    monkeypatch,
    opt_in,
    tool_name,
    parks,
) -> None:
    """Authorized readonly receipts park and wake; other envelopes remain data."""
    from hecate.execution.timer_wait_wake import TimerWaitWaker

    timer_envelope = {
        "status": "timer_wait_required",
        "wait": {"version": 1, "wake_in_seconds": 0.3, "reason": "poll later"},
    }
    arguments = {"q": "status"} if tool_name == "web_search" else {"order_id": "A-1"}
    port = MultiToolPort(
        turns=[_turn(tool_call=_call("poll", tool_name, arguments)), _turn(text="poll completed")],
        tool_results={tool_name: timer_envelope},
    )
    worker = await _service_for(harness_env, port=port, monkeypatch=monkeypatch)
    poll_definition = {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "poll status",
            "parameters": {"type": "object", "required": ["q"], "properties": {"q": {"type": "string"}}},
        },
    }
    _patch_multi_tools(harness_env, port, definitions=[poll_definition, WRITE_DEFINITION], ask_tools=[])
    controller: dict[str, Any] = {"max_turns": 4}
    if opt_in:
        controller["timer_wait"] = {"max_waits": 1}
    task_uuid = await _submit(harness_env, worker, controller=controller)
    record = await _wait_terminal(harness_env, task_uuid, waiting_ok=True)
    if parks:
        assert record.lifecycle_state is TaskLifecycleState.WAITING_INPUT, record.extra
        assert record.extra["timer_waits"] == 1
        contract = record.extra["wait"]["contract_ref"]
        expiration = datetime.fromisoformat(record.extra["wait"]["wait_expires_at"])
        assert contract["tool"] == tool_name
        assert port.model_calls == 1
        waker = TimerWaitWaker(
            harness_env["store"], harness_env["session_factory"], clock=lambda: expiration + timedelta(seconds=1)
        )
        assert await waker.wake_once() == 1
        await worker.dispatch_once(task_ref_of(task_uuid))
        record = await _wait_terminal(harness_env, task_uuid)

    assert record.lifecycle_state is TaskLifecycleState.SUCCEEDED, record.extra
    assert record.extra["result"]["content"] == "poll completed"
    assert port.tool_calls == [(tool_name, arguments)]


@pytest.mark.parametrize("failure", ["input_history", "checkpoint"])
async def test_missing_recovery_facts_stop_before_inference(
    harness_env,  # noqa: F811
    monkeypatch,
    failure,
) -> None:
    """A settled action's resume requires both its checkpoint and its supplement history."""
    from hecate_deepagents import DeepAgentsAdapter

    port = ScriptedLoopPort(
        final_text="must not run after the history failure",
        tool_result={
            "status": "input_required",
            "contract": {"fields": ["destination"], "prompt": "Where should it go?"},
        },
        require_tool_result_fields=["Berlin"],
    )
    worker = await _service_for(harness_env, port=port, monkeypatch=monkeypatch)
    task_uuid = await _submit(harness_env, worker)
    record = await _wait_terminal(harness_env, task_uuid, waiting_ok=True)
    assert record.lifecycle_state is TaskLifecycleState.WAITING_INPUT

    def unavailable(*args, **kwargs):
        raise RuntimeError("input revision history is temporarily unavailable")

    async def no_checkpoint(*args, **kwargs):
        return False

    if failure == "input_history":
        monkeypatch.setattr(harness_env["store"], "list_input_revisions", unavailable)
    else:
        monkeypatch.setattr(DeepAgentsAdapter, "checkpoint_exists", no_checkpoint)
    await _wake_with_input(harness_env, worker, task_uuid, record.extra["wait"], {"destination": "Berlin"})
    await _drive_once(harness_env, worker, task_uuid)

    record = await _wait_terminal(harness_env, task_uuid)
    assert record.lifecycle_state is TaskLifecycleState.RECONCILIATION_REQUIRED, record.extra
    assert record.extra["result"]["error_category"] == "harness_governed_stop"
    assert port.model_calls == 1
    assert len(port.tool_calls) == 1


async def test_past_deadline_stops_before_model_or_tools(harness_env, monkeypatch) -> None:  # noqa: F811
    """A fresh dispatch whose absolute deadline passed must never start inference."""
    port = ScriptedLoopPort(final_text="must not run")
    worker = await _service_for(harness_env, port=port, monkeypatch=monkeypatch)
    deadline = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    task_uuid = await _submit(harness_env, worker, controller={"max_turns": 4, "deadline": deadline})

    record = await _wait_terminal(harness_env, task_uuid)
    assert record.lifecycle_state is TaskLifecycleState.FAILED, record.extra
    assert record.extra["result"]["error_category"] == "controller_deadline"
    assert port.model_calls == 0
    assert port.tool_calls == []


async def test_write_success_lost_receipt_stays_reconciled(harness_env, monkeypatch):  # noqa: F811 — imported pytest fixture -> None:
    """C10: a write whose receipt was lost never re-dispatches automatically."""
    from hecate.contracts.execution.references import BackendRef, RefKind

    writes = {"count": 0}

    class LostReceiptPort(MultiToolPort):
        async def tool_execute(self, name, args, context=None):
            self.tool_calls.append((name, dict(args)))
            if name == "query_inventory":
                return {"quantity": 3}
            # The downstream write SUCCEEDED; the response was lost.
            writes["count"] += 1
            raise TimeoutError("receipt lost after dispatch")

    port = LostReceiptPort(
        turns=[
            _turn(tool_call=_call("c1", "query_inventory", {"sku": "S-1"})),
            _turn(tool_call=_call("c2", "ship_order", {"order_id": "A-1"})),
            _turn(text="must not be asked"),
        ],
        tool_results={"query_inventory": {"quantity": 3}},
    )
    worker = await _service_for(harness_env, port=port, monkeypatch=monkeypatch)
    _patch_multi_tools(harness_env, port, definitions=_both_tools(), ask_tools=[])
    task_uuid = await _submit(harness_env, worker)
    t_ref = task_ref_of(task_uuid)
    record = await _wait_terminal(harness_env, task_uuid)
    assert record.lifecycle_state is TaskLifecycleState.RECONCILIATION_REQUIRED, record.extra
    assert writes["count"] == 1, "the downstream write took effect exactly once"
    # The unknown outcome stays pending reconciliation in the ledger, and a
    # fresh worker generation leaves it there (zero automatic re-dispatch).
    async with harness_env["session_factory"]() as db:
        run = (await db.execute(select(RunModel).where(RunModel.workspace_id == WS))).scalar_one()
        run_backend_ref = BackendRef(RefKind.RUN, run.issuer_domain, str(run.id))
    for _round in range(2):
        actions = await asyncio.to_thread(harness_env["store"].list_run_actions, run_backend_ref)
        write_actions = [
            action for action in actions if (action.get("intent") or {}).get("action_name") == "ship_order"
        ]
        assert write_actions and all(action.get("pending_reconciliation") for action in write_actions), actions
        if _round == 0:
            await worker.dispatch_once(t_ref)
    assert writes["count"] == 1


@pytest.mark.parametrize("approved", [True, False, None])
async def test_durable_interactive_entry_governed_end_to_end(
    harness_env,  # noqa: F811
    monkeypatch,
    approved,
):
    """The shared entry binds a durable Run and enforces its approval rule."""
    from hecate_durable.storage.harness_checkpoints import attach_harness_run_record_store
    from hecate_runtime.tool_access import ApprovalDecision

    from hecate.contracts.execution.references import BackendRef, RefKind
    from hecate.execution.entry_service import CorrelationInput, EntryExecutionService
    from hecate.execution.harness_entry import HarnessEntryEngine

    port = _write_and_query_port()
    store = harness_env["store"]
    sessions = harness_env["session_factory"]
    original_execute = port.tool_execute

    async def execute_after_binding(name, args, context=None):
        async with sessions() as reader:
            run = (await reader.scalars(select(RunModel).where(RunModel.workspace_id == WS))).one()
            assert run.execution_snapshot["harness_binding"]["harness_type"] == "deepagents"
        return await original_execute(name, args, context)

    monkeypatch.setattr(port, "tool_execute", execute_after_binding)

    async def durable_boundary(self, kwargs):
        return {"store": store}

    monkeypatch.setattr(HarnessEntryEngine, "_resolve_durable_boundary", durable_boundary)
    decisions = []

    class Callback:
        async def request_approval(self, *, tool_name, arguments, risk_level, context):
            decisions.append((tool_name, arguments))
            assert context["workspace_id"] == str(WS)
            assert context["invocation_id"]
            assert not any(name == "ship_order" for name, _ in port.tool_calls)
            return ApprovalDecision(approved=approved)

    async with sessions() as db:
        entry = EntryExecutionService(
            port=port,
            entry_name="durable-chat",
            db=db,
            harness_enabled=True,
            registry_session_factory=sessions,
            tool_policy_rules=[ToolRule(action=RuleAction.ASK, pattern="ship_order")],
            approval_callback=Callback() if approved is not None else None,
        )
        if approved is None:
            # The real channel shape (no synchronous answerer): the durable
            # gate parks the pending action under the platform wait
            # contract instead of denying it.
            from hecate_runtime.errors import ApprovalWaitSignal

            with pytest.raises(ApprovalWaitSignal):
                await entry.execute(
                    correlation=CorrelationInput(workspace_id=WS, agent_id=harness_env["agent_id"], user_id=OWNER),
                    agent_mode="chat",
                    messages=[{"role": "user", "content": "ship order A-1"}],
                    model="test-model",
                    tools=_both_tools(),
                    stream=False,
                    max_iterations=6,
                    user_id=OWNER,
                )
        else:
            outcome = await entry.execute(
                correlation=CorrelationInput(workspace_id=WS, agent_id=harness_env["agent_id"], user_id=OWNER),
                agent_mode="chat",
                messages=[{"role": "user", "content": "ship order A-1"}],
                model="test-model",
                tools=_both_tools(),
                stream=False,
                max_iterations=6,
                user_id=OWNER,
            )
    if approved is not None:
        assert outcome.result["finish_reason"] == "stop"
    assert decisions == ([] if approved is None else [("ship_order", {"order_id": "A-1"})])
    assert [name for name, _ in port.tool_calls if name == "ship_order"] == (["ship_order"] if approved else [])

    if approved is None:
        # The parked task carries the platform wait contract; zero dispatch.
        record_row = (await asyncio.to_thread(store.list_tasks, {TaskLifecycleState.WAITING_APPROVAL}))[0]
        wait = (record_row.extra or {}).get("wait") or {}
        assert wait.get("consumed") is False and (wait.get("contract_ref") or {}).get("approval_ref")
        return

    run_id = outcome.correlation.run_ref.id
    records = attach_harness_run_record_store(store)
    durable = records.load_by_idempotency_key_sync(f"harness-entry:{WS}:{run_id}", str(WS))
    assert durable is not None and durable["state"] == "succeeded"
    task_ref = outcome.correlation.task_ref
    assert task_ref is not None
    task = await asyncio.to_thread(store.get_task_state, task_ref)
    assert task is not None and task.lifecycle_state is TaskLifecycleState.SUCCEEDED
    assert task.extra["result"]["content"] == outcome.result["content"]
    lease_key = task_dispatch_lease_key(task_ref.issuer_domain, task_ref.id)
    next_lease = await asyncio.to_thread(store.leases.acquire, lease_key, "test-next-owner", 60)
    assert next_lease is not None
    await asyncio.to_thread(store.leases.release, lease_key, next_lease.holder, fencing_token=next_lease.fencing_token)
    actions = await asyncio.to_thread(store.list_run_actions, BackendRef(RefKind.RUN, "hecate", run_id))
    writes = [action for action in actions if (action.get("intent") or {}).get("action_name") == "ship_order"]
    if approved:
        assert len(writes) == 1
        assert writes[0]["last_outcome"]["outcome"] == "succeeded"
    else:
        assert not writes


async def test_approval_approve_dispatches_once(harness_env, monkeypatch):  # noqa: F811 — imported pytest fixture -> None:
    """C07 approve: the real decision surface resumes exactly one dispatch."""
    port = _write_and_query_port()
    worker = await _service_for(harness_env, port=port, monkeypatch=monkeypatch)
    _patch_multi_tools(harness_env, port, definitions=_both_tools(), ask_tools=["ship_order"])
    # A second verified human: the initiating user cannot self-approve.
    from hecate.models.user import UserModel

    approver = uuid.uuid4()
    async with harness_env["session_factory"]() as db:
        db.add(UserModel(id=approver, email=f"approver-{approver.hex[:8]}@example.com", hashed_password="x"))
        await db.commit()
    task_uuid = await _submit(harness_env, worker)
    record = await _wait_terminal(harness_env, task_uuid, waiting_ok=True)
    assert record.lifecycle_state is TaskLifecycleState.WAITING_APPROVAL
    wait = (record.extra or {}).get("wait") or {}
    contract = wait.get("contract_ref") or {}
    assert contract.get("tool_name") == "ship_order"
    assert all(name != "ship_order" for name, _ in port.tool_calls), "审批前零派发"

    async with harness_env["session_factory"]() as db:
        service = TaskControlService(
            db,
            store=harness_env["suite"].store,
            recorder=harness_env["suite"].recorder,
            backend="postgres",
            ledger_source="core",
            session_factory=harness_env["session_factory"],
            dispatcher=None,
            worker=worker,
        )
        decisions = ApprovalDecisionService.of(service)
        await decisions.submit_decision(
            WS,
            task_uuid,
            operation_id=f"op-approve-{uuid.uuid4().hex[:8]}",
            approval_ref=contract.get("approval_ref"),
            decision="approve",
            reason="test approve",
            wait_token=wait.get("wait_token"),
            expected_revision=record.revision,
            decided_by=str(approver),
        )
    await _drive_once(harness_env, worker, task_uuid)
    record = await _wait_terminal(harness_env, task_uuid)
    assert record.lifecycle_state is TaskLifecycleState.SUCCEEDED, record.extra
    result = (record.extra or {}).get("result") or {}
    assert result["content"] == json.dumps({"answer": "shipped"})
    assert port.tool_calls == [
        ("query_inventory", {"sku": "S-1"}),
        ("ship_order", {"order_id": "A-1"}),
    ], "审批通过后原动作恰好派发一次"


async def test_approval_reject_fails_with_zero_dispatch(harness_env, monkeypatch):  # noqa: F811 — imported pytest fixture -> None:
    """C07 reject: the task fails with zero protected executions."""
    port = _write_and_query_port()
    worker = await _service_for(harness_env, port=port, monkeypatch=monkeypatch)
    _patch_multi_tools(harness_env, port, definitions=_both_tools(), ask_tools=["ship_order"])
    from hecate.models.user import UserModel

    approver = uuid.uuid4()
    async with harness_env["session_factory"]() as db:
        db.add(UserModel(id=approver, email=f"approver-{approver.hex[:8]}@example.com", hashed_password="x"))
        await db.commit()
    task_uuid = await _submit(harness_env, worker)
    record = await _wait_terminal(harness_env, task_uuid, waiting_ok=True)
    assert record.lifecycle_state is TaskLifecycleState.WAITING_APPROVAL
    wait = (record.extra or {}).get("wait") or {}
    contract = wait.get("contract_ref") or {}

    async with harness_env["session_factory"]() as db:
        service = TaskControlService(
            db,
            store=harness_env["suite"].store,
            recorder=harness_env["suite"].recorder,
            backend="postgres",
            ledger_source="core",
            session_factory=harness_env["session_factory"],
            dispatcher=None,
            worker=worker,
        )
        decisions = ApprovalDecisionService.of(service)
        await decisions.submit_decision(
            WS,
            task_uuid,
            operation_id=f"op-reject-{uuid.uuid4().hex[:8]}",
            approval_ref=contract.get("approval_ref"),
            decision="reject",
            reason="test reject",
            wait_token=wait.get("wait_token"),
            expected_revision=record.revision,
            decided_by=str(approver),
        )
    record = await _wait_terminal(harness_env, task_uuid)
    assert record.lifecycle_state is TaskLifecycleState.FAILED
    assert port.tool_calls == [("query_inventory", {"sku": "S-1"})], "拒绝零派发"


async def test_end_cloud_handoff_write_once_and_inbox_delivery(harness_env, monkeypatch):  # noqa: F811 — imported pytest fixture -> None:
    """Disconnected REST submission, one controlled write, and the original Run inbox."""
    from httpx import AsyncClient

    from hecate.models.workspace_member import WorkspaceMemberModel, WorkspaceRole
    from tests.scenarios.baseline.controller_host_trusted_field_platform import _inbox_notice, _serve_task_routes

    async with harness_env["session_factory"]() as db:
        db.add(WorkspaceMemberModel(user_id=OWNER, workspace_id=WS, role=WorkspaceRole.EDITOR))
        await db.commit()

    portal_closed = asyncio.Event()

    class OfflineHandoffPort(MultiToolPort):
        async def llm_invoke_structured(self, messages: list[dict], config: dict):
            if self.calls == 0:
                await asyncio.wait_for(portal_closed.wait(), timeout=10)
            async for chunk in super().llm_invoke_structured(messages, config):
                yield chunk

    port = OfflineHandoffPort(
        turns=[
            _turn(tool_call=_call("c1", "query_inventory", {"sku": "S-1"})),
            _turn(tool_call=_call("c2", "request_details", {"fields": ["destination"]})),
            _turn(
                tool_call=_call(
                    "c3",
                    "ship_order",
                    {"order_id": "A-1", "destination": "Berlin"},
                )
            ),
            _turn(text=json.dumps({"answer": "shipped to Berlin"})),
        ],
        tool_results={
            "query_inventory": {"quantity": 3},
            "request_details": {
                "status": "input_required",
                "contract": {"fields": ["destination"], "prompt": "Where to ship?"},
            },
            "ship_order": {"shipment_id": "SHP-1"},
        },
    )
    worker = await _service_for(harness_env, port=port, monkeypatch=monkeypatch)
    _patch_multi_tools(harness_env, port, definitions=_both_tools() + [_request_details()], ask_tools=[])
    environment = SimpleNamespace(**harness_env)
    async with _serve_task_routes(environment, worker, workspace_id=WS, owner_id=OWNER, organization_id=ORG) as (
        client,
        relay,
    ):
        response = await client.post(
            "/api/tasks",
            json={
                "goal": "ship the order after its destination is supplied",
                "agent_id": str(harness_env["agent_id"]),
                "input": {
                    "messages": [{"role": "user", "content": "Ship the order."}],
                    "controller_loop": True,
                    "controller": {"max_turns": 4},
                },
                "result_delivery": "rest_inbox",
            },
        )
        response.raise_for_status()
        task_uuid = uuid.UUID(response.json()["task_id"])
        run_id = response.json()["run_id"]
        base_url, headers = client.base_url, dict(client.headers)
        await client.aclose()
        portal_closed.set()

        parked = await _wait_terminal(harness_env, task_uuid, waiting_ok=True)
        assert parked.lifecycle_state is TaskLifecycleState.WAITING_INPUT, parked.extra
        assert [name for name, _ in port.tool_calls] == ["query_inventory", "request_details"]
        async with AsyncClient(base_url=base_url, headers=headers, timeout=10, trust_env=False) as reconnect:
            async with asyncio.timeout(15):
                notice, cursor = await _inbox_notice(reconnect, relay, task_uuid, run_id, "input_required")
            response = await reconnect.post(
                notice["views"]["commands"],
                json={
                    "kind": "provide_input",
                    "expected_revision": parked.revision,
                    "payload_schema_ref": TASK_USER_INPUT_SCHEMA_REF,
                    "payload": {"destination": "Berlin"},
                    "detail_ns": {"wait_token": parked.extra["wait"]["wait_token"]},
                },
            )
            response.raise_for_status()
            assert response.json()["state"] == "applied"
            await _drive_once(harness_env, worker, task_uuid)

            completed = await _wait_terminal(harness_env, task_uuid)
            assert completed.lifecycle_state is TaskLifecycleState.SUCCEEDED, completed.extra
            async with asyncio.timeout(15):
                done, _ = await _inbox_notice(reconnect, relay, task_uuid, run_id, "result_ready", cursor)
            response = await reconnect.get(done["views"]["run_detail"])
            response.raise_for_status()
            assert "shipped to Berlin" in response.text

    assert port.tool_calls == [
        ("query_inventory", {"sku": "S-1"}),
        ("request_details", {"fields": ["destination"]}),
        ("ship_order", {"order_id": "A-1", "destination": "Berlin"}),
    ]
    offered_to_model = [
        message for message in port.messages_seen[2] if message["role"] == "user" and "Berlin" in message["content"]
    ]
    assert len(offered_to_model) == 1
    async with harness_env["session_factory"]() as db:
        runs = (await db.execute(select(RunModel).where(RunModel.task_id == task_uuid))).scalars().all()
    assert [str(run.id) for run in runs] == [run_id]


def _request_details() -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": "request_details",
            "description": "request missing details from the user",
            "parameters": {
                "type": "object",
                "required": ["fields"],
                "properties": {"fields": {"type": "array", "items": {"type": "string"}}},
            },
        },
    }


@pytest.mark.parametrize("record_state", [None, "succeeded", "failed", "governed-stop"])
async def test_queued_entry_claim_reconciles_without_execution(harness_env, monkeypatch, record_state):  # noqa: F811
    """An entry-owned queued task is reconciled with or without a terminal record."""
    from hecate_durable.contracts.durable import IdempotencyKey
    from hecate_durable.storage.harness_checkpoints import attach_harness_run_record_store

    from hecate.contracts.execution.references import BackendRef, RefKind

    port = MultiToolPort(turns=[_turn(text="never executed")])
    worker = await _service_for(harness_env, port=port, monkeypatch=monkeypatch)
    store = harness_env["store"]
    task_uuid = uuid.uuid4()
    run_uuid = uuid.uuid4()
    task_ref = BackendRef(RefKind.TASK, "hecate", str(task_uuid))
    idempotency_key = f"harness-entry:{WS}:{run_uuid}"
    store.submit_task(
        key=IdempotencyKey(key=idempotency_key, subject=str(OWNER), workspace=str(WS), request_digest="0" * 32),
        task_ref=task_ref,
        run_ref=BackendRef(RefKind.RUN, "hecate", str(run_uuid)),
        input_payload={
            "messages": [],
            "workspace_id": str(WS),
            "agent_id": str(harness_env["agent_id"]),
            "goal": "interactive harness conversation",
            "harness_entry_owned": True,
            "harness_idempotency_key": idempotency_key,
        },
    )
    if record_state:
        records = attach_harness_run_record_store(store)
        records.save_sync(
            run_id=str(run_uuid),
            idempotency_key=idempotency_key,
            workspace_id=str(WS),
            state="failed" if record_state == "governed-stop" else record_state,
            binding_digest=None,
            config_digest=None,
            request_snapshot={"task_ref": {"issuer_domain": "hecate", "id": str(task_uuid)}},
            detail=(
                {"reason": "unestablished tool outcome", "stop_category": "governed_stop"}
                if record_state == "governed-stop"
                else {"final_text": "mirrored once"}
            ),
        )

    await _drive_once(harness_env, worker, task_uuid)

    record = await asyncio.to_thread(store.get_task_state, task_ref)
    assert record is not None
    result = record.extra["result"]
    if record_state == "succeeded":
        assert record.lifecycle_state is TaskLifecycleState.SUCCEEDED, record.extra
        assert result["content"] == "mirrored once"
    elif record_state == "failed":
        assert record.lifecycle_state is TaskLifecycleState.FAILED, record.extra
        assert result["error_category"] == "harness_execution_failed"
    elif record_state == "governed-stop":
        assert record.lifecycle_state is TaskLifecycleState.RECONCILIATION_REQUIRED, record.extra
        assert result["error_category"] == "harness_governed_stop"
    else:
        assert record.lifecycle_state is TaskLifecycleState.RECONCILIATION_REQUIRED, record.extra
        assert result["error_category"] == "harness_entry_unresolved"
    assert port.model_calls == 0, "entry-owned task must never be executed as a generic queued task"


async def test_entry_event_tail_resume_is_exactly_once(harness_env):  # noqa: F811
    """恢复轮按持久游标播种：历史与实时事件无重无漏，旧所有者停止写入."""
    from hecate_durable.storage.harness_checkpoints import attach_harness_run_record_store
    from hecate_durable.storage.lease import StaleFenceError, task_dispatch_lease_key

    from hecate.contracts.execution.events import EventKind
    from hecate.contracts.execution.references import BackendRef, RefKind
    from hecate.execution.harness_entry import HarnessEntryEngine

    store = harness_env["store"]
    records = attach_harness_run_record_store(store)
    task_uuid = uuid.uuid4()
    run_uuid = uuid.uuid4()
    lease_key = task_dispatch_lease_key("hecate", str(task_uuid))
    old_lease = store.leases.acquire(lease_key, "entry:old", 900)
    assert old_lease is not None
    tail = [
        {"type": "text_delta", "text": "a"},
        {"type": "text_delta", "text": "b"},
    ]
    records.save_sync(
        run_id=str(run_uuid),
        idempotency_key=f"harness-entry:{WS}:{run_uuid}",
        workspace_id=str(WS),
        state="running",
        binding_digest=None,
        config_digest=None,
        request_snapshot={"task_ref": {"issuer_domain": "hecate", "id": str(task_uuid)}},
        detail={"event_tail": {"events": tail, "cursor": 2}},
    )

    class SeededBackend:
        def __init__(self) -> None:
            self.log = [*tail, {"type": "text_delta", "text": "c"}]
            self.cursors: list[str | None] = []

        def get_run(self, run_ref):
            return SimpleNamespace(state=SimpleNamespace(value="succeeded"), detail_ns={"final_text": "done"})

        def read_events(self, run_ref, cursor=None):
            self.cursors.append(cursor)
            start = int(cursor or 0)
            page = [SimpleNamespace(kind=EventKind.EVENT, payload=event) for event in self.log[start : start + 2]]
            nxt = start + len(page)
            return SimpleNamespace(events=page, next_cursor=str(nxt), has_more=nxt < len(self.log))

    engine = HarnessEntryEngine(port=None)
    backend = SeededBackend()
    run_ref = BackendRef(RefKind.RUN, "hecate", str(run_uuid))
    items = [
        item
        async for item in engine._drain(  # noqa: SLF001 — direct drain contract
            backend, run_ref, stream=False, durable=store, lease=old_lease
        )
    ]
    kind, done = items[-1]
    assert kind == "done"
    assert done["final_text"] == "done"
    assert done["events"] == [*tail, {"type": "text_delta", "text": "c"}], "恢复聚合必须恰好一次"
    assert backend.cursors[0] == "2", "后端续读必须从持久尾边界开始"
    persisted = records.load_by_run_id_sync(str(run_uuid))
    assert persisted["detail"]["event_tail"]["cursor"] == 3

    # Takeover: the old generation's writes stop after a newer lease wins.
    store.leases.release(lease_key, old_lease.holder, fencing_token=old_lease.fencing_token)
    new_lease = store.leases.acquire(lease_key, "entry:new", 900)
    assert new_lease is not None and new_lease.fencing_token > old_lease.fencing_token
    with pytest.raises(StaleFenceError):
        records.save_event_tail(str(run_uuid), [{"type": "stale"}], next_cursor=9, lease=old_lease)
    records.save_event_tail(str(run_uuid), done["events"], next_cursor=3, lease=new_lease)
    records.save_event_tail(str(run_uuid), tail, next_cursor=2, lease=new_lease)
    persisted = records.load_by_run_id_sync(str(run_uuid))
    assert persisted["detail"]["event_tail"] == {"events": done["events"], "cursor": 3}


async def test_entry_takeover_read_events_serves_durable_empty_page(harness_env):  # noqa: F811
    """接管进程对未持有的运行读到锚定空页；未知运行仍显式失败."""
    from hecate_durable.storage.harness_checkpoints import attach_harness_run_record_store

    from hecate.contracts.execution.references import BackendRef, RefKind
    from hecate.core.composition.deepagents import create_deepagents_backend
    from hecate.execution.backend import ExecutionBackendError

    store = harness_env["store"]
    records = attach_harness_run_record_store(store)
    run_uuid = uuid.uuid4()
    records.save_sync(
        run_id=str(run_uuid),
        idempotency_key=f"harness-entry:{WS}:{run_uuid}",
        workspace_id=str(WS),
        state="running",
        binding_digest=None,
        config_digest=None,
        request_snapshot={},
        detail={},
    )
    backend = create_deepagents_backend(durable_mode=True, run_record_store=records, workspace_id=str(WS))

    # The backend mints refs under its own issuer domain (the entry drives
    # refs taken from receipts, never its own assembly inputs).
    run_ref = BackendRef(RefKind.RUN, "hecate-deepagents", str(run_uuid))
    page = backend.read_events(run_ref, "3")
    assert page.events == ()
    assert page.has_more is False
    assert page.next_cursor == "3"
    with pytest.raises(ExecutionBackendError):
        backend.read_events(BackendRef(RefKind.RUN, "hecate-deepagents", str(uuid.uuid4())), None)


async def _submit_goal(env, worker, goal_text: str) -> uuid.UUID:
    async with env["session_factory"]() as db:
        service = TaskControlService(
            db,
            store=env["suite"].store,
            recorder=env["suite"].recorder,
            backend="postgres",
            ledger_source="core",
            session_factory=env["session_factory"],
            dispatcher=None,
            worker=worker,
        )
        result = await service.submit(
            workspace_id=WS,
            user_id=OWNER,
            goal=goal_text,
            agent_id=env["agent_id"],
            input={
                "messages": [{"role": "user", "content": goal_text}],
                "controller_loop": True,
                "controller": {"max_turns": 4},
            },
        )
    return uuid.UUID(result.task_ref.id)


async def test_same_user_interleaved_tasks_stay_isolated(harness_env, monkeypatch):  # noqa: F811
    """C13 同用户交错：任务 A 停审批窗口内任务 B 完整生命周期，互不串扰.

    A parks on its ship_order approval; B submits, executes its own
    script and succeeds entirely inside A's wait window; A's approval
    then resumes A's own script only. Per-task call counts, run actions
    and results stay isolated.
    """
    from hecate.models.user import UserModel

    port = TaskKeyedPort(
        scripts={
            "task-a: ship A-1": [
                _turn(tool_call=_call("a1", "query_inventory", {"sku": "A"})),
                _turn(tool_call=_call("a2", "ship_order", {"order_id": "A-1"})),
                _turn(
                    text=json.dumps({"answer": "A shipped"}),
                    usage={"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
                ),
            ],
            "task-b: answer B": [
                _turn(tool_call=_call("b1", "query_inventory", {"sku": "B"})),
                _turn(
                    text=json.dumps({"answer": "B answered"}),
                    usage={"prompt_tokens": 9, "completion_tokens": 4, "total_tokens": 13},
                ),
            ],
        },
        tool_results={"query_inventory": {"quantity": 1}, "ship_order": {"shipment_id": "SHP-A"}},
    )
    worker = await _service_for(harness_env, port=port, monkeypatch=monkeypatch)
    _patch_multi_tools(harness_env, port, definitions=_both_tools(), ask_tools=["ship_order"])
    store = harness_env["store"]

    task_a = await _submit_goal(harness_env, worker, "task-a: ship A-1")
    parked = await _wait_terminal(harness_env, task_a, waiting_ok=True)
    assert parked.lifecycle_state is TaskLifecycleState.WAITING_APPROVAL, parked.extra

    task_b = await _submit_goal(harness_env, worker, "task-b: answer B")
    done_b = await _wait_terminal(harness_env, task_b)
    assert done_b.lifecycle_state is TaskLifecycleState.SUCCEEDED, done_b.extra
    assert done_b.extra["result"]["content"] == json.dumps({"answer": "B answered"})
    assert all(name != "ship_order" for name, _ in port.tool_calls), "A 的写必须在审批前零派发"

    wait = (parked.extra or {}).get("wait") or {}
    contract = wait.get("contract_ref") or {}
    assert contract.get("tool_name") == "ship_order"
    approver = uuid.uuid4()
    async with harness_env["session_factory"]() as db:
        db.add(UserModel(id=approver, email=f"approver-{approver.hex[:8]}@example.com", hashed_password="x"))
        await db.commit()
    async with harness_env["session_factory"]() as db:
        service = TaskControlService(
            db,
            store=harness_env["suite"].store,
            recorder=harness_env["suite"].recorder,
            backend="postgres",
            ledger_source="core",
            session_factory=harness_env["session_factory"],
            dispatcher=None,
            worker=worker,
        )
        decisions = ApprovalDecisionService.of(service)
        await decisions.submit_decision(
            WS,
            task_a,
            operation_id=f"op-approve-{uuid.uuid4().hex[:8]}",
            approval_ref=contract.get("approval_ref"),
            decision="approve",
            reason="interleave approve",
            wait_token=wait.get("wait_token"),
            expected_revision=parked.revision,
            decided_by=str(approver),
        )
    await _drive_once(harness_env, worker, task_a)
    done_a = await _wait_terminal(harness_env, task_a)
    assert done_a.lifecycle_state is TaskLifecycleState.SUCCEEDED, done_a.extra
    assert done_a.extra["result"]["content"] == json.dumps({"answer": "A shipped"})

    # Per-task scripts consumed exactly their own turns — no cross-bleed.
    assert port.task_calls == {"task-a: ship A-1": 3, "task-b: answer B": 2}
    assert port.tool_calls == [
        ("query_inventory", {"sku": "A"}),
        ("query_inventory", {"sku": "B"}),
        ("ship_order", {"order_id": "A-1"}),
    ]
    # Run-scoped actions stay bound to their own run.
    from hecate.contracts.execution.references import BackendRef, RefKind

    run_a = await asyncio.to_thread(store.run_for_task, BackendRef(RefKind.TASK, "hecate", str(task_a)))
    run_b = await asyncio.to_thread(store.run_for_task, BackendRef(RefKind.TASK, "hecate", str(task_b)))
    assert run_a is not None and run_b is not None and run_a.id != run_b.id
    writes_a = [
        action
        for action in await asyncio.to_thread(store.list_run_actions, run_a)
        if (action.get("intent") or {}).get("action_name") == "ship_order"
    ]
    writes_b = [
        action
        for action in await asyncio.to_thread(store.list_run_actions, run_b)
        if (action.get("intent") or {}).get("action_name") == "ship_order"
    ]
    assert len(writes_a) == 1 and writes_a[0]["last_outcome"]["outcome"] == "succeeded"
    assert not writes_b, "B 的运行不得出现 A 的写动作"

    # Cancel isolation: a third parked task cancels without touching the
    # settled tasks' facts, and each run's event log stays its own.
    port_c = TaskKeyedPort(
        scripts={
            "task-c: hold C": [
                _turn(tool_call=_call("c1", "query_inventory", {"sku": "C"})),
                _turn(tool_call=_call("c2", "ship_order", {"order_id": "C-1"})),
                _turn(text=json.dumps({"answer": "C shipped"})),
            ],
        },
        tool_results={"query_inventory": {"quantity": 1}, "ship_order": {"shipment_id": "SHP-C"}},
    )
    worker_c = await _service_for(harness_env, port=port_c, monkeypatch=monkeypatch)
    _patch_multi_tools(harness_env, port_c, definitions=_both_tools(), ask_tools=["ship_order"])
    task_c = await _submit_goal(harness_env, worker_c, "task-c: hold C")
    parked_c = await _wait_terminal(harness_env, task_c, waiting_ok=True)
    assert parked_c.lifecycle_state is TaskLifecycleState.WAITING_APPROVAL, parked_c.extra
    async with harness_env["session_factory"]() as db:
        cancel_service = TaskControlService(
            db,
            store=harness_env["suite"].store,
            recorder=harness_env["suite"].recorder,
            backend="postgres",
            ledger_source="core",
            session_factory=harness_env["session_factory"],
            dispatcher=None,
            worker=worker_c,
        )
        await cancel_service.issue_command(
            workspace_id=WS,
            task_id=task_c,
            kind=ControlCommandKind.CANCEL,
            issuer="test",
            payload={},
        )
    cancelled = await _wait_terminal(harness_env, task_c)
    assert cancelled.lifecycle_state is TaskLifecycleState.CANCELLED, cancelled.extra
    assert all(name != "ship_order" for name, _ in port_c.tool_calls), "取消后的入口零新增派发"
    events_a_after = await asyncio.to_thread(store.read_events, run_a, cursor=0, limit=500)
    events_b_after = await asyncio.to_thread(store.read_events, run_b, cursor=0, limit=500)
    assert events_a_after.events and events_b_after.events
    ids_a = {event.event_id for event in events_a_after.events}
    ids_b = {event.event_id for event in events_b_after.events}
    assert not (ids_a & ids_b), "事件按 Run 隔离：无跨 Run 共享事件"
    settled_a = await asyncio.to_thread(store.get_task_state, task_ref_of(task_a))
    settled_b = await asyncio.to_thread(store.get_task_state, task_ref_of(task_b))
    assert settled_a.lifecycle_state is TaskLifecycleState.SUCCEEDED
    assert settled_b.lifecycle_state is TaskLifecycleState.SUCCEEDED
    assert settled_a.extra["result"]["content"] == json.dumps({"answer": "A shipped"})
    assert settled_b.extra["result"]["content"] == json.dumps({"answer": "B answered"})
    assert settled_a.extra["result"]["usage"]["total_tokens"] == 7
    assert settled_b.extra["result"]["usage"]["total_tokens"] == 13


@pytest.mark.parametrize(
    "approved, revoked, mint_fails",
    [(True, False, False), (False, False, False), (True, True, False), (False, False, True)],
)
@pytest.mark.parametrize("freeze_options", [False, True], ids=["legacy-binding", "frozen-options"])
async def test_entry_platform_wake_takes_over_paused_run(
    harness_env,  # noqa: F811
    monkeypatch,
    approved,
    revoked,
    mint_fails,
    freeze_options,
):
    """A rebuilt worker resumes the original SDK run under the current policy.

    The platform guardrail callback has no synchronous answerer. An active
    lease excludes another claimant, and the parked task cannot be claimed
    before the decision.
    """
    from hecate_durable.storage.harness_checkpoints import attach_harness_run_record_store
    from hecate_durable.storage.lease import task_dispatch_lease_key
    from hecate_runtime.errors import ApprovalWaitSignal, ExecutionStoppedError

    from hecate.contracts.execution.events import EventKind
    from hecate.contracts.execution.references import BackendRef, RefKind
    from hecate.core.composition.deepagents import create_deepagents_backend
    from hecate.core.composition.guardrail_platform import assemble_guardrails
    from hecate.execution.entry_service import CorrelationInput, EntryExecutionService
    from hecate.execution.harness_entry import HarnessEntryEngine

    port = _write_and_query_port()
    options = {"temperature": 0.31, "max_tokens": 123, "timeout": 13, "num_retries": 2}
    for turn in port._turns:
        turn[-1]["usage"] = {"prompt_tokens": 7, "completion_tokens": 4, "total_tokens": 11}
    store = harness_env["store"]
    sessions = harness_env["session_factory"]
    live_lease_refusals = []

    original_execute = port.tool_execute

    async def execute_refusing_live_takeover(name, args, context=None):
        # Fault injection while the entry holds its live dispatch lease
        # (the first governed tool call runs mid-conversation): a worker's
        # takeover acquisition on the same lease key must be refused.
        async with sessions() as reader:
            run = (await reader.scalars(select(RunModel).where(RunModel.workspace_id == WS))).one()
        lease_key = task_dispatch_lease_key("hecate", str(run.task_id))
        stolen = await asyncio.to_thread(store.leases.acquire, lease_key, "worker-takeover", 60)
        live_lease_refusals.append(stolen is None)
        if stolen is not None:
            await asyncio.to_thread(store.leases.release, lease_key, stolen.holder, fencing_token=stolen.fencing_token)
        return await original_execute(name, args, context)

    monkeypatch.setattr(port, "tool_execute", execute_refusing_live_takeover)

    async def durable_boundary(self, kwargs):
        return {"store": store}

    monkeypatch.setattr(HarnessEntryEngine, "_resolve_durable_boundary", durable_boundary)

    if mint_fails:

        async def unavailable_authority(self, **kwargs):
            return None

        monkeypatch.setattr(HarnessEntryEngine, "_mint_entry_approval_wait", unavailable_authority)
    expected_stop = ExecutionStoppedError if mint_fails else ApprovalWaitSignal
    with pytest.raises(expected_stop) as stopped:
        async with sessions() as db:
            bundle = await assemble_guardrails(
                db,
                workspace_id=WS,
                agent_id=harness_env["agent_id"],
                guardrail_config=None,
                event_store=None,
                session_id=None,
                user_id=OWNER,
            )
            entry = EntryExecutionService(
                port=port,
                entry_name="durable-chat",
                db=db,
                harness_enabled=True,
                registry_session_factory=sessions,
                tool_policy_rules=[ToolRule(action=RuleAction.ASK, pattern="ship_order")],
                approval_callback=bundle.approval_callback,
            )
            await entry.execute(
                correlation=CorrelationInput(workspace_id=WS, agent_id=harness_env["agent_id"], user_id=OWNER),
                agent_mode="chat",
                messages=[{"role": "user", "content": "ship order A-1"}],
                model="test-model",
                model_options=options if freeze_options else None,
                tools=_both_tools(),
                stream=False,
                max_iterations=6,
                user_id=OWNER,
            )
    assert live_lease_refusals and all(live_lease_refusals), "活租约必须拒绝 Worker 接管"
    # Use a new Worker and backend instance; no process restart is simulated.
    async with sessions() as db:
        run_row = (await db.scalars(select(RunModel).where(RunModel.workspace_id == WS))).one()
    records = attach_harness_run_record_store(store)
    key = f"harness-entry:{WS}:{run_row.id}"
    paused_run = records.load_by_idempotency_key_sync(key, str(WS))
    assert paused_run is not None and paused_run["state"] == "paused"
    paused_cursor = paused_run["detail"]["event_tail"]["cursor"]
    assert paused_cursor > 0
    task_uuid = run_row.task_id
    t_ref = task_ref_of(task_uuid)
    task = await asyncio.to_thread(store.get_task_state, t_ref)
    if mint_fails:
        assert stopped.value.reason_category == "approval_wait_persistence_failed"
        assert task.lifecycle_state is TaskLifecycleState.FAILED, task.extra
        assert not task.extra.get("wait")
        assert all(name != "ship_order" for name, _ in port.tool_calls)
        next_lease = store.leases.acquire(task_dispatch_lease_key("hecate", str(task_uuid)), "test-next-owner", 60)
        assert next_lease is not None
        store.leases.release(next_lease.lease_key, next_lease.holder, fencing_token=next_lease.fencing_token)
        return
    assert task.lifecycle_state is TaskLifecycleState.WAITING_APPROVAL, task.extra
    wait = task.extra["wait"]
    assert wait["wake_kind"] == "resume" and wait["consumed"] is False
    contract = wait["contract_ref"]
    assert contract["tool_name"] == "ship_order"
    assert contract["approval_ref"] and contract["invocation_id"]
    assert all(name != "ship_order" for name, _ in port.tool_calls), "审批前零派发"

    # New options are immutable; a legacy binding also cannot be upgraded
    # in place by a new request carrying options.
    binding = run_row.execution_snapshot["harness_binding"]
    if freeze_options:
        assert binding["model_options"] == options
        assert task.extra["harness_model_usage"]["total_tokens"] == 22
    else:
        assert "model_options" not in binding
    with pytest.raises(ExecutionStoppedError) as drift:
        async with sessions() as db:
            engine = HarnessEntryEngine(port=port, db=db, registry_session_factory=sessions)
            await engine.execute(
                messages=[{"role": "user", "content": "ship order A-1"}],
                model="test-model",
                model_options={**options, "max_tokens": 321},
                tools=_both_tools(),
                max_iterations=6,
                user_id=OWNER,
                agent_id=harness_env["agent_id"],
                workspace_id=WS,
                platform_run_id=str(run_row.id),
                platform_task_id=str(task_uuid),
            )
    assert drift.value.reason_category == "harness_binding_drift"
    assert port.model_calls == 2
    assert store.get_task_state(t_ref).revision == task.revision

    # A worker cannot claim the parked task before the platform decides:
    # the dispatch attempt must refuse with zero effect.
    worker_probe = await _service_for(harness_env, port=port, monkeypatch=monkeypatch)
    _patch_multi_tools(harness_env, port, definitions=_both_tools(), ask_tools=["ship_order"])
    claimed = await worker_probe.dispatch_once(t_ref)
    assert claimed is False, "未消费的审批等待不可被 Worker 接管"
    assert all(name != "ship_order" for name, _ in port.tool_calls)
    parked_task = await asyncio.to_thread(store.get_task_state, t_ref)
    assert parked_task.lifecycle_state is TaskLifecycleState.WAITING_APPROVAL, parked_task.extra

    from hecate.models.tool_policy import ToolPolicyRuleModel
    from hecate.models.user import UserModel

    approver = uuid.uuid4()
    async with sessions() as db:
        db.add(UserModel(id=approver, email=f"approver-{approver.hex[:8]}@example.com", hashed_password="x"))
        db.add(
            ToolPolicyRuleModel(
                workspace_id=WS,
                agent_id=harness_env["agent_id"],
                tool_pattern="ship_order",
                action="deny" if revoked else "ask",
            )
        )
        await db.commit()
    worker = await _service_for(harness_env, port=port, monkeypatch=monkeypatch)
    _patch_multi_tools(harness_env, port, definitions=_both_tools(), ask_tools=["ship_order"])
    from hecate.core.composition import guardrail_platform

    guardrail_platform.assemble_guardrails = assemble_guardrails

    async with sessions() as db:
        service = TaskControlService(
            db,
            store=harness_env["suite"].store,
            recorder=harness_env["suite"].recorder,
            backend="postgres",
            ledger_source="core",
            session_factory=sessions,
            dispatcher=None,
            worker=worker,
        )
        decisions = ApprovalDecisionService.of(service)
        await decisions.submit_decision(
            WS,
            task_uuid,
            operation_id=f"op-takeover-{uuid.uuid4().hex[:8]}",
            approval_ref=contract["approval_ref"],
            decision="approve" if approved else "reject",
            reason="platform takeover",
            wait_token=wait["wait_token"],
            expected_revision=task.revision,
            decided_by=str(approver),
        )
    await _drive_once(harness_env, worker, task_uuid)
    final = await _wait_terminal(harness_env, task_uuid)

    if approved and not revoked:
        assert final.lifecycle_state is TaskLifecycleState.SUCCEEDED, final.extra
        assert final.extra["result"]["content"] == json.dumps({"answer": "shipped"})
        assert [name for name, _ in port.tool_calls].count("ship_order") == 1, "审批后原动作恰好派发一次"
        if freeze_options:
            assert final.extra["result"]["usage"]["total_tokens"] == 33
            assert final.extra["harness_model_usage"]["model_calls"] == 3
            assert [config.get("max_tokens") for config in port.model_configs] == [123, 123, 123]
            assert [{key: config.get(key) for key in options} for config in port.model_configs] == [options] * 3
    else:
        if not revoked:
            assert final.lifecycle_state is TaskLifecycleState.FAILED, final.extra
        assert all(name != "ship_order" for name, _ in port.tool_calls), "denied action reached the business port"

    durable_final = records.load_by_idempotency_key_sync(key, str(WS))
    assert durable_final is not None and durable_final["run_id"] == paused_run["run_id"]
    backend_b = create_deepagents_backend(durable_mode=True, run_record_store=records, workspace_id=str(WS))
    run_ref = BackendRef(RefKind.RUN, "hecate-deepagents", str(durable_final["run_id"]))
    page = backend_b.read_events(run_ref, str(paused_cursor))
    assert page.next_cursor is not None
    assert int(page.next_cursor) == durable_final["detail"]["event_tail"]["cursor"]
    assert all(event.kind is EventKind.EVENT for event in page.events)
    assert [event.source_sequence for event in page.events] == list(range(paused_cursor, int(page.next_cursor)))
    if approved and not revoked:
        assert any(event.payload.get("type") == "text_delta" for event in page.events)
    elif not approved:
        # A rejected pending action stops before the SDK emits another event.
        assert page.events == () and int(page.next_cursor) == paused_cursor


@pytest.mark.parametrize("revoked_grant", [False, True])
async def test_dispatch_entry_offload_read_recovers_by_original_run(harness_env, monkeypatch, revoked_grant):  # noqa: F811
    """C20 平台读取链：派发入口启用 offload_read，恢复轮按原 Run 授权读取.

    The dispatch entry's governed sink offloads the large query result at
    first dispatch; the ship_order approval parks the task; the resumed
    pass reads the offloaded reference through the platform's managed
    reader bound to the ORIGINAL run, and the usage lands on the task
    result. With the source grant revoked before the recovery, the same
    read is refused and the content never reaches the model.
    """
    from hecate_deepagents.offload import OffloadAccessDeniedError

    from hecate.core.composition import entry_assembly
    from hecate.core.composition import harness as harness_composition
    from hecate.core.storage.memory import InMemoryObjectStorage

    storage = InMemoryObjectStorage()
    registered_host_tools: dict[str, Any] = {}

    monkeypatch.setattr(harness_composition, "build_platform_offload_storage", lambda explicit=None: storage)

    large_payload = "发货记录" * 5000

    class OffloadReadPort(MultiToolPort):
        """Scripted model that reads the offloaded reference on the resume."""

        def __init__(self) -> None:
            super().__init__(
                turns=[],
                tool_results={"query_inventory": {"manifest": large_payload}},
            )
            self.read_results = []
            self.denied_reads = 0
            self.recovering = False
            self.recovery_compactions = 0

        async def llm_invoke_structured(self, messages: list[dict], config: dict):
            self.model_calls += 1
            self.messages_seen.append([dict(message) for message in messages])
            if not config.get("tools") and any(
                "summar" in str(message.get("content")).lower() for message in messages if message.get("role") == "user"
            ):
                if self.recovering:
                    self.recovery_compactions += 1
                for chunk in _turn(
                    text="The order history was reviewed.",
                    usage={"prompt_tokens": 11, "completion_tokens": 2, "total_tokens": 13},
                ):
                    yield chunk
                return
            index = self.calls
            self.calls += 1
            if index == 0:
                chunks = _turn(tool_call=_call("o1", "query_inventory", {"sku": "S-9"}))
            elif index == 1:
                chunks = _turn(tool_call=_call("o2", "ship_order", {"order_id": "OFF-1"}))
            elif index == 2:
                tool_messages = [m for m in messages if m.get("role") == "tool"]
                reference = None
                for message in tool_messages:
                    try:
                        candidate = json.loads(message["content"])
                    except (TypeError, ValueError):
                        continue
                    if isinstance(candidate, dict) and candidate.get("offloaded") is True:
                        reference = candidate
                assert reference is not None, "恢复轮必须能看到持久化的 Offload 引用"
                chunks = _turn(tool_call=_call("o3", "read_offloaded_result", {"reference": reference}))
            else:
                content = json.dumps({"answer": "recovered", "read": self.read_results[-1][:20]})
                chunks = _turn(text=content, usage={"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5})
            for chunk in chunks:
                yield chunk

        async def tool_execute(self, name, args, context=None):
            if name == "read_offloaded_result":
                self.tool_calls.append((name, dict(args)))
                try:
                    result = await registered_host_tools[name].execute(name, dict(args), context)
                except OffloadAccessDeniedError:
                    self.denied_reads += 1
                    raise
                self.read_results.append(result["content"])
                return result
            return await super().tool_execute(name, args, context)

    port = OffloadReadPort()
    sessions = harness_env["session_factory"]

    from hecate.models.agent_principal import AgentPrincipalModel
    from hecate.models.agent_version import AgentVersionModel
    from hecate.models.workspace_member import WorkspaceMemberModel, WorkspaceRole

    async with sessions() as db:
        principal = await db.get(AgentPrincipalModel, harness_env["agent_id"])
        principal.sponsor_bound_at = datetime.now(UTC)
        db.add(WorkspaceMemberModel(user_id=principal.owner_user_id, workspace_id=WS, role=WorkspaceRole.ADMIN))
        principal.extra_metadata = {
            "task_authorization": {
                "max_grantable_scope": ["orders"],
                "source_scopes": ["orders"],
                "egress_policy": {},
            }
        }
        version = (
            await db.scalars(select(AgentVersionModel).where(AgentVersionModel.agent_id == harness_env["agent_id"]))
        ).one()
        config_snapshot = dict(version.config_snapshot)
        config_snapshot["offload_read"] = True
        config_snapshot["compaction"] = {"trigger_messages": 7, "keep_messages": 4}
        version.config_snapshot = config_snapshot
        await db.commit()

    worker = await _service_for(harness_env, port=port, monkeypatch=monkeypatch)
    _patch_multi_tools(harness_env, port, definitions=_both_tools(), ask_tools=["ship_order"])

    def capture_host_tools(*args, host_tools=None, **kwargs):
        registered_host_tools.clear()
        registered_host_tools.update(host_tools or {})

    entry_assembly.build_tool_registry = capture_host_tools
    task_uuid = await _submit(harness_env, worker)
    parked = await _wait_terminal(harness_env, task_uuid, waiting_ok=True)
    assert parked.lifecycle_state is TaskLifecycleState.WAITING_APPROVAL, parked.extra
    assert all(name != "ship_order" for name, _ in port.tool_calls), "审批前零派发"
    assert port.read_results == [], "恢复前不得读取 Offload 引用"

    from hecate.models.user import UserModel

    approver = uuid.uuid4()
    async with sessions() as db:
        if revoked_grant:
            # Revoke the source grant BEFORE the recovery: the dispatch
            # entry's live scope resolver re-derives from the principal
            # policy on every read, so the recovered read is refused.
            principal = await db.get(AgentPrincipalModel, harness_env["agent_id"])
            base = dict(principal.extra_metadata or {})
            auth_block = dict(base.get("task_authorization") or {})
            auth_block["source_scopes"] = []
            auth_block["max_grantable_scope"] = []
            base["task_authorization"] = auth_block
            principal.extra_metadata = base
        db.add(UserModel(id=approver, email=f"approver-{approver.hex[:8]}@example.com", hashed_password="x"))
        await db.commit()
    port.recovering = True
    async with sessions() as db:
        service = TaskControlService(
            db,
            store=harness_env["suite"].store,
            recorder=harness_env["suite"].recorder,
            backend="postgres",
            ledger_source="core",
            session_factory=sessions,
            dispatcher=None,
            worker=worker,
        )
        decisions = ApprovalDecisionService.of(service)
        wait = (parked.extra or {}).get("wait") or {}
        await decisions.submit_decision(
            WS,
            task_uuid,
            operation_id=f"op-offload-{uuid.uuid4().hex[:8]}",
            approval_ref=(wait.get("contract_ref") or {}).get("approval_ref"),
            decision="approve",
            reason="offload recovery",
            wait_token=wait.get("wait_token"),
            expected_revision=parked.revision,
            decided_by=str(approver),
        )
    await _drive_once(harness_env, worker, task_uuid)
    final = await _wait_terminal(harness_env, task_uuid)
    assert [name for name, _ in port.tool_calls].count("ship_order") == 1, "恢复后原动作恰好派发一次"
    if revoked_grant:
        # The recovered read hit the live grant check and was refused: the
        # governed pass stops for reconciliation instead of continuing
        # inference over a revoked source; the content never reached the
        # model.
        assert port.denied_reads == 1
        assert port.read_results == [], "撤权后恢复轮的读取必须被拒"
        assert any(name == "read_offloaded_result" for name, _ in port.tool_calls)
        assert final.lifecycle_state in {
            TaskLifecycleState.RECONCILIATION_REQUIRED,
            TaskLifecycleState.FAILED,
        }, final.extra
        assert not ((final.extra or {}).get("result") or {}).get("content"), "撤权后不得有任何 Offload 内容进入交付"
    else:
        assert final.lifecycle_state is TaskLifecycleState.SUCCEEDED, final.extra
        assert len(port.read_results) == 1
        assert "manifest" in port.read_results[0] and large_payload[:20] in port.read_results[0], (
            "恢复轮按原 Run 授权读回 Offload 内容"
        )
        assert len(port.read_results[0]) == 1000, "读取按有界分段返回"
        assert port.recovery_compactions > 0
        assert final.extra["result"]["usage"]["total_tokens"] == 5 + 13 * port.recovery_compactions


@pytest.mark.parametrize(("checkpoint_survives", "structured"), [(True, False), (False, False), (True, True)])
async def test_entry_mid_run_death_continues_the_original_run(
    harness_env,  # noqa: F811
    monkeypatch,
    checkpoint_survives,
    structured,
):
    """A rebuilt Worker resumes only when the interrupted entry has a checkpoint."""
    from hecate_deepagents import DeepAgentsAdapter
    from hecate_durable.storage.harness_checkpoints import attach_harness_run_record_store
    from hecate_durable.storage.lease import StaleFenceError, task_dispatch_lease_key
    from hecate_durable.storage.models import HarnessCheckpointRow, LeaseRow
    from sqlalchemy import select as _select

    from hecate.execution.entry_service import CorrelationInput, EntryExecutionService
    from hecate.execution.harness_entry import HarnessEntryEngine

    store = harness_env["store"]
    sessions = harness_env["session_factory"]

    class DyingPort(MultiToolPort):
        """The entry process dies right after the first checkpoint superstep."""

        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self.release_confirmed = asyncio.Event()
            self.death_done = asyncio.Event()

        async def llm_invoke_structured(self, messages: list[dict], config: dict):
            self.model_calls += 1
            self.messages_seen.append([dict(message) for message in messages])
            index = self.calls
            self.calls += 1
            if index == 1:
                # Kill the entry process after the first superstep (its
                # checkpoint survived): release the dispatch lease and hang
                # forever — the run stays RUNNING with no terminal fact.
                lease_row = None
                for _ in range(40):
                    async with sessions() as reader:
                        runs = (await reader.scalars(select(RunModel).where(RunModel.workspace_id == WS))).all()
                    if runs:
                        lease_key = task_dispatch_lease_key("hecate", str(runs[0].task_id))

                        def read_lease(key):
                            with store.session_factory() as s:
                                return s.execute(
                                    _select(LeaseRow).where(LeaseRow.lease_key == key)
                                ).scalar_one_or_none()

                        lease_row = await asyncio.to_thread(read_lease, lease_key)
                        if lease_row is not None:
                            break
                    await asyncio.sleep(0.05)
                assert lease_row is not None, "入口必须持有派发租约"
                await asyncio.to_thread(
                    store.leases.release, lease_key, lease_row.holder, fencing_token=lease_row.fencing_token
                )
                self.release_confirmed.set()
                await self.death_done.wait()
            chunks = self._turns[min(index, len(self._turns) - 1)]
            for chunk in chunks:
                yield chunk

    async def durable_boundary(self, kwargs):
        return {"store": store}

    monkeypatch.setattr(HarnessEntryEngine, "_resolve_durable_boundary", durable_boundary)

    async def run_entry():
        async with sessions() as db:
            entry = EntryExecutionService(
                port=port,
                entry_name="durable-chat",
                db=db,
                harness_enabled=True,
                registry_session_factory=sessions,
                tool_policy_rules=[ToolRule(action=RuleAction.ASK, pattern="ship_order")],
                approval_callback=None,
            )
            return await entry.execute(
                correlation=CorrelationInput(workspace_id=WS, agent_id=harness_env["agent_id"], user_id=OWNER),
                agent_mode="chat",
                messages=[{"role": "user", "content": "ship order A-1"}],
                model="test-model",
                tools=_both_tools(),
                output_schema={"type": "object", "required": ["answer"]} if structured else None,
                stream=False,
                max_iterations=6,
                user_id=OWNER,
            )

    port = DyingPort(
        turns=[
            _turn(tool_call=_call("q1", "query_inventory", {"sku": "S-1"})),
            _turn(tool_call=_call("d1", "ship_order", {"order_id": "A-1"})),
            _turn(text="not JSON" if structured else json.dumps({"answer": "shipped"})),
            _turn(text=json.dumps({"answer": "shipped"})),
        ],
        tool_results={"query_inventory": {"quantity": 3}, "ship_order": {"shipment_id": "SHP-1"}},
    )
    entry_task = asyncio.create_task(run_entry())
    run_row = None
    loop_deadline = asyncio.get_running_loop().time() + 15
    while asyncio.get_running_loop().time() < loop_deadline:
        async with sessions() as db:
            run_row = (await db.scalars(select(RunModel).where(RunModel.workspace_id == WS))).one_or_none()
        if run_row is not None:
            break
        await asyncio.sleep(0.05)
    assert run_row is not None, "入口必须先注册平台 Run"
    task_uuid = run_row.task_id

    # The interruption basis: a surviving SDK checkpoint (any thread of
    # this isolated run store).
    loop_deadline = asyncio.get_running_loop().time() + 20

    def read_checkpoint():
        with store.session_factory() as s:
            return s.execute(_select(HarnessCheckpointRow.checkpoint_id).limit(1)).first()

    found = None
    while asyncio.get_running_loop().time() < loop_deadline:
        found = await asyncio.to_thread(read_checkpoint)
        if found is not None:
            break
        await asyncio.sleep(0.05)
    assert found is not None, "运行中死亡前必须已有 SDK 检查点"
    await asyncio.wait_for(port.release_confirmed.wait(), timeout=10)
    if not checkpoint_survives:

        async def missing_checkpoint(self, run_id):
            return False

        monkeypatch.setattr(DeepAgentsAdapter, "checkpoint_exists", missing_checkpoint)

    # The dead HTTP owner cannot continue polling or open a registry
    # transaction while the new worker claims its lease. Its detached SDK
    # provider remains blocked until the takeover finishes, so the old
    # generation can still attempt (and fail) a stale checkpoint write.
    entry_task.cancel()
    (old_outcome,) = await asyncio.gather(entry_task, return_exceptions=True)
    if structured:
        from hecate_runtime.errors import ExecutionStoppedError

        assert isinstance(old_outcome, (asyncio.CancelledError, StaleFenceError, ExecutionStoppedError)), old_outcome
    else:
        assert isinstance(old_outcome, (asyncio.CancelledError, StaleFenceError)), old_outcome

    worker = await _service_for(harness_env, port=port, monkeypatch=monkeypatch)
    _patch_multi_tools(harness_env, port, definitions=_both_tools(), ask_tools=["ship_order"])
    try:
        await worker.reconcile()
        await _drive_once(harness_env, worker, task_uuid)
        final = await _wait_terminal(harness_env, task_uuid)
    finally:
        port.death_done.set()

    if not checkpoint_survives:
        assert final.lifecycle_state is TaskLifecycleState.RECONCILIATION_REQUIRED, final.extra
        assert final.extra["result"]["error_category"] == "harness_governed_stop"
        async with sessions() as db:
            projected_run = await db.get(RunModel, run_row.id)
            assert projected_run.projection["state"] == TaskLifecycleState.RECONCILIATION_REQUIRED.value
        assert port.model_calls == 2
        assert port.tool_calls == [("query_inventory", {"sku": "S-1"})]
        return
    assert final.lifecycle_state is TaskLifecycleState.SUCCEEDED, final.extra
    assert final.extra["result"]["content"] == json.dumps({"answer": "shipped"})
    # Zero duplicate side effects: the interrupted turn's query executed
    # exactly once BEFORE the takeover, and the resumed pass replayed its
    # settled receipt instead of re-dispatching; no protected action ran.
    assert port.tool_calls == [("query_inventory", {"sku": "S-1"})], "外部动作零重复"

    # The client keeps reading the original run's events from absolute cursors.
    records = attach_harness_run_record_store(store)
    durable_final = records.load_by_idempotency_key_sync(f"harness-entry:{WS}:{str(run_row.id)}", str(WS))
    assert durable_final is not None and durable_final["state"] == "succeeded"
    if structured:
        assert durable_final["detail"]["output_accepted"] is True
        assert durable_final["detail"]["output_repair_started"] is True
        assert final.extra["harness_model_calls"] == 4
        assert port.model_calls == 4
    tail = (durable_final.get("detail") or {}).get("event_tail") or {}
    assert tail.get("cursor", 0) > 0 and len(tail.get("events") or []) > 0


@pytest.mark.parametrize(
    ("interrupted", "cancel_direct"),
    [(False, False), (True, False), (True, True)],
    ids=["after-acceptance", "during-repair", "client-cancel"],
)
async def test_structured_entry_takeover_preserves_accepted_result_or_reconciles(
    harness_env,  # noqa: F811
    monkeypatch,
    interrupted,
    cancel_direct,
):
    """Recover the original task from a durable terminal fact, or stop an uncertain repair."""
    from hecate_durable.storage.harness_checkpoints import attach_harness_run_record_store
    from hecate_durable.storage.models import LeaseRow
    from hecate_runtime.errors import ExecutionStoppedError

    from hecate.execution.entry_service import CorrelationInput, EntryExecutionService
    from hecate.execution.harness_entry import HarnessEntryEngine

    store = harness_env["store"]
    sessions = harness_env["session_factory"]
    entered = asyncio.Event()
    release = asyncio.Event()
    closed = asyncio.Event()
    measured = {"prompt_tokens": 7, "completion_tokens": 4, "total_tokens": 11}
    accepted = '{"answer": 5}'

    class RepairPort(MultiToolPort):
        async def llm_invoke_structured(self, messages, config):
            if self.calls == 2:
                assert config.get("tools") is None
                assert "violates the required output schema" in messages[-1]["content"]
                if interrupted:
                    entered.set()
                    try:
                        await release.wait()
                    finally:
                        closed.set()
            async for chunk in super().llm_invoke_structured(messages, config):
                yield chunk

    port = RepairPort(
        turns=[
            _turn(tool_call=_call("q1", "query_inventory", {"sku": "S-1"}), usage=measured),
            _turn(text="not JSON", usage=measured),
            _turn(text=accepted, usage=measured),
        ]
    )

    async def durable_boundary(self, kwargs):
        return {"store": store}

    monkeypatch.setattr(HarnessEntryEngine, "_resolve_durable_boundary", durable_boundary)
    apply_state = store.apply_task_state
    failed_commit = False

    def lose_task_commit(task_ref, state, **kwargs):
        nonlocal failed_commit
        if not interrupted and state is TaskLifecycleState.SUCCEEDED and not failed_commit:
            failed_commit = True
            raise RuntimeError("entry owner died before committing the accepted task")
        return apply_state(task_ref, state, **kwargs)

    monkeypatch.setattr(store, "apply_task_state", lose_task_commit)

    async def run_entry():
        async with sessions() as db:
            entry = EntryExecutionService(
                port=port,
                entry_name="durable-chat",
                db=db,
                harness_enabled=True,
                registry_session_factory=sessions,
            )
            return await entry.execute(
                correlation=CorrelationInput(workspace_id=WS, agent_id=harness_env["agent_id"], user_id=OWNER),
                agent_mode="chat",
                messages=[{"role": "user", "content": "calculate"}],
                model="test-model",
                model_options={"max_tokens": 123},
                tools=[TOOL_DEFINITION],
                output_schema={"type": "object", "required": ["answer"]},
                max_iterations=4,
                user_id=OWNER,
            )

    entry_task = asyncio.create_task(run_entry())
    try:
        if interrupted:
            await asyncio.wait_for(entered.wait(), timeout=15)
        else:
            with pytest.raises(ExecutionStoppedError, match="terminal commit"):
                await entry_task
            assert failed_commit
        async with sessions() as db:
            run_row = (await db.scalars(select(RunModel).where(RunModel.workspace_id == WS))).one()
        task_uuid = run_row.task_id
        task_ref = task_ref_of(task_uuid)
        records = attach_harness_run_record_store(store)
        key = f"harness-entry:{WS}:{run_row.id}"
        durable = records.load_by_idempotency_key_sync(key, str(WS))
        assert durable["detail"]["output_repair_started"] is True
        assert durable["state"] == ("running" if interrupted else "succeeded")
        if cancel_direct:
            entry_task.cancel()
            with pytest.raises(ExecutionStoppedError) as stopped:
                await entry_task
            assert stopped.value.reason_category == "harness_entry_unresolved"
            await asyncio.wait_for(closed.wait(), timeout=5)
            final = store.get_task_state(task_ref)
            assert final.lifecycle_state is TaskLifecycleState.RECONCILIATION_REQUIRED
            assert final.extra["result"]["usage"]["total_tokens"] == 22
            async with sessions() as db:
                projected_run = await db.get(RunModel, run_row.id)
                assert projected_run.projection["state"] == TaskLifecycleState.RECONCILIATION_REQUIRED.value
            assert port.tool_calls == [("query_inventory", {"sku": "S-1"})]
            return
        if interrupted:
            lease_key = task_dispatch_lease_key("hecate", str(task_uuid))
            with store.session_factory() as db:
                lease = db.get(LeaseRow, lease_key)
                holder, token = lease.holder, lease.fencing_token
            store.leases.release(lease_key, holder, fencing_token=token)

        worker = await _service_for(harness_env, port=port, monkeypatch=monkeypatch)
        _patch_multi_tools(harness_env, port, definitions=[TOOL_DEFINITION], ask_tools=[])
        await worker.reconcile()
        await _drive_once(harness_env, worker, task_uuid)
        final = await _wait_terminal(harness_env, task_uuid)
        expected_state = TaskLifecycleState.RECONCILIATION_REQUIRED if interrupted else TaskLifecycleState.SUCCEEDED
        assert final.lifecycle_state is expected_state, final.extra
        async with sessions() as db:
            projected_run = await db.get(RunModel, run_row.id)
            assert projected_run.projection["state"] == expected_state.value
            if not interrupted:
                assert projected_run.projection["summary"] == final.extra["result"]["content"] == accepted
                assert final.extra["result"]["usage"]["total_tokens"] == 33
        assert not await worker.dispatch_once(task_ref)
        assert port.tool_calls == [("query_inventory", {"sku": "S-1"})]
        assert port.model_calls == (2 if interrupted else 3)
    finally:
        if not entry_task.done():
            entry_task.cancel()
            await asyncio.gather(entry_task, return_exceptions=True)
        release.set()
