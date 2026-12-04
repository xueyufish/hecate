"""Outbox relay projection tests (step6 worker change).

The durable event log is the authoritative outbox; the platform read model
(``platform_events``) is fed by the relay. These tests run a real
``OutboxRelay`` with the platform projector against one file-backed SQLite
database holding both schemas: governance events committed with the seam
state writes must appear in the read model exactly once, workspace-scoped,
with re-sequenced monotonic streams — and a relay outage loses nothing.
"""

from __future__ import annotations

import uuid

import pytest
from hecate_durable.storage import SqlDurableStore
from hecate_durable.worker import OutboxRelay
from sqlalchemy import delete
from sqlalchemy import event as sa_event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from hecate.contracts.execution.durable import IdempotencyKey, TaskLifecycleState
from hecate.contracts.execution.references import BackendRef, RefKind, run_ref, task_ref
from hecate.core.database import Base
from hecate.execution.event_relay import PlatformOutboxProjector
from hecate.execution.governance_events import TASK_STATE_CHANGED, TASK_SUBMITTED, PlatformEventService
from hecate.models.platform_event import PlatformEventModel

WS = uuid.uuid4()


@pytest.fixture
async def env(tmp_path):
    db_file = tmp_path / "relay.db"
    dsn = f"sqlite:///{db_file}"
    async_engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")

    @sa_event.listens_for(async_engine.sync_engine, "connect")
    def _wal_async(dbapi_conn, _record):
        dbapi_conn.execute("PRAGMA journal_mode=WAL")

    store = SqlDurableStore(dsn, source="platform")

    @sa_event.listens_for(store.engine, "connect")
    def _wal_sync(dbapi_conn, _record):
        dbapi_conn.execute("PRAGMA journal_mode=WAL")

    store.create_schema()
    async with async_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)

    t = task_ref("host", "relay-task")
    r = run_ref("host", "relay-run")
    store.submit_task(
        key=IdempotencyKey(key="relay-key", subject="s", workspace=str(WS), request_digest="d" * 8),
        task_ref=t,
        run_ref=r,
        input_payload={"goal": "relay", "workspace_id": str(WS)},
    )
    store.apply_task_state(t, TaskLifecycleState.RUNNING)
    store.apply_task_state(t, TaskLifecycleState.FAILED)

    yield {"store": store, "session_factory": session_factory, "engine": async_engine}

    await async_engine.dispose()
    store.dispose()


async def test_governance_events_project_once_with_resequencing(env):
    projector = PlatformOutboxProjector(env["store"], env["session_factory"])
    relay = OutboxRelay(env["store"].session_factory, projector, relay_key="test")

    projected = await relay.pump_once()
    assert projected == 3  # submitted + two state transitions
    assert await relay.pump_once() == 0  # idempotent: no double projection

    async with env["session_factory"]() as db:
        page = await PlatformEventService(db).read_run_events(
            BackendRef(RefKind.RUN, "host", "relay-run"), workspace_id=WS
        )
        schemas = [e.payload_schema_ref for e in page.events]
        assert schemas[0] == TASK_SUBMITTED
        assert TASK_STATE_CHANGED in schemas
        sequences = [e.source_sequence for e in page.events]
        assert sequences == sorted(sequences) and len(set(sequences)) == len(sequences)


async def test_relay_outage_then_recovery_projects_everything(env):
    projector = PlatformOutboxProjector(env["store"], env["session_factory"])

    class FlakyProjector:
        def __init__(self, inner) -> None:
            self.inner = inner
            self.down = True

        async def __call__(self, envelope: dict) -> None:
            if self.down:
                raise RuntimeError("read model down")
            await self.inner(envelope)

    flaky = FlakyProjector(projector)
    relay = OutboxRelay(env["store"].session_factory, flaky, relay_key="test", max_consecutive_failures=50)
    assert await relay.pump_once() == 0  # outage: nothing projected, nothing lost
    flaky.down = False
    assert await relay.pump_once() == 3  # full recovery
    async with env["session_factory"]() as db:
        page = await PlatformEventService(db).read_run_events(
            BackendRef(RefKind.RUN, "host", "relay-run"), workspace_id=WS
        )
        assert len(list(page.events)) == 3


async def test_relay_retries_after_projection_commits_before_acknowledgement(env):
    """Replay the committed event when the relay could not acknowledge it."""
    store = env["store"]
    projector = PlatformOutboxProjector(store, env["session_factory"])
    attempts = []

    async def interrupt_after_first_projection(envelope: dict) -> None:
        attempts.append(envelope["event_id"])
        await projector(envelope)
        if len(attempts) == 1:
            raise RuntimeError("interrupted before acknowledging durable cursor")

    ref = BackendRef(RefKind.RUN, "host", "relay-run")
    relay = OutboxRelay(store.session_factory, interrupt_after_first_projection, relay_key="ack-retry")
    assert await relay.pump_once() == 0
    async with env["session_factory"]() as db:
        service = PlatformEventService(db)
        committed = (await service.read_run_events(ref, workspace_id=WS)).events
        assert len(committed) == 1
        assert not (await service.read_run_events(ref, workspace_id=uuid.uuid4())).events

    assert await relay.pump_once() == 3
    assert await relay.pump_once() == 0
    assert attempts[0] == attempts[1]
    async with env["session_factory"]() as db:
        page = await PlatformEventService(db).read_run_events(ref, workspace_id=WS)
        assert len({event.event_id for event in page.events}) == len(page.events) == 3
        assert page.events[0].event_id == committed[0].event_id
        assert page.events[0].source_sequence == committed[0].source_sequence


async def test_durable_governance_projection_can_be_rebuilt(env):
    """Replay a Durable event family into a fresh read model."""
    store = env["store"]
    sessions = env["session_factory"]
    projector = PlatformOutboxProjector(store, sessions)
    ref = BackendRef(RefKind.RUN, "host", "relay-run")
    assert await OutboxRelay(store.session_factory, projector, relay_key="initial").pump_once() == 3

    async with sessions() as db:
        original = (await PlatformEventService(db).read_run_events(ref, workspace_id=WS)).events
        await db.execute(delete(PlatformEventModel).where(PlatformEventModel.workspace_id == WS))
        await db.commit()

    assert await OutboxRelay(store.session_factory, projector, relay_key="rebuild").pump_once() == 3
    async with sessions() as db:
        rebuilt = (await PlatformEventService(db).read_run_events(ref, workspace_id=WS)).events
        assert [(item.event_id, item.source_sequence, item.payload) for item in rebuilt] == [
            (item.event_id, item.source_sequence, item.payload) for item in original
        ]


async def test_acceptance_terminal_projects_once_through_outage(env):
    """The acceptance-bearing terminal event survives a projection outage once.

    The terminal state commit (with the delivery result and acceptance
    record) is authoritative and already durable; the relay outage only
    delays the read model. Recovery projects the run_terminal event exactly
    once, with the acceptance facts byte-identical to the committed record.
    """
    store = env["store"]
    t2 = task_ref("host", "relay-acceptance-task")
    r2 = run_ref("host", "relay-acceptance-run")
    store.submit_task(
        key=IdempotencyKey(key="relay-acceptance-key", subject="s", workspace=str(WS), request_digest="e" * 8),
        task_ref=t2,
        run_ref=r2,
        input_payload={"goal": "acceptance", "workspace_id": str(WS)},
    )
    acceptance = {
        "checker_version": "delivery-acceptance/1",
        "version": 2,
        "declaration_sha256": "a" * 64,
        "status": "passed",
        "checks": [{"kind": "content_contains", "status": "passed"}],
        "content_sha256": "b" * 64,
        "final_decision": {"decision_step_id": "agent-turn-000002", "content_digest": "c" * 64},
    }
    outcome = {"status": "succeeded", "content": '{"answer": "ok"}', "acceptance": acceptance}
    store.apply_task_state(t2, TaskLifecycleState.RUNNING)
    store.apply_task_state(
        t2,
        TaskLifecycleState.SUCCEEDED,
        extra_update={"result": outcome},
        terminal_payload=outcome,
    )

    projector = PlatformOutboxProjector(store, env["session_factory"])

    class FlakyProjector:
        def __init__(self, inner) -> None:
            self.inner = inner
            self.down = True

        async def __call__(self, envelope: dict) -> None:
            if self.down:
                raise RuntimeError("read model down")
            await self.inner(envelope)

    flaky = FlakyProjector(projector)
    relay = OutboxRelay(store.session_factory, flaky, relay_key="acceptance", max_consecutive_failures=50)
    assert await relay.pump_once() == 0  # outage: the terminal fact waits
    flaky.down = False
    # Both tasks fully project: the fixture task (3) plus this task's
    # submitted + state transitions + the acceptance-bearing run_terminal.
    assert await relay.pump_once() == 6
    assert await relay.pump_once() == 1
    assert await relay.pump_once() == 0  # nothing projects twice

    async with env["session_factory"]() as db:
        page = await PlatformEventService(db).read_run_events(
            BackendRef(RefKind.RUN, "host", "relay-acceptance-run"), workspace_id=WS
        )
        terminals = [e for e in page.events if e.payload_schema_ref == "hecate.platform.run_terminal/0"]
        assert len(terminals) == 1
        assert terminals[0].payload["acceptance"] == acceptance
        assert terminals[0].payload["content"] == '{"answer": "ok"}'


# --- run terminal projection convergence (M1-T3 / B review P1) -------------


async def _seed_platform_run(env, *, projection: dict | None) -> tuple[uuid.UUID, uuid.UUID]:
    """One platform Task + Run pair with a UUID id, mirroring the
    dispatcher's registration; ``projection`` presets the stored view.
    Returns ``(workspace_id, run_id)``."""
    from hecate.contracts.execution.identity import IdentityChain, WorkloadIdentity
    from hecate.contracts.execution.references import deployment_ref
    from hecate.execution.task_run_registry import TaskRunRegistry
    from hecate.models.agent import AgentModel
    from hecate.models.agent_deployment import AccessMode, AgentDeploymentModel, BackendType
    from hecate.models.agent_principal import AgentPrincipalModel
    from hecate.models.agent_version import AgentVersionModel
    from hecate.models.organization import OrganizationModel
    from hecate.models.user import UserModel
    from hecate.models.workspace import WorkspaceModel

    async with env["session_factory"]() as db:
        suffix = uuid.uuid4().hex[:8]
        owner = UserModel(email=f"relay-{suffix}@example.com", hashed_password=uuid.uuid4().hex)
        db.add(owner)
        await db.flush()
        org = OrganizationModel(name=f"relay-org-{suffix}", slug=f"relay-org-{suffix}", owner_id=owner.id)
        db.add(org)
        await db.flush()
        ws = WorkspaceModel(org_id=org.id, name=f"relay-ws-{suffix}", slug=f"relay-ws-{suffix}")
        db.add(ws)
        await db.flush()
        agent = AgentModel(workspace_id=ws.id, name=f"agent-{suffix}")
        db.add(agent)
        await db.flush()
        version = AgentVersionModel(
            agent_id=agent.id,
            version=1,
            config_snapshot={"model": "stub"},
            content_hash="a" * 64,
        )
        db.add(version)
        await db.flush()
        db.add(
            AgentPrincipalModel(
                id=agent.id,
                agent_id=agent.id,
                workspace_id=ws.id,
                organization_id=org.id,
                owner_user_id=owner.id,
            )
        )
        await db.flush()
        deployment = AgentDeploymentModel(
            agent_id=agent.id,
            agent_version_id=version.id,
            workspace_id=ws.id,
            backend_type=BackendType.BUILTIN,
            access_mode=AccessMode.IN_PROCESS,
            issuer_domain="hecate",
            capability_snapshot={},
            axes_harness="hecate",
            axes_environment="none",
            axes_tool_execution="hecate_gateway",
        )
        db.add(deployment)
        await db.flush()

        chain = IdentityChain(
            initiator=str(owner.id),
            principal_id=str(agent.id),
            workload=WorkloadIdentity(
                deployment=deployment_ref("hecate", str(deployment.id)),
                workload_id="workload-1",
            ),
            audience="enterprise-tools",
        )
        registry = TaskRunRegistry(db)
        task = await registry.create_task(goal="relay-terminal", initiator_ref=chain.to_dict(), workspace_id=ws.id)
        run = await registry.create_run(
            task_id=task.id,
            workspace_id=ws.id,
            deployment_id=deployment.id,
            identity_chain=chain,
            backend_run_ref=BackendRef(RefKind.RUN, "backend", "br-1"),
        )
        if projection is not None:
            await registry.update_projection(run.id, ws.id, projection=projection)
        await db.commit()
        return ws.id, run.id


async def _emit_terminal(env, workspace_id: uuid.UUID, run_id: uuid.UUID) -> None:
    """Commit a durable terminal whose run linkage carries the platform run id."""
    store = env["store"]
    payload_workspace = str(workspace_id)
    t = task_ref("host", f"terminal-task-{run_id}")
    r = run_ref("hecate", str(run_id))
    store.submit_task(
        key=IdempotencyKey(key=f"terminal-{run_id}", subject="s", workspace=payload_workspace, request_digest="d" * 8),
        task_ref=t,
        run_ref=r,
        input_payload={"goal": "terminal", "workspace_id": payload_workspace},
    )
    store.apply_task_state(t, TaskLifecycleState.RUNNING)
    store.apply_task_state(
        t,
        TaskLifecycleState.SUCCEEDED,
        terminal_payload={"status": "succeeded", "content": "ok"},
    )


@pytest.fixture
def run_updates(env):
    """Record persisted SQL updates to the platform Run table."""
    updates: list[str] = []

    @sa_event.listens_for(env["engine"].sync_engine, "before_cursor_execute")
    def record_update(_conn, _cursor, statement, _parameters, _context, _executemany):
        if statement.startswith("UPDATE runs SET "):
            updates.append(statement)

    return updates


async def test_relay_replay_skips_converged_terminal_projection(env, run_updates):
    """After the dispatcher's direct write, the relay replay performs NO
    second projection write: identical facts stay read-only."""
    from hecate.execution.task_run_registry import TaskRunRegistry

    workspace_id, run_id = await _seed_platform_run(
        env,
        projection={"state": "succeeded", "error": None, "error_category": None, "result_preview": "ok"},
    )
    await _emit_terminal(env, workspace_id, run_id)

    run_updates.clear()
    relay = OutboxRelay(env["store"].session_factory, PlatformOutboxProjector(env["store"], env["session_factory"]))
    assert await relay.pump_once() >= 1

    assert run_updates == [], "a converged terminal projection must not be written again"
    async with env["session_factory"]() as db:
        run = await TaskRunRegistry(db).get_run(run_id, workspace_id)
        assert run.projection["state"] == "succeeded"


async def test_relay_replay_converges_interrupted_terminal_projection(env, run_updates):
    """A dispatcher crash between the durable commit and its projection
    write is healed by the relay: divergent facts converge exactly once."""
    from hecate.execution.task_run_registry import TaskRunRegistry

    workspace_id, run_id = await _seed_platform_run(env, projection={"state": "running"})
    await _emit_terminal(env, workspace_id, run_id)

    run_updates.clear()
    relay = OutboxRelay(env["store"].session_factory, PlatformOutboxProjector(env["store"], env["session_factory"]))
    assert await relay.pump_once() >= 1

    assert len(run_updates) == 1, "the interrupted write converges exactly once"
    async with env["session_factory"]() as db:
        run = await TaskRunRegistry(db).get_run(run_id, workspace_id)
        assert run.projection == {
            "state": "succeeded",
            "error": None,
            "error_category": None,
            "result_preview": "ok",
        }


async def test_stale_dispatcher_skips_terminal_projection_applied_by_relay(env, run_updates):
    """The dispatcher refreshes its cached Run before comparing terminal facts."""
    from hecate.execution.task_run_registry import TaskRunRegistry

    workspace_id, run_id = await _seed_platform_run(env, projection={"state": "running"})
    await _emit_terminal(env, workspace_id, run_id)
    run_updates.clear()

    async with env["session_factory"]() as dispatch_db:
        registry = TaskRunRegistry(dispatch_db)
        run = await registry.get_run(run_id, workspace_id)
        relay = OutboxRelay(env["store"].session_factory, PlatformOutboxProjector(env["store"], env["session_factory"]))
        assert await relay.pump_once() >= 1
        assert run.projection == {"state": "running"}
        await registry.converge_terminal_projection(
            run_id, workspace_id, state="succeeded", outcome={"status": "succeeded", "content": "ok"}
        )
        await dispatch_db.commit()
        assert run.projection["state"] == "succeeded"
    assert len(run_updates) == 1
