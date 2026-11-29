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
import hashlib
import logging
import uuid
from datetime import UTC, datetime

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

    def _get_scheduler(self) -> object:
        """Lazily create and return the APScheduler instance."""
        if self._scheduler is not None:
            return self._scheduler

        try:
            from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
            from apscheduler.schedulers.asyncio import AsyncIOScheduler
        except ImportError as err:
            raise ImportError(
                "apscheduler is required for scheduling. Install with: pip install hecate[scheduling]"
            ) from err

        jobstores: dict[str, object] = {
            "default": SQLAlchemyJobStore(url=self._database_url or "sqlite:///jobs.sqlite")
        }
        self._scheduler = AsyncIOScheduler(jobstores=jobstores)
        return self._scheduler

    async def start(self) -> None:
        """Start the scheduler."""
        try:
            scheduler = self._get_scheduler()
            scheduler.start()
            logger.info("ScheduleManager started")
        except ImportError:
            logger.info("ScheduleManager disabled — apscheduler not installed")

    async def stop(self) -> None:
        """Shutdown the scheduler gracefully."""
        if self._scheduler is not None:
            self._scheduler.shutdown(wait=True)
            self._scheduler = None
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
                self._execute_task,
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
        callback (APScheduler supplies it): it is the trigger's durable
        identity, so repeated or delayed callbacks for one fire share one
        execution identity and a not-yet-due callback never mints one.

        Args:
            task_id: UUID of the task to execute.
            scheduled_run_time: The fire's scheduled time, when the caller
                is the scheduler (or a probe replaying one fire).
        """
        async with async_session_factory() as session:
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
            # already enqueued mint nothing new — and after a crash between
            # enqueue and bookkeeping, the submission registry is exactly
            # the anchor that remembers the fire. The durable fleet owns
            # that trigger now.
            if await self._fire_already_enqueued(task_id, fire_at):
                logger.info("Task %s fire %s already has its durable Task/Run; not re-dispatching", task_id, fire_at)
                return

            # Project open executions BEFORE the concurrency count: a
            # completed durable trigger frees its slot, an unfinished one
            # keeps occupying it.
            await self._project_open_executions(session, task_id)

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

            # Advisory lock for multi-node safety (PostgreSQL only; a
            # single-process sqlite profile has no competing node)
            acquired = True
            lock_id = 0
            if session.bind is not None and session.bind.dialect.name == "postgresql":
                lock_id = int(hashlib.sha256(f"{task_id}:{datetime.now(UTC).date()}".encode()).hexdigest()[:15], 16)
                lock_result = await session.execute(text("SELECT pg_try_advisory_lock(:lock_id)"), {"lock_id": lock_id})
                acquired = bool(lock_result.scalar_one())
            if not acquired:
                logger.debug("Skipping task %s — another node is executing", task_id)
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
            finally:
                # Unlock on the SAME transaction/connection as the lock:
                # PostgreSQL session advisory locks live on the connection,
                # so a mid-flow commit would strand the lock on a pooled
                # connection and block every later fire of the schedule.
                if lock_id:
                    await session.execute(text("SELECT pg_advisory_unlock(:lock_id)"), {"lock_id": lock_id})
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
    async def _fire_already_enqueued(task_id: uuid.UUID, fire_at: datetime) -> bool:
        """Whether this fire already has its durable Task/Run (a replay)."""

        # Lazy sibling-domain import: ops must not import the composition
        # domain at module level (tests/test_layering_domain.py).
        from hecate.core.composition.durable_platform import get_durable_suite

        try:
            lookup = getattr(get_durable_suite().store, "submission_for_key", None)
            if lookup is None:
                return False
            key = f"schedule:{task_id}:{fire_at.isoformat()}"
            return await asyncio.to_thread(lookup, key) is not None
        except Exception:  # noqa: BLE001 — no durable suite: nothing to dedupe against
            return False

    async def _project_open_executions(self, session: AsyncSession, task_id: uuid.UUID) -> None:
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
                row.status = terminal_status[state]
                row.completed_at = datetime.now(UTC)
                if state != "succeeded":
                    row.error_message = str(
                        ((record.extra or {}).get("result") or {}).get("error") or f"durable task reached {state}"
                    )
