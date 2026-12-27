"""Task control service tests (step6 worker change).

The service spans two engines by design — the async application ORM and
the synchronous durable-seam store — so these tests run both on one
file-backed SQLite database. Dispatch goes through the real durable
worker + dispatcher chain with the entry-service boundary stubbed (the
entry chain has its own suites); idempotent submission, cancel
arbitration, command receipts, durable waits, cursor pagination, and
reconciliation run for real.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import event, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from hecate.contracts.execution.durable import CommandState, ControlCommandKind, TaskLifecycleState
from hecate.core.database import Base
from hecate.execution.governance_events import RUN_TERMINAL, TASK_SUBMITTED
from hecate.execution.task_control import (
    SubmissionConflictError,
    TaskControlService,
    task_ref_of,
)
from hecate.models.agent import AgentModel
from hecate.models.agent_deployment import AccessMode, AgentDeploymentModel, BackendType
from hecate.models.agent_principal import AgentPrincipalModel
from hecate.models.agent_version import AgentVersionModel
from hecate.models.managed_delivery import ManagedDeliveryModel  # noqa: F401
from hecate.models.organization import OrganizationModel
from hecate.models.standalone_enrollment import StandaloneEnrollmentModel  # noqa: F401
from hecate.models.user import UserModel
from hecate.models.workspace import WorkspaceModel

# Isolated per-test identifiers (the file DB is per-test, but explicit
# constants keep cross-workspace assertions readable).
WS = uuid.UUID("00000000-0000-0000-0000-000000000010")
OTHER_WS = uuid.UUID("00000000-0000-0000-0000-000000000011")
ORG = uuid.UUID("00000000-0000-0000-0000-000000000012")
OWNER = uuid.UUID("00000000-0000-0000-0000-000000000013")


class _EntryStub:
    """Patches the dispatcher's entry boundary; records calls, canned reply."""

    def __init__(self, content: str = "stub reply") -> None:
        self.calls: list[dict[str, Any]] = []
        self.content = content
        self.gate: asyncio.Event | None = None
        self._real: Any = None

    def patch(self) -> None:
        import hecate.execution.task_dispatcher as dispatcher_module

        self._real = dispatcher_module.PlatformTaskDispatcher._execute
        dispatcher_module.PlatformTaskDispatcher._execute = _execute_patch(self)

    def unpatch(self) -> None:
        import hecate.execution.task_dispatcher as dispatcher_module

        dispatcher_module.PlatformTaskDispatcher._execute = self._real

    async def __call__(self, db, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        if self.gate is not None:
            await self.gate.wait()
        return {"status": "succeeded", "content": self.content}


def _execute_patch(stub: _EntryStub):
    async def _execute(self, db, context, **kwargs: Any) -> dict[str, Any]:
        return await stub(db, **kwargs)

    return _execute


class _GatedEntry(_EntryStub):
    """Entry boundary that blocks until released (running-state tests)."""

    def __init__(self) -> None:
        super().__init__("late reply")
        self.gate = asyncio.Event()
        self.started = asyncio.Event()

    async def __call__(self, db, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        self.started.set()
        await self.gate.wait()
        return {"status": "succeeded", "content": self.content}


@pytest.fixture
async def harness(tmp_path):
    """File-backed SQLite with both engines plus seeded tenant and agent."""

    db_file = tmp_path / "task_control.db"
    async_engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")

    # WAL lets the async sessions' open read transactions coexist with the
    # seam store's independent write transactions on the same file.
    @event.listens_for(async_engine.sync_engine, "connect")
    def _wal_async(dbapi_conn, _record):
        dbapi_conn.execute("PRAGMA journal_mode=WAL")

    from hecate_durable.storage import SqlDurableStore

    from hecate.core.composition.durable_platform import to_sync_database_url

    store = SqlDurableStore(f"sqlite:///{db_file}", source="platform")
    store.create_schema()

    @event.listens_for(store.engine, "connect")
    def _wal_sync(dbapi_conn, _record):
        dbapi_conn.execute("PRAGMA journal_mode=WAL")

    async with async_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)

    from hecate.core.composition.durable_platform import DurableSuite

    suite = DurableSuite(
        store=store,
        recorder=store,
        ledger=store,
        backend="postgres",
        ledger_source="core",
    )

    async with session_factory() as db:
        db.add(OrganizationModel(id=ORG, name="org", slug=f"org-{ORG.hex[:12]}", owner_id=OWNER))
        db.add(WorkspaceModel(id=WS, org_id=ORG, name="ws", slug=f"ws-{WS.hex}"))
        db.add(WorkspaceModel(id=OTHER_WS, org_id=ORG, name="other", slug=f"ws-{OTHER_WS.hex}"))
        db.add(UserModel(id=OWNER, email="owner@example.com", hashed_password=uuid.uuid4().hex))
        from hecate.models.workspace_member import WorkspaceMemberModel, WorkspaceRole

        db.add(WorkspaceMemberModel(workspace_id=WS, user_id=OWNER, role=WorkspaceRole.EDITOR))
        agent = AgentModel(workspace_id=WS, name="task-agent")
        db.add(agent)
        await db.flush()
        version = AgentVersionModel(
            agent_id=agent.id, version=1, config_snapshot={"model": "stub"}, content_hash="a" * 64
        )
        db.add(version)
        await db.flush()
        db.add(
            AgentPrincipalModel(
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
        await db.commit()
        agent_id = agent.id

    yield {
        "session_factory": session_factory,
        "suite": suite,
        "agent_id": agent_id,
        "engine": async_engine,
        "store": store,
        "sync_url": to_sync_database_url(f"sqlite+aiosqlite:///{db_file}"),
    }

    await async_engine.dispose()
    store.dispose()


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


async def _submit(
    harness,
    db: AsyncSession,
    service: TaskControlService | None = None,
    **overrides: Any,
):
    svc = service or _service(harness, db)
    kwargs: dict[str, Any] = dict(
        workspace_id=WS,
        user_id=OWNER,
        goal="summarize the inventory",
        agent_id=harness["agent_id"],
        input={"messages": [{"role": "user", "content": "summarize"}]},
    )
    kwargs.update(overrides)
    return await svc.submit(**kwargs)


async def test_submit_wait_reaches_terminal_via_worker(harness):
    stub = _EntryStub("final answer")
    stub.patch()
    try:
        from hecate_durable.worker import DurableWorker

        worker = DurableWorker(harness["store"], _dispatcher(harness), leases=harness["store"].leases)
        async with harness["session_factory"]() as db:
            result = await _submit(harness, db, _service(harness, db, worker=worker), wait=True)
            assert result.lifecycle_state == "succeeded"

        task_uuid = uuid.UUID(result.task_ref.id)
        async with harness["session_factory"]() as db:
            detail = await _service(harness, db).get_task_detail(WS, task_uuid)
            assert detail["lifecycle_state"] == "succeeded"
            assert len(detail["runs"]) == 1
            assert detail["runs"][0]["projection"]["state"] == "succeeded"

            page = await _service(harness, db).read_run_events(WS, uuid.UUID(result.run_ref.id))
            assert page.events[-1].payload_schema_ref == RUN_TERMINAL
            sequences = [e.source_sequence for e in page.events]
            assert sequences == sorted(sequences) and len(set(sequences)) == len(sequences)
            for envelope in page.events:
                assert envelope.actor is not None and envelope.source is not None
    finally:
        stub.unpatch()


async def test_submit_idempotent_replay_returns_original(harness):
    stub = _EntryStub()
    stub.patch()
    try:
        async with harness["session_factory"]() as db:
            service = _service(harness, db)
            first = await _submit(harness, db, service, idempotency_key="key-1", wait=True)
            second = await _submit(harness, db, service, idempotency_key="key-1", wait=True)
            assert second.replayed is True
            assert second.task_ref == first.task_ref
            assert second.run_ref == first.run_ref

            detail = await _service(harness, db).get_task_detail(WS, uuid.UUID(first.task_ref.id))
            assert len(detail["runs"]) == 1  # no second execution minted
    finally:
        stub.unpatch()


async def test_concurrent_same_key_submissions_share_task_and_run(harness, monkeypatch):
    """Two request sessions converge on the same durable submission and registration."""
    from hecate.execution import task_control as task_control_module
    from hecate.execution.task_run_registry import TaskRunRegistry

    monkeypatch.setattr(task_control_module, "_spawn_background", lambda coro: coro.close())
    ready = asyncio.Barrier(2)
    original_create = TaskRunRegistry.create_task

    async def create_after_both_miss(self, **kwargs):
        await ready.wait()
        return await original_create(self, **kwargs)

    monkeypatch.setattr(TaskRunRegistry, "create_task", create_after_both_miss)

    async def submit():
        async with harness["session_factory"]() as db:
            return await _submit(harness, db, idempotency_key="concurrent-key", wait=False)

    first, second = await asyncio.wait_for(asyncio.gather(submit(), submit()), timeout=30)
    assert first.replayed != second.replayed
    assert first.task_ref == second.task_ref
    assert first.run_ref == second.run_ref
    async with harness["session_factory"]() as db:
        detail = await _service(harness, db).get_task_detail(WS, uuid.UUID(first.task_ref.id))
        assert len(detail["runs"]) == 1


async def test_submission_registration_preserves_integrity_error_without_winner(harness, monkeypatch):
    """A failed Run insert rolls back its Task and exposes the original integrity error."""
    from hecate.execution.task_run_registry import TaskRunRegistry
    from hecate.models.task import TaskModel

    error = IntegrityError(None, None, ValueError("invalid run insert"))

    async def fail_create_run(self, **kwargs):
        raise error

    monkeypatch.setattr(TaskRunRegistry, "create_run", fail_create_run)
    async with harness["session_factory"]() as db:
        with pytest.raises(IntegrityError) as caught:
            await _submit(harness, db, idempotency_key="invalid-run-insert")
    assert caught.value is error
    (durable_task,) = harness["store"].list_tasks()
    async with harness["session_factory"]() as db:
        assert await db.get(TaskModel, uuid.UUID(durable_task.task_ref.id)) is None


async def test_submission_replay_refuses_mismatched_run_binding(harness, monkeypatch):
    """An existing Run ID cannot substitute a different frozen backend binding."""
    from hecate.execution import task_control as task_control_module
    from hecate.execution.task_run_registry import TaskRunValidationError
    from hecate.models.run import RunModel

    monkeypatch.setattr(task_control_module, "_spawn_background", lambda coro: coro.close())
    async with harness["session_factory"]() as db:
        first = await _submit(harness, db, idempotency_key="conflicting-run-binding", wait=False)
        run = await db.get(RunModel, uuid.UUID(first.run_ref.id))
        assert run is not None
        run.backend_ref = {**run.backend_ref, "id": str(uuid.uuid4())}
        await db.commit()

    async with harness["session_factory"]() as db:
        with pytest.raises(TaskRunValidationError, match="registered run binding differs"):
            await _submit(harness, db, idempotency_key="conflicting-run-binding", wait=False)


async def test_submit_conflicting_replay_rejected(harness):
    stub = _EntryStub()
    stub.patch()
    try:
        async with harness["session_factory"]() as db:
            service = _service(harness, db)
            await _submit(harness, db, service, idempotency_key="key-2", goal="first goal", wait=True)
            with pytest.raises(SubmissionConflictError):
                await _submit(harness, db, service, idempotency_key="key-2", goal="different goal", wait=True)
    finally:
        stub.unpatch()


async def test_task_detail_projects_revision_from_durable_state(harness, monkeypatch):
    """The detail revision comes from the durable record read, never a guess.

    A submitted task carries its recorded revision so revision-bound commands
    can pin the page state; a platform task with no durable record projects
    ``None`` and callers must refuse to submit rather than invent one.
    """
    import hecate.execution.task_control as task_control_module

    # Keep the submitted task queued (no background dispatch contention).
    monkeypatch.setattr(task_control_module, "_spawn_background", lambda coro: coro.close())
    stub = _EntryStub()
    stub.patch()
    try:
        async with harness["session_factory"]() as db:
            service = _service(harness, db)
            submitted = await _submit(harness, db, service)
            detail = await service.get_task_detail(WS, uuid.UUID(submitted.task_ref.id))
            assert detail["lifecycle_state"] == "queued"
            assert isinstance(detail["revision"], int)
            assert detail["revision"] >= 0

            from hecate.contracts.execution.identity import IdentityChain, WorkloadIdentity
            from hecate.contracts.execution.references import deployment_ref
            from hecate.execution.task_run_registry import TaskRunRegistry

            deployment_id = (
                await db.execute(select(AgentDeploymentModel.id).where(AgentDeploymentModel.workspace_id == WS))
            ).scalar_one()
            chain = IdentityChain(
                initiator=str(OWNER),
                principal_id=str(harness["agent_id"]),
                workload=WorkloadIdentity(
                    deployment=deployment_ref("hecate", str(deployment_id)),
                    workload_id="hecate:revision-projection",
                ),
                audience="hecate:test",
            )
            orphan = await TaskRunRegistry(db).create_task(
                goal="no durable record",
                initiator_ref=chain.to_dict(),
                workspace_id=WS,
            )
            # The seam store's SQLite read path takes BEGIN IMMEDIATE; close
            # this session's flush transaction before handing control over.
            await db.commit()
            unrecorded = await service.get_task_detail(WS, orphan.id)
            assert unrecorded["lifecycle_state"] == "unrecorded"
            assert unrecorded["revision"] is None
    finally:
        stub.unpatch()


async def test_command_replay_authorizes_task_and_binds_request(harness):
    """A settled ID cannot disclose a foreign receipt or change command input."""
    from hecate.execution.task_control import TaskControlNotFoundError, TaskControlValidationError

    stub = _EntryStub()
    stub.patch()
    try:
        async with harness["session_factory"]() as db:
            service = _service(harness, db)
            submitted = await _submit(harness, db, service, wait=True)
            args = dict(
                workspace_id=WS,
                task_id=uuid.UUID(submitted.task_ref.id),
                kind=ControlCommandKind.CANCEL,
                issuer=str(OWNER),
                command_id="fixed-command",
            )
            first = await service.issue_command(**args)
            assert first.record.state is CommandState.REJECTED
            assert (await service.issue_command(**args)).record.command_id == "fixed-command"
            with pytest.raises(TaskControlNotFoundError):
                await service.issue_command(**{**args, "workspace_id": OTHER_WS})
            with pytest.raises(TaskControlValidationError):
                await service.issue_command(**{**args, "kind": ControlCommandKind.PAUSE})
            with pytest.raises(TaskControlValidationError):
                await service.issue_command(**{**args, "issuer": "someone-else"})
    finally:
        stub.unpatch()


async def test_managed_command_is_persisted_without_platform_side_effect(harness, monkeypatch):
    """Managed commands remain requested until the host returns an effect receipt."""

    import hecate.execution.task_control as task_control_module

    monkeypatch.setattr(task_control_module, "_spawn_background", lambda coro: coro.close())
    async with harness["session_factory"]() as db:
        service = _service(harness, db)
        submitted = await _submit(harness, db, service)
        enrollment = StandaloneEnrollmentModel(
            workspace_id=WS,
            host_identity_ref={"issuer_domain": "test", "id": "managed-host"},
            trust_root_ref={"issuer_domain": "test", "id": "managed-root"},
        )
        db.add(enrollment)
        await db.flush()
        db.add(
            ManagedDeliveryModel(
                enrollment_id=enrollment.id,
                workspace_id=WS,
                task_ref=submitted.task_ref.to_dict(),
                run_ref=submitted.run_ref.to_dict(),
                input_payload={},
                state="delivered",
                accepted_refs={
                    "task_ref": {"kind": "task", "issuer_domain": "managed-host", "id": "local-task"},
                    "run_ref": {"kind": "run", "issuer_domain": "managed-host", "id": "local-run"},
                },
            )
        )
        await db.commit()

        issued = await service.issue_command(
            workspace_id=WS,
            task_id=uuid.UUID(submitted.task_ref.id),
            kind=ControlCommandKind.CANCEL,
            issuer=str(OWNER),
            command_id="managed-cancel",
        )

        assert issued.record.state is CommandState.REQUESTED
        assert issued.detail == "command persisted for managed host delivery"
        assert harness["store"].get_task_state(submitted.task_ref).lifecycle_state is TaskLifecycleState.QUEUED
        assert harness["store"].get("managed-cancel").state is CommandState.REQUESTED


async def test_background_dispatch_via_worker_reconciles(harness, monkeypatch):
    """A queued task survives the submission process: a second worker picks it up.

    The submission-side background trigger is held (simulating a crash right
    after submit); a separate worker's reconcile must take over.
    """

    stub = _EntryStub("async reply")
    stub.patch()
    held: list[Any] = []

    import hecate.execution.task_control as task_control_module

    monkeypatch.setattr(task_control_module, "_spawn_background", held.append)
    try:
        async with harness["session_factory"]() as db:
            result = await _submit(harness, db)  # queued; trigger held
            assert result.lifecycle_state == "queued"
        assert held, "background trigger must have been scheduled"

        from hecate_durable.worker import DurableWorker

        reconciler = DurableWorker(harness["store"], _dispatcher(harness), leases=harness["store"].leases)
        assert await reconciler.reconcile() == 1

        async with harness["session_factory"]() as db:
            detail = await _service(harness, db).get_task_detail(WS, uuid.UUID(result.task_ref.id))
            assert detail["lifecycle_state"] == "succeeded"
            assert len(stub.calls) == 1
    finally:
        stub.unpatch()


async def test_cancel_running_stays_requested(harness):
    gated = _GatedEntry()
    gated.patch()

    try:
        from hecate_durable.worker import DurableWorker

        worker = DurableWorker(harness["store"], _dispatcher(harness), leases=harness["store"].leases)
        async with harness["session_factory"]() as db:
            service = _service(harness, db, worker=worker)
            result = await _submit(harness, db, service)  # dispatch via worker
            await gated.started.wait()

            issued = await _service(harness, db).issue_command(
                workspace_id=WS,
                task_id=uuid.UUID(result.task_ref.id),
                kind=ControlCommandKind.CANCEL,
                issuer=str(OWNER),
            )
            # HTTP-visible success is only a recorded request — never applied.
            assert issued.record.state is CommandState.REQUESTED
            assert "no cooperative abort channel" in (issued.detail or "")

            gated.gate.set()
        deadline = asyncio.get_running_loop().time() + 10
        state = "running"
        while asyncio.get_running_loop().time() < deadline:
            async with harness["session_factory"]() as db:
                detail = await _service(harness, db).get_task_detail(WS, uuid.UUID(result.task_ref.id))
                state = detail["lifecycle_state"]
            if state in ("succeeded", "failed", "cancelled"):
                break
            await asyncio.sleep(0.05)
        assert state == "succeeded"
    finally:
        gated.unpatch()


async def test_cancel_queued_applies_without_execution(harness, monkeypatch):
    stub = _EntryStub("should not run")
    stub.patch()
    held: list[Any] = []
    import hecate.execution.task_control as task_control_module

    monkeypatch.setattr(task_control_module, "_spawn_background", held.append)
    try:
        async with harness["session_factory"]() as db:
            result = await _submit(harness, db)  # queued, no worker bound
            issued = await _service(harness, db).issue_command(
                workspace_id=WS,
                task_id=uuid.UUID(result.task_ref.id),
                kind=ControlCommandKind.CANCEL,
                issuer=str(OWNER),
            )
            # The CAS applied the cancel immediately — nothing was executing.
            assert issued.record.state is CommandState.APPLIED
            detail = await _service(harness, db).get_task_detail(WS, uuid.UUID(result.task_ref.id))
            assert detail["lifecycle_state"] == "cancelled"
            assert stub.calls == []  # no execution ever started
    finally:
        stub.unpatch()


async def test_cancel_terminal_task_rejected(harness):
    stub = _EntryStub()
    stub.patch()
    try:
        async with harness["session_factory"]() as db:
            service = _service(harness, db)
            result = await _submit(harness, db, service, wait=True)
            issued = await _service(harness, db).issue_command(
                workspace_id=WS,
                task_id=uuid.UUID(result.task_ref.id),
                kind=ControlCommandKind.CANCEL,
                issuer=str(OWNER),
            )
            assert issued.record.state is CommandState.REJECTED
            assert "terminal" in (issued.detail or "")
    finally:
        stub.unpatch()


async def test_unsupported_command_kind_rejected(harness):
    stub = _EntryStub()
    stub.patch()
    try:
        async with harness["session_factory"]() as db:
            service = _service(harness, db)
            result = await _submit(harness, db, service, wait=True)
            issued = await _service(harness, db).issue_command(
                workspace_id=WS,
                task_id=uuid.UUID(result.task_ref.id),
                kind=ControlCommandKind.PAUSE,
                issuer=str(OWNER),
            )
            assert issued.record.state is CommandState.REJECTED
    finally:
        stub.unpatch()


async def test_expired_command_converges_on_read(harness, monkeypatch):
    gated = _GatedEntry()
    gated.patch()
    held: list[Any] = []
    import hecate.execution.task_control as task_control_module

    monkeypatch.setattr(task_control_module, "_spawn_background", held.append)
    try:
        past = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
        async with harness["session_factory"]() as db:
            service = _service(harness, db)
            result = await _submit(harness, db, service)  # queued
            issued = await _service(harness, db).issue_command(
                workspace_id=WS,
                task_id=uuid.UUID(result.task_ref.id),
                kind=ControlCommandKind.CANCEL,
                issuer=str(OWNER),
                expires_at=past,
            )
            record = await _service(harness, db).get_command(WS, issued.record.command_id)
            assert record.state is CommandState.EXPIRED
            assert harness["store"].get_task_state(result.task_ref).lifecycle_state is TaskLifecycleState.QUEUED
    finally:
        gated.unpatch()


async def test_events_workspace_isolation(harness):
    from hecate.execution.task_control import TaskControlNotFoundError

    stub = _EntryStub()
    stub.patch()
    try:
        async with harness["session_factory"]() as db:
            service = _service(harness, db)
            result = await _submit(harness, db, service, wait=True)
            with pytest.raises(TaskControlNotFoundError):
                await _service(harness, db).read_run_events(OTHER_WS, uuid.UUID(result.run_ref.id))
    finally:
        stub.unpatch()


async def test_events_pagination_resumes_by_cursor(harness):
    stub = _EntryStub()
    stub.patch()
    try:
        async with harness["session_factory"]() as db:
            service = _service(harness, db)
            result = await _submit(harness, db, service, wait=True)
            run_id = uuid.UUID(result.run_ref.id)

            # All governance facts use the outbox. A one-event page must
            # resume through state changes and end at one terminal event.
            first = await service.read_run_events(WS, run_id, limit=1)
            assert len(first.events) == 1
            assert first.events[-1].payload_schema_ref == TASK_SUBMITTED
            second = await service.read_run_events(WS, run_id, cursor=first.next_cursor, limit=100)
            assert second.events[-1].payload_schema_ref == RUN_TERMINAL
            complete = [*first.events, *second.events]
            assert len({e.event_id for e in complete}) == len(complete)
            assert sum(e.payload_schema_ref == RUN_TERMINAL for e in complete) == 1
            assert list((await service.read_run_events(WS, run_id, cursor=second.next_cursor)).events) == []
    finally:
        stub.unpatch()


async def test_pending_reconciliation_lists_tasks_and_actions(harness):
    async with harness["session_factory"]() as db:
        result = await _submit(harness, db)  # queued, nothing will run it
        t_ref = task_ref_of(uuid.UUID(result.task_ref.id))
        # Park it in reconciliation the way the worker's retry budget does.
        await asyncio.to_thread(
            harness["store"].apply_task_state,
            t_ref,
            TaskLifecycleState.RECONCILIATION_REQUIRED,
            extra_update={"dispatch_attempts": 5, "last_error": "boom"},
        )

        view = await _service(harness, db).pending_reconciliation(WS)
        assert view["ledger_source"] == "core"
        entry = next(item for item in view["tasks"] if item["task_ref"]["id"] == t_ref.id)
        assert entry["dispatch_attempts"] == 5
        other_view = await _service(harness, db).pending_reconciliation(OTHER_WS)
        assert other_view["tasks"] == []


async def test_pending_reconciliation_keeps_predecessor_actions_visible(harness):
    """M2-T1b §6.6: a successor run never hides the predecessor's pending writes.

    The projection must cover EVERY attempt (attempt order, deduped by the
    stable ledger identity), so an operator keeps seeing the original
    unknown write after the platform opened a successor run.
    """
    from hecate_durable.contracts.durable import ActionIntent, ActionOutcome, ActionOutcomeRecord
    from hecate_durable.contracts.references import BackendRef as DurableBackendRef
    from hecate_durable.contracts.references import RefKind as DurableRefKind
    from hecate_durable.contracts.tools import ToolSideEffectClass

    from hecate.models.agent_deployment import AgentDeploymentModel
    from hecate.models.run import RunModel

    async with harness["session_factory"]() as db:
        result = await _submit(harness, db)
        task_uuid = uuid.UUID(result.task_ref.id)
        t_ref = task_ref_of(task_uuid)
        await asyncio.to_thread(
            harness["store"].apply_task_state,
            t_ref,
            TaskLifecycleState.RECONCILIATION_REQUIRED,
        )
        deployment_id = (
            await db.execute(select(AgentDeploymentModel.id).where(AgentDeploymentModel.workspace_id == WS))
        ).scalar_one()
        base_attempt = (
            await db.execute(select(func.max(RunModel.attempt_no)).where(RunModel.task_id == task_uuid))
        ).scalar_one() or 0
        run_one = uuid.uuid4()
        run_two = uuid.uuid4()
        db.add(
            RunModel(
                id=run_one,
                task_id=task_uuid,
                deployment_id=deployment_id,
                attempt_no=base_attempt + 1,
                workspace_id=WS,
                issuer_domain="hecate",
                identity_chain={},
                backend_ref={"kind": "run", "issuer_domain": "hecate", "id": str(run_one)},
                origin="platform",
            )
        )
        db.add(
            RunModel(
                id=run_two,
                task_id=task_uuid,
                deployment_id=deployment_id,
                attempt_no=base_attempt + 2,
                workspace_id=WS,
                issuer_domain="hecate",
                identity_chain={},
                backend_ref={"kind": "run", "issuer_domain": "hecate", "id": str(run_two)},
                origin="platform",
            )
        )
        await db.commit()

        # The predecessor run's write was claimed but its outcome is unknown.
        predecessor_ref = DurableBackendRef(DurableRefKind.RUN, "hecate", str(run_one))
        execution_id = "exec-predecessor-1"
        await asyncio.to_thread(
            harness["store"].record_intent_ex,
            ActionIntent(
                action_key=execution_id,
                action_name="ship_order",
                arguments_digest="a" * 64,
                side_effect_class=ToolSideEffectClass.NON_IDEMPOTENT_WRITE,
            ),
            task_ref=t_ref,
            run_ref=predecessor_ref,
            session_id="sess-1",
            execution_id=execution_id,
            tool_call_id="tc-1",
        )
        await asyncio.to_thread(
            harness["store"].record_outcome_ex,
            ActionOutcomeRecord(
                action_key=execution_id,
                outcome=ActionOutcome.UNKNOWN,
                result_digest=None,
            ),
        )

        # An accepted retry can refer to the same stable action from a
        # successor, without taking away its original ledger ownership.
        await asyncio.to_thread(
            harness["store"].record_intent_ex,
            ActionIntent(execution_id, "ship_order", "a" * 64, ToolSideEffectClass.NON_IDEMPOTENT_WRITE),
            task_ref=t_ref,
            run_ref=DurableBackendRef(DurableRefKind.RUN, "hecate", str(run_two)),
            execution_id=execution_id,
        )
        view = await _service(harness, db).pending_reconciliation(WS)
        actions = view["actions"]
        assert actions, "the predecessor's unknown write must surface"
        first = actions[0]
        assert first["run_id"] == str(run_one), "the action is attributed to its owning run"
        assert first["execution_id"] == execution_id
        assert first["pending_reconciliation"] is True
        # Exactly ONE entry for the same stable action identity.
        assert [item["execution_id"] for item in actions].count(execution_id) == 1


async def test_durable_wait_and_wake(harness):
    """An execution that raises the wait signal parks the task; the token wakes it."""

    import hecate.execution.task_dispatcher as dispatcher_module
    from hecate.contracts.execution.durable import ControlCommandKind as Kind

    real = dispatcher_module.PlatformTaskDispatcher._execute

    async def waiting_execute(self, db, context, **kwargs):
        raise dispatcher_module.TaskWaitingSignalError(
            Kind.PROVIDE_INPUT, {"reason": "missing parameter"}, expires_in_seconds=3600
        )

    dispatcher_module.PlatformTaskDispatcher._execute = waiting_execute
    try:
        from hecate_durable.worker import DurableWorker

        worker = DurableWorker(harness["store"], _dispatcher(harness), leases=harness["store"].leases)
        async with harness["session_factory"]() as db:
            result = await _submit(harness, db, _service(harness, db, worker=worker), wait=True)
            assert result.lifecycle_state == "waiting_input"

            task_uuid = uuid.UUID(result.task_ref.id)
            detail = await _service(harness, db).get_task_detail(WS, task_uuid)
            wait = detail["wait"]
            assert wait["wake_kind"] == "provide_input"
            assert wait["consumed"] is False

            # Worker-deployment wiring: the wake requeues only; the durable
            # worker's cycle performs the re-dispatch (the inline spawn is
            # exercised by the workflow-callback API tests).
            # Wrong token is rejected.
            wrong = await _service(harness, db, worker=worker).issue_command(
                workspace_id=WS,
                task_id=task_uuid,
                kind=Kind.PROVIDE_INPUT,
                issuer=str(OWNER),
                detail_ns={"wait_token": "bogus"},
            )
            assert wrong.record.state is CommandState.REJECTED

            # The correct token wakes and requeues the task.
            ok = await _service(harness, db, worker=worker).issue_command(
                workspace_id=WS,
                task_id=task_uuid,
                kind=Kind.PROVIDE_INPUT,
                issuer=str(OWNER),
                detail_ns={"wait_token": wait["wait_token"]},
                payload={"answer": 42},
                payload_schema_ref="test:provide-input/0",
            )
            assert ok.record.state is CommandState.APPLIED
            detail = await _service(harness, db).get_task_detail(WS, task_uuid)
            assert detail["lifecycle_state"] == "queued"
            assert detail["wait"]["consumed"] is True

            # Token reuse is rejected.
            reuse = await _service(harness, db, worker=worker).issue_command(
                workspace_id=WS,
                task_id=task_uuid,
                kind=Kind.PROVIDE_INPUT,
                issuer=str(OWNER),
                detail_ns={"wait_token": wait["wait_token"]},
            )
            assert reuse.record.state is CommandState.REJECTED
    finally:
        dispatcher_module.PlatformTaskDispatcher._execute = real


async def test_committed_submission_recovers_missing_platform_records(harness, monkeypatch) -> None:
    """Crash after durable submit retains the original IDs and frozen identity."""
    from hecate_durable.worker import DurableWorker

    import hecate.execution.task_control as task_control_module
    import hecate.execution.task_registration as registration

    monkeypatch.setattr(task_control_module, "_spawn_background", lambda coro: coro.close())
    real = registration.ensure_submission_registration

    async def crash(*args, **kwargs):
        raise RuntimeError("crash after durable commit")

    monkeypatch.setattr(registration, "ensure_submission_registration", crash)
    async with harness["session_factory"]() as db:
        with pytest.raises(RuntimeError, match="crash after durable commit"):
            await _submit(harness, db, idempotency_key="crash-registration")
    monkeypatch.setattr(registration, "ensure_submission_registration", real)
    records = harness["store"].list_tasks()
    assert len(records) == 1
    task_ref = records[0].task_ref
    original = harness["store"].get_task_input(task_ref)
    stub = _EntryStub()
    stub.patch()
    try:
        worker = DurableWorker(harness["store"], _dispatcher(harness), leases=harness["store"].leases)
        assert await worker.reconcile() == 1
        async with harness["session_factory"]() as db:
            service = _service(harness, db)
            replay = await _submit(harness, db, service, idempotency_key="crash-registration")
            assert replay.task_ref == task_ref
            assert replay.run_ref.id == original["platform_run_id"]
            detail = await service.get_task_detail(WS, uuid.UUID(task_ref.id))
            assert len(detail["runs"]) == 1
    finally:
        stub.unpatch()


async def test_stale_expected_revision_rejects_cancel_without_effect(harness, monkeypatch) -> None:
    import hecate.execution.task_control as task_control_module

    monkeypatch.setattr(task_control_module, "_spawn_background", lambda coro: coro.close())
    async with harness["session_factory"]() as db:
        service = _service(harness, db)
        result = await _submit(harness, db, service)
        harness["store"].apply_task_state(result.task_ref, TaskLifecycleState.RUNNING, expected_revision=0)
        harness["store"].apply_task_state(result.task_ref, TaskLifecycleState.WAITING_INPUT, expected_revision=1)
        issued = await service.issue_command(
            workspace_id=WS,
            task_id=uuid.UUID(result.task_ref.id),
            kind=ControlCommandKind.CANCEL,
            issuer=str(OWNER),
            expected_revision=0,
        )
        assert issued.record.state is CommandState.REJECTED
        assert harness["store"].get_task_state(result.task_ref).lifecycle_state is TaskLifecycleState.WAITING_INPUT


async def test_bare_background_dispatch_opens_a_private_session(harness, monkeypatch):
    """Without a worker or a session factory, a background dispatch never
    drives the caller's request session.

    The bare fallback used to reuse ``self._db`` — the spawning request's
    session — so the request's teardown commit raced the dispatch's SQL on
    that shared session ("prepared" state), stranding RUNNING tasks behind
    the workflow-callback wakes. The background trigger must open its own
    session on the same engine instead.
    """
    import hecate.execution.task_control as task_control_module

    held: list[Any] = []
    monkeypatch.setattr(task_control_module, "_spawn_background", held.append)
    stub = _EntryStub("background reply")
    stub.patch()
    try:
        async with harness["session_factory"]() as db:
            service = TaskControlService(
                db,
                store=harness["suite"].store,
                recorder=harness["suite"].recorder,
                backend="postgres",
                ledger_source="core",
                dispatcher=_dispatcher(harness),
            )
            captured: dict[str, Any] = {}

            async def _capture(t_ref, *, db=None):
                captured["db"] = db

            monkeypatch.setattr(service, "_dispatch_now", _capture)
            result = await _submit(harness, db, service)
            assert result.lifecycle_state == "queued"
            assert held, "background trigger must have been scheduled"
            await held[0]
            assert captured["db"] is not None
            assert captured["db"] is not db  # never the caller's session
            assert captured["db"].bind is db.bind  # same engine, private session
    finally:
        stub.unpatch()


@pytest.mark.parametrize("terminal_state", [TaskLifecycleState.FAILED, TaskLifecycleState.CANCELLED])
async def test_pending_reconciliation_keeps_claimed_write_after_task_failed(harness, terminal_state):
    """A task terminal state must not conceal an unresolved external write."""
    from hecate_durable.contracts.durable import ActionIntent, ActionOutcome, ActionOutcomeRecord
    from hecate_durable.contracts.tools import ToolSideEffectClass

    from hecate.execution.task_dispatcher import run_row_ref
    from hecate.models.run import RunModel

    async with harness["session_factory"]() as db:
        result = await _submit(harness, db)
        task_id = uuid.UUID(result.task_ref.id)
        task_ref = task_ref_of(task_id)
        run = await db.scalar(select(RunModel).where(RunModel.task_id == task_id, RunModel.workspace_id == WS))
        assert run is not None
        action_key = "claimed-write-without-receipt"
        store = harness["store"]
        await asyncio.to_thread(
            store.record_intent_ex,
            ActionIntent(
                action_key=action_key,
                action_name="ship_order",
                arguments_digest="a" * 64,
                side_effect_class=ToolSideEffectClass.NON_IDEMPOTENT_WRITE,
            ),
            task_ref=task_ref,
            run_ref=run_row_ref(run),
            execution_id=action_key,
        )
        claim, token = await asyncio.to_thread(store.claim_ex, action_key, holder="original-worker")
        assert claim.claimed
        assert token is not None
        await asyncio.to_thread(
            store.apply_task_state,
            task_ref,
            terminal_state,
            extra_update={"last_error": "authority_revoked"},
        )
        assert (await asyncio.to_thread(store.recovery, action_key)).pending_reconciliation

        view = await _service(harness, db).pending_reconciliation(WS)
        actions = [(row["action_key"], row["run_id"]) for row in view["actions"]]
        assert actions == [(action_key, str(run.id))]

        assert view["tasks"][0]["lifecycle_state"] == terminal_state.value
        assert view["tasks"][0]["last_error"] == "authority_revoked"
        assert "claim_token" not in view["actions"][0]
        assert "result_payload" not in view["actions"][0]
        assert (await _service(harness, db).pending_reconciliation(OTHER_WS))["actions"] == []

        await asyncio.to_thread(
            store.record_outcome_ex,
            ActionOutcomeRecord(action_key=action_key, outcome=ActionOutcome.SUCCEEDED),
            claim_token=token,
            result_payload={"private": "test result"},
        )
        settled = await _service(harness, db).pending_reconciliation(WS)
        assert settled["actions"] == []
        assert settled["tasks"] == []


async def test_pending_reconciliation_ignores_intent_reads_replayable_claims_and_definite_failures(harness):
    """Only unconfirmed external effects appear in the operational projection."""
    from hecate_durable.contracts.durable import ActionIntent, ActionOutcome, ActionOutcomeRecord
    from hecate_durable.contracts.tools import ToolSideEffectClass

    from hecate.execution.task_dispatcher import run_row_ref
    from hecate.models.run import RunModel

    async with harness["session_factory"]() as db:
        result = await _submit(harness, db)
        task_id = uuid.UUID(result.task_ref.id)
        run = await db.scalar(select(RunModel).where(RunModel.task_id == task_id, RunModel.workspace_id == WS))
        assert run is not None
        store = harness["store"]
        for key, effect, should_claim in (
            ("intent-only", ToolSideEffectClass.NON_IDEMPOTENT_WRITE, False),
            ("read", ToolSideEffectClass.READONLY, True),
            ("replayable", ToolSideEffectClass.IDEMPOTENT_WRITE, True),
            ("known-failure", ToolSideEffectClass.NON_IDEMPOTENT_WRITE, True),
            ("known-success", ToolSideEffectClass.NON_IDEMPOTENT_WRITE, True),
        ):
            await asyncio.to_thread(
                store.record_intent_ex,
                ActionIntent(key, "example", "a" * 64, effect),
                task_ref=task_ref_of(task_id),
                run_ref=run_row_ref(run),
            )
            if should_claim:
                assert (await asyncio.to_thread(store.claim, key)).claimed
        await asyncio.to_thread(store.record_outcome, ActionOutcomeRecord("known-failure", ActionOutcome.FAILED))
        await asyncio.to_thread(store.record_outcome, ActionOutcomeRecord("known-success", ActionOutcome.SUCCEEDED))
        await asyncio.to_thread(store.apply_task_state, task_ref_of(task_id), TaskLifecycleState.RUNNING)
        await asyncio.to_thread(store.apply_task_state, task_ref_of(task_id), TaskLifecycleState.SUCCEEDED)

        view = await _service(harness, db).pending_reconciliation(WS)
        assert view["actions"] == []
        assert view["tasks"] == []


async def test_pending_reconciliation_distinguishes_unavailable_ledger(harness, monkeypatch):
    """An unavailable ledger is an error rather than a clean operator view."""
    from sqlalchemy.exc import OperationalError

    from hecate.execution.reconciliation_projection import ReconciliationLedgerUnavailableError

    def unavailable(*args, **kwargs):
        raise OperationalError(None, None, OSError("test database unavailable"))

    async with harness["session_factory"]() as db:
        service = _service(harness, db)
        assert (await service.pending_reconciliation(WS))["actions"] == []
        monkeypatch.setattr(harness["store"], "list_pending_reconciliation_actions", unavailable)
        with pytest.raises(ReconciliationLedgerUnavailableError):
            await service.pending_reconciliation(WS)
