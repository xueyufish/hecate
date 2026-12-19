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

import asyncio
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import hecate.execution.scheduling.manager as manager_module
import hecate.models.scheduled_task  # noqa: F401  (metadata registration)
import tests.conftest  # noqa: F401  (registers the full model set)
from hecate.core.database import Base
from hecate.execution.scheduling.executors import ExecutorRegistry, TaskExecutor
from hecate.execution.scheduling.manager import ScheduleManager, set_executor_registry
from hecate.execution.scheduling.retirement import GRAPH_SCHEDULE_RETIRED, migrate_graph_schedules
from hecate.execution.scheduling.service import ScheduledTaskService, ScheduleTargetError
from hecate.models.scheduled_task import (
    ScheduledTaskExecutionModel,
    ScheduledTaskModel,
    ScheduleState,
)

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
    agent_id: uuid.UUID | None = None,
) -> uuid.UUID:
    """A baseline-shaped graph-era row: workflow target, no handler pin."""

    async with factory() as db:
        if workflow_id is None:
            # The graph tables are gone; the legacy schedule rows survive as
            # plain UUID bindings on scheduled_tasks (no FK), which is exactly
            # what the retirement sweep reads.
            workflow_id = uuid.uuid4()
        task = ScheduledTaskModel(
            org_id=ORG,
            workspace_id=WS,
            name=f"legacy-{uuid.uuid4().hex[:6]}",
            cron_expression="*/5 * * * *",
            workflow_id=workflow_id,
            agent_id=agent_id,
            execution_config=config or {},
            state=state,
            enabled=enabled,
        )
        db.add(task)
        await db.commit()
        return task.id


async def _seed_dispatch_agent(factory: async_sessionmaker[AsyncSession], *, workspace_id: uuid.UUID = WS) -> uuid.UUID:
    """A dispatchable agent (builtin/in_process default deployment) in one tenant."""

    from hecate.models.agent import AgentModel
    from hecate.models.agent_deployment import AccessMode, AgentDeploymentModel, BackendType
    from hecate.models.agent_version import AgentVersionModel

    async with factory() as db:
        agent = AgentModel(workspace_id=workspace_id, name=f"dispatch-agent-{uuid.uuid4().hex[:6]}")
        db.add(agent)
        await db.flush()
        version = AgentVersionModel(agent_id=agent.id, version=1, config_snapshot={}, content_hash="a" * 64)
        db.add(version)
        await db.flush()
        db.add(
            AgentDeploymentModel(
                agent_id=agent.id,
                agent_version_id=version.id,
                workspace_id=workspace_id,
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


class _RetiringExecutor(TaskExecutor):
    """Executor double returning the production stable-refusal marker."""

    def __init__(self) -> None:
        self.calls = 0

    async def execute(
        self, task_id, task_config, *, workspace_id=None, agent_id=None, workflow_id=None, triggered_at=None
    ):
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
    agent_id = await _seed_dispatch_agent(dispatch_db)
    task_id = await _seed_legacy_schedule(dispatch_db, workflow_id=workflow_id, config={"input_data": {"x": 1}})
    binding = {"name": "suggestions", "version": 2, "digest": "pin-v2", "inputs": {"x": 1}}
    async with dispatch_db() as db:
        report = await migrate_graph_schedules(
            db, bindings={workflow_id: {"handler": binding, "agent_id": str(agent_id)}}
        )
    assert [entry["id"] for entry in report["migrated"]] == [str(task_id)]
    assert report["migrated"][0]["agent_id"] == str(agent_id)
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


async def test_retired_schedule_cannot_be_changed_resumed_or_manually_triggered(dispatch_db):
    task_id = await _seed_legacy_schedule(dispatch_db)
    async with dispatch_db() as db:
        await migrate_graph_schedules(db)
        service = ScheduledTaskService(db)
        with pytest.raises(ScheduleTargetError, match=GRAPH_SCHEDULE_RETIRED):
            await service.update_task(task_id, enabled=True, execution_config={})
        with pytest.raises(ScheduleTargetError, match=GRAPH_SCHEDULE_RETIRED):
            await service.resume_task(task_id)
        with pytest.raises(ScheduleTargetError, match=GRAPH_SCHEDULE_RETIRED):
            await service.trigger_manual_run(task_id)
        row = await service.get_task(task_id)
        assert row is not None and row.state == ScheduleState.PAUSED
        assert row.execution_config["retired"]["reason"] == GRAPH_SCHEDULE_RETIRED
        assert await service.list_executions(task_id) == ([], 0)


# --- runtime: stable refusal deactivates and stops re-dispatching ----------------


async def test_executor_retired_refusal_persists_deactivation_and_stops_next_run(dispatch_db):
    task_id = await _seed_legacy_schedule(dispatch_db)
    executor = _RetiringExecutor()
    registry = ExecutorRegistry()
    registry.register("workflow", executor)
    set_executor_registry(registry)

    await ScheduleManager()._execute_task(task_id, scheduled_run_time=datetime(2026, 1, 1, 6, 0, tzinfo=UTC))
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
    await ScheduleManager()._execute_task(task_id, scheduled_run_time=datetime(2026, 1, 1, 6, 0, tzinfo=UTC))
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


# --- the executable upgrade entry (review P1-2) ---------------------------------


async def _write_manifest(tmp_path, manifest: dict[str, Any]) -> str:
    import json

    path = tmp_path / "mapping.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return str(path)


async def test_upgrade_entry_migrates_and_deactivates_over_mapping_manifest(dispatch_db, tmp_path):
    """The actual upgrade entry runs the batch disposal over the manifest."""

    from hecate.execution.scheduling.upgrade import main

    mapped_wf = uuid.uuid4()
    agent_id = await _seed_dispatch_agent(dispatch_db)
    mapped_task = await _seed_legacy_schedule(dispatch_db, workflow_id=mapped_wf, config={"input_data": {"x": 1}})
    unbound_task = await _seed_legacy_schedule(dispatch_db)
    manifest_path = await _write_manifest(
        tmp_path,
        {
            str(mapped_wf): {
                "handler": {"name": "ticket_flow", "version": 1, "digest": "decl-approved", "inputs": {}},
                "agent_id": str(agent_id),
            }
        },
    )
    assert await asyncio.to_thread(main, ["--mapping", manifest_path], session_factory=dispatch_db) == 0

    async with dispatch_db() as db:
        migrated = await db.get(ScheduledTaskModel, mapped_task)
        assert (migrated.execution_config or {})["handler"]["name"] == "ticket_flow"
        assert str(migrated.agent_id) == str(agent_id)
        deactivated = await db.get(ScheduledTaskModel, unbound_task)
        assert deactivated.enabled is False
        assert (deactivated.execution_config or {})["retired"]["reason"] == GRAPH_SCHEDULE_RETIRED


async def test_upgrade_entry_is_restart_and_repeat_safe(dispatch_db, tmp_path):
    """Re-running the entry keeps pinned rows exactly as pinned (idempotent)."""

    from hecate.execution.scheduling.upgrade import main

    mapped_wf = uuid.uuid4()
    agent_id = await _seed_dispatch_agent(dispatch_db)
    mapped_task = await _seed_legacy_schedule(dispatch_db, workflow_id=mapped_wf)
    manifest_path = await _write_manifest(
        tmp_path,
        {
            str(mapped_wf): {
                "handler": {"name": "ticket_flow", "version": 1, "digest": "decl-approved", "inputs": {}},
                "agent_id": str(agent_id),
            }
        },
    )
    assert await asyncio.to_thread(main, ["--mapping", manifest_path], session_factory=dispatch_db) == 0
    async with dispatch_db() as db:
        first_pin = dict((await db.get(ScheduledTaskModel, mapped_task)).execution_config or {})
    assert await asyncio.to_thread(main, ["--mapping", manifest_path], session_factory=dispatch_db) == 0
    async with dispatch_db() as db:
        second_pin = dict((await db.get(ScheduledTaskModel, mapped_task)).execution_config or {})
    assert second_pin == first_pin
    assert second_pin["handler"]["digest"] == "decl-approved"


async def test_upgrade_entry_preserves_history_reads(dispatch_db, tmp_path):
    """Execution history rows survive the upgrade untouched and readable."""

    from hecate.execution.scheduling.upgrade import main

    mapped_wf = uuid.uuid4()
    agent_id = await _seed_dispatch_agent(dispatch_db)
    task_id = await _seed_legacy_schedule(dispatch_db, workflow_id=mapped_wf)
    history_id = uuid.uuid4()
    async with dispatch_db() as db:
        db.add(
            ScheduledTaskExecutionModel(
                id=history_id,
                task_id=task_id,
                status="success",
                triggered_by="cron",
                result_summary={"legacy": True},
            )
        )
        await db.commit()
    manifest_path = await _write_manifest(
        tmp_path,
        {
            str(mapped_wf): {
                "handler": {"name": "ticket_flow", "version": 1, "digest": "decl-approved", "inputs": {}},
                "agent_id": str(agent_id),
            }
        },
    )
    assert await asyncio.to_thread(main, ["--mapping", manifest_path], session_factory=dispatch_db) == 0
    async with dispatch_db() as db:
        history = await db.get(ScheduledTaskExecutionModel, history_id)
        assert history is not None
        assert history.result_summary == {"legacy": True}
        existing = select(ScheduledTaskExecutionModel).where(ScheduledTaskExecutionModel.task_id == task_id)
        rows = (await db.execute(existing)).scalars().all()
        assert [r.id for r in rows] == [history_id]


async def test_upgrade_entry_without_equivalents_keeps_first_retirement_date(dispatch_db, tmp_path):
    """An explicit empty mapping retires legacy schedules, preserving the audit timestamp on retry."""
    from hecate.execution.scheduling.upgrade import main

    task_id = await _seed_legacy_schedule(dispatch_db)
    manifest_path = await _write_manifest(tmp_path, {})
    retirements = []
    for _ in range(2):
        assert await asyncio.to_thread(main, ["--mapping", manifest_path], session_factory=dispatch_db) == 0
        async with dispatch_db() as db:
            task = await db.get(ScheduledTaskModel, task_id)
            assert task is not None and not task.enabled
            retirements.append(task.execution_config["retired"])
    assert retirements[0]["reason"] == GRAPH_SCHEDULE_RETIRED
    assert retirements[1] == retirements[0]


async def test_upgrade_entry_rejects_a_malformed_manifest_without_touching_rows(dispatch_db, tmp_path):
    """A malformed manifest upgrades nothing — validation precedes any write."""

    from hecate.execution.scheduling.upgrade import main

    task_id = await _seed_legacy_schedule(dispatch_db)
    manifest_path = await _write_manifest(tmp_path, {"not-a-uuid": {"handler": {"name": "x"}}})
    with pytest.raises(ValueError):
        main(["--mapping", manifest_path], session_factory=dispatch_db)
    async with dispatch_db() as db:
        untouched = await db.get(ScheduledTaskModel, task_id)
        assert untouched.enabled is True
        assert (untouched.execution_config or {}).get("retired") is None


# --- dispatch identity confirmation (review P2) ---------------------------------


async def test_migration_needs_identity_without_a_dispatch_agent(dispatch_db):
    """No identity anywhere: the row is NOT pinned — a correctable conclusion."""

    workflow_id = uuid.uuid4()
    task_id = await _seed_legacy_schedule(dispatch_db, workflow_id=workflow_id)
    async with dispatch_db() as db:
        report = await migrate_graph_schedules(
            db, bindings={workflow_id: {"name": "ticket_flow", "version": 1, "digest": "decl-approved", "inputs": {}}}
        )
    assert [entry["id"] for entry in report["needs_identity"]] == [str(task_id)]
    assert "mapping_identity_unconfirmed" in report["needs_identity"][0]["reason"]
    async with dispatch_db() as db:
        row = await db.get(ScheduledTaskModel, task_id)
    assert (row.execution_config or {}).get("handler") is None
    assert row.enabled is True


async def test_migration_needs_identity_for_a_cross_tenant_agent(dispatch_db):
    """A foreign-tenant agent is not a confirmed dispatch identity."""

    workflow_id = uuid.uuid4()
    foreign_agent = await _seed_dispatch_agent(dispatch_db, workspace_id=uuid.uuid4())
    task_id = await _seed_legacy_schedule(dispatch_db, workflow_id=workflow_id)
    async with dispatch_db() as db:
        report = await migrate_graph_schedules(
            db,
            bindings={
                workflow_id: {
                    "handler": {"name": "ticket_flow", "version": 1, "digest": "decl-approved", "inputs": {}},
                    "agent_id": str(foreign_agent),
                }
            },
        )
    assert [entry["id"] for entry in report["needs_identity"]] == [str(task_id)]
    assert "mapping_agent_wrong_tenant" in report["needs_identity"][0]["reason"]
    async with dispatch_db() as db:
        row = await db.get(ScheduledTaskModel, task_id)
    assert (row.execution_config or {}).get("handler") is None
    assert row.enabled is True


async def test_migration_with_a_valid_mapping_stamps_the_dispatch_agent(dispatch_db):
    """A same-tenant dispatchable agent confirms the identity and is stamped."""

    workflow_id = uuid.uuid4()
    agent_id = await _seed_dispatch_agent(dispatch_db)
    task_id = await _seed_legacy_schedule(dispatch_db, workflow_id=workflow_id)
    async with dispatch_db() as db:
        report = await migrate_graph_schedules(
            db,
            bindings={
                workflow_id: {
                    "handler": {"name": "ticket_flow", "version": 1, "digest": "decl-approved", "inputs": {}},
                    "agent_id": str(agent_id),
                }
            },
        )
    assert [entry["id"] for entry in report["migrated"]] == [str(task_id)]
    assert report["needs_identity"] == []
    async with dispatch_db() as db:
        row = await db.get(ScheduledTaskModel, task_id)
    assert str(row.agent_id) == str(agent_id)
    assert (row.execution_config or {})["handler"]["name"] == "ticket_flow"
