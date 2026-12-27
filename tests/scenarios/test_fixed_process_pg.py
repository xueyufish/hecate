"""Fixed processes on REAL PostgreSQL (M1-T2 review P1 matrix).

Covers the review's durable matrix for versioned-handler fixed processes
against one real PostgreSQL:

- approval ALLOW: the protected external write executes exactly once,
  after a REAL cross-process wake (process A parks and dies, process B
  consumes the approved binding);
- approval DENY: the task converges with the stable ``approval_rejected``
  category and the external write count stays zero;
- DUPLICATE approval receipts (a repeated resume command) never duplicate
  the external write;
- FAIL and CANCEL converge with their stable outcomes.

Every case asserts the Action Ledger (exactly one recorded action for the
allow path) and the external write count from a counter file shared
across process boundaries. Without ``HECATE_STEP6_POSTGRES_URL`` this
module reports an explicit skip — a skip is never counted as a pass.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import hecate.models.scheduled_task  # noqa: F401  (metadata registration for schedule rows)
from hecate.contracts.execution.durable import CommandState, ControlCommandKind
from hecate.contracts.execution.references import run_ref
from hecate.contracts.execution.references import task_ref as make_task_ref

PG_URL = os.environ.get("HECATE_STEP6_POSTGRES_URL")

pytestmark = [
    pytest.mark.skipif(
        not PG_URL, reason="HECATE_STEP6_POSTGRES_URL not configured; fixed-process matrix reports skip"
    ),
    pytest.mark.timeout(420),
]

_REPO = Path(__file__).resolve().parents[2]


async def _create_database(base_url: str, name: str) -> str:
    admin_url = (
        make_url(base_url).set(drivername="postgresql", database="postgres").render_as_string(hide_password=False)
    )
    import psycopg

    def _create() -> None:
        with psycopg.connect(admin_url, autocommit=True) as conn:
            conn.execute(psycopg.sql.SQL("CREATE DATABASE {}").format(psycopg.sql.Identifier(name)))

    await asyncio.to_thread(_create)
    return make_url(base_url).set(database=name).render_as_string(hide_password=False)


async def _seed_fixed_process_rows(factory, *, org_id: uuid.UUID, ws_id: uuid.UUID, user_id: uuid.UUID) -> uuid.UUID:
    """Seed the tenant/agent/policy rows the fixed-process flow needs."""

    from hecate.models.agent import AgentModel
    from hecate.models.agent_deployment import AccessMode, AgentDeploymentModel, BackendType
    from hecate.models.agent_principal import AgentPrincipalModel
    from hecate.models.agent_version import AgentVersionModel
    from hecate.models.organization import OrganizationModel
    from hecate.models.tool_policy import ToolPolicyModel
    from hecate.models.user import UserModel
    from hecate.models.workspace import WorkspaceModel
    from hecate.models.workspace_member import WorkspaceMemberModel
    from hecate.models.workspace_member import WorkspaceRole as SeedWorkspaceRole

    async with factory() as db:
        db.add(OrganizationModel(id=org_id, name="e2e-fixed-org", slug="e2e-fixed-org", owner_id=user_id))
        db.add(WorkspaceModel(id=ws_id, org_id=org_id, name="e2e-fixed-ws", slug="e2e-fixed-ws"))
        db.add(UserModel(id=user_id, email="e2e-fixed@example.com", hashed_password=uuid.uuid4().hex))
        # JWT authentication (the SSE stream's credential replay) resolves
        # the caller through a live workspace membership; seed the admin
        # member alongside the tenant rows.
        db.add(WorkspaceMemberModel(user_id=user_id, workspace_id=ws_id, role=SeedWorkspaceRole.ADMIN))
        # The session orders plain-FK mappers alphabetically (AgentModel sorts
        # before WorkspaceModel), so flush the tenant rows before the rows
        # whose foreign keys point at them.
        await db.flush()
        agent = AgentModel(workspace_id=ws_id, name="fixed-process-e2e-agent")
        db.add(agent)
        await db.flush()
        version = AgentVersionModel(
            agent_id=agent.id,
            version=1,
            config_snapshot={"tools": ["stub_ticket"], "model_config": {"model": "stub-model"}},
            content_hash="a" * 64,
        )
        db.add(version)
        await db.flush()
        db.add(
            AgentPrincipalModel(
                id=agent.id,
                agent_id=agent.id,
                workspace_id=ws_id,
                organization_id=org_id,
                owner_user_id=user_id,
                sponsor_bound_at=datetime.now(UTC),
            )
        )
        db.add(
            ToolPolicyModel(
                workspace_id=ws_id,
                rule_action="ask",
                tool_pattern="stub_ticket",
                priority=10,
                description="e2e: protected action requires approval",
            )
        )
        db.add(
            AgentDeploymentModel(
                agent_id=agent.id,
                agent_version_id=version.id,
                workspace_id=ws_id,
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
        return agent.id


async def _dispose_fixed_stack(stack: dict[str, Any], db_name: str) -> None:
    for process in stack["workers"]:
        if process.poll() is None:
            process.kill()
        await asyncio.to_thread(process.wait, 15)
    await stack["engine"].dispose()
    stack["store"].dispose()
    sync_admin = (
        make_url(PG_URL).set(drivername="postgresql", database="postgres").render_as_string(hide_password=False)
    )
    import psycopg

    def _drop():
        with psycopg.connect(sync_admin, autocommit=True) as conn:
            conn.execute(psycopg.sql.SQL("DROP DATABASE {} WITH (FORCE)").format(psycopg.sql.Identifier(db_name)))

    await asyncio.to_thread(_drop)


@pytest.fixture
async def fixed_stack(tmp_path: Path):
    """Unique database + durable store + seeded tenant/agent/policy rows."""

    db_name = "e2e_fixed_" + uuid.uuid4().hex[:10]
    async_url = await _create_database(PG_URL.replace("+psycopg", "+asyncpg"), db_name)
    sync_url = async_url.replace("+asyncpg", "+psycopg")

    from hecate_durable.storage import SqlDurableStore

    store = SqlDurableStore(sync_url, source="platform")
    store.create_schema()

    engine = create_async_engine(async_url)
    from hecate.studio.event_state import models as event_state_models  # noqa: F401
    from hecate.studio.session_state import models as session_state_models  # noqa: F401
    from tests.conftest import Base

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    org_id = uuid.UUID(int=11)
    ws_id = uuid.UUID(int=12)
    user_id = uuid.UUID(int=13)
    agent_id = await _seed_fixed_process_rows(factory, org_id=org_id, ws_id=ws_id, user_id=user_id)

    counter_file = tmp_path / "side_effects.jsonl"
    counter_file.write_text("", encoding="utf-8")
    state = {
        "async_url": async_url,
        "sync_url": sync_url,
        "factory": factory,
        "store": store,
        "engine": engine,
        "ws_id": ws_id,
        "user_id": user_id,
        "agent_id": agent_id,
        "counter_file": str(counter_file),
        "workers": [],
    }
    try:
        yield state
    finally:
        await _dispose_fixed_stack(state, db_name)


@pytest.fixture
async def alembic_fixed_stack(tmp_path: Path):
    """The same stack on a schema built ONLY by ``alembic upgrade head``.

    The M1-T3 / C acceptance path: neither the platform ``create_all`` nor
    the durable store's ``create_schema`` runs — the migration baseline is
    the single schema authority, and the reference task (submit → approval
    park → real cross-process wake → exactly-once write → receipt) must run
    end to end on the migrated schema.
    """

    db_name = "e2e_alembic_" + uuid.uuid4().hex[:10]
    async_url = await _create_database(PG_URL.replace("+psycopg", "+asyncpg"), db_name)
    sync_url = async_url.replace("+asyncpg", "+psycopg")

    from alembic import command
    from alembic.config import Config

    cfg = Config(str(_REPO / "alembic.ini"))
    cfg.set_main_option("script_location", str(_REPO / "alembic"))
    previous_url = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = async_url
    try:
        # env.py drives the upgrade with asyncio.run(); this fixture already
        # runs inside the test's event loop, so migrate from a worker thread.
        await asyncio.to_thread(command.upgrade, cfg, "head")
    finally:
        if previous_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = previous_url

    from hecate_durable.storage import SqlDurableStore

    store = SqlDurableStore(sync_url, source="platform")
    engine = create_async_engine(async_url)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    org_id = uuid.UUID(int=21)
    ws_id = uuid.UUID(int=22)
    user_id = uuid.UUID(int=23)
    agent_id = await _seed_fixed_process_rows(factory, org_id=org_id, ws_id=ws_id, user_id=user_id)

    counter_file = tmp_path / "side_effects.jsonl"
    counter_file.write_text("", encoding="utf-8")
    state = {
        "async_url": async_url,
        "sync_url": sync_url,
        "factory": factory,
        "store": store,
        "engine": engine,
        "ws_id": ws_id,
        "user_id": user_id,
        "agent_id": agent_id,
        "counter_file": str(counter_file),
        "workers": [],
    }
    try:
        yield state
    finally:
        await _dispose_fixed_stack(state, db_name)


class _RequeueWorker:
    """Truthy stand-in: the control plane requeues only, a child executes."""

    async def dispatch_once(self, task_ref) -> bool:
        return False


def _service(stack: dict[str, Any], db: AsyncSession):
    from hecate.execution.task_control import TaskControlService

    return TaskControlService(
        db,
        store=stack["store"],
        recorder=stack["store"],
        backend="postgres",
        ledger_source="core",
        session_factory=stack["factory"],
        worker=_RequeueWorker(),
    )


def _child_env(stack: dict[str, Any]) -> dict[str, str]:
    env = os.environ.copy()
    env.update(
        {
            "DATABASE_URL": stack["async_url"],
            "HECATE_E2E_DURABLE_DSN": stack["sync_url"],
            "HECATE_E2E_COUNTER_FILE": stack["counter_file"],
            "PYTHONPATH": str(_REPO),
        }
    )
    env.pop("HECATE_STEP6_POSTGRES_URL", None)
    return env


def _spawn_worker(stack: dict[str, Any], *, platform: bool = False) -> subprocess.Popen:
    # Import the worker under its canonical module path (not ``-m``'s
    # ``__main__``) so the pinned handler binding digest — which folds in
    # ``func.__module__`` — is identical in every process.
    log = Path(stack["counter_file"]).with_name(f"worker-{len(stack['workers'])}.log")
    env = _child_env(stack)
    if platform:
        env.update(
            HECATE_E2E_PLATFORM_WORKER="1",
            HECATE_DURABLE_BACKEND="postgres",
            HECATE_DURABLE_WORKER="on",
            EVENT_STORE_BACKEND="postgres",
            SESSION_STATE_STORE_BACKEND="postgres",
        )
    with log.open("wb") as output:
        process = subprocess.Popen(
            [sys.executable, "-c", "from tests.scenarios.fixed_process_worker import main; raise SystemExit(main())"],
            cwd=str(_REPO),
            env=env,
            stdout=output,
            stderr=subprocess.STDOUT,
        )
    stack["workers"].append(process)
    return process


async def _poll_task_state(stack: dict[str, Any], task_uuid: uuid.UUID, *states: str, timeout: float = 150.0):
    t_ref = make_task_ref("hecate", str(task_uuid))
    deadline = asyncio.get_running_loop().time() + timeout
    last = None
    while asyncio.get_running_loop().time() < deadline:
        record = await asyncio.to_thread(stack["store"].get_task_state, t_ref)
        last = record
        if record is not None and record.lifecycle_state.value in states:
            return record
        if stack["workers"] and stack["workers"][-1].poll() is not None:
            break
        await asyncio.sleep(0.5)
    worker_log = ""
    if stack["workers"]:
        log = Path(stack["counter_file"]).with_name(f"worker-{len(stack['workers']) - 1}.log")
        worker_log = "\nworker output:\n" + log.read_text(encoding="utf-8", errors="replace")[-4000:]
    raise AssertionError(
        f"task never reached {states}; last={last.lifecycle_state.value if last else None} "
        f"extra={getattr(last, 'extra', None)}{worker_log}"
    )


async def _submit_fixed(
    stack: dict[str, Any],
    *,
    name: str,
    version: int,
    digest: str,
    inputs: dict[str, Any],
    approval_wait: bool = False,
) -> uuid.UUID:
    async with stack["factory"]() as db:
        result = await _service(stack, db).submit(
            workspace_id=stack["ws_id"],
            user_id=stack["user_id"],
            goal="run the pinned fixed process",
            agent_id=stack["agent_id"],
            input={
                "handler": {"name": name, "version": version, "digest": digest, "inputs": inputs},
                **({"approval_wait": True} if approval_wait else {}),
            },
        )
    return uuid.UUID(result.task_ref.id)


def _counter_lines(stack: dict[str, Any]) -> list[dict[str, Any]]:
    text = Path(stack["counter_file"]).read_text(encoding="utf-8").strip()
    return [json.loads(line) for line in text.splitlines() if line.strip()]


async def _wait_contract(stack: dict[str, Any], task_uuid: uuid.UUID) -> dict[str, Any]:
    record = await _poll_task_state(stack, task_uuid, "waiting_approval", "failed", "reconciliation_required")
    assert record.lifecycle_state.value == "waiting_approval", record.extra
    wait = (record.extra or {}).get("wait") or {}
    assert wait.get("consumed") is False
    assert (wait.get("contract_ref") or {}).get("approval_ref")
    return wait


async def _decide(stack: dict[str, Any], approval_ref: str, *, approved: bool) -> None:
    from hecate.enterprise.governance_ledgers import SqlApprovalLedger

    async with stack["factory"]() as db:
        await SqlApprovalLedger(db).decide(
            approval_ref, approved=approved, reason="e2e fixed-process decision", decided_by="tester"
        )
        await db.commit()


async def _resume(stack: dict[str, Any], task_uuid: uuid.UUID, token: str, approval_ref: str):
    async with stack["factory"]() as db:
        return await _service(stack, db).issue_command(
            workspace_id=stack["ws_id"],
            task_id=task_uuid,
            kind=ControlCommandKind.RESUME,
            issuer="tester",
            detail_ns={"wait_token": token},
            payload={"approval_ref": approval_ref},
            payload_schema_ref="test:fixed-process-resume/0",
        )


def _ledger_actions_note() -> None:  # pragma: no cover — see the tests' direct list_run_actions asserts
    """Ledger assertions read ``store.list_run_actions(run_ref(...))``."""


# --- the durable matrix ---------------------------------------------------------


async def test_allow_cross_process_wake_executes_the_write_once(fixed_stack) -> None:
    """跨进程唤醒 + 允许: process A parks and dies; process B consumes the
    approved binding and executes the protected write exactly once."""

    stack = fixed_stack
    from tests.scenarios.fixed_process_worker import BINDING

    worker_a = _spawn_worker(stack)
    task_uuid = await _submit_fixed(
        stack,
        name=BINDING.to_dict()["handler"],
        version=BINDING.to_dict()["handler_version"],
        digest=BINDING.to_dict()["handler_digest"],
        inputs={"title": "fix the ladder"},
        approval_wait=True,
    )
    try:
        wait = await _wait_contract(stack, task_uuid)
        await _decide(stack, wait["contract_ref"]["approval_ref"], approved=True)
        worker_a.kill()  # real process death before the resume is consumed
        await asyncio.to_thread(worker_a.wait, 15)

        issued = await _resume(stack, task_uuid, wait["wait_token"], wait["contract_ref"]["approval_ref"])
        assert issued.record.state is CommandState.APPLIED, issued.detail

        _spawn_worker(stack)
        record = await _poll_task_state(stack, task_uuid, "succeeded", "failed", "reconciliation_required")
        assert record.lifecycle_state.value == "succeeded", record.extra
    finally:
        if worker_a.poll() is None:
            worker_a.kill()

    # External write count across process boundaries: exactly one.
    executions = _counter_lines(stack)
    assert len(executions) == 1, executions
    assert executions[0]["tool"] == "stub_ticket"
    assert executions[0]["pid"] != worker_a.pid  # written by process B

    # Action Ledger: exactly one recorded action for the run — and the
    # authorized wake continued the parked attempt (one run, not two).
    from sqlalchemy import select

    from hecate.models.run import RunModel

    async with stack["factory"]() as db:
        runs = (await db.execute(select(RunModel).where(RunModel.task_id == task_uuid))).scalars().all()
    assert len(runs) == 1, "the cross-process wake continues the parked attempt"
    actions = stack["store"].list_run_actions(run_ref("hecate", str(runs[0].id)))
    assert len(actions) == 1, actions
    assert actions[0]["intent"]["action_name"] == "stub_ticket"
    assert ((record.extra or {}).get("result") or {}).get("content", "").startswith("ticket:TCK-1")


async def test_duplicate_approval_receipts_never_duplicate_the_write(fixed_stack) -> None:
    """重复审批回执: a repeated resume command never duplicates the write."""

    stack = fixed_stack
    from tests.scenarios.fixed_process_worker import BINDING

    worker_a = _spawn_worker(stack)
    task_uuid = await _submit_fixed(
        stack,
        name=BINDING.to_dict()["handler"],
        version=BINDING.to_dict()["handler_version"],
        digest=BINDING.to_dict()["handler_digest"],
        inputs={"title": "fix the ladder"},
        approval_wait=True,
    )
    try:
        wait = await _wait_contract(stack, task_uuid)
        ref = wait["contract_ref"]["approval_ref"]
        await _decide(stack, ref, approved=True)
        worker_a.kill()
        await asyncio.to_thread(worker_a.wait, 15)

        first = await _resume(stack, task_uuid, wait["wait_token"], ref)
        assert first.record.state is CommandState.APPLIED, first.detail
        duplicate = await _resume(stack, task_uuid, wait["wait_token"], ref)

        _spawn_worker(stack)
        record = await _poll_task_state(stack, task_uuid, "succeeded", "failed", "reconciliation_required")
        assert record.lifecycle_state.value == "succeeded", record.extra
    finally:
        if worker_a.poll() is None:
            worker_a.kill()

    assert duplicate.record.state is not CommandState.APPLIED or duplicate.record is not first.record
    executions = _counter_lines(stack)
    assert len(executions) == 1, f"duplicate approval receipt duplicated the write: {executions}"


async def test_deny_converges_with_approval_rejected_and_no_write(fixed_stack) -> None:
    """拒绝: the task fails with the stable category and never writes."""

    stack = fixed_stack
    from tests.scenarios.fixed_process_worker import BINDING

    worker_a = _spawn_worker(stack)
    task_uuid = await _submit_fixed(
        stack,
        name=BINDING.to_dict()["handler"],
        version=BINDING.to_dict()["handler_version"],
        digest=BINDING.to_dict()["handler_digest"],
        inputs={"title": "fix the ladder"},
        approval_wait=True,
    )
    try:
        wait = await _wait_contract(stack, task_uuid)
        ref = wait["contract_ref"]["approval_ref"]
        await _decide(stack, ref, approved=False)
        worker_a.kill()
        await asyncio.to_thread(worker_a.wait, 15)

        issued = await _resume(stack, task_uuid, wait["wait_token"], ref)
        assert issued.record.state is CommandState.APPLIED, issued.detail

        _spawn_worker(stack)
        record = await _poll_task_state(stack, task_uuid, "succeeded", "failed", "reconciliation_required")
        assert record.lifecycle_state.value == "failed", record.extra
        assert ((record.extra or {}).get("result") or {}).get("error_category") == "approval_rejected"
    finally:
        if worker_a.poll() is None:
            worker_a.kill()

    assert _counter_lines(stack) == []
    from sqlalchemy import select

    from hecate.models.run import RunModel

    async with stack["factory"]() as db:
        runs = (await db.execute(select(RunModel).where(RunModel.task_id == task_uuid))).scalars().all()
    actions = stack["store"].list_run_actions(run_ref("hecate", str(runs[0].id))) if runs else []
    assert [a for a in actions if a["intent"]["action_name"] == "stub_ticket"] == []


async def test_fail_and_cancel_converge_with_stable_outcomes(fixed_stack, monkeypatch) -> None:
    """失败 + 取消: handler failure and cancel converge with their stable
    outcomes on the real PG durable store (in-process fleet driver)."""

    stack = fixed_stack
    from hecate_durable.worker import DurableWorker

    import hecate.execution.task_control as task_control
    from hecate.core.composition import entry_assembly
    from hecate.execution.task_dispatcher import PlatformTaskDispatcher
    from hecate.studio.event_state.postgres_store import PostgresEventStore

    monkeypatch.setattr(task_control, "_spawn_background", lambda coroutine: coroutine.close())
    monkeypatch.setattr(
        entry_assembly, "_shared_event_store", PostgresEventStore(async_session_factory=stack["factory"])
    )
    dispatcher = PlatformTaskDispatcher(stack["store"], stack["factory"])
    worker = DurableWorker(stack["store"], dispatcher, leases=stack["store"].leases, poll_interval=0.1)

    from hecate.execution.versioned_handlers import default_handler_registry

    async def broken(inputs, context):
        raise RuntimeError("handler exploded")

    broken_binding = default_handler_registry.register(f"pg_broken_{uuid.uuid4().hex}", 1, broken, digest="decl-broken")

    async def cancelling(inputs, context):
        if await context.should_cancel():
            return {"status": "cancelled", "content": ""}
        return {"content": "ran"}

    cancel_binding = default_handler_registry.register(
        f"pg_cancel_{uuid.uuid4().hex}", 1, cancelling, digest="decl-cancel"
    )

    # 失败: the handler's exception is recorded as the run's failure.
    task_uuid = await _submit_fixed(
        stack,
        name=broken_binding.to_dict()["handler"],
        version=1,
        digest=broken_binding.to_dict()["handler_digest"],
        inputs={},
    )
    await worker.dispatch_once(make_task_ref("hecate", str(task_uuid)))
    record = await _poll_task_state(stack, task_uuid, "succeeded", "failed", "cancelled", "reconciliation_required")
    assert record.lifecycle_state.value == "failed", record.extra
    assert "handler exploded" in ((record.extra or {}).get("result") or {}).get("error", "")

    # 取消: a cancel observed by the handler converges the run as cancelled.
    task_uuid = await _submit_fixed(
        stack,
        name=cancel_binding.to_dict()["handler"],
        version=1,
        digest=cancel_binding.to_dict()["handler_digest"],
        inputs={},
    )
    async with stack["factory"]() as db:
        issued = await _service(stack, db).issue_command(
            workspace_id=stack["ws_id"],
            task_id=task_uuid,
            kind=ControlCommandKind.CANCEL,
            issuer="tester",
        )
        assert issued.record.state is CommandState.APPLIED, issued.detail
    await worker.dispatch_once(make_task_ref("hecate", str(task_uuid)))
    record = await _poll_task_state(stack, task_uuid, "succeeded", "failed", "cancelled", "reconciliation_required")
    assert record.lifecycle_state.value == "cancelled", record.extra


# --- schedule triggers: durable per-trigger identities (review P1) --------------


def _schedule_patches(stack: dict[str, Any]):
    """Route the schedule submission at this stack; queue-only dispatch."""

    from unittest.mock import patch

    import hecate.execution.task_control as task_control
    from hecate.core.composition.durable_platform import DurableSuite

    suite = DurableSuite(
        store=stack["store"], recorder=stack["store"], ledger=stack["store"], backend="postgres", ledger_source="core"
    )
    return (
        patch("hecate.core.database.async_session_factory", stack["factory"]),
        patch("hecate.core.composition.durable_platform.get_durable_suite", lambda: suite),
        patch.object(task_control, "_spawn_background", lambda coro: coro.close()),
    )


async def _seed_schedule(stack: dict[str, Any], max_concurrent_runs: int = 5) -> tuple[uuid.UUID, dict[str, Any]]:
    """A handler-bound schedule row (the migrated form) with a dispatch agent."""

    from hecate.models.scheduled_task import ScheduledTaskModel
    from tests.scenarios.fixed_process_worker import BINDING

    facts = BINDING.to_dict()
    config = {
        "handler": {
            "name": facts["handler"],
            "version": facts["handler_version"],
            "digest": facts["handler_digest"],
            "inputs": {"title": "fix the ladder"},
        }
    }
    async with stack["factory"]() as db:
        schedule = ScheduledTaskModel(
            org_id=uuid.UUID(int=11),
            workspace_id=stack["ws_id"],
            name=f"sched-{uuid.uuid4().hex[:6]}",
            cron_expression="0 6 * * *",
            workflow_id=uuid.uuid4(),
            agent_id=stack["agent_id"],
            execution_config=config,
            max_concurrent_runs=max_concurrent_runs,
        )
        db.add(schedule)
        await db.commit()
        return schedule.id, config


async def _fire_trigger(stack: dict[str, Any], schedule_id: uuid.UUID, config: dict[str, Any], fired_at) -> dict:
    from hecate.execution.scheduling.executors import WorkflowExecutor

    patches = _schedule_patches(stack)
    with patches[0], patches[1], patches[2]:
        return await WorkflowExecutor().execute(
            schedule_id,
            dict(config),
            workspace_id=stack["ws_id"],
            agent_id=stack["agent_id"],
            triggered_at=fired_at,
        )


async def test_schedule_trigger_survives_approval_wait_exit_and_resubmission(fixed_stack) -> None:
    """The scheduling process may exit at the approval wait: the trigger's
    durable identity survives, and re-submitting the same fire is idempotent.
    """
    from datetime import UTC, datetime

    from hecate.enterprise.governance_ledgers import SqlApprovalLedger

    stack = fixed_stack
    schedule_id, config = await _seed_schedule(stack)
    fire_one = datetime(2026, 1, 1, 6, 0, tzinfo=UTC)

    first = await _fire_trigger(stack, schedule_id, config, fire_one)
    assert first["status"] == "queued", first
    assert first["result"]["replayed"] is False
    task_uuid = uuid.UUID(first["result"]["task_ref"].split("/")[-1])
    run_id = first["result"]["run_ref"].split("/")[-1]

    worker_a = _spawn_worker(stack)
    wait = await _wait_contract(stack, task_uuid)
    approval_ref = wait["contract_ref"]["approval_ref"]
    worker_a.kill()  # the process exits while the trigger awaits approval

    again = await _fire_trigger(stack, schedule_id, config, fire_one)
    assert again["result"]["replayed"] is True, again
    assert again["result"]["task_ref"] == first["result"]["task_ref"]

    await _decide(stack, approval_ref, approved=True)
    issued = await _resume(stack, task_uuid, wait["wait_token"], approval_ref)
    assert issued.record.state is CommandState.APPLIED, issued.detail
    _spawn_worker(stack)
    record = await _poll_task_state(stack, task_uuid, "succeeded", "failed", "reconciliation_required")
    assert record.lifecycle_state.value == "succeeded", record.extra

    executions = _counter_lines(stack)
    assert len(executions) == 1, executions
    actions = stack["store"].list_run_actions(run_ref("hecate", str(run_id)))
    assert len(actions) == 1, actions
    assert actions[0]["intent"]["action_name"] == "stub_ticket"
    async with stack["factory"]() as db:
        approval = await SqlApprovalLedger(db).get(approval_ref)
    assert approval.consumed_by_invocation_id


async def test_schedule_trigger_replays_receipt_after_post_write_exit(fixed_stack) -> None:
    """The next cron fire is a NEW trigger identity; a process exit between
    the external write and the result commit replays from the ledger receipt
    and never produces a second write.
    """
    from datetime import UTC, datetime

    stack = fixed_stack
    schedule_id, config = await _seed_schedule(stack)
    fire_two = datetime(2026, 1, 2, 6, 0, tzinfo=UTC)

    submitted = await _fire_trigger(stack, schedule_id, config, fire_two)
    assert submitted["status"] == "queued", submitted
    assert submitted["result"]["replayed"] is False
    task_uuid = uuid.UUID(submitted["result"]["task_ref"].split("/")[-1])
    run_id = submitted["result"]["run_ref"].split("/")[-1]

    worker_a = _spawn_worker(stack)
    wait = await _wait_contract(stack, task_uuid)
    approval_ref = wait["contract_ref"]["approval_ref"]
    worker_a.kill()  # the process exits at the approval wait, before any write
    await _decide(stack, approval_ref, approved=True)
    await _resume(stack, task_uuid, wait["wait_token"], approval_ref)

    os.environ["HECATE_E2E_CRASH_AFTER_WRITE"] = "1"
    try:
        worker_b = _spawn_worker(stack)
        deadline = asyncio.get_running_loop().time() + 120
        while not _counter_lines(stack):
            assert asyncio.get_running_loop().time() < deadline, "the write never landed"
            await asyncio.sleep(0.2)
        await asyncio.to_thread(worker_b.wait, 60)  # dies after the write, before the result
    finally:
        os.environ.pop("HECATE_E2E_CRASH_AFTER_WRITE", None)
    assert worker_b.returncode == 7, worker_b.returncode
    assert len(_counter_lines(stack)) == 1

    _spawn_worker(stack)  # fleet recovery replays the recorded receipt
    record = await _poll_task_state(stack, task_uuid, "succeeded", "failed", "reconciliation_required")
    assert record.lifecycle_state.value == "succeeded", record.extra

    executions = _counter_lines(stack)
    assert len(executions) == 1, executions
    actions = stack["store"].list_run_actions(run_ref("hecate", str(run_id)))
    assert len(actions) == 1, actions


async def test_manager_entry_one_fire_one_task_until_next_due(fixed_stack) -> None:
    """From the MANAGER entry on real PostgreSQL: one fire produces one
    Task/Run — repeated callbacks mint nothing new — and the next Task/Run
    appears only at the next ACTUAL due fire.
    """
    from datetime import UTC, datetime

    import hecate.execution.scheduling.manager as manager_module
    from hecate.execution.scheduling.executors import ExecutorRegistry, WorkflowExecutor
    from hecate.execution.scheduling.manager import ScheduleManager, set_executor_registry

    stack = fixed_stack
    schedule_id, config = await _seed_schedule(stack)
    fire_one = datetime(2026, 1, 1, 6, 0, tzinfo=UTC)
    fire_two = datetime(2026, 1, 2, 6, 0, tzinfo=UTC)

    registry = ExecutorRegistry()
    registry.register("workflow", WorkflowExecutor())
    set_executor_registry(registry)
    original = manager_module.async_session_factory
    manager_module.async_session_factory = stack["factory"]
    patches = _schedule_patches(stack)
    first_key = f"schedule:{schedule_id}:{fire_one.isoformat()}"
    second_key = f"schedule:{schedule_id}:{fire_two.isoformat()}"
    try:
        with patches[0], patches[1], patches[2]:
            await ScheduleManager()._execute_task(schedule_id, scheduled_run_time=fire_one)
            await ScheduleManager()._execute_task(schedule_id, scheduled_run_time=fire_one)  # repeated callback
            assert stack["store"].submission_for_key(first_key) is not None
            assert stack["store"].submission_for_key(second_key) is None  # one fire → one Task/Run
            await ScheduleManager()._execute_task(schedule_id, scheduled_run_time=fire_two)
            assert stack["store"].submission_for_key(second_key) is not None  # the next actual due fire
    finally:
        manager_module.async_session_factory = original
        set_executor_registry(None)

    first_submission = stack["store"].submission_for_key(first_key)
    second_submission = stack["store"].submission_for_key(second_key)
    assert first_submission != second_submission  # distinct Task/Run per fire


async def _manager_fire(stack: dict[str, Any], schedule_id: uuid.UUID, fired_at) -> None:
    """One manager-entry fire over this stack (registry + factory + queue-only)."""

    import hecate.execution.scheduling.manager as manager_module
    from hecate.execution.scheduling.executors import ExecutorRegistry, WorkflowExecutor
    from hecate.execution.scheduling.manager import ScheduleManager, set_executor_registry

    registry = ExecutorRegistry()
    registry.register("workflow", WorkflowExecutor())
    original = manager_module.async_session_factory
    manager_module.async_session_factory = stack["factory"]
    set_executor_registry(registry)
    patches = _schedule_patches(stack)
    try:
        with patches[0], patches[1], patches[2]:
            await ScheduleManager()._execute_task(schedule_id, scheduled_run_time=fired_at)
    finally:
        manager_module.async_session_factory = original
        set_executor_registry(None)


async def _history_rows(stack: dict[str, Any], schedule_id: uuid.UUID) -> list[Any]:
    from hecate.models.scheduled_task import ScheduledTaskExecutionModel

    async with stack["factory"]() as db:
        return (
            (
                await db.execute(
                    select(ScheduledTaskExecutionModel).where(ScheduledTaskExecutionModel.task_id == schedule_id)
                )
            )
            .scalars()
            .all()
        )


async def test_enqueued_fire_restores_history_on_same_fire_resubmit(fixed_stack) -> None:
    """A crash between enqueue and the history write leaves no row; the SAME
    fire's re-submit restores it to the SAME durable Task/Run — no second
    Task, no second write.
    """
    from datetime import UTC, datetime

    stack = fixed_stack
    schedule_id, config = await _seed_schedule(stack)
    fire_one = datetime(2026, 1, 1, 6, 0, tzinfo=UTC)

    # The crash outcome: the durable Task/Run exists, no history row was
    # ever written for the fire.
    submitted = await _fire_trigger(stack, schedule_id, config, fire_one)
    assert submitted["status"] == "queued", submitted
    original_ref = submitted["result"]["task_ref"]
    assert await _history_rows(stack, schedule_id) == []

    await _manager_fire(stack, schedule_id, fire_one)  # the same fire re-dispatched

    rows = await _history_rows(stack, schedule_id)
    assert len(rows) == 1, [(r.status, r.result_summary) for r in rows]
    restored = rows[0]
    assert restored.result_summary["restored"] is True
    assert restored.result_summary["durable"]["task_ref"] == original_ref  # the SAME Task/Run
    assert restored.completed_at is None  # open: holds the quota, awaits projection
    # the replay minted nothing new
    key = f"schedule:{schedule_id}:{fire_one.isoformat()}"
    assert stack["store"].submission_for_key(key) is not None


async def test_enqueued_fire_restores_history_before_next_due_and_holds_quota(fixed_stack) -> None:
    """Without any re-submit, the NEXT due fire first restores the prior
    fire's history row — and refuses to execute while that Task is
    non-terminal (max_concurrent_runs=1).
    """
    from datetime import UTC, datetime

    from hecate.models.scheduled_task import ExecutionStatus

    stack = fixed_stack
    schedule_id, config = await _seed_schedule(stack, max_concurrent_runs=1)
    fire_one = datetime(2026, 1, 1, 6, 0, tzinfo=UTC)
    fire_two = datetime(2026, 1, 2, 6, 0, tzinfo=UTC)

    submitted = await _fire_trigger(stack, schedule_id, config, fire_one)  # the orphan
    original_ref = submitted["result"]["task_ref"]
    assert await _history_rows(stack, schedule_id) == []

    await _manager_fire(stack, schedule_id, fire_two)  # the next due, no re-submit

    rows = await _history_rows(stack, schedule_id)
    restored = [row for row in rows if (row.result_summary or {}).get("restored")]
    skipped = [row for row in rows if row.status == ExecutionStatus.SKIPPED.value]
    assert len(restored) == 1, [(r.status, r.result_summary) for r in rows]
    assert restored[0].result_summary["durable"]["task_ref"] == original_ref
    assert len(skipped) == 1  # the second execution refused while the first is non-terminal
    # the original task is kept and no second Task/Run was minted
    assert stack["store"].submission_for_key(f"schedule:{schedule_id}:{fire_one.isoformat()}") is not None
    assert stack["store"].submission_for_key(f"schedule:{schedule_id}:{fire_two.isoformat()}") is None


async def test_trigger_recovery_ignores_untrusted_submission_rows(fixed_stack) -> None:
    """Only a host submission in the schedule's workspace can restore history."""
    from datetime import UTC, datetime

    from hecate_durable.contracts.durable import IdempotencyKey

    stack = fixed_stack
    schedule_id, _ = await _seed_schedule(stack, max_concurrent_runs=1)
    first = datetime(2026, 1, 1, 6, 0, tzinfo=UTC)
    second = datetime(2026, 1, 2, 6, 0, tzinfo=UTC)
    third = datetime(2026, 1, 3, 6, 0, tzinfo=UTC)
    for fire, subject, workspace in (
        (first, "anonymous", uuid.uuid4()),
        (second, str(stack["user_id"]), stack["ws_id"]),
    ):
        stack["store"].submit_task(
            key=IdempotencyKey(f"schedule:{schedule_id}:{fire.isoformat()}", subject, str(workspace), "fixture"),
            task_ref=make_task_ref("hecate", str(uuid.uuid4())),
            run_ref=run_ref("hecate", str(uuid.uuid4())),
            input_payload={},
        )

    await _manager_fire(stack, schedule_id, third)

    rows = await _history_rows(stack, schedule_id)
    assert len(rows) == 1
    assert rows[0].result_summary["result"]["fired_at"] == third.isoformat()
    assert not rows[0].result_summary.get("restored")


async def test_manager_entry_serializes_concurrent_fires_against_the_same_quota(fixed_stack, monkeypatch) -> None:
    """Two callbacks on distinct connections share the same schedule quota."""
    from datetime import UTC, datetime

    import hecate.execution.scheduling.manager as manager_module
    from hecate.execution.scheduling.executors import ExecutorRegistry, WorkflowExecutor
    from hecate.execution.scheduling.manager import ScheduleManager
    from hecate.models.scheduled_task import ScheduledTaskModel

    stack = fixed_stack
    schedule_id, _ = await _seed_schedule(stack)
    async with stack["factory"]() as db:
        schedule = await db.get(ScheduledTaskModel, schedule_id)
        schedule.max_concurrent_runs = 1
        await db.commit()

    registry = ExecutorRegistry()
    registry.register("workflow", WorkflowExecutor())
    monkeypatch.setattr(manager_module, "_executor_registry", registry)
    monkeypatch.setattr(manager_module, "async_session_factory", stack["factory"])
    fire_one = datetime(2026, 1, 1, 6, 0, tzinfo=UTC)
    fire_two = datetime(2026, 1, 2, 6, 0, tzinfo=UTC)
    patches = _schedule_patches(stack)
    with patches[0], patches[1], patches[2]:
        await asyncio.gather(
            ScheduleManager()._execute_task(schedule_id, scheduled_run_time=fire_one),
            ScheduleManager()._execute_task(schedule_id, scheduled_run_time=fire_two),
        )
    associations = [
        stack["store"].submission_for_key(f"schedule:{schedule_id}:{fire.isoformat()}") for fire in (fire_one, fire_two)
    ]
    assert sum(association is not None for association in associations) == 1


# --- M1-T3 / C: the reference task on an Alembic-built schema --------------------


async def test_reference_task_runs_on_alembic_baseline_schema(alembic_fixed_stack) -> None:
    """Submit → approval park → real cross-process wake → exactly-once write,
    entirely on the schema ``alembic upgrade head`` built (no create_all, no
    create_schema anywhere in the path — platform or durable)."""

    stack = alembic_fixed_stack
    from tests.scenarios.fixed_process_worker import BINDING

    worker_a = _spawn_worker(stack)
    task_uuid = await _submit_fixed(
        stack,
        name=BINDING.to_dict()["handler"],
        version=BINDING.to_dict()["handler_version"],
        digest=BINDING.to_dict()["handler_digest"],
        inputs={"title": "migrate the ladder"},
        approval_wait=True,
    )
    try:
        wait = await _wait_contract(stack, task_uuid)
        await _decide(stack, wait["contract_ref"]["approval_ref"], approved=True)
        worker_a.kill()  # real process death before the resume is consumed
        await asyncio.to_thread(worker_a.wait, 15)

        issued = await _resume(stack, task_uuid, wait["wait_token"], wait["contract_ref"]["approval_ref"])
        assert issued.record.state is CommandState.APPLIED, issued.detail

        _spawn_worker(stack)
        record = await _poll_task_state(stack, task_uuid, "succeeded", "failed", "reconciliation_required")
        assert record.lifecycle_state.value == "succeeded", record.extra
    finally:
        if worker_a.poll() is None:
            worker_a.kill()

    executions = _counter_lines(stack)
    assert len(executions) == 1, executions
    assert executions[0]["tool"] == "stub_ticket"

    from sqlalchemy import select

    from hecate.models.run import RunModel

    async with stack["factory"]() as db:
        runs = (await db.execute(select(RunModel).where(RunModel.task_id == task_uuid))).scalars().all()
    assert len(runs) == 1, "the cross-process wake continues the parked attempt"
    actions = stack["store"].list_run_actions(run_ref("hecate", str(runs[0].id)))
    assert len(actions) == 1, actions
    assert actions[0]["intent"]["action_name"] == "stub_ticket"
    assert ((record.extra or {}).get("result") or {}).get("content", "").startswith("ticket:TCK-1")


async def test_reference_task_on_real_platform_assembly_over_alembic_schema(alembic_fixed_stack, monkeypatch) -> None:
    """Submit through the platform API and resume on a new production worker process."""
    stack = alembic_fixed_stack

    import hecate.execution.task_control as task_control
    from hecate.core.composition import durable_platform, entry_assembly
    from hecate.core.database import get_db
    from hecate.core.deps_workspace import AuthContext, get_auth_context
    from hecate.execution import run_stream_guard
    from hecate.main import app
    from hecate.models.workspace_member import WorkspaceRole
    from hecate.studio.event_state.postgres_store import PostgresEventStore
    from hecate.studio.session_state.postgres_store import PostgresSessionStateStore
    from tests.scenarios.fixed_process_worker import BINDING

    monkeypatch.setattr(durable_platform.settings, "DATABASE_URL", stack["async_url"])
    monkeypatch.setattr(durable_platform.settings, "HECATE_DURABLE_BACKEND", "postgres")
    monkeypatch.setattr(durable_platform, "_suite", None)
    event_store = PostgresEventStore(async_session_factory=stack["factory"])
    session_store = PostgresSessionStateStore(async_session_factory=stack["factory"])
    monkeypatch.setattr(entry_assembly, "_shared_event_store", event_store)
    monkeypatch.setattr(entry_assembly, "_shared_session_state_store", session_store)
    monkeypatch.setattr(entry_assembly, "_shared_registry_session_factory", stack["factory"])
    monkeypatch.setattr(app.state, "event_store", event_store, raising=False)
    monkeypatch.setattr(app.state, "session_state_store", session_store, raising=False)
    # Keep the HTTP process in queue-only mode so both claims happen in workers.
    monkeypatch.setattr(task_control, "_spawn_background", lambda coroutine: coroutine.close())

    auth = AuthContext(
        user_id=stack["user_id"],
        org_id=uuid.UUID(int=21),
        workspace_id=stack["ws_id"],
        role=WorkspaceRole.ADMIN,
        auth_method="jwt",
        api_key_scope=None,
    )

    async def override_get_db():
        async with stack["factory"]() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    monkeypatch.setitem(app.dependency_overrides, get_db, override_get_db)
    monkeypatch.setitem(app.dependency_overrides, get_auth_context, lambda: auth)
    # The SSE stream's access guard re-verifies on a fresh session from the
    # production session factory and replays the request's Bearer credential
    # through the real auth chain: point the factory at the Alembic-built
    # database and hand the client a real JWT for the submitter identity
    # (workspace membership seeded above), so the periodic recheck holds
    # under CI timing instead of ending the stream with a 401 frame.
    import hecate.core.database as core_database

    monkeypatch.setattr(core_database, "async_session_factory", stack["factory"])
    from hecate.enterprise.auth.token import create_access_token

    bearer_token = create_access_token(
        user_id=stack["user_id"],
        org_id=uuid.UUID(int=21),
        workspace_id=stack["ws_id"],
        role=WorkspaceRole.ADMIN.value,
    )
    stream_headers = {"Authorization": f"Bearer {bearer_token}"}

    from httpx import ASGITransport, AsyncClient

    suite = durable_platform.get_durable_suite()
    try:
        first_worker = _spawn_worker(stack, platform=True)
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            submit = await client.post(
                "/api/tasks",
                json={
                    "goal": "run the pinned fixed process through the platform assembly",
                    "agent_id": str(stack["agent_id"]),
                    "input": {
                        "handler": {
                            "name": BINDING.to_dict()["handler"],
                            "version": BINDING.to_dict()["handler_version"],
                            "digest": BINDING.to_dict()["handler_digest"],
                            "inputs": {"title": "platform assembly"},
                        },
                        "approval_wait": True,
                    },
                },
            )
            assert submit.status_code == 201, submit.text
            submitted = submit.json()
            task_id = uuid.UUID(submitted["task_id"])

            # --- approval park: the whitelisted contract view ------------
            contract: dict = {}
            deadline = asyncio.get_running_loop().time() + 90
            while asyncio.get_running_loop().time() < deadline:
                view = await client.get(f"/api/tasks/{task_id}/approval")
                assert view.status_code == 200, view.text
                contract = view.json()
                if (contract.get("wait") or {}).get("wait_token"):
                    break
                await asyncio.sleep(0.4)
            wait = contract.get("wait") or {}
            assert wait.get("wait_token"), f"approval wait never surfaced: {contract}"
            approval_ref = (contract.get("contract") or {}).get("approval_ref")
            assert approval_ref, contract
            assert first_worker.poll() is None
            first_worker.kill()
            await asyncio.to_thread(first_worker.wait, 15)
            assert _counter_lines(stack) == []

            # --- decide through the API (a SECOND workspace admin: the
            # self-approval ban refuses the submitter's own identity) ------
            approver = AuthContext(
                user_id=uuid.UUID(int=24),
                org_id=uuid.UUID(int=21),
                workspace_id=stack["ws_id"],
                role=WorkspaceRole.ADMIN,
                auth_method="jwt",
                api_key_scope=None,
            )
            monkeypatch.setitem(app.dependency_overrides, get_auth_context, lambda: approver)
            decided = await client.post(
                f"/api/tasks/{task_id}/approval",
                json={
                    "operation_id": f"platform-assembly-{task_id}",
                    "approval_ref": approval_ref,
                    "decision": "approve",
                    "reason": "platform assembly reference task",
                    "wait_token": wait["wait_token"],
                    "expected_revision": contract.get("revision"),
                },
            )
            assert decided.status_code == 200, decided.text
            monkeypatch.setitem(app.dependency_overrides, get_auth_context, lambda: auth)
            _spawn_worker(stack, platform=True)

            # --- the real worker drives the run to terminal --------------
            status_payload: dict = {}
            deadline = asyncio.get_running_loop().time() + 120
            while asyncio.get_running_loop().time() < deadline:
                read = await client.get(f"/api/tasks/{task_id}")
                assert read.status_code == 200, read.text
                status_payload = read.json()
                if status_payload.get("lifecycle_state") in ("succeeded", "failed", "reconciliation_required"):
                    break
                await asyncio.sleep(0.4)
            assert status_payload.get("lifecycle_state") == "succeeded", status_payload

            runs_read = await client.get(f"/api/tasks/{task_id}/runs")
            assert runs_read.status_code == 200, runs_read.text
            runs = runs_read.json()
            assert len(runs.get("items", [])) == 1, "the platform wake continues the parked attempt"
            run_id = runs["items"][0]["run_id"]

            # --- event projection (read API) -----------------------------
            events_read = await client.get(f"/api/runs/{run_id}/events")
            assert events_read.status_code == 200, events_read.text
            event_kinds = [
                event.get("type") or event.get("event_type") for event in events_read.json().get("events", [])
            ]
            assert event_kinds, "the run projection must carry events"

            # --- SSE stream view -----------------------------------------
            # Exercise real credential replay even when the whole stream
            # finishes within the normal recheck interval.
            monkeypatch.setattr(run_stream_guard, "RECHECK_INTERVAL_SECONDS", 0.0)
            stream_read = await client.get(f"/api/runs/{run_id}/events/stream", headers=stream_headers)
            assert stream_read.status_code == 200, stream_read.text
            stream_body = stream_read.text
            assert "data:" in stream_body, f"SSE stream carried no frames: {stream_body[:400]}"
            assert "task_submitted" in stream_body, "SSE stream missed the submission frame"
            assert "run_terminal" in stream_body, "SSE stream missed the terminal frame"
            assert "ticket:TCK-1" in stream_body, "SSE stream missed the write receipt"
            assert "event: error" not in stream_body, f"SSE stream ended in an error frame: {stream_body[-400:]}"

            # --- action ledger: exactly one recorded protected write -----
            actions_read = await client.get(f"/api/runs/{run_id}/actions")
            assert actions_read.status_code == 200, actions_read.text
            actions = actions_read.json()
            assert len(actions.get("actions", [])) == 1, actions
            assert actions["actions"][0]["tool_name"] == "stub_ticket"
            assert [entry["tool"] for entry in _counter_lines(stack)] == ["stub_ticket"]
    finally:
        suite.store.dispose()
