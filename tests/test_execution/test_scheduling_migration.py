"""Persisted APScheduler references keep their original callable and shared state."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from importlib import import_module
from types import SimpleNamespace

import pytest
from apscheduler.util import ref_to_obj

from hecate.execution.scheduling import manager
from hecate.execution.scheduling.executors import create_default_registry
from hecate.execution.scheduling.service import ScheduledTaskService, ScheduleTargetError
from hecate.models.agent import AgentModel
from hecate.models.agent_deployment import AccessMode, AgentDeploymentModel, BackendType
from hecate.models.agent_principal import AgentPrincipalModel
from hecate.models.agent_version import AgentVersionModel
from hecate.models.scheduled_task import ScheduledTaskExecutionModel, ScheduledTaskModel, ScheduleState
from tests.test_execution.test_fixed_process import ORG, OWNER, WS
from tests.test_execution.test_fixed_process import harness as harness


def test_old_persisted_cron_job_reference_resolves_same_callable():
    assert ref_to_obj("hecate.ops.scheduling.manager:_cron_job") is manager._cron_job
    assert ref_to_obj("hecate.execution.scheduling.manager:_cron_job") is manager._cron_job


def test_legacy_modules_share_the_relocated_module_identity():
    for module in ("manager", "service", "executors", "retirement", "upgrade"):
        assert import_module(f"hecate.ops.scheduling.{module}") is import_module(
            f"hecate.execution.scheduling.{module}"
        )


class StubJobStore:
    def __init__(self, *job_ids):
        self.jobs = [SimpleNamespace(id=str(job_id)) for job_id in job_ids]
        self.removed = []

    def get_jobs(self):
        return self.jobs

    def remove_job(self, job_id):
        self.removed.append(job_id)

    def resume(self):
        pass


class StubRegistration:
    def __init__(self):
        self.added = []

    async def add_schedule(self, task):
        self.added.append(task.id)

    def calculate_next_run(self, _expression, _timezone):
        return datetime(2030, 1, 1, tzinfo=UTC)


@pytest.fixture
def real_schedule_admission(harness, monkeypatch):
    from hecate.core.composition import durable_platform

    monkeypatch.setattr(manager, "_executor_registry", create_default_registry())
    monkeypatch.setattr(manager, "async_session_factory", harness["session_factory"])
    monkeypatch.setattr(durable_platform, "get_durable_suite", lambda: harness["suite"])


async def test_unbound_agent_creation_blocks_until_explicit_resume(harness, monkeypatch, real_schedule_admission):
    from hecate.core.composition import durable_platform

    registration = StubRegistration()
    async with harness["session_factory"]() as db:
        agent = AgentModel(workspace_id=WS, name="unbound agent")
        db.add(agent)
        await db.flush()
        service = ScheduledTaskService(db, registration)
        task = await service.create_task(
            workspace_id=WS, name="legacy delivery", cron_expression="0 9 * * *", agent_id=agent.id
        )
        assert task.state == ScheduleState.ERROR.value
        assert task.enabled is False and task.next_run_at is None
        assert "not_dispatchable" in task.execution_config["durable_dispatch_blocked"]["reason"]
        assert registration.added == []
        with pytest.raises(ScheduleTargetError, match="not_dispatchable"):
            await service.resume_task(task.id, workspace_id=WS)
        version = AgentVersionModel(
            agent_id=agent.id, version=1, config_snapshot={"model": "stub"}, content_hash="a" * 64
        )
        db.add(version)
        await db.flush()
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
        await db.flush()
        with pytest.raises(ScheduleTargetError, match="principal_unavailable"):
            await service.resume_task(task.id, workspace_id=WS)
        db.add(
            AgentPrincipalModel(
                id=agent.id, agent_id=agent.id, workspace_id=WS, organization_id=ORG, owner_user_id=OWNER
            )
        )
        await db.flush()
        monkeypatch.setattr(durable_platform, "get_durable_suite", lambda: replace(harness["suite"], backend="stub"))
        with pytest.raises(ScheduleTargetError, match="durable_backend_required"):
            await service.resume_task(task.id, workspace_id=WS)
        monkeypatch.setattr(durable_platform, "get_durable_suite", lambda: harness["suite"])
        assert task.state == ScheduleState.ERROR.value
        resumed = await service.resume_task(task.id, workspace_id=WS)
        assert resumed.state == ScheduleState.ACTIVE.value and resumed.enabled
        assert "durable_dispatch_blocked" not in resumed.execution_config
        assert resumed.next_run_at is not None
        assert registration.added == [task.id]


async def test_owner_reconciliation_blocks_legacy_agents_before_the_first_fire(
    harness, monkeypatch, real_schedule_admission
):
    from sqlalchemy import select

    from hecate.core.composition import durable_platform

    async with harness["session_factory"]() as db:
        unbound = AgentModel(workspace_id=WS, name="unbound historical")
        db.add(unbound)
        await db.flush()
        previous_due = datetime(2030, 1, 1, 9, 0)
        rows = [
            ScheduledTaskModel(
                workspace_id=WS,
                org_id=ORG,
                name="legacy unbound",
                agent_id=unbound.id,
                cron_expression="0 9 * * *",
                next_run_at=previous_due,
            ),
            ScheduledTaskModel(
                workspace_id=WS,
                org_id=ORG,
                name="legacy stub",
                agent_id=harness["agent_id"],
                cron_expression="0 9 * * *",
            ),
        ]
        db.add_all(rows)
        await db.commit()
        row_ids = [row.id for row in rows]
    jobs = StubJobStore(*row_ids)
    scheduler = manager.ScheduleManager()
    scheduler._scheduler = jobs
    monkeypatch.setattr(durable_platform, "get_durable_suite", lambda: replace(harness["suite"], backend="stub"))
    await scheduler.reconcile_schedules()
    assert set(jobs.removed) == set(map(str, row_ids))
    # Even a previously persisted/late callback is held before dispatch.
    for task_id in row_ids:
        await scheduler._execute_task(task_id, scheduled_run_time=datetime.now(UTC))
    async with harness["session_factory"]() as db:
        rows = [await db.get(ScheduledTaskModel, task_id) for task_id in row_ids]
        assert all(row.state == ScheduleState.ERROR.value and not row.enabled for row in rows)
        assert "not_dispatchable" in rows[0].execution_config["durable_dispatch_blocked"]["reason"]
        assert rows[0].execution_config["durable_dispatch_blocked"]["previous_next_run_at"] == previous_due.isoformat()
        assert "durable_backend_required" in rows[1].execution_config["durable_dispatch_blocked"]["reason"]
        assert (await db.scalars(select(ScheduledTaskExecutionModel))).all() == []


async def test_ready_legacy_job_fires_durably_with_original_schedule_and_history(
    harness, monkeypatch, real_schedule_admission
):
    from apscheduler.events import EVENT_JOB_EXECUTED
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from sqlalchemy import select

    from hecate.core import database
    from hecate.execution import task_control

    monkeypatch.setattr(database, "async_session_factory", harness["session_factory"])
    # The scheduler submits; a separate durable worker owns model dispatch.
    monkeypatch.setattr(task_control, "_spawn_background", lambda coro: coro.close())
    async with harness["session_factory"]() as db:
        old = ScheduledTaskModel(
            workspace_id=WS,
            org_id=ORG,
            name="ready historical",
            agent_id=harness["agent_id"],
            cron_expression="0 9 * * *",
            execution_config={"message": "scheduled inventory"},
            last_run_at=datetime.now(UTC) - timedelta(days=1),
            max_concurrent_runs=5,
        )
        db.add(old)
        await db.flush()
        historical = ScheduledTaskExecutionModel(
            task_id=old.id,
            started_at=old.last_run_at,
            completed_at=old.last_run_at,
            status="success",
            triggered_by="cron",
            result_summary={"legacy": True},
        )
        db.add(historical)
        await db.commit()
        task_id, history_id = old.id, historical.id

    owner = manager.ScheduleManager()
    scheduler = AsyncIOScheduler()
    scheduler.start(paused=True)
    scheduler.add_listener(owner._on_cron_executed, EVENT_JOB_EXECUTED)
    owner._scheduler = scheduler
    owner._loop = asyncio.get_running_loop()
    try:
        old_ref = "hecate.ops.scheduling.manager:_cron_job"
        registered = scheduler.add_job(
            old_ref,
            trigger=owner._cron_trigger(old),
            id=str(task_id),
            name=old.name,
            kwargs={"task_id": task_id},
            misfire_grace_time=manager._MISFIRE_GRACE_SECONDS,
        )
        assert registered.__getstate__()["func"] == old_ref
        old_due = registered.next_run_time
        await owner.reconcile_schedules()
        kept = scheduler.get_job(str(task_id))
        assert kept.__getstate__()["func"] == old_ref and kept.next_run_time == old_due

        fire_at = datetime.now(UTC) + timedelta(milliseconds=250)
        scheduler.modify_job(str(task_id), next_run_time=fire_at)

        async def history_rows():
            async with harness["session_factory"]() as db:
                return (
                    await db.scalars(
                        select(ScheduledTaskExecutionModel).where(ScheduledTaskExecutionModel.task_id == task_id)
                    )
                ).all()

        async with asyncio.timeout(20):
            while len(rows := await history_rows()) < 2:
                await asyncio.sleep(0.05)
        previous = next(row for row in rows if row.id == history_id)
        submitted = next(row for row in rows if row.id != history_id)
        assert previous.result_summary == {"legacy": True}
        assert submitted.result_summary["submitted"] is True
        durable_ref = submitted.result_summary["durable"]["task_ref"]
        assert durable_ref.startswith("hecate/")
        async with harness["session_factory"]() as db:
            current = await db.get(ScheduledTaskModel, task_id)
            assert current.state == ScheduleState.ACTIVE.value and current.enabled
        # A replay of precisely that fire has no new durable association.
        await owner._dispatch_cron_fire(task_id, fire_at)
        assert len(await history_rows()) == 2
    finally:
        await owner.stop()
