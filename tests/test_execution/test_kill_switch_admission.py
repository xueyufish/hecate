"""Kill switch admission in task control: new tasks, replays, wakes, Child Runs and the dispatch gate (M2-T4).

Runs on the shared durable-dispatch harness (SQLite by default, isolated
PostgreSQL through ``HECATE_STEP6_POSTGRES_URL``). Covers K04 (new task
refusal with the idempotent semantics preserved), K06 (new Child Run
refused), the wake refusal that keeps approved work recoverable, and the
pre-claim dispatch gate that holds queued work without spending retry
budget.
"""

from __future__ import annotations

import uuid

import pytest
from hecate_durable.worker import DurableWorker
from sqlalchemy import func, select

from hecate.contracts.execution.durable import CommandState, ControlCommandKind, TaskLifecycleState
from hecate.core import database
from hecate.core.composition import durable_platform
from hecate.execution import task_control as task_control_module
from hecate.execution.agent_child import AgentChildDelegateTool
from hecate.execution.governance_revocation import KillSwitchStateUnavailableError
from hecate.execution.kill_switch import KillSwitchDispatchGate, KillSwitchService
from hecate.execution.scheduling.executors import AgentExecutor, WorkflowExecutor
from hecate.execution.task_control import (
    KillSwitchRefusedError,
    SubmissionConflictError,
    TaskControlService,
)
from hecate.execution.task_dispatcher import PlatformTaskDispatcher
from hecate.models.task import TaskModel
from tests.test_execution.conftest import HARNESS_OWNER as OWNER
from tests.test_execution.conftest import HARNESS_WS as WS
from tests.test_execution.test_agent_child_run import _add_agent, _children_of, _declaration_of, _submit_parent

MESSAGES = [{"role": "user", "content": "summarize the incident"}]


class _EntryStub:
    """Records dispatches; answers with a canned reply."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def __call__(self, db, **kwargs):
        self.calls.append(kwargs["context"].task_id.hex)
        return {"status": "succeeded", "content": "stub reply"}


@pytest.fixture
async def entry_stub(monkeypatch: pytest.MonkeyPatch):
    stub = _EntryStub()
    real = PlatformTaskDispatcher._execute

    async def _execute(self, db, context, **kwargs):
        return await stub(db, context=context, **kwargs)

    monkeypatch.setattr(PlatformTaskDispatcher, "_execute", _execute)
    yield stub
    monkeypatch.setattr(PlatformTaskDispatcher, "_execute", real)


@pytest.fixture(autouse=True)
def _quiet_inline_dispatch(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("hecate.execution.task_control._spawn_background", lambda coro: coro.close())


def _service(harness, db) -> TaskControlService:
    return TaskControlService(
        db,
        store=harness["store"],
        recorder=harness["store"],
        backend="postgres",
        ledger_source="core",
        session_factory=harness["session_factory"],
    )


async def _submit(harness, key=None, goal="summarize the incident", agent_id=None):
    async with harness["session_factory"]() as db:
        return await _service(harness, db).submit(
            workspace_id=WS,
            user_id=OWNER,
            goal=goal,
            agent_id=agent_id or harness["agent_id"],
            input={"messages": MESSAGES},
            idempotency_key=key,
        )


async def _freeze(harness, scope, operation_id, **ids):
    async with harness["session_factory"]() as db:
        receipt = await KillSwitchService(db).activate(
            workspace_id=WS, actor_id=OWNER, scope=scope, reason="incident", operation_id=operation_id, **ids
        )
        return receipt


async def _release(harness, scope, operation_id, **ids):
    async with harness["session_factory"]() as db:
        return await KillSwitchService(db).release(
            workspace_id=WS, actor_id=OWNER, scope=scope, reason="contained", operation_id=operation_id, **ids
        )


async def _deployment_of(harness, agent_id):
    from hecate.models.agent_deployment import AgentDeploymentModel

    async with harness["session_factory"]() as db:
        return (
            await db.execute(
                select(AgentDeploymentModel.id).where(
                    AgentDeploymentModel.agent_id == agent_id, AgentDeploymentModel.is_default.is_(True)
                )
            )
        ).scalar_one()


async def _counts(harness):
    async with harness["session_factory"]() as db:
        tasks = (await db.execute(select(func.count()).select_from(TaskModel))).scalar_one()
    return tasks, len(harness["store"].list_tasks())


async def _admin_member(harness):
    from hecate.models.workspace_member import WorkspaceMemberModel, WorkspaceRole

    async with harness["session_factory"]() as db:
        member = await db.scalar(
            select(WorkspaceMemberModel).where(
                WorkspaceMemberModel.user_id == OWNER, WorkspaceMemberModel.workspace_id == WS
            )
        )
        member.role = WorkspaceRole.ADMIN
        await db.commit()


@pytest.mark.parametrize("scope", ["workspace", "agent", "deployment"])
async def test_frozen_scope_refuses_new_submissions_only(harness, entry_stub, scope):
    """K04: a freeze refuses NEW tasks; replays and digest conflicts keep their semantics."""
    await _admin_member(harness)
    ids = {}
    if scope == "agent":
        ids = {"agent_id": harness["agent_id"]}
    elif scope == "deployment":
        ids = {"deployment_id": await _deployment_of(harness, harness["agent_id"])}
    first = await _submit(harness, key="request-1")
    assert first.replayed is False
    before = await _counts(harness)
    await _freeze(harness, scope, f"op-{scope}", **ids)

    # A new request under a new key (or no key) is refused with the scope's reason.
    for key in ("request-2", None):
        with pytest.raises(KillSwitchRefusedError) as refused:
            await _submit(harness, key=key)
        assert refused.value.reason == f"kill_switch_{scope}"
        assert f"kill_switch_{scope}" in refused.value.frozen_scopes
    # Nothing was created: no platform task row, no durable task row.
    assert await _counts(harness) == before

    # The original submission stays readable (idempotent replay) ...
    replay = await _submit(harness, key="request-1")
    assert replay.replayed is True and replay.task_ref == first.task_ref
    # ... and a different request under that key still conflicts (409 semantics).
    with pytest.raises(SubmissionConflictError):
        await _submit(harness, key="request-1", goal="a different goal")
    assert await _counts(harness) == before

    # Release: new work is admitted again.
    await _release(harness, scope, f"rel-{scope}", **ids)
    after = await _submit(harness, key="request-2")
    assert after.replayed is False and after.task_ref != first.task_ref


async def test_unverifiable_state_refuses_admission(harness, entry_stub, monkeypatch):
    """A freeze state that cannot be read closes new tasks (fail closed)."""

    async def unavailable(*args, **kwargs):
        raise KillSwitchStateUnavailableError("pg://user:secret@host/db down")

    monkeypatch.setattr(task_control_module, "read_freeze_verdict", unavailable)
    with pytest.raises(KillSwitchRefusedError) as refused:
        await _submit(harness, key="unverified")
    assert refused.value.reason == "revocation_unverified"
    assert "secret" not in str(refused.value)
    assert await _counts(harness) == (0, 0)


async def test_dispatch_gate_holds_queued_work_without_spending_retry_budget(harness, entry_stub):
    """K09/K10: queued work of a frozen scope is held, then dispatched normally after release."""
    await _admin_member(harness)
    held = await _submit(harness, key="held")
    other = await _submit(harness, key="other")  # same agent; both held by the agent freeze
    store = harness["store"]
    await _freeze(harness, "agent", "op-agent", agent_id=harness["agent_id"])
    worker = DurableWorker(
        store,
        PlatformTaskDispatcher(store, harness["session_factory"]),
        leases=store.leases,
        claim_gate=KillSwitchDispatchGate(store, harness["session_factory"]),
    )
    for _ in range(3):
        assert await worker.dispatch_once(held.task_ref) is False
        assert await worker.reconcile() == 0
    state = store.get_task_state(held.task_ref)
    assert state.lifecycle_state is TaskLifecycleState.QUEUED
    assert "dispatch_starts" not in state.extra and "dispatch_attempts" not in state.extra
    assert entry_stub.calls == []
    # A worker without the gate is the pre-existing behaviour: it would claim. The
    # gate is what holds the task, and a restart of the worker keeps holding it.
    restarted = DurableWorker(
        store,
        PlatformTaskDispatcher(store, harness["session_factory"]),
        leases=store.leases,
        claim_gate=KillSwitchDispatchGate(store, harness["session_factory"]),
    )
    assert await restarted.reconcile() == 0
    assert entry_stub.calls == []

    await _release(harness, "agent", "rel-agent", agent_id=harness["agent_id"])
    assert await restarted.reconcile() == 2
    assert sorted(entry_stub.calls) == sorted([uuid.UUID(held.task_ref.id).hex, uuid.UUID(other.task_ref.id).hex])
    for ref in (held.task_ref, other.task_ref):
        assert store.get_task_state(ref).lifecycle_state is TaskLifecycleState.SUCCEEDED


async def test_dispatch_gate_fails_closed_when_state_unreadable(harness, entry_stub, monkeypatch):
    await _admin_member(harness)
    held = await _submit(harness, key="held")

    async def unavailable(*args, **kwargs):
        raise KillSwitchStateUnavailableError("down")

    monkeypatch.setattr("hecate.execution.kill_switch.read_freeze_verdict", unavailable)
    store = harness["store"]
    worker = DurableWorker(
        store,
        PlatformTaskDispatcher(store, harness["session_factory"]),
        leases=store.leases,
        claim_gate=KillSwitchDispatchGate(store, harness["session_factory"]),
    )
    assert await worker.dispatch_once(held.task_ref) is False
    assert store.get_task_state(held.task_ref).lifecycle_state is TaskLifecycleState.QUEUED
    assert entry_stub.calls == []


async def test_wake_is_refused_without_recording_and_recovers_after_release(harness):
    """A wake of a frozen task raises before anything is recorded; the retry after release proceeds."""
    await _admin_member(harness)
    submitted = await _submit(harness, key="wake")
    t_ref = submitted.task_ref
    store = harness["store"]
    await _freeze(harness, "workspace", "op-ws")
    async with harness["session_factory"]() as db:
        service = _service(harness, db)
        for kind in (ControlCommandKind.PROVIDE_INPUT, ControlCommandKind.RESUME):
            with pytest.raises(KillSwitchRefusedError):
                await service.issue_command(
                    workspace_id=WS,
                    task_id=uuid.UUID(t_ref.id),
                    kind=kind,
                    issuer=str(OWNER),
                    command_id=f"resume-{kind.value}",
                    payload={"approval_ref": "x"},
                    payload_schema_ref="urn:hecate:kill-switch-test/0",
                    detail_ns={"wait_token": "t"},
                )
        assert store.get("resume-provide_input") is None and store.get("resume-resume") is None
        # Cancellation stays available during a freeze.
        cancelled = await service.issue_command(
            workspace_id=WS,
            task_id=uuid.UUID(t_ref.id),
            kind=ControlCommandKind.CANCEL,
            issuer=str(OWNER),
            command_id="cancel-1",
        )
        assert cancelled.record.state is CommandState.APPLIED
    await _release(harness, "workspace", "rel-ws")
    async with harness["session_factory"]() as db:
        service = _service(harness, db)
        # The deterministic command id stayed unregistered: the retry now runs the
        # normal wake path (the task is terminal, so it is honestly rejected).
        recorded = await service.issue_command(
            workspace_id=WS,
            task_id=uuid.UUID(t_ref.id),
            kind=ControlCommandKind.RESUME,
            issuer=str(OWNER),
            command_id="resume-resume",
            payload={"approval_ref": "x"},
            payload_schema_ref="urn:hecate:kill-switch-test/0",
            detail_ns={"wait_token": "t"},
        )
        assert recorded.record.state is CommandState.REJECTED
        assert store.get("resume-resume") is not None


async def test_new_child_run_is_refused_while_parent_or_target_is_frozen(harness):
    """K06: a freeze on the parent's agent, the target's agent or a deployment blocks new Child Runs."""
    await _admin_member(harness)
    target_id = await _add_agent(harness, "frozen-worker")
    declaration = _declaration_of(harness, target_id)
    parent = await _submit_parent(harness, declaration)
    store = harness["store"]

    def tool() -> AgentChildDelegateTool:
        return AgentChildDelegateTool(
            policy={"targets": {t["alias"]: t for t in declaration["targets"]}, "max_calls": declaration["max_calls"]},
            parent_ref=parent.task_ref,
            parent_goal="delegate",
            initiator_user_id=str(OWNER),
            parent_agent_id=harness["agent_id"],
            workspace_id=str(WS),
            session_factory=harness["session_factory"],
            store=store,
            engine_backed=True,
        )

    # Target agent frozen: the call is refused as structured data; no child task exists.
    await _freeze(harness, "agent", "op-target", agent_id=target_id)
    refusal = await tool().execute(
        "delegate_agent", {"alias": "worker", "input": {"task": "x"}}, {"invocation_id": "call-1"}
    )
    assert refusal["status"] == "agent_child_refused"
    assert "kill_switch_agent" in refusal["reason"] and "child runs are blocked" in refusal["reason"]
    assert _children_of(harness, parent.task_ref) == []
    await _release(harness, "agent", "rel-target", agent_id=target_id)

    # Parent agent frozen: the parent can no longer spawn children.
    await _freeze(harness, "agent", "op-parent", agent_id=harness["agent_id"])
    refusal = await tool().execute(
        "delegate_agent", {"alias": "worker", "input": {"task": "x"}}, {"invocation_id": "call-1"}
    )
    assert refusal["status"] == "agent_child_refused" and "kill_switch_agent" in refusal["reason"]
    assert _children_of(harness, parent.task_ref) == []
    await _release(harness, "agent", "rel-parent", agent_id=harness["agent_id"])

    # Target deployment frozen: same refusal through the deployment granularity.
    target_deployment = await _deployment_of(harness, target_id)
    await _freeze(harness, "deployment", "op-dep", deployment_id=target_deployment)
    refusal = await tool().execute(
        "delegate_agent", {"alias": "worker", "input": {"task": "x"}}, {"invocation_id": "call-1"}
    )
    assert refusal["status"] == "agent_child_refused" and "kill_switch_deployment" in refusal["reason"]
    assert _children_of(harness, parent.task_ref) == []
    await _release(harness, "deployment", "rel-dep", deployment_id=target_deployment)

    # Released: the freeze no longer refuses (any remaining refusal is the
    # ordinary delegation policy, never the kill switch).
    outcome = await tool().execute(
        "delegate_agent", {"alias": "worker", "input": {"task": "x"}}, {"invocation_id": "call-1"}
    )
    assert "kill switch" not in str(outcome.get("reason", ""))


async def test_parent_deployment_race_at_child_submission(harness, monkeypatch):
    """A parent deployment frozen after preflight still blocks the child at submission."""
    await _admin_member(harness)
    target_id = await _add_agent(harness, "race-worker")
    declaration = _declaration_of(harness, target_id)
    parent = await _submit_parent(harness, declaration)
    tool = AgentChildDelegateTool(
        policy={"targets": {t["alias"]: t for t in declaration["targets"]}, "max_calls": declaration["max_calls"]},
        parent_ref=parent.task_ref,
        parent_goal="delegate",
        initiator_user_id=str(OWNER),
        parent_agent_id=harness["agent_id"],
        workspace_id=str(WS),
        session_factory=harness["session_factory"],
        store=harness["store"],
        engine_backed=True,
    )
    preflight = tool._freeze_reason

    async def freeze_after_preflight(target):
        assert await preflight(target) is None
        deployment = await _deployment_of(harness, harness["agent_id"])
        await _freeze(harness, "deployment", "race-parent", deployment_id=deployment)
        return None

    monkeypatch.setattr(tool, "_freeze_reason", freeze_after_preflight)
    result = await tool.execute(
        "delegate_agent", {"alias": "worker", "input": {"task": "x"}}, {"invocation_id": "race"}
    )
    assert _children_of(harness, parent.task_ref) == []
    assert result["status"] == "agent_child_refused" and "kill_switch_deployment" in result["reason"]


async def test_reads_stay_available_and_show_the_freeze(harness, entry_stub):
    """Queries, receipts and the task detail stay readable; the detail carries the freeze state."""
    await _admin_member(harness)
    submitted = await _submit(harness, key="visible")
    task_id = uuid.UUID(submitted.task_ref.id)
    await _freeze(harness, "agent", "op-agent", agent_id=harness["agent_id"])
    async with harness["session_factory"]() as db:
        service = _service(harness, db)
        detail = await service.get_task_detail(WS, task_id)
        assert detail["kill_switch"]["frozen"] is True
        assert detail["kill_switch"]["reason"] == "kill_switch_agent"
        assert detail["kill_switch"]["new_tasks_blocked"] is True
        assert detail["kill_switch"]["new_actions_blocked"] is True
        assert detail["kill_switch"]["agent_id"] == str(harness["agent_id"])
        assert detail["kill_switch"]["deployment_id"] == str(await _deployment_of(harness, harness["agent_id"]))
        items, _total = await service.list_tasks(WS)
        assert [item["task_id"] for item in items] == [str(task_id)]
        actions = await service.list_run_actions(WS, uuid.UUID(detail["runs"][0]["run_id"]))
        assert actions["kill_switch"]["frozen"] is True and actions["actions"] == []
    # A release is reflected on the next read.
    await _release(harness, "agent", "rel-agent", agent_id=harness["agent_id"])
    async with harness["session_factory"]() as db:
        detail = await _service(harness, db).get_task_detail(WS, task_id)
        assert detail["kill_switch"]["frozen"] is False and detail["kill_switch"]["active_scopes"] == []


async def test_scheduled_fire_is_refused_without_disabling_the_schedule(harness, monkeypatch):
    """K04 (Schedule): the fire is refused with a structured result that is not an admission block."""
    await _admin_member(harness)
    suite = durable_platform.DurableSuite(
        store=harness["store"],
        recorder=harness["store"],
        ledger=harness["store"],
        backend="postgres",
        ledger_source="core",
    )
    monkeypatch.setattr(durable_platform, "get_durable_suite", lambda: suite)
    monkeypatch.setattr(database, "async_session_factory", harness["session_factory"])
    await _freeze(harness, "workspace", "op-ws")
    from datetime import UTC, datetime

    fired = await AgentExecutor().execute(
        uuid.uuid4(),
        {"message": "nightly"},
        agent_id=harness["agent_id"],
        workspace_id=WS,
        triggered_at=datetime.now(UTC),
    )
    assert fired["status"] == "failed" and fired["reason"] == "kill_switch_workspace" and fired["frozen"] is True
    assert "admission_blocked" not in fired  # the manager only disables schedules on admission blocks
    assert await _counts(harness) == (0, 0)
    from hecate.execution.versioned_handlers import default_handler_registry

    async def _handler(ctx):  # noqa: ANN001 — never invoked: the fire is refused before dispatch
        return {"status": "succeeded"}

    handler_name = f"ks-fixed-{uuid.uuid4().hex[:8]}"
    binding = default_handler_registry.register(handler_name, 1, _handler, digest="pinned")
    fixed = await WorkflowExecutor().execute(
        uuid.uuid4(),
        {
            "handler": {"name": handler_name, "version": 1, "digest": binding.digest, "inputs": {}},
            "agent_id": str(harness["agent_id"]),
        },
        workspace_id=WS,
        agent_id=harness["agent_id"],
        triggered_at=datetime.now(UTC),
    )
    assert fixed["status"] == "failed" and fixed["reason"] == "kill_switch_workspace" and fixed["frozen"] is True
    await _release(harness, "workspace", "rel-ws")
    admitted = await AgentExecutor().execute(
        uuid.uuid4(),
        {"message": "nightly"},
        agent_id=harness["agent_id"],
        workspace_id=WS,
        triggered_at=datetime.now(UTC),
    )
    assert admitted["status"] == "queued" and admitted["submitted"] is True


async def test_freeze_rows_survive_a_fresh_service_session(harness):
    """K01/K09: the freeze is a database fact, not process state."""
    await _admin_member(harness)
    await _freeze(harness, "deployment", "op-dep", deployment_id=await _deployment_of(harness, harness["agent_id"]))
    # A brand-new engine/session on the same database (no shared identity map) sees it.
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from hecate.execution.governance_revocation import read_freeze_verdict

    fresh = async_sessionmaker(harness["session_factory"].kw["bind"], expire_on_commit=False)
    async with fresh() as db:
        verdict = await read_freeze_verdict(
            db, workspace_id=WS, agent_id=None, deployment_id=await _deployment_of(harness, harness["agent_id"])
        )
    assert verdict.frozen and verdict.reason == "kill_switch_deployment"
    assert len(harness["store"].list_tasks()) == 0
