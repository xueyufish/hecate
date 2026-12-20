"""Scheduler dispatch wiring tests (step6 platform track, step5 tail).

``ScheduleManager._execute_task`` must route cron triggers through the
executor registry and record the executor's real result — success and
failure alike. The executor is stubbed (the real agent/workflow
executors have their own suites); the manager's dispatch, concurrency
gate, and execution-record mapping run for real.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import hecate.execution.scheduling.manager as manager_module
import hecate.models.scheduled_task  # noqa: F401  (metadata registration)
import tests.conftest  # noqa: F401  (registers the full model set)
from hecate.core.database import Base
from hecate.execution.scheduling.executors import ExecutorRegistry, TaskExecutor
from hecate.execution.scheduling.manager import ScheduleManager, set_executor_registry
from hecate.execution.scheduling.service import ScheduledTaskService
from hecate.models.scheduled_task import (
    ExecutionStatus,
    ScheduledTaskExecutionModel,
    ScheduledTaskModel,
    ScheduleState,
)

_FIRE = datetime(2026, 1, 1, 6, 0, tzinfo=UTC)
_NEXT_FIRE = datetime(2026, 1, 2, 6, 0, tzinfo=UTC)


class RecordingExecutor(TaskExecutor):
    """Stub executor capturing dispatch arguments."""

    def __init__(self, outcome: dict[str, Any]) -> None:
        self.outcome = outcome
        self.calls: list[dict[str, Any]] = []

    async def execute(
        self,
        task_id: uuid.UUID,
        task_config: dict[str, Any],
        *,
        workspace_id: uuid.UUID | None = None,
        agent_id: uuid.UUID | str | None = None,
        workflow_id: uuid.UUID | None = None,
        triggered_at: Any = None,
    ) -> dict[str, Any]:
        self.calls.append(
            {
                "task_id": task_id,
                "task_config": task_config,
                "workspace_id": workspace_id,
                "agent_id": agent_id,
                "workflow_id": workflow_id,
                "triggered_at": triggered_at,
            }
        )
        return self.outcome


@pytest.fixture
async def dispatch_db():
    """Isolated engine whose session factory the manager is pointed at."""

    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    original = manager_module.async_session_factory
    manager_module.async_session_factory = factory
    try:
        yield factory
    finally:
        manager_module.async_session_factory = original
    await engine.dispose()


@pytest.fixture(autouse=True)
def _restore_registry():
    yield
    set_executor_registry(None)


async def _seed_task(
    factory: async_sessionmaker[AsyncSession],
    *,
    agent_id: uuid.UUID | None,
    workflow_id=None,
    config=None,
    max_concurrent_runs: int = 1,
    next_run_at: datetime | None = None,
) -> uuid.UUID:
    async with factory() as db:
        task = ScheduledTaskModel(
            org_id=uuid.UUID(int=1),
            workspace_id=uuid.UUID(int=2),
            name=f"cron-{uuid.uuid4().hex[:6]}",
            cron_expression="*/5 * * * *",
            agent_id=agent_id,
            workflow_id=workflow_id,
            execution_config=config or {},
            state=ScheduleState.ACTIVE.value,
            enabled=True,
            max_concurrent_runs=max_concurrent_runs,
            next_run_at=next_run_at,
        )
        db.add(task)
        await db.commit()
        return task.id


async def _execution_row(factory, task_id: uuid.UUID) -> ScheduledTaskExecutionModel:
    async with factory() as db:
        row = (
            (
                await db.execute(
                    select(ScheduledTaskExecutionModel)
                    .where(ScheduledTaskExecutionModel.task_id == task_id)
                    .order_by(ScheduledTaskExecutionModel.created_at.desc())
                )
            )
            .scalars()
            .first()
        )
        assert row is not None
        return row


async def test_dispatch_runs_agent_executor_and_records_success(dispatch_db):
    agent_id = uuid.uuid4()
    executor = RecordingExecutor({"status": "success", "result": "done"})
    registry = ExecutorRegistry()
    registry.register("agent", executor)
    set_executor_registry(registry)

    task_id = await _seed_task(dispatch_db, agent_id=agent_id, config={"message": "hello"})
    await ScheduleManager()._execute_task(task_id, scheduled_run_time=_FIRE)
    await ScheduleManager()._execute_task(task_id, scheduled_run_time=_FIRE)

    assert len(executor.calls) == 2
    call = executor.calls[0]
    assert call["task_id"] == task_id
    assert call["agent_id"] == agent_id
    assert call["task_config"] == {"message": "hello"}

    row = await _execution_row(dispatch_db, task_id)
    assert row.status == ExecutionStatus.SUCCESS.value
    assert row.completed_at is not None
    assert row.result_summary == {"status": "success", "result": "done"}


async def test_dispatch_maps_executor_failure(dispatch_db):
    executor = RecordingExecutor({"status": "failed", "error": "agent missing"})
    registry = ExecutorRegistry()
    registry.register("agent", executor)
    set_executor_registry(registry)

    task_id = await _seed_task(dispatch_db, agent_id=uuid.uuid4())
    await ScheduleManager()._execute_task(task_id, scheduled_run_time=_FIRE)

    row = await _execution_row(dispatch_db, task_id)
    assert row.status == ExecutionStatus.FAILED.value
    assert row.completed_at is not None
    assert "agent missing" in (row.error_message or "")


async def test_dispatch_without_target_fails_explicitly(dispatch_db):
    executor = RecordingExecutor({"status": "success"})
    registry = ExecutorRegistry()
    registry.register("agent", executor)
    set_executor_registry(registry)

    task_id = await _seed_task(dispatch_db, agent_id=None, workflow_id=None)
    await ScheduleManager()._execute_task(task_id, scheduled_run_time=_FIRE)

    row = await _execution_row(dispatch_db, task_id)
    assert row.status == ExecutionStatus.FAILED.value
    assert "neither agent_id nor workflow_id" in (row.error_message or "")
    assert executor.calls == []


async def test_dispatch_without_executor_fails_explicitly(dispatch_db):
    set_executor_registry(ExecutorRegistry())  # nothing registered
    task_id = await _seed_task(dispatch_db, agent_id=uuid.uuid4())
    await ScheduleManager()._execute_task(task_id, scheduled_run_time=_FIRE)

    row = await _execution_row(dispatch_db, task_id)
    assert row.status == ExecutionStatus.FAILED.value
    assert "no executor registered" in (row.error_message or "")


# --- cron fire identity + durable projection (review P1) ------------------------


class _DurableStub:
    """Submission registry + terminal-state stub for the durable seam."""

    def __init__(self) -> None:
        self.submissions: dict[str, str] = {}
        self.state = "queued"
        self.extra: dict[str, Any] = {}

    def submission_for_key(self, key: str):
        return self.submissions.get(key)

    def get_task_state(self, ref: Any):
        return SimpleNamespace(lifecycle_state=SimpleNamespace(value=self.state), extra=self.extra)


class _SubmittingExecutor(TaskExecutor):
    """Stub executor registering submissions the way the real one does."""

    def __init__(self, store: _DurableStub, outcome: dict[str, Any]) -> None:
        self.store = store
        self.outcome = outcome
        self.calls: list[dict[str, Any]] = []

    async def execute(
        self,
        task_id: uuid.UUID,
        task_config: dict[str, Any],
        *,
        workspace_id: uuid.UUID | None = None,
        agent_id: uuid.UUID | str | None = None,
        workflow_id: uuid.UUID | str | None = None,
        triggered_at: datetime | None = None,
    ) -> dict[str, Any]:
        self.calls.append({"task_id": task_id, "triggered_at": triggered_at})
        self.store.submissions[f"schedule:{task_id}:{triggered_at.isoformat()}"] = f"hecate/{uuid.uuid4()}"
        return dict(self.outcome)


_QUEUED_OUTCOME = {
    "status": "queued",
    "submitted": True,
    "result": {"task_ref": "hecate/stub", "run_ref": "hecate/stub-run"},
    "durable": {"task_ref": "hecate/stub", "run_ref": "hecate/stub-run"},
}


def _durable_patched(store: _DurableStub):
    def _suite():
        return SimpleNamespace(store=store)

    return patch("hecate.core.composition.durable_platform.get_durable_suite", _suite)


async def test_persisted_apscheduler_job_delivers_its_actual_fire_time(dispatch_db, tmp_path):
    """The scheduled time arrives from a real APScheduler job execution event."""
    pytest.importorskip("apscheduler")
    executor = RecordingExecutor({"status": "success", "result": "done"})
    registry = ExecutorRegistry()
    registry.register("agent", executor)
    set_executor_registry(registry)
    task_id = await _seed_task(dispatch_db, agent_id=uuid.uuid4())
    manager = ScheduleManager(f"sqlite:///{tmp_path / 'cron-jobs.db'}")
    await manager.start()
    try:
        async with dispatch_db() as db:
            await manager.add_schedule(await db.get(ScheduledTaskModel, task_id))
        due_at = datetime.now(UTC) + timedelta(milliseconds=200)
        manager._get_scheduler().modify_job(str(task_id), next_run_time=due_at)
        async with asyncio.timeout(5):
            while not executor.calls:
                await asyncio.sleep(0.01)
    finally:
        await manager.stop()
    assert [call["triggered_at"] for call in executor.calls] == [due_at]


async def test_repeated_fire_is_not_re_dispatched_and_not_due_is_not_a_fire(dispatch_db):
    """One fire → one dispatch identity; repeats and not-yet-due callbacks mint none."""

    store = _DurableStub()
    executor = _SubmittingExecutor(store, _QUEUED_OUTCOME)
    registry = ExecutorRegistry()
    registry.register("agent", executor)
    set_executor_registry(registry)
    task_id = await _seed_task(dispatch_db, agent_id=uuid.uuid4(), max_concurrent_runs=5, next_run_at=_NEXT_FIRE)

    with _durable_patched(store):
        await ScheduleManager()._execute_task(task_id, scheduled_run_time=_FIRE)
        await ScheduleManager()._execute_task(task_id, scheduled_run_time=_FIRE)  # repeated callback
        await ScheduleManager()._execute_task(task_id)  # no anchor, cursor not yet due
        await ScheduleManager()._execute_task(task_id, scheduled_run_time=_NEXT_FIRE)  # the next actual due

    assert [call["triggered_at"] for call in executor.calls] == [_FIRE, _NEXT_FIRE]
    async with dispatch_db() as db:
        count = (
            await db.execute(
                select(func.count())
                .select_from(ScheduledTaskExecutionModel)
                .where(ScheduledTaskExecutionModel.task_id == task_id)
            )
        ).scalar_one()
    assert count == 2  # one execution record per actual fire


async def test_submitted_execution_stays_open_while_not_terminal(dispatch_db):
    """Queued and waiting-approval runs are not success: the row stays open."""

    store = _DurableStub()
    executor = _SubmittingExecutor(store, _QUEUED_OUTCOME)
    registry = ExecutorRegistry()
    registry.register("agent", executor)
    set_executor_registry(registry)
    task_id = await _seed_task(dispatch_db, agent_id=uuid.uuid4(), max_concurrent_runs=5)

    with _durable_patched(store):
        await ScheduleManager()._execute_task(task_id, scheduled_run_time=_FIRE)
        row = await _execution_row(dispatch_db, task_id)
        assert row.status == ExecutionStatus.RUNNING.value
        assert row.completed_at is None
        assert row.result_summary["durable"]["task_ref"] == "hecate/stub"

        store.state = "waiting_approval"
        await ScheduleManager()._execute_task(task_id, scheduled_run_time=_NEXT_FIRE)
        async with dispatch_db() as db:
            open_row = await db.get(ScheduledTaskExecutionModel, row.id)
        assert open_row.status == ExecutionStatus.RUNNING.value
        assert open_row.completed_at is None


@pytest.mark.parametrize(
    ("durable_state", "expected"),
    [
        ("succeeded", ExecutionStatus.SUCCESS.value),
        ("failed", ExecutionStatus.FAILED.value),
        ("reconciliation_required", ExecutionStatus.FAILED.value),
        ("cancelled", ExecutionStatus.CANCELLED.value),
    ],
)
async def test_projection_maps_real_terminal_states(dispatch_db, durable_state, expected):
    """Success, rejection/failure and cancellation project from the durable run."""

    store = _DurableStub()
    executor = _SubmittingExecutor(store, _QUEUED_OUTCOME)
    registry = ExecutorRegistry()
    registry.register("agent", executor)
    set_executor_registry(registry)
    task_id = await _seed_task(dispatch_db, agent_id=uuid.uuid4(), max_concurrent_runs=5)

    with _durable_patched(store):
        await ScheduleManager()._execute_task(task_id, scheduled_run_time=_FIRE)
        store.state = durable_state
        store.extra = {"result": {"content": "durable result"}}
        async with dispatch_db() as db:
            rows, count = await ScheduledTaskService(db).list_executions(task_id)
            assert count == 1
            closed = rows[0]
    assert closed.status == expected
    assert closed.completed_at is not None
    assert closed.result_summary["status"] == expected
    assert closed.result_summary["durable"]["lifecycle_state"] == durable_state
    assert closed.result_summary["result"] == {"content": "durable result"}


async def test_unfinished_run_occupies_the_concurrency_quota(dispatch_db):
    """An open trigger holds its slot until the durable run reaches a terminal."""

    store = _DurableStub()
    executor = _SubmittingExecutor(store, _QUEUED_OUTCOME)
    registry = ExecutorRegistry()
    registry.register("agent", executor)
    set_executor_registry(registry)
    task_id = await _seed_task(dispatch_db, agent_id=uuid.uuid4(), max_concurrent_runs=1)

    with _durable_patched(store):
        await ScheduleManager()._execute_task(task_id, scheduled_run_time=_FIRE)
        assert len(executor.calls) == 1
        await ScheduleManager()._execute_task(task_id, scheduled_run_time=_NEXT_FIRE)
        assert len(executor.calls) == 1  # the open run holds the only slot
        store.state = "succeeded"
        await ScheduleManager()._execute_task(task_id, scheduled_run_time=datetime(2026, 1, 3, 6, 0, tzinfo=UTC))
        assert len(executor.calls) == 2  # the terminal projection freed the slot


# --- the app's single scheduler owner (review P1) -------------------------------


async def test_app_lifecycle_owns_one_scheduler_and_recovers_persisted_jobs(dispatch_db, tmp_path):
    """App startup owns the single scheduler: REST-registered jobs fire for
    real, and the persistent job store hands them back after a restart.
    """

    from fastapi import FastAPI

    from hecate.core.composition.wiring import start_schedule_runtime, stop_schedule_runtime
    from hecate.core.config import settings
    from hecate.execution.scheduling.manager import set_shared_schedule_manager
    from hecate.execution.scheduling.service import ScheduledTaskService
    from hecate.models.agent import AgentModel
    from hecate.models.organization import OrganizationModel
    from hecate.models.user import UserModel
    from hecate.models.workspace import WorkspaceModel
    from hecate.ops.api.schedules import get_schedule_manager

    store = _DurableStub()
    executor = _SubmittingExecutor(store, _QUEUED_OUTCOME)
    registry = ExecutorRegistry()
    registry.register("agent", executor)
    set_executor_registry(registry)

    org_id, ws_id, owner_id, agent_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    async with dispatch_db() as db:
        db.add(OrganizationModel(id=org_id, name="sched-org", slug=f"org-{org_id.hex[:12]}", owner_id=owner_id))
        db.add(WorkspaceModel(id=ws_id, org_id=org_id, name="sched-ws", slug=f"ws-{ws_id.hex[:12]}"))
        db.add(UserModel(id=owner_id, email="sched@example.com", hashed_password=uuid.uuid4().hex))
        # Plain-FK mappers flush alphabetically; tenant rows go first.
        await db.flush()
        db.add(AgentModel(id=agent_id, workspace_id=ws_id, name="sched-api-agent"))
        await db.commit()

    # Release configuration: the job store is the BUSINESS database — the
    # source that survives app-instance replacement (blue-green deploys
    # migrate the business DB, never a container-local file).
    original_db_url = settings.DATABASE_URL
    settings.DATABASE_URL = f"sqlite+aiosqlite:///{tmp_path / 'business.db'}"

    manager = ScheduleManager()  # release configuration: business-DB job store
    set_shared_schedule_manager(manager)
    app = FastAPI()
    try:
        # The REST DI seam resolves the SAME owner the app lifecycle starts.
        assert get_schedule_manager() is manager
        await start_schedule_runtime(app)
        assert app.state.schedule_manager is manager

        # The REST creation path (the route's service call) registers into
        # the owned persistent job store.
        async with dispatch_db() as db:
            service = ScheduledTaskService(db, get_schedule_manager())
            task = await service.create_task(
                workspace_id=ws_id,
                name=f"api-cron-{uuid.uuid4().hex[:6]}",
                cron_expression=f"0 0 1 {(datetime.now(UTC).month + 5) % 12 + 1} *",
                agent_id=agent_id,
                execution_config={"message": "hello"},
                max_concurrent_runs=5,
            )
            await db.commit()

        # Wait for real reconciliation, then make the registered job due
        # without depending on wall-clock minute boundaries.
        async with asyncio.timeout(45):
            while not app.state.schedule_runtime.owns:
                await asyncio.sleep(0.02)
            scheduler = manager._get_scheduler()
            while scheduler.get_job(str(task.id)) is None:
                await asyncio.sleep(0.02)
        first_fire = datetime.now(UTC) - timedelta(seconds=2)
        scheduler.modify_job(str(task.id), next_run_time=first_fire)
        async with asyncio.timeout(30):
            while not executor.calls:
                await asyncio.sleep(0.02)
        assert [call["triggered_at"] for call in executor.calls] == [first_fire]

        # Persist an overdue fire with the previous release's one-second
        # grace while paused, then let only the replacement consume it.
        scheduler.pause()
        second_fire = datetime.now(UTC) - timedelta(seconds=2)
        scheduler.modify_job(str(task.id), next_run_time=second_fire, misfire_grace_time=1)
        await stop_schedule_runtime(app)
        set_shared_schedule_manager(ScheduleManager())  # the replacement instance
        await start_schedule_runtime(app)
        async with asyncio.timeout(30):
            while len(executor.calls) < 2:
                await asyncio.sleep(0.02)
        assert [call["triggered_at"] for call in executor.calls] == [first_fire, second_fire]
        assert {call["task_id"] for call in executor.calls} == {task.id}
        # one Task/Run per real fire, across the replacement
        assert len(store.submissions) == len(executor.calls)
    finally:
        await stop_schedule_runtime(app)
        set_shared_schedule_manager(None)
        set_executor_registry(None)
        settings.DATABASE_URL = original_db_url


def test_release_jobstore_is_the_business_database_not_a_local_file(tmp_path):
    """Release configuration derives the job store from the business DB."""

    from hecate.core.composition.durable_platform import to_sync_database_url
    from hecate.core.config import settings
    from hecate.execution.scheduling.manager import business_jobstore_url

    original = settings.DATABASE_URL
    settings.DATABASE_URL = f"sqlite+aiosqlite:///{tmp_path / 'business.db'}"
    try:
        derived = business_jobstore_url()
        assert derived == to_sync_database_url(f"sqlite+aiosqlite:///{tmp_path / 'business.db'}")
        assert "jobs.sqlite" not in derived  # never a container-local file
    finally:
        settings.DATABASE_URL = original


def test_image_installs_the_scheduling_extra():
    """The app image must carry the scheduling dependencies (apscheduler, croniter)."""

    import tomllib
    from pathlib import Path

    root = Path(__file__).resolve().parents[3]
    dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")
    with (root / "pyproject.toml").open("rb") as config:
        scheduling_dependencies = tomllib.load(config)["project"]["optional-dependencies"]["scheduling"]
    assert ".[dev,scheduling]" in dockerfile, "the image install must include the scheduling extra"
    assert any(requirement.startswith("psycopg[binary]") for requirement in scheduling_dependencies)
