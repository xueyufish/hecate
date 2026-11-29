"""Scheduler dispatch wiring tests (step6 platform track, step5 tail).

``ScheduleManager._execute_task`` must route cron triggers through the
executor registry and record the executor's real result — success and
failure alike. The executor is stubbed (the real agent/workflow
executors have their own suites); the manager's dispatch, concurrency
gate, and execution-record mapping run for real.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import hecate.models.scheduled_task  # noqa: F401  (metadata registration)
import hecate.ops.scheduling.manager as manager_module
import tests.conftest  # noqa: F401  (registers the full model set)
from hecate.core.database import Base
from hecate.models.scheduled_task import (
    ExecutionStatus,
    ScheduledTaskExecutionModel,
    ScheduledTaskModel,
    ScheduleState,
)
from hecate.ops.scheduling.executors import ExecutorRegistry, TaskExecutor
from hecate.ops.scheduling.manager import ScheduleManager, set_executor_registry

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
        row = await _execution_row(dispatch_db, task_id)
        store.state = durable_state
        await ScheduleManager()._execute_task(task_id, scheduled_run_time=_NEXT_FIRE)
    async with dispatch_db() as db:
        closed = await db.get(ScheduledTaskExecutionModel, row.id)
    assert closed.status == expected
    assert closed.completed_at is not None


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
