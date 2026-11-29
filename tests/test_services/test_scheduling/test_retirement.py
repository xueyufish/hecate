"""Graph-era schedule retirement over baseline-generated records (M1-T2).

The migration accepts legacy scheduled rows exactly as the graph era left
them (workflow target, no handler binding): declared equivalent schedules
migrate to their pinned versioned handler (the pinned VERSION survives
later handler publications), every remaining graph-era row is persistently
deactivated with the stable ``graph_workflow_retired`` reason, history rows
stay readable, and the trigger entries stop re-dispatching — an executor's
stable ``retired`` refusal deactivates the row and never projects another
run, and retired rows cannot re-register with the scheduler.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import hecate.models.scheduled_task  # noqa: F401  (metadata registration)
import hecate.ops.scheduling.manager as manager_module
import tests.conftest  # noqa: F401  (registers the full model set)
from hecate.core.database import Base
from hecate.models.scheduled_task import (
    ScheduledTaskExecutionModel,
    ScheduledTaskModel,
    ScheduleState,
)
from hecate.models.workflow import WorkflowModel
from hecate.ops.scheduling.executors import ExecutorRegistry, TaskExecutor
from hecate.ops.scheduling.manager import ScheduleManager, set_executor_registry
from hecate.ops.scheduling.retirement import GRAPH_SCHEDULE_RETIRED, migrate_graph_schedules

WS = uuid.UUID("00000000-0000-0000-0000-000000000040")
ORG = uuid.UUID("00000000-0000-0000-0000-000000000041")


@pytest.fixture
async def dispatch_db():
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


async def _seed_legacy_schedule(
    factory: async_sessionmaker[AsyncSession],
    *,
    workflow_id: uuid.UUID | None = None,
    config: dict[str, Any] | None = None,
    enabled: bool = True,
    state: str = ScheduleState.ACTIVE.value,
) -> uuid.UUID:
    """A baseline-shaped graph-era row: workflow target, no handler pin."""

    async with factory() as db:
        if workflow_id is None:
            workflow = WorkflowModel(name=f"graph-wf-{uuid.uuid4().hex[:6]}", workspace_id=WS)
            db.add(workflow)
            await db.flush()
            workflow_id = workflow.id
        task = ScheduledTaskModel(
            org_id=ORG,
            workspace_id=WS,
            name=f"legacy-{uuid.uuid4().hex[:6]}",
            cron_expression="*/5 * * * *",
            workflow_id=workflow_id,
            execution_config=config or {},
            state=state,
            enabled=enabled,
        )
        db.add(task)
        await db.commit()
        return task.id


class _RetiringExecutor(TaskExecutor):
    """Executor double returning the production stable-refusal marker."""

    def __init__(self) -> None:
        self.calls = 0

    async def execute(self, task_id, task_config, *, workspace_id=None, agent_id=None, workflow_id=None):
        self.calls += 1
        return {
            "status": "failed",
            "reason": GRAPH_SCHEDULE_RETIRED,
            "retired": True,
            "error": f"scheduled workflow targets the retired graph stack (reason: {GRAPH_SCHEDULE_RETIRED})",
        }


# --- migration over baseline-generated records ----------------------------------


async def test_migration_deactivates_unbound_graph_schedules_with_stable_reason(dispatch_db):
    task_id = await _seed_legacy_schedule(dispatch_db)
    async with dispatch_db() as db:
        report = await migrate_graph_schedules(db)
    assert [entry["id"] for entry in report["deactivated"]] == [str(task_id)]
    assert report["deactivated"][0]["reason"] == GRAPH_SCHEDULE_RETIRED
    async with dispatch_db() as db:
        row = await db.get(ScheduledTaskModel, task_id)
    assert row.enabled is False
    assert row.state == ScheduleState.PAUSED.value
    assert row.next_run_at is None
    assert (row.execution_config or {})["retired"]["reason"] == GRAPH_SCHEDULE_RETIRED


async def test_migration_migrates_equivalent_schedules_preserving_bound_version(dispatch_db):
    workflow_id = uuid.uuid4()
    task_id = await _seed_legacy_schedule(dispatch_db, workflow_id=workflow_id, config={"input_data": {"x": 1}})
    binding = {"name": "suggestions", "version": 2, "digest": "pin-v2", "inputs": {"x": 1}}
    async with dispatch_db() as db:
        report = await migrate_graph_schedules(db, bindings={workflow_id: binding})
    assert [entry["id"] for entry in report["migrated"]] == [str(task_id)]
    assert report["migrated"][0]["handler"] == {
        "handler": "suggestions",
        "handler_version": 2,
        "handler_digest": "pin-v2",
    }
    async with dispatch_db() as db:
        row = await db.get(ScheduledTaskModel, task_id)
    # The schedule stays live and its pinned VERSION survives later handler
    # publications: the execution_config pin is the recorded binding.
    assert row.enabled is True
    assert row.state == ScheduleState.ACTIVE.value
    assert (row.execution_config or {})["handler"] == binding
    assert (row.execution_config or {})["migrated_from_graph_schedule"]["workflow_id"] == str(workflow_id)


async def test_migration_keeps_already_pinned_schedules_untouched(dispatch_db):
    binding = {"name": "openings", "version": 1, "digest": "pin-v1", "inputs": {}}
    task_id = await _seed_legacy_schedule(dispatch_db, config={"handler": binding})
    async with dispatch_db() as db:
        report = await migrate_graph_schedules(db)
    assert [entry["id"] for entry in report["kept"]] == [str(task_id)]
    async with dispatch_db() as db:
        row = await db.get(ScheduledTaskModel, task_id)
    assert (row.execution_config or {})["handler"] == binding
    assert row.enabled is True
    assert (row.execution_config or {}).get("retired") is None


# --- runtime: stable refusal deactivates and stops re-dispatching ----------------


async def test_executor_retired_refusal_persists_deactivation_and_stops_next_run(dispatch_db):
    task_id = await _seed_legacy_schedule(dispatch_db)
    executor = _RetiringExecutor()
    registry = ExecutorRegistry()
    registry.register("workflow", executor)
    set_executor_registry(registry)

    await ScheduleManager()._execute_task(task_id)
    async with dispatch_db() as db:
        row = await db.get(ScheduledTaskModel, task_id)
        executions = (
            (
                await db.execute(
                    select(ScheduledTaskExecutionModel).where(ScheduledTaskExecutionModel.task_id == task_id)
                )
            )
            .scalars()
            .all()
        )
    # The deactivation is persisted once: disabled, unpinned from the future,
    # with the stable reason on the row — and the failed run stays readable
    # as history.
    assert row.enabled is False
    assert row.state == ScheduleState.PAUSED.value
    assert row.next_run_at is None
    assert (row.execution_config or {})["retired"]["reason"] == GRAPH_SCHEDULE_RETIRED
    assert executions and executions[0].result_summary.get("retired") is True

    # A second tick (the job may still fire once) never re-dispatches.
    await ScheduleManager()._execute_task(task_id)
    assert executor.calls == 1


async def test_retired_rows_never_register_with_the_scheduler(dispatch_db):
    class _RecordingScheduler:
        def __init__(self) -> None:
            self.added: list[str] = []

        def add_job(self, func, *, id, **kwargs):
            self.added.append(id)

    scheduler = _RecordingScheduler()
    original = ScheduleManager._get_scheduler
    ScheduleManager._get_scheduler = lambda self: scheduler  # type: ignore[method-assign]
    try:
        task_id = await _seed_legacy_schedule(dispatch_db)
        async with dispatch_db() as db:
            retired = await db.get(ScheduledTaskModel, task_id)
            retired.enabled = False
            retired.state = ScheduleState.PAUSED.value
            retired.execution_config = {
                **(retired.execution_config or {}),
                "retired": {"reason": GRAPH_SCHEDULE_RETIRED},
            }
            await db.commit()
            await db.refresh(retired)
            await ScheduleManager().add_schedule(retired)
        assert scheduler.added == []
    finally:
        ScheduleManager._get_scheduler = original  # type: ignore[method-assign]
