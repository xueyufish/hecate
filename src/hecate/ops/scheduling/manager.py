"""Scheduled task manager wrapping APScheduler with PostgreSQL job store.

Provides cron-based scheduling with:

- :class:`ScheduleManager` — manages APScheduler lifecycle and job CRUD
- Advisory lock support for multi-node execution
- Cron expression validation via croniter
- Trigger dispatch through the executor registry (step6 wiring): a cron
  fire resolves the scheduled task's target (agent/workflow) and runs it
  through the registered executor — the same entry-service path as every
  migrated entry chain. No execution happens without an executor result.
- Graceful degradation when apscheduler is not installed
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.core.database import async_session_factory
from hecate.models.scheduled_task import (
    ExecutionStatus,
    ScheduledTaskExecutionModel,
    ScheduledTaskModel,
    ScheduleState,
    TriggerType,
)

logger = logging.getLogger(__name__)

# Lazy import guard — apscheduler may not be installed
_apscheduler: object | None = None
_croniter: object | None = None

# Process-level executor registry: built once, reused by every cron fire.
_executor_registry: object | None = None


def _get_executor_registry() -> object:
    """Lazily create the default executor registry (agent + workflow)."""

    global _executor_registry  # noqa: PLW0603
    if _executor_registry is None:
        from hecate.ops.scheduling.executors import create_default_registry

        _executor_registry = create_default_registry()
    return _executor_registry


def set_executor_registry(registry: object) -> None:
    """Override the process registry (tests inject stub executors)."""

    global _executor_registry  # noqa: PLW0603
    _executor_registry = registry


# Process's single scheduler owner. The APScheduler persistent job store
# must be owned by exactly ONE scheduler instance: API registration,
# persisted-job recovery and the running scheduler share this instance
# and its configuration (APScheduler 3 user guide, job stores).
_shared_manager: ScheduleManager | None = None


def get_shared_schedule_manager() -> ScheduleManager:
    """The process's single scheduler owner (explicit single-instance)."""

    global _shared_manager  # noqa: PLW0603
    if _shared_manager is None:
        _shared_manager = ScheduleManager()
    return _shared_manager


def set_shared_schedule_manager(manager: ScheduleManager | None) -> None:
    """Replace the process's scheduler owner (host/test configuration seam)."""

    global _shared_manager  # noqa: PLW0603
    _shared_manager = manager


class ScheduleOwnership:
    """Deploy-level unique consumer for the shared scheduler job store.

    Blue-green deploys run several app instances against one business
    database, and APScheduler delivers a shared job store's due jobs to
    EVERY running scheduler — so exactly one instance may run it. The
    ownership lease is a PostgreSQL advisory lock held on a dedicated
    connection: it releases the moment the owner dies, followers poll to
    take over, and the successor's scheduler restores the persisted
    jobs. A SQLite profile has no competing node and owns outright.

    The owner also RECONCILES the scheduler against the shared schedule
    rows every cycle: registrations submitted through any instance land
    in the business database first (REST create/update/delete writes the
    row), and this path projects them into the one owned scheduler —
    additions, updates and deletions included.
    """

    # Stable across deployments ("HECASCH"): every instance computes the
    # same key, so exactly one of them can hold the advisory lock.
    _LOCK_ID = 0x48454341534348

    def __init__(
        self,
        manager: ScheduleManager,
        *,
        poll_interval: float = 15.0,
    ) -> None:
        self._manager = manager
        self._poll_interval = poll_interval
        self._stop = asyncio.Event()
        self._lock_connection: Any = None
        self._lock_engine: Any = None
        self._owns = False

    @property
    def owns(self) -> bool:
        """Whether this instance is the active scheduler consumer."""

        return self._owns

    async def run(self) -> None:
        """Own the scheduler while this instance holds the lease."""

        while not self._stop.is_set():
            try:
                if not self._owns and await self._try_acquire():
                    await self._manager.start()
                    self._owns = True
                    logger.info("Schedule runtime acquired the deploy ownership lease")
                if self._owns:
                    await self._manager.reconcile_schedules()
            except Exception:  # noqa: BLE001 — one bad cycle never stops the lease loop
                logger.exception("scheduler ownership cycle failed")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self._poll_interval)
            except TimeoutError:
                continue
        await self._release()
        await self._manager.stop()
        self._owns = False

    async def stop(self) -> None:
        """Ask the loop to release the lease and stop the owned scheduler."""

        self._stop.set()

    async def _try_acquire(self) -> bool:
        """Take the deploy lease: one held advisory connection on the job store.

        The lease guards exactly the shared job store (the contended
        resource): the business database in release configuration.
        """

        from hecate.core.composition.durable_platform import create_sync_engine

        try:
            engine = create_sync_engine(self._manager.jobstore_url)
        except Exception:  # noqa: BLE001 — an unbuildable store is not owned
            return False
        if engine.dialect.name != "postgresql":
            # A single-node profile has no competing consumer.
            engine.dispose()
            return True

        def _lock() -> Any:
            connection = engine.connect()
            acquired = bool(
                connection.execute(
                    text("SELECT pg_try_advisory_lock(:lock_id)"), {"lock_id": self._LOCK_ID}
                ).scalar_one()
            )
            if not acquired:
                connection.close()
            return connection if acquired else None

        try:
            connection = await asyncio.to_thread(_lock)
        except Exception:  # noqa: BLE001 — an unverifiable lease is not owned
            with contextlib.suppress(Exception):
                engine.dispose()
            return False
        if connection is None:
            engine.dispose()
            return False
        # HOLD the connection: the session-level advisory lock lives on it
        # and releases the moment this process dies — the follower's next
        # poll then takes over the shared job store.
        self._lock_connection = connection
        self._lock_engine = engine
        return True

    async def _release(self) -> None:
        connection, engine = self._lock_connection, self._lock_engine
        self._lock_connection, self._lock_engine = None, None
        if connection is not None:

            def _unlock() -> None:
                with contextlib.suppress(Exception):
                    connection.execute(text("SELECT pg_advisory_unlock(:lock_id)"), {"lock_id": self._LOCK_ID})
                connection.close()
                if engine is not None:
                    engine.dispose()

            await asyncio.to_thread(_unlock)


def _get_croniter() -> object:
    """Lazy import of croniter."""
    global _croniter  # noqa: PLW0603
    if _croniter is None:
        try:
            import croniter as _ci

            _croniter = _ci
        except ImportError as err:
            raise ImportError(
                "croniter is required for scheduling. Install with: pip install hecate[scheduling]"
            ) from err
    return _croniter


async def _cron_job(task_id: uuid.UUID) -> uuid.UUID:
    """Identify the persisted cron job to the scheduler's event listener."""
    return task_id


def business_jobstore_url() -> str:
    """The persistent business database as the scheduler's job store.

    The job source must survive APP-INSTANCE REPLACEMENT: a blue-green
    deploy migrates the business database, never a container-local file.
    Registering on the business database hands every registered job to
    the next instance's scheduler — which, as the process's single owner,
    is the only consumer of that store.
    """

    from hecate.core.composition.durable_platform import to_sync_database_url
    from hecate.core.config import settings

    return to_sync_database_url(settings.DATABASE_URL)


class ScheduleManager:
    """Manage cron-based task scheduling with APScheduler.

    Wraps APScheduler with PostgreSQL job store for durable scheduling.
    Gracefully degrades when apscheduler is not installed.

    Args:
        database_url: SQLAlchemy connection string for the job store.
    """

    def __init__(self, database_url: str | None = None) -> None:
        self._database_url = database_url
        self._scheduler: object | None = None
        self._cron_dispatches: set[asyncio.Task[None]] = set()
        self._loop: asyncio.AbstractEventLoop | None = None

    @property
    def jobstore_url(self) -> str:
        """The persistent job store's URL — the business DB in release config."""

        return self._database_url or business_jobstore_url()

    def _get_scheduler(self) -> object:
        """Lazily create and return the APScheduler instance."""
        if self._scheduler is not None:
            return self._scheduler

        try:
            from apscheduler.events import EVENT_JOB_EXECUTED
            from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
            from apscheduler.schedulers.asyncio import AsyncIOScheduler
        except ImportError as err:
            raise ImportError(
                "apscheduler is required for scheduling. Install with: pip install hecate[scheduling]"
            ) from err

        jobstores: dict[str, object] = {"default": SQLAlchemyJobStore(url=self.jobstore_url)}
        scheduler = AsyncIOScheduler(jobstores=jobstores)
        scheduler.add_listener(self._on_cron_executed, EVENT_JOB_EXECUTED)
        self._scheduler = scheduler
        return self._scheduler

    def _on_cron_executed(self, event) -> None:
        # APScheduler 3 exposes the fire time on the execution event, but
        # notifies listeners off the event loop: marshal the dispatch back
        # to the loop captured at start() before touching asyncio.
        task_id = event.retval
        logger.info("Cron fire observed for job %s (retval %r)", event.job_id, task_id)
        if not (isinstance(task_id, uuid.UUID) and str(task_id) == event.job_id):
            return
        loop = self._loop
        if loop is None:
            logger.warning(
                "Schedule %s fired with no running scheduler loop; fire %s dropped", task_id, event.scheduled_run_time
            )
            return

        def _schedule() -> None:
            dispatch = asyncio.ensure_future(self._dispatch_cron_fire(task_id, event.scheduled_run_time))
            self._cron_dispatches.add(dispatch)
            dispatch.add_done_callback(self._cron_dispatches.discard)

        loop.call_soon_threadsafe(_schedule)

    async def _dispatch_cron_fire(self, task_id: uuid.UUID, fire_at: datetime) -> None:
        try:
            await self._execute_task(task_id, scheduled_run_time=fire_at)
        except Exception:
            logger.exception("Schedule %s failed to record cron fire %s", task_id, fire_at)

    async def start(self) -> None:
        """Start the scheduler."""
        try:
            scheduler = self._get_scheduler()
            self._loop = asyncio.get_running_loop()
            scheduler.start()
            logger.info("ScheduleManager started")
        except ImportError:
            logger.info("ScheduleManager disabled — apscheduler not installed")

    async def stop(self) -> None:
        """Shutdown the scheduler gracefully."""
        if self._scheduler is not None:
            self._scheduler.remove_listener(self._on_cron_executed)
            self._scheduler.shutdown(wait=True)
            self._scheduler = None
            await asyncio.gather(*self._cron_dispatches)
            self._loop = None
            logger.info("ScheduleManager stopped")

    def validate_cron(self, expression: str) -> bool:
        """Validate a cron expression.

        Args:
            expression: 5-field cron expression (e.g. ``*/5 * * * *``).

        Returns:
            True if valid, False otherwise.
        """
        try:
            croniter_mod = _get_croniter()
            croniter_cls = croniter_mod.croniter
            croniter_cls(expression)
            return True
        except (ValueError, ImportError):
            return False

    def calculate_next_run(self, cron_expression: str, timezone: str = "UTC") -> datetime:
        """Calculate the next run time for a cron expression.

        Args:
            cron_expression: Valid 5-field cron expression.
            timezone: Timezone for calculation.

        Returns:
            The next scheduled datetime.
        """
        croniter_mod = _get_croniter()
        croniter_cls = croniter_mod.croniter
        now = datetime.now(UTC)
        cron = croniter_cls(cron_expression, now)
        return cron.get_next(datetime)

    async def reconcile_schedules(self) -> None:
        """Project the shared schedule ROWS into the owned scheduler.

        Registrations from ANY instance land in the business database
        first (REST create/update/delete writes the row); this path is
        the synchronization into the one owned scheduler — additions,
        cron updates and deletions included. Runs on the ownership cycle:
        a non-owner's ``add_schedule`` only queues in ITS process, so the
        rows are the shared truth.
        """

        async with async_session_factory() as session:
            rows = (
                (await session.execute(select(ScheduledTaskModel).where(ScheduledTaskModel.deleted.is_(False))))
                .scalars()
                .all()
            )
        wanted = {
            str(row.id): row
            for row in rows
            if row.enabled
            and row.state == ScheduleState.ACTIVE.value
            and (row.execution_config or {}).get("retired") is None
        }
        if self._scheduler is None:
            return
        current = {job.id for job in self._scheduler.get_jobs()}
        for job_id in current - set(wanted):
            with contextlib.suppress(Exception):
                self._scheduler.remove_job(job_id)
        for row in wanted.values():
            await self.add_schedule(row)

    async def add_schedule(self, task: ScheduledTaskModel) -> None:
        """Add a scheduled task to APScheduler.

        Args:
            task: The task model with cron expression and execution config.
        """
        config = task.execution_config or {}
        if (
            task.deleted
            or not task.enabled
            or task.state != ScheduleState.ACTIVE.value
            or config.get("retired") is not None
        ):
            # M1-T2 graph retirement: a deactivated (or retired) row must
            # never re-register — revival attempts cannot re-dispatch it.
            logger.debug("Not scheduling task %s — disabled, inactive or retired", task.id)
            return
        try:
            from apscheduler.triggers.cron import CronTrigger

            scheduler = self._get_scheduler()

            parts = task.cron_expression.split()
            trigger = CronTrigger(
                minute=parts[0],
                hour=parts[1],
                day=parts[2],
                month=parts[3],
                day_of_week=parts[4],
                timezone=task.timezone or "UTC",
            )

            scheduler.add_job(
                _cron_job,
                trigger=trigger,
                id=str(task.id),
                name=task.name,
                kwargs={"task_id": task.id},
                replace_existing=True,
            )
            logger.info("Added schedule for task %s (%s)", task.id, task.cron_expression)
        except ImportError:
            logger.debug("APScheduler not available — schedule not added")

    async def remove_schedule(self, task_id: uuid.UUID) -> None:
        """Remove a scheduled task from APScheduler.

        Args:
            task_id: UUID of the task to remove.
        """
        try:
            scheduler = self._get_scheduler()
            scheduler.remove_job(str(task_id))
            logger.info("Removed schedule for task %s", task_id)
        except Exception:
            logger.debug("Failed to remove schedule for task %s (may not exist)", task_id)

    async def update_schedule(self, task: ScheduledTaskModel) -> None:
        """Update a schedule by removing and re-adding it.

        Args:
            task: Updated task model.
        """
        await self.remove_schedule(task.id)
        if task.enabled and task.state == ScheduleState.ACTIVE.value:
            await self.add_schedule(task)

    async def _execute_task(self, task_id: uuid.UUID, scheduled_run_time: datetime | None = None) -> None:
        """Execute one cron fire (called by APScheduler).

        Includes advisory lock check for multi-node safety and
        max_concurrent_runs enforcement. The trigger dispatches through the
        executor registry (agent/workflow target resolution); the execution
        record reflects the executor's real result — there is no
        record-success-without-executing path.

        ``scheduled_run_time`` is the cron's ACTUAL due time for this
        callback (forwarded from the APScheduler event): it is the trigger's durable
        identity, so repeated or delayed callbacks for one fire share one
        execution identity and a not-yet-due callback never mints one.

        Args:
            task_id: UUID of the task to execute.
            scheduled_run_time: The fire's scheduled time, when the caller
                is the scheduler (or a probe replaying one fire).
        """
        async with async_session_factory() as session:
            # Quota and deduplication must see the rows committed by the
            # previous callback. The transaction owns the lock until commit
            # or rollback, including cancellation and database errors.
            if session.bind is not None and session.bind.dialect.name == "postgresql":
                lock_id = int.from_bytes(hashlib.sha256(task_id.bytes).digest()[:8], "big", signed=True)
                await session.execute(text("SELECT pg_advisory_xact_lock(:lock_id)"), {"lock_id": lock_id})
            # Load task
            result = await session.execute(select(ScheduledTaskModel).where(ScheduledTaskModel.id == task_id))
            task = result.scalar_one_or_none()
            if task is None or task.deleted or not task.enabled or task.state != ScheduleState.ACTIVE.value:
                return
            if (task.execution_config or {}).get("retired") is not None:
                return

            # The cron's actual due time is the trigger's durable identity.
            # A callback without one (replayed late with an advanced cursor,
            # or a direct invocation before the fire is due) must not mint
            # an execution identity — there is no fire to record.
            fire_at = self._fire_identity(task, scheduled_run_time)
            if fire_at is None:
                logger.info(
                    "Task %s callback carries no due fire (cursor %s); not dispatching",
                    task_id,
                    task.next_run_at,
                )
                return

            # Repeated or delayed callbacks for a fire whose durable Task is
            # already enqueued mint nothing new — and the submission
            # registry is exactly the anchor that remembers a fire whose
            # history row never committed (crash between enqueue and the
            # history write): the trigger ledger recovers to the SAME
            # durable Task/Run before the quota counts.
            if await self._recover_trigger_ledger(session, task, fire_at):
                logger.info("Task %s fire %s already has its durable Task/Run; not re-dispatching", task_id, fire_at)
                await session.commit()
                return

            # Project open executions BEFORE the concurrency count: a
            # completed durable trigger frees its slot, an unfinished one
            # keeps occupying it.
            await self.project_open_executions(session, task_id)

            # Check max_concurrent_runs
            active_count = await session.execute(
                select(func.count())
                .select_from(ScheduledTaskExecutionModel)
                .where(
                    ScheduledTaskExecutionModel.task_id == task_id,
                    ScheduledTaskExecutionModel.started_at.isnot(None),
                    ScheduledTaskExecutionModel.completed_at.is_(None),
                )
            )
            if (active_count.scalar_one() or 0) >= task.max_concurrent_runs:
                logger.debug("Skipping task %s — max concurrent runs reached", task_id)
                execution = ScheduledTaskExecutionModel(
                    task_id=task_id,
                    status=ExecutionStatus.SKIPPED.value,
                    triggered_by=TriggerType.CRON.value,
                )
                session.add(execution)
                await session.commit()
                return

            try:
                started = datetime.now(UTC)
                execution = ScheduledTaskExecutionModel(
                    task_id=task_id,
                    started_at=started,
                    status=ExecutionStatus.RUNNING.value,
                    triggered_by=TriggerType.CRON.value,
                )
                session.add(execution)

                # Dispatch through the executor registry: the scheduled row's
                # target binding decides which executor runs; the registry
                # runs it through the platform entry service (real
                # execution + Task/Run correlation), never a stub success.
                registry = _get_executor_registry()
                if (task.execution_config or {}).get("handler") is not None or task.workflow_id is not None:
                    # A pinned handler binding routes to the fixed-process
                    # executor regardless of row bindings: the upgrade
                    # mapping stamps a dispatch agent onto migrated rows,
                    # and the fixed-process submission confirms the
                    # deployment and tenant at the durable dispatch.
                    executor_type = "workflow"
                elif task.agent_id is not None:
                    executor_type = "agent"
                else:
                    raise ValueError("scheduled task has neither agent_id nor workflow_id; cannot resolve executor")
                executor = registry.get(executor_type)
                if executor is None:
                    raise ValueError(f"no executor registered for task type {executor_type!r}")
                executor_result = await executor.execute(
                    task_id,
                    dict(task.execution_config or {}),
                    workspace_id=task.workspace_id,
                    agent_id=task.agent_id,
                    workflow_id=task.workflow_id,
                    # The cron's actual due time is the trigger's durable
                    # identity: re-dispatching the same fire reuses one
                    # execution identity end to end.
                    triggered_at=fire_at,
                )
                if isinstance(executor_result, dict) and executor_result.get("submitted"):
                    # A queued durable execution is NOT a terminal success:
                    # the row stays open (status running, no completed_at,
                    # holding its concurrency slot) and closes only on the
                    # durable Task/Run's real terminal projection.
                    execution.status = ExecutionStatus.RUNNING.value
                    execution.completed_at = None
                    execution.result_summary = executor_result
                else:
                    success = isinstance(executor_result, dict) and executor_result.get("status") == "success"
                    execution.status = ExecutionStatus.SUCCESS.value if success else ExecutionStatus.FAILED.value
                    execution.completed_at = datetime.now(UTC)
                    execution.result_summary = executor_result if isinstance(executor_result, dict) else None
                    if not success:
                        error = executor_result.get("error") if isinstance(executor_result, dict) else None
                        execution.error_message = str(error or "executor reported a non-success status")

                if isinstance(executor_result, dict) and executor_result.get("retired"):
                    # Graph-era schedule without a handler binding (M1-T2
                    # review P1): persist the stable deactivation ONCE and
                    # never project another run — a retired schedule must
                    # stop re-dispatching from every trigger entry. History
                    # rows stay untouched and readable.
                    from hecate.ops.scheduling.retirement import retired_schedule_mark

                    config = dict(task.execution_config or {})
                    config.setdefault("retired", retired_schedule_mark(task))
                    task.execution_config = config
                    task.enabled = False
                    task.state = ScheduleState.PAUSED.value
                    task.next_run_at = None
                    await self.remove_schedule(task_id)
                else:
                    # Update task last_run_at and next_run_at. The next-run
                    # projection needs croniter (optional extra); without it
                    # the run keeps its previous projection — the executed
                    # result must not be marked failed over a missing
                    # calendar helper.
                    task.last_run_at = started
                    try:
                        task.next_run_at = self.calculate_next_run(task.cron_expression, task.timezone)
                    except ImportError:
                        logger.debug("croniter not installed; next_run_at left unchanged for task %s", task_id)

                await session.flush()
                logger.info(
                    "Executed scheduled task %s via %s executor: %s",
                    task_id,
                    executor_type,
                    execution.status,
                )
            except Exception as e:
                logger.error("Scheduled task %s execution failed: %s", task_id, e)
                execution.status = ExecutionStatus.FAILED.value
                execution.completed_at = datetime.now(UTC)
                execution.error_message = str(e)
            await session.commit()

    @staticmethod
    def _fire_identity(task: ScheduledTaskModel, scheduled_run_time: datetime | None) -> datetime | None:
        """The cron's actual due time for THIS callback — the trigger identity.

        ``scheduled_run_time`` is what the scheduler knows the fire to be:
        repeated or delayed callbacks for one fire carry the same value, so
        one fire keeps one durable execution identity. Direct invocations
        fall back to the row's due cursor and count as a fire only while
        that cursor is actually due — a not-yet-due cursor (a previous
        callback already advanced it) must never mint a second identity,
        and a missing cursor without a scheduler fire time is not a fire.
        """

        def _utc(value: datetime) -> datetime:
            # SQLite returns timezone-naive UTC timestamps where PostgreSQL
            # returns offsets; both normalize to UTC here.
            return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)

        if scheduled_run_time is not None:
            return _utc(scheduled_run_time)
        due = task.next_run_at
        if due is None:
            return None
        due = _utc(due)
        return due if due <= datetime.now(UTC) else None

    @staticmethod
    async def _recover_trigger_ledger(session: AsyncSession, task: ScheduledTaskModel, fire_at: datetime) -> bool:
        """Restore history rows lost between enqueue and the history write.

        The submission registry is the durable anchor for every fire: a
        crash after the durable Task/Run committed but before the history
        transaction leaves no row — no quota occupation and no projection
        target. Every enqueued fire of this schedule without a history row
        is restored to the SAME durable Task/Run (open, holding its
        concurrency slot) before the quota counts. Returns ``True`` when
        THIS fire is already enqueued (a replay: nothing new may mint).
        """

        # Lazy sibling-domain import: ops must not import the composition
        # domain at module level (tests/test_layering_domain.py).
        from hecate.core.composition.durable_platform import get_durable_suite

        task_id = task.id
        if task.workspace_id is None:
            return False
        prefix = f"schedule:{task_id}:"
        current_key = f"{prefix}{fire_at.isoformat()}"
        store = get_durable_suite().store
        if getattr(store, "session_factory", None) is None:
            lookup = getattr(store, "submission_for_key", None)
            return lookup is not None and await asyncio.to_thread(lookup, current_key) is not None
        rows = await asyncio.to_thread(ScheduleManager._submission_rows, store, prefix, task.workspace_id)
        if not rows:
            return False
        already = False
        known: set[str] = set()
        for record in (
            await session.execute(
                select(ScheduledTaskExecutionModel).where(ScheduledTaskExecutionModel.task_id == task_id)
            )
        ).scalars():
            ref = ((record.result_summary or {}).get("durable") or {}).get("task_ref")
            if ref:
                known.add(str(ref))
        for key, task_ref, run_ref in rows:
            if not key.startswith(prefix):
                continue
            if key == current_key:
                already = True
            if task_ref in known:
                continue
            fired_at = key[len(prefix) :]
            try:
                started = datetime.fromisoformat(fired_at)
            except ValueError:
                continue
            session.add(
                ScheduledTaskExecutionModel(
                    task_id=task_id,
                    started_at=started,
                    status=ExecutionStatus.RUNNING.value,
                    triggered_by=TriggerType.CRON.value,
                    result_summary={
                        "restored": True,
                        "fired_at": fired_at,
                        "durable": {"task_ref": task_ref, "run_ref": run_ref},
                    },
                )
            )
            known.add(task_ref)
            logger.info("Task %s fire %s: restored history row for durable Task %s", task_id, fired_at, task_ref)
        return already

    @staticmethod
    def _submission_rows(store: Any, prefix: str, workspace_id: uuid.UUID) -> list[tuple[str, str, str]]:
        """The schedule's enqueued fires from the submission registry."""

        with store.session_factory() as session:
            result = session.execute(
                text(
                    "SELECT key, task_issuer, task_id, run_issuer, run_id "
                    "FROM durable_submission WHERE key LIKE :prefix AND workspace = :workspace "
                    "AND subject = 'anonymous' ORDER BY key"
                ),
                {"prefix": f"{prefix}%", "workspace": str(workspace_id)},
            )
            return [
                (row.key, f"{row.task_issuer}/{row.task_id}", f"{row.run_issuer}/{row.run_id}")
                for row in result.fetchall()
            ]

    @staticmethod
    async def project_open_executions(session: AsyncSession, task_id: uuid.UUID) -> None:
        """Close execution rows from their durable Task/Run's terminal state.

        A submitted trigger stays ``running`` (occupying its concurrency
        slot) until its durable task reaches a terminal projection:
        queued and waiting-approval runs are NOT success, and this
        projection is the only path to a completed execution row.
        """

        # Lazy sibling-domain imports: the ops domain must not import the
        # execution/durable domains at module level (tests/test_layering_domain.py).
        from hecate.contracts.execution.references import task_ref as make_task_ref
        from hecate.core.composition.durable_platform import get_durable_suite

        open_rows = (
            (
                await session.execute(
                    select(ScheduledTaskExecutionModel).where(
                        ScheduledTaskExecutionModel.task_id == task_id,
                        ScheduledTaskExecutionModel.started_at.isnot(None),
                        ScheduledTaskExecutionModel.completed_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        if not open_rows:
            return
        store = get_durable_suite().store
        terminal_status = {
            "succeeded": ExecutionStatus.SUCCESS.value,
            "cancelled": ExecutionStatus.CANCELLED.value,
            "failed": ExecutionStatus.FAILED.value,
            "reconciliation_required": ExecutionStatus.FAILED.value,
        }
        for row in open_rows:
            summary = row.result_summary or {}
            durable = summary.get("durable") or {}
            ref = durable.get("task_ref") or summary.get("task_ref")
            if not isinstance(ref, str) or "/" not in ref:
                continue
            issuer, _, ref_id = ref.partition("/")
            record = await asyncio.to_thread(store.get_task_state, make_task_ref(issuer, ref_id))
            state = getattr(getattr(record, "lifecycle_state", None), "value", None)
            if state in terminal_status:
                status = terminal_status[state]
                result = (record.extra or {}).get("result")
                row.status = status
                row.completed_at = datetime.now(UTC)
                row.result_summary = {
                    **summary,
                    "status": status,
                    "durable": {**durable, "lifecycle_state": state},
                    "result": result if isinstance(result, dict) else summary.get("result"),
                }
                if state != "succeeded":
                    row.error_message = str(
                        (result.get("error") if isinstance(result, dict) else None) or f"durable task reached {state}"
                    )
