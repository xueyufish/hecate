"""Deploy-level scheduler ownership over a shared PostgreSQL job store (M1-T2).

Blue-green deploys run several app instances against one business
database; APScheduler delivers a shared job store's due jobs to EVERY
running scheduler, so exactly one instance may consume it. This matrix
runs two real APScheduler instances (blue + green) overlapping in a due
window and verifies the review's acceptance:

- the shared job is delivered EXACTLY ONCE while both instances overlap;
- additions and updates submitted through the NON-OWNER instance take
  effect (the owner reconciles the shared schedule rows into its
  scheduler);
- when the owner exits, the follower takes over and continues.

Without ``HECATE_STEP6_POSTGRES_URL`` this module reports an explicit
skip — a skip is never counted as a pass.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import uuid
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import hecate.models.scheduled_task  # noqa: F401  (metadata registration)
import hecate.ops.scheduling.manager as manager_module
import tests.conftest  # noqa: F401  (registers the full model set)
from hecate.core.database import Base
from hecate.models.organization import OrganizationModel
from hecate.models.scheduled_task import ScheduledTaskModel
from hecate.models.workflow import WorkflowModel
from hecate.ops.scheduling.executors import ExecutorRegistry, TaskExecutor
from hecate.ops.scheduling.manager import ScheduleManager, ScheduleOwnership, set_executor_registry

PG_URL = os.environ.get("HECATE_STEP6_POSTGRES_URL")

pytestmark = [
    pytest.mark.skipif(
        not PG_URL, reason="HECATE_STEP6_POSTGRES_URL not configured; scheduler ownership matrix reports skip"
    ),
    pytest.mark.timeout(600),
]

ORG = uuid.UUID("00000000-0000-0000-0000-000000000050")
WS = uuid.UUID("00000000-0000-0000-0000-000000000051")


class _CountingExecutor(TaskExecutor):
    """Stub executor counting the cron deliveries each instance makes."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def execute(
        self,
        task_id: uuid.UUID,
        task_config: dict[str, Any],
        *,
        workspace_id: uuid.UUID | None = None,
        agent_id: uuid.UUID | str | None = None,
        workflow_id: uuid.UUID | str | None = None,
        triggered_at: Any = None,
    ) -> dict[str, Any]:
        self.calls.append({"task_id": task_id, "config": dict(task_config), "triggered_at": triggered_at})
        return {"status": "success", "result": "done"}


async def _create_database(base_url: str, name: str) -> str:
    """One unique database per run (asyncpg cannot create databases)."""

    admin_url = (
        make_url(base_url).set(drivername="postgresql", database="postgres").render_as_string(hide_password=False)
    )
    import psycopg

    def _create() -> None:
        with psycopg.connect(admin_url, autocommit=True) as conn:
            conn.execute(psycopg.sql.SQL("CREATE DATABASE {}").format(psycopg.sql.Identifier(name)))

    await asyncio.to_thread(_create)
    return make_url(base_url).set(database=name).render_as_string(hide_password=False)


@pytest.fixture
async def ownership_stack(tmp_path):
    """One shared business database — the job store both instances consume."""

    db_name = "e2e_schedown_" + uuid.uuid4().hex[:10]
    async_url = await _create_database(PG_URL.replace("+psycopg", "+asyncpg"), db_name)
    sync_url = make_url(async_url).set(drivername="postgresql+psycopg").render_as_string(hide_password=False)

    engine = create_async_engine(async_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async with factory() as db:
        db.add(OrganizationModel(id=ORG, name="schedown-org", slug="schedown-org", owner_id=uuid.uuid4()))
        await db.commit()

    original_factory = manager_module.async_session_factory
    manager_module.async_session_factory = factory
    executor = _CountingExecutor()
    registry = ExecutorRegistry()
    registry.register("workflow", executor)
    set_executor_registry(registry)

    state = {
        "engine": engine,
        "factory": factory,
        "jobstore_url": sync_url,
        "executor": executor,
    }
    try:
        yield state
    finally:
        manager_module.async_session_factory = original_factory
        set_executor_registry(None)
        await engine.dispose()
        admin_url = (
            make_url(PG_URL).set(drivername="postgresql", database="postgres").render_as_string(hide_password=False)
        )
        import psycopg

        def _drop() -> None:
            with psycopg.connect(admin_url, autocommit=True) as conn:
                conn.execute(psycopg.sql.SQL("DROP DATABASE {} WITH (FORCE)").format(psycopg.sql.Identifier(db_name)))

        await asyncio.to_thread(_drop)


async def test_blue_green_overlap_delivers_once_and_the_follower_takes_over(ownership_stack) -> None:
    """Two real APScheduler instances overlap in a due window: one delivery,
    non-owner registrations take effect, and the follower continues after
    the owner exits.
    """
    stack = ownership_stack
    loop = asyncio.get_running_loop()

    # Two app instances (blue + green) over the SAME business database.
    blue = ScheduleManager(database_url=stack["jobstore_url"])
    green = ScheduleManager(database_url=stack["jobstore_url"])
    blue_owner = ScheduleOwnership(blue, poll_interval=2.0)
    green_owner = ScheduleOwnership(green, poll_interval=2.0)
    blue_task = loop.create_task(blue_owner.run())
    green_task = loop.create_task(green_owner.run())
    try:
        # Exactly ONE instance holds the deploy lease.
        deadline = loop.time() + 15
        while not (blue_owner.owns or green_owner.owns) and loop.time() < deadline:
            await asyncio.sleep(0.2)
        assert blue_owner.owns != green_owner.owns, "the deploy lease must elect exactly one consumer"
        owner, follower = (blue_owner, green_owner) if blue_owner.owns else (green_owner, blue_owner)
        follower_manager = follower._manager  # noqa: SLF001

        # A registration through the NON-OWNER instance lands in the shared
        # rows first; the owner's reconcile projects it into its scheduler.
        from hecate.ops.scheduling.service import ScheduledTaskService

        async with stack["factory"]() as db:
            workflow = WorkflowModel(name=f"overlap-wf-{uuid.uuid4().hex[:6]}", workspace_id=WS)
            db.add(workflow)
            await db.flush()
            service = ScheduledTaskService(db, follower_manager)
            task = await service.create_task(
                org_id=ORG,
                name=f"overlap-{uuid.uuid4().hex[:6]}",
                cron_expression="* * * * *",
                workflow_id=workflow.id,
                execution_config={"handler": {"name": "overlap_probe", "version": 1, "digest": "d"}},
                max_concurrent_runs=5,
            )
            await db.commit()

        # The due window: the shared job delivers EXACTLY ONCE despite two
        # schedulers being alive (the follower never ran one).
        deadline = loop.time() + 75
        while not stack["executor"].calls and loop.time() < deadline:
            await asyncio.sleep(1.0)
        assert stack["executor"].calls, "the shared job never delivered"
        await asyncio.sleep(10.0)  # a duplicate delivery would arrive with the same boundary
        assert len(stack["executor"].calls) == 1, stack["executor"].calls
        assert {call["task_id"] for call in stack["executor"].calls} == {task.id}

        # An UPDATE through the non-owner takes effect on the owner's job.
        owner_scheduler = owner._manager._get_scheduler()  # noqa: SLF001
        next_fire = owner_scheduler.get_job(str(task.id)).next_run_time
        async with stack["factory"]() as db:
            row = await db.get(ScheduledTaskModel, task.id)
            row.name = f"overlap-renamed-{uuid.uuid4().hex[:6]}"
            await db.commit()
        deadline = loop.time() + 15
        updated = False
        renamed = ""
        while not updated and loop.time() < deadline:
            job = owner_scheduler.get_job(str(task.id))
            # the reconciled job carries the UPDATED name
            renamed = str(job.name) if job is not None else ""
            updated = renamed.startswith("overlap-renamed-")
            if not updated:
                await asyncio.sleep(1.0)
        assert updated, "a non-owner's schedule update never reached the owner's scheduler"
        assert job.next_run_time == next_fire, "renaming must preserve the persisted cron cursor"

        # Owner exit: the follower takes over the shared job store and the
        # job continues.
        await owner.stop()
        owner_task = blue_task if owner is blue_owner else green_task
        await owner_task
        deadline = loop.time() + 15
        while not follower.owns and loop.time() < deadline:
            await asyncio.sleep(0.2)
        assert follower.owns, "the follower never took over after the owner exited"
        before = len(stack["executor"].calls)
        deadline = loop.time() + 75
        while len(stack["executor"].calls) <= before and loop.time() < deadline:
            await asyncio.sleep(1.0)
        assert len(stack["executor"].calls) > before, "the successor did not continue the shared job"
    finally:
        await blue_owner.stop()
        await green_owner.stop()
        for task_handle in (blue_task, green_task):
            if not task_handle.done():
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(task_handle, timeout=10)


async def test_disconnected_owner_cannot_reconnect_to_the_job_store(ownership_stack, monkeypatch) -> None:
    """Losing only the advisory-lock session fences a still-running scheduler."""
    stack = ownership_stack
    owner_manager = ScheduleManager(database_url=stack["jobstore_url"])
    owner = ScheduleOwnership(owner_manager, poll_interval=30)
    follower = ScheduleOwnership(ScheduleManager(database_url=stack["jobstore_url"]), poll_interval=0.1)
    owner_task = asyncio.create_task(owner.run())
    follower_task = None
    try:
        async with asyncio.timeout(10):
            while not owner.owns:
                await asyncio.sleep(0.01)
        old_scheduler = owner_manager._get_scheduler()  # noqa: SLF001
        async with stack["engine"].begin() as connection:
            assert await connection.scalar(
                text(
                    "SELECT pg_terminate_backend(pid, 5000) "
                    "FROM pg_locks WHERE locktype = 'advisory' AND granted "
                    "AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
                )
            )
        follower_task = asyncio.create_task(follower.run())
        async with asyncio.timeout(10):
            while not follower.owns:
                await asyncio.sleep(0.01)
        assert old_scheduler.running and not owner_task.done()
        with pytest.raises(ConnectionError, match="lost its ownership session"):
            old_scheduler.get_jobs()
        execute_task = AsyncMock()
        monkeypatch.setattr(owner_manager, "_execute_task", execute_task)
        await owner_manager._dispatch_cron_fire(uuid.uuid4(), datetime.now(UTC))  # noqa: SLF001
        execute_task.assert_not_awaited()
    finally:
        await owner.stop()
        await follower.stop()
        await owner_task
        if follower_task is not None:
            await follower_task
