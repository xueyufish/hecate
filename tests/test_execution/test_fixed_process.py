"""Fixed processes on the task dispatcher (M1-T2 review P1).

Deterministic SQLite coverage for the versioned-handler fixed process:
the handler binding freezes into the run's persisted snapshot before the
first dispatch, every dispatch resolves by the RECORDED binding (a later
published handler version never re-binds a pinned run, a conflicting or
unresolvable pin fails closed), and handler outcomes map onto the task
lifecycle (allow / deny / cancel / fail). External writes flow through
the governed tool seam under stable business call ids: a replayed call
resolves its Action Ledger receipt instead of writing twice, and an
approval-pending call parks and resumes against the recorded decision.

The durable PostgreSQL matrix (cross-process wake, duplicate approval
receipts, Action Ledger and external-write counts) lives in
``tests/scenarios/`` gated on ``HECATE_STEP6_POSTGRES_URL``.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import event, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from hecate.contracts.execution.durable import CommandState, ControlCommandKind, TaskLifecycleState
from hecate.core.database import Base
from hecate.execution.task_control import TaskControlService, task_ref_of
from hecate.models.agent import AgentModel
from hecate.models.agent_deployment import AccessMode, AgentDeploymentModel, BackendType
from hecate.models.agent_principal import AgentPrincipalModel
from hecate.models.agent_version import AgentVersionModel
from hecate.models.organization import OrganizationModel
from hecate.models.tool_policy import ToolPolicyModel
from hecate.models.user import UserModel
from hecate.models.workspace import WorkspaceModel

WS = uuid.UUID("00000000-0000-0000-0000-000000000030")
ORG = uuid.UUID("00000000-0000-0000-0000-000000000031")
OWNER = uuid.UUID("00000000-0000-0000-0000-000000000032")

PROTECTED_TOOL = "create_ticket"
PROTECTED_ARGS = {"title": "fix the ladder"}


# --- harness --------------------------------------------------------------------


@pytest.fixture
async def harness(tmp_path, monkeypatch):
    # Drive claims explicitly; background dispatch would outlive the fixture
    # and race SQLite's synchronous outbox receipts on the event-loop thread.
    monkeypatch.setattr("hecate.execution.task_control._spawn_background", lambda coroutine: coroutine.close())
    from hecate_runtime.session_state import InMemorySessionStateStore

    monkeypatch.setattr(
        "hecate.core.composition.entry_assembly._shared_session_state_store", InMemorySessionStateStore()
    )
    db_file = tmp_path / "fixed_process.db"
    async_engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")

    @event.listens_for(async_engine.sync_engine, "connect")
    def _wal_async(dbapi_conn, _record):
        dbapi_conn.execute("PRAGMA journal_mode=WAL")
        dbapi_conn.execute("PRAGMA busy_timeout=30000")

    from hecate_durable.storage import SqlDurableStore

    store = SqlDurableStore(f"sqlite:///{db_file}", source="platform")
    store.create_schema()

    @event.listens_for(store.engine, "connect")
    def _wal_sync(dbapi_conn, _record):
        dbapi_conn.execute("PRAGMA journal_mode=WAL")
        dbapi_conn.execute("PRAGMA busy_timeout=30000")

    async with async_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)

    from hecate.core.composition.durable_platform import DurableSuite

    suite = DurableSuite(store=store, recorder=store, ledger=store, backend="postgres", ledger_source="core")

    async with session_factory() as db:
        db.add(OrganizationModel(id=ORG, name="org", slug=f"org-{ORG.hex[:12]}", owner_id=OWNER))
        db.add(WorkspaceModel(id=WS, org_id=ORG, name="ws", slug=f"ws-{WS.hex}"))
        db.add(UserModel(id=OWNER, email="owner@example.com", hashed_password=uuid.uuid4().hex))
        from hecate.models.workspace_member import WorkspaceMemberModel, WorkspaceRole

        db.add(WorkspaceMemberModel(workspace_id=WS, user_id=OWNER, role=WorkspaceRole.EDITOR))
        agent = AgentModel(workspace_id=WS, name="fixed-process-agent")
        db.add(agent)
        await db.flush()
        version = AgentVersionModel(
            agent_id=agent.id, version=1, config_snapshot={"model": "stub"}, content_hash="a" * 64
        )
        db.add(version)
        await db.flush()
        db.add(
            AgentPrincipalModel(
                id=agent.id,
                agent_id=agent.id,
                workspace_id=WS,
                organization_id=ORG,
                owner_user_id=OWNER,
                sponsor_bound_at=datetime.now(UTC),
            )
        )
        db.add(
            AgentDeploymentModel(
                agent_id=agent.id,
                agent_version_id=version.id,
                workspace_id=WS,
                backend_type=BackendType.BUILTIN,
                access_mode=AccessMode.IN_PROCESS,
                issuer_domain="hecate",
                capability_snapshot={},
                axes_harness="hecate",
                axes_environment="none",
                axes_tool_execution="hecate_gateway",
                is_default=True,
            )
        )
        db.add(
            ToolPolicyModel(
                workspace_id=WS,
                rule_action="ask",
                tool_pattern=PROTECTED_TOOL,
                priority=10,
                description="protected action needs approval",
            )
        )
        await db.commit()
        agent_id = agent.id

    state = {
        "session_factory": session_factory,
        "suite": suite,
        "agent_id": agent_id,
        "engine": async_engine,
        "store": store,
        "cleanups": [],
    }
    yield state

    for cleanup in reversed(state["cleanups"]):
        cleanup()
    await async_engine.dispose()
    store.dispose()


class _CountingPort:
    """Stub transport: counts external writes; claims/receipts stay real."""

    def __init__(self) -> None:
        self.writes: list[dict[str, Any]] = []

    async def create_span(self, **kwargs: Any) -> Any:
        return SimpleNamespace(span_id=f"span-{len(self.writes)}")

    async def end_span(self, span_id: str, output_data: Any = None, **kwargs: Any) -> None:
        return None

    async def tool_execute(self, *, name: str, args: dict[str, Any], context: Any = None) -> Any:
        self.writes.append({"name": name, "args": dict(args)})
        return {"content": f"wrote:{name}", "is_error": False}

    async def tool_execute_sandbox(self, **kwargs: Any) -> Any:
        return await self.tool_execute(**kwargs)


def _install_port(monkeypatch) -> _CountingPort:
    port = _CountingPort()
    monkeypatch.setattr("hecate.core.composition.runtime_port_adapter.create_runtime_port", lambda *a, **k: port)
    return port


def _dispatcher(harness) -> Any:
    from hecate.execution.task_dispatcher import PlatformTaskDispatcher

    return PlatformTaskDispatcher(harness["store"], harness["session_factory"])


def _service(harness, db: AsyncSession, *, worker: Any | None = None) -> TaskControlService:
    return TaskControlService(
        db,
        store=harness["suite"].store,
        recorder=harness["suite"].recorder,
        backend="postgres",
        ledger_source="core",
        session_factory=harness["session_factory"],
        dispatcher=None if worker is not None else _dispatcher(harness),
        worker=worker,
    )


async def _wait_for_state(harness, t_ref, *states: str, timeout: float = 60.0, worker: Any | None = None) -> Any:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if worker is not None:
            await worker.reconcile()
        record = await asyncio.to_thread(harness["store"].get_task_state, t_ref)
        if record is not None and record.lifecycle_state.value in states:
            return record
        await asyncio.sleep(0.25)
    record = await asyncio.to_thread(harness["store"].get_task_state, t_ref)
    raise AssertionError(
        f"task never reached {states}; last={record.lifecycle_state.value if record else None} "
        f"extra={getattr(record, 'extra', None)}"
    )


async def _decide(harness, ref: str, *, approved: bool, reason: str) -> None:
    from hecate.enterprise.governance_ledgers import SqlApprovalLedger

    async with harness["session_factory"]() as db:
        await SqlApprovalLedger(db).decide(ref, approved=approved, reason=reason, decided_by=str(OWNER))
        await db.commit()


async def _issue_resume(harness, task_uuid: uuid.UUID, token: str, worker: Any, payload: dict | None = None):
    body = payload or {}
    async with harness["session_factory"]() as db:
        issued = await _service(harness, db, worker=worker).issue_command(
            workspace_id=WS,
            task_id=task_uuid,
            kind=ControlCommandKind.RESUME,
            issuer=str(OWNER),
            detail_ns={"wait_token": token},
            payload=body,
            payload_schema_ref="test:fixed-process-resume/0" if body else None,
        )
    if worker is not None and issued.record.state is CommandState.APPLIED:
        await worker.dispatch_once(task_ref_of(task_uuid))
    return issued


async def _submit_fixed(harness, *, handler: dict[str, Any], approval_wait: bool = False):
    from hecate_durable.worker import DurableWorker

    worker_obj = DurableWorker(harness["store"], _dispatcher(harness), leases=harness["store"].leases)
    async with harness["session_factory"]() as db:
        result = await _service(harness, db, worker=worker_obj).submit(
            workspace_id=WS,
            user_id=OWNER,
            goal="run the fixed process",
            agent_id=harness["agent_id"],
            input={"handler": handler, **({"approval_wait": True} if approval_wait else {})},
        )
    task_uuid = uuid.UUID(result.task_ref.id)
    return task_uuid, task_ref_of(task_uuid), worker_obj


def _register(name: str, version: int, func: Any, *, declared: str = "decl") -> Any:
    from hecate.execution.versioned_handlers import default_handler_registry

    return default_handler_registry.register(name, version, func, digest=declared)


async def _run_snapshot_binding(harness, task_uuid: uuid.UUID) -> dict[str, Any] | None:
    from sqlalchemy import select

    from hecate.models.run import RunModel

    async with harness["session_factory"]() as db:
        runs = (
            (await db.execute(select(RunModel).where(RunModel.task_id == task_uuid).order_by(RunModel.created_at)))
            .scalars()
            .all()
        )
    if not runs:
        return None
    return (runs[-1].execution_snapshot or {}).get("handler_binding")


# --- binding pinning and recorded-version replay --------------------------------


async def test_binding_persisted_in_run_snapshot_and_recorded_version_wins(harness, monkeypatch) -> None:
    """The pin freezes before execution; a live v2 never re-binds a pinned v1 run."""
    _install_port(monkeypatch)
    name = f"fp-pin-{uuid.uuid4().hex}"

    async def handler_v1(inputs: dict[str, Any], context: Any) -> dict[str, str]:
        return {"content": f"v1:{inputs.get('k', '')}"}

    async def handler_v2(inputs: dict[str, Any], context: Any) -> dict[str, str]:
        return {"content": "v2"}

    b1 = _register(name, 1, handler_v1)
    _register(name, 2, handler_v2)

    task_uuid, t_ref, worker = await _submit_fixed(
        harness, handler={"name": name, "version": 1, "digest": b1.digest, "inputs": {"k": "v"}}
    )
    record = await _wait_for_state(harness, t_ref, "succeeded", "failed", "cancelled", worker=worker)
    assert record.lifecycle_state is TaskLifecycleState.SUCCEEDED
    assert (record.extra or {}).get("result", {}).get("content") == "v1:v"
    # The run's persisted snapshot carries the pinned facts (name, version, digest).
    assert await _run_snapshot_binding(harness, task_uuid) == b1.to_dict()


async def test_unregistered_pin_fails_closed(harness, monkeypatch) -> None:
    _install_port(monkeypatch)
    task_uuid, t_ref, worker = await _submit_fixed(
        harness, handler={"name": f"ghost-{uuid.uuid4().hex}", "version": 1, "digest": "deadbeef"}
    )
    record = await _wait_for_state(harness, t_ref, "succeeded", "failed", "cancelled", worker=worker)
    assert record.lifecycle_state is TaskLifecycleState.FAILED
    result = (record.extra or {}).get("result", {})
    assert result.get("error_category") == "handler_binding_unresolved"


async def test_declaration_conflict_with_recorded_pin_fails_closed(harness) -> None:
    """A mutated declaration never re-binds a run whose snapshot pinned another binding."""
    name = f"fp-conflict-{uuid.uuid4().hex}"

    async def handler_v1(inputs: dict[str, Any], context: Any) -> dict[str, str]:
        return {"content": "v1"}

    async def handler_v2(inputs: dict[str, Any], context: Any) -> dict[str, str]:
        return {"content": "v2"}

    b1 = _register(name, 1, handler_v1)
    b2 = _register(name, 2, handler_v2)
    dispatcher = _dispatcher(harness)
    task_uuid = uuid.uuid4()
    fake_run = SimpleNamespace(id=uuid.uuid4(), execution_snapshot={"handler_binding": b1.to_dict()})
    from hecate.contracts.execution.references import run_ref
    from hecate.execution.task_dispatcher import _DispatchContext

    context = _DispatchContext(
        task_id=task_uuid,
        workspace_id=WS,
        agent_id=harness["agent_id"],
        user_id=OWNER,
        goal="g",
        messages=[],
        model=None,
        stream=False,
        provided=None,
        fixed_handler={"handler": name, "handler_version": 2, "handler_digest": b2.digest, "inputs": {}},
    )
    async with harness["session_factory"]() as db:
        outcome = await dispatcher._execute_fixed_process(
            db,
            context,
            task_ref=task_ref_of(task_uuid),
            run_ref=run_ref("hecate", str(fake_run.id)),
            engine_session=uuid.uuid4(),
            run=fake_run,
        )
    assert outcome["status"] == "failed"
    assert outcome["error_category"] == "handler_binding_conflict"


# --- allow / fail / cancel outcomes ---------------------------------------------


async def test_handler_failure_records_failed(harness, monkeypatch) -> None:
    _install_port(monkeypatch)
    name = f"fp-fail-{uuid.uuid4().hex}"

    async def handler(inputs: dict[str, Any], context: Any) -> dict[str, str]:
        raise RuntimeError("boom")

    b1 = _register(name, 1, handler)
    task_uuid, t_ref, worker = await _submit_fixed(harness, handler={"name": name, "version": 1, "digest": b1.digest})
    record = await _wait_for_state(harness, t_ref, "succeeded", "failed", "cancelled", worker=worker)
    assert record.lifecycle_state is TaskLifecycleState.FAILED
    assert "boom" in ((record.extra or {}).get("result", {}).get("error") or "")


async def test_cancel_reaches_the_fixed_process(harness, monkeypatch) -> None:
    """A cancel observed by the handler converges the run as cancelled."""
    _install_port(monkeypatch)
    name = f"fp-cancel-{uuid.uuid4().hex}"

    async def handler(inputs: dict[str, Any], context: Any) -> dict[str, Any]:
        if await context.should_cancel():
            return {"status": "cancelled", "content": ""}
        return {"content": "ran"}

    b1 = _register(name, 1, handler)
    task_uuid, t_ref, worker = await _submit_fixed(harness, handler={"name": name, "version": 1, "digest": b1.digest})
    async with harness["session_factory"]() as db:
        issued = await _service(harness, db, worker=worker).issue_command(
            workspace_id=WS, task_id=task_uuid, kind=ControlCommandKind.CANCEL, issuer=str(OWNER)
        )
        assert issued.record.state is CommandState.APPLIED
    record = await _wait_for_state(harness, t_ref, "succeeded", "failed", "cancelled", worker=worker)
    assert record.lifecycle_state is TaskLifecycleState.CANCELLED


# --- governed writes: exactly-once receipts -------------------------------------


async def test_replayed_call_id_resolves_receipt_instead_of_writing_twice(harness, monkeypatch) -> None:
    """The handler names writes by stable business call ids: a replay of the
    same call id backfills from the Action Ledger receipt (one external write)."""
    port = _install_port(monkeypatch)
    name = f"fp-write-{uuid.uuid4().hex}"

    async def handler(inputs: dict[str, Any], context: Any) -> dict[str, Any]:
        first = await context.execute_tool("some_write", {"n": 1}, "write-1")
        second = await context.execute_tool("some_write", {"n": 1}, "write-1")
        return {"content": f"{first.get('content', '')}|{second.get('content', '')}"}

    b1 = _register(name, 1, handler)
    task_uuid, t_ref, worker = await _submit_fixed(harness, handler={"name": name, "version": 1, "digest": b1.digest})
    record = await _wait_for_state(harness, t_ref, "succeeded", "failed", "cancelled", worker=worker)
    assert record.lifecycle_state is TaskLifecycleState.SUCCEEDED
    assert len(port.writes) == 1


# --- approval park + resume against the recorded decision -----------------------


@pytest.mark.parametrize("freeze", [False, True])
async def test_fixed_process_preflight_refuses_before_parking(harness, monkeypatch, freeze) -> None:
    """The real fixed-process boundary checks a freeze before parking or dispatch."""
    from sqlalchemy import select

    from hecate.execution.kill_switch import KillSwitchService
    from hecate.models.tool import ToolModel
    from hecate.models.tool_decision import ToolDecisionModel
    from hecate.models.workspace_member import WorkspaceMemberModel, WorkspaceRole

    async with harness["session_factory"]() as db:
        db.add(
            ToolModel(
                name=PROTECTED_TOOL,
                description="Approval-gated ticket",
                parameters={"type": "object", "required": ["project"]},
                source="builtin",
                workspace_id=WS,
                approval_required=True,
            )
        )
        if freeze:
            await db.execute(
                update(WorkspaceMemberModel)
                .where(WorkspaceMemberModel.workspace_id == WS, WorkspaceMemberModel.user_id == OWNER)
                .values(role=WorkspaceRole.ADMIN)
            )
        await db.commit()

    async def handler(inputs: dict[str, Any], context: Any) -> dict[str, Any]:
        result = await context.execute_tool(PROTECTED_TOOL, dict(PROTECTED_ARGS), "create-1")
        return {"content": str(result.get("is_error"))}

    name = f"fp-preflight-{uuid.uuid4().hex}"
    binding = _register(name, 1, handler)
    monkeypatch.setattr("hecate.execution.task_control._spawn_background", lambda coro: coro.close())
    task_id, ref, worker = await _submit_fixed(
        harness, handler={"name": name, "version": 1, "digest": binding.digest}, approval_wait=True
    )
    if freeze:
        async with harness["session_factory"]() as db:
            await KillSwitchService(db).activate(
                workspace_id=WS,
                actor_id=OWNER,
                scope="workspace",
                reason="integration test",
                operation_id="fixed-freeze",
            )
    record = await _wait_for_state(harness, ref, "succeeded", "failed", "waiting_approval", worker=worker)
    assert record.lifecycle_state is TaskLifecycleState.SUCCEEDED
    async with harness["session_factory"]() as db:
        row = (
            await db.execute(
                select(ToolDecisionModel).where(
                    ToolDecisionModel.evidence_origin == "platform-preflight",
                    ToolDecisionModel.task_ref == str(task_id),
                )
            )
        ).scalar_one()
        expected_rule = "revocation:kill_switch_workspace" if freeze else "schema:invalid"
        assert (row.decision, row.rule_id) == ("deny", expected_rule)
        assert row.action_ref and row.run_ref


async def test_approval_deny_withholds_the_external_write(harness, monkeypatch) -> None:
    port = _install_port(monkeypatch)
    name = f"fp-deny-{uuid.uuid4().hex}"

    async def handler(inputs: dict[str, Any], context: Any) -> dict[str, Any]:
        res = await context.execute_tool(PROTECTED_TOOL, dict(PROTECTED_ARGS), "create-1")
        return {"content": f"denied:{bool(res.get('is_error'))}"}

    b1 = _register(name, 1, handler)
    task_uuid, t_ref, worker = await _submit_fixed(
        harness, handler={"name": name, "version": 1, "digest": b1.digest}, approval_wait=True
    )
    parked = await _wait_for_state(harness, t_ref, "waiting_approval", "failed", worker=worker)
    assert parked.lifecycle_state is TaskLifecycleState.WAITING_APPROVAL
    wait = (parked.extra or {}).get("wait") or {}
    ref = (wait.get("contract_ref") or {}).get("approval_ref")
    assert ref
    await _decide(harness, ref, approved=False, reason="not now")
    await _issue_resume(harness, task_uuid, wait["wait_token"], worker, payload={"approval_ref": ref})
    record = await _wait_for_state(harness, t_ref, "succeeded", "failed", "cancelled", worker=worker)
    # A rejected approval is the platform's stable deny outcome: the task
    # fails with the ``approval_rejected`` category and the protected write
    # never executes.
    assert record.lifecycle_state is TaskLifecycleState.FAILED
    assert ((record.extra or {}).get("result") or {}).get("error_category") == "approval_rejected"
    assert port.writes == []


async def test_approval_allow_executes_the_external_write_once(harness, monkeypatch) -> None:
    port = _install_port(monkeypatch)
    name = f"fp-allow-{uuid.uuid4().hex}"

    async def handler(inputs: dict[str, Any], context: Any) -> dict[str, Any]:
        res = await context.execute_tool(PROTECTED_TOOL, dict(PROTECTED_ARGS), "create-1")
        return {"content": f"done:{res.get('content', '')}"}

    b1 = _register(name, 1, handler)
    task_uuid, t_ref, worker = await _submit_fixed(
        harness, handler={"name": name, "version": 1, "digest": b1.digest}, approval_wait=True
    )
    parked = await _wait_for_state(harness, t_ref, "waiting_approval", "failed", worker=worker)
    assert parked.lifecycle_state is TaskLifecycleState.WAITING_APPROVAL
    wait = (parked.extra or {}).get("wait") or {}
    ref = (wait.get("contract_ref") or {}).get("approval_ref")
    assert ref
    await _decide(harness, ref, approved=True, reason="go")
    await _issue_resume(harness, task_uuid, wait["wait_token"], worker, payload={"approval_ref": ref})
    record = await _wait_for_state(harness, t_ref, "succeeded", "failed", "cancelled", worker=worker)
    assert record.lifecycle_state is TaskLifecycleState.SUCCEEDED
    assert len(port.writes) == 1
    assert port.writes[0]["name"] == PROTECTED_TOOL
