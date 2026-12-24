"""Task executors for scheduled agent and fixed-process runs.

Provides:

- :class:`TaskExecutor` — ABC for scheduled task execution
- :class:`AgentExecutor` — runs an agent through the platform entry
  execution service (same assembly and Task/Run correlation as the
  HTTP/MCP/IM/A2A entries)
- :class:`WorkflowExecutor` — runs a pinned versioned-handler fixed
  process (M1-T2: graph-era workflow targets are retired — an unbound
  legacy target is refused with the stable ``graph_workflow_retired``
  reason and flagged so the trigger deactivates the schedule)
- :class:`ExecutorRegistry` — maps task_type strings to executor instances
"""

from __future__ import annotations

import logging
import uuid
from abc import ABC, abstractmethod
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger(__name__)


class TaskExecutor(ABC):
    """Abstract base class for scheduled task execution.

    Subclasses implement the actual execution logic for a specific
    task type (agent, workflow, etc.).
    """

    @abstractmethod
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
        """Execute a scheduled task.

        Args:
            task_id: UUID of the scheduled task.
            task_config: Task configuration (agent_id, input params, etc.).
            workspace_id: Workspace of the scheduled-task row, when the
                caller has it — the authoritative workspace attribution
                (overrides ``task_config``-derived values).
            agent_id: Agent binding of the scheduled-task row, if any.
            workflow_id: Workflow binding of the scheduled-task row, if any.
            triggered_at: The scheduled fire time of THIS trigger (the
                row's due ``next_run_at``). It is the trigger's durable
                identity: re-dispatching the same fire reuses the same
                execution identity instead of minting a second one.

        Returns:
            Dict with execution result (at minimum ``{"status": "success"}``).
        """


class _AgentScheduleAdmissionError(RuntimeError):
    """An agent trigger cannot satisfy the current durable binding."""


class AgentExecutor(TaskExecutor):
    """Execute a scheduled agent run through the platform entry service.

    The executor opens its own session (a background scheduler has no
    request context), resolves the agent row, and delegates to
    ``EntryExecutionService`` — the same entry service the HTTP chat,
    MCP, IM and A2A chains use — so the run gets the shared assembly
    (agent tools, guardrail bundle, event store) and Task/Run
    correlation. There is no direct LLM call here.

    Expected task_config keys:

    - ``agent_id`` (str): UUID of the agent to run (fallback when the
      executor is called without the row-context ``agent_id`` argument).
    - ``message`` (str): User message to send.
    """

    async def admission_error(self, db: Any, *, workspace_id: uuid.UUID | None, agent_id: uuid.UUID) -> str | None:
        """Check whether the agent schedule can enter durable dispatch today."""
        from hecate.core.composition.durable_platform import POSTGRES_BACKEND, get_durable_suite
        from hecate.execution.fixed_process import confirm_dispatch_identity

        issue = await confirm_dispatch_identity(db, workspace_id, agent_id, require_active_principal=True)
        if issue is not None:
            return issue
        if get_durable_suite().backend != POSTGRES_BACKEND:
            return "agent_schedule_durable_backend_required: configure the postgres durable backend"
        return None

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
        """Run an agent with the configured message."""
        del workflow_id
        resolved_agent_id = agent_id or task_config.get("agent_id")
        message = task_config.get("message", "")

        if not resolved_agent_id:
            return {"status": "failed", "error": "Missing agent_id in task_config"}

        if triggered_at is not None:
            if workspace_id is None:
                return {"status": "failed", "error": "Scheduled agent trigger has no workspace"}
            from hecate.execution.task_control import KillSwitchRefusedError

            try:
                return await self._submit_trigger(task_id, workspace_id, resolved_agent_id, message, triggered_at)
            except _AgentScheduleAdmissionError as exc:
                return {"status": "failed", "error": str(exc), "admission_blocked": str(exc)}
            except KillSwitchRefusedError as exc:
                # M2-T4: the fire is refused, recorded honestly and NOT a
                # schedule-level admission problem — the schedule stays
                # enabled and its next fire after the release is admitted.
                return {"status": "failed", "error": str(exc), "reason": exc.reason, "frozen": True}
            except Exception as exc:  # noqa: BLE001 — report scheduler failure
                logger.error("AgentExecutor submission failed for task %s: %s", task_id, exc)
                return {"status": "failed", "error": str(exc)}

        try:
            from sqlalchemy import select

            from hecate.core.database import async_session_factory
            from hecate.models.agent import AgentModel

            agent_uuid = (
                resolved_agent_id if isinstance(resolved_agent_id, uuid.UUID) else uuid.UUID(str(resolved_agent_id))
            )
            async with async_session_factory() as db:
                result = await db.execute(select(AgentModel).where(AgentModel.id == agent_uuid))
                agent = result.scalar_one_or_none()
                if agent is None:
                    return {"status": "failed", "error": f"Agent {resolved_agent_id} not found"}

                content = await self._run_via_entry_service(db, agent, message, workspace_id=workspace_id)
                # Commit so the Task/Run correlation rows written on this
                # session survive past its close (fail-open: a correlation
                # failure never blocks the execution result).
                await db.commit()

            logger.info("AgentExecutor completed for task %s agent %s", task_id, agent_uuid)
            return {"status": "success", "result": content}
        except Exception as e:
            logger.error("AgentExecutor failed for task %s: %s", task_id, e)
            return {"status": "failed", "error": str(e)}

    async def _submit_trigger(
        self,
        task_id: uuid.UUID,
        workspace_id: uuid.UUID,
        agent_id: uuid.UUID | str,
        message: str,
        triggered_at: datetime,
    ) -> dict[str, Any]:
        """Submit a cron fire through the durable entry with its stable identity."""
        from hecate.core.composition.durable_platform import POSTGRES_BACKEND, get_durable_suite
        from hecate.core.database import async_session_factory
        from hecate.execution.entry_service import EntryExecutionService
        from hecate.execution.task_control import TaskControlService

        suite = get_durable_suite()
        if suite.backend != POSTGRES_BACKEND:
            raise _AgentScheduleAdmissionError(
                "agent_schedule_durable_backend_required: configure the postgres durable backend"
            )
        fire_time = triggered_at.replace(tzinfo=UTC) if triggered_at.tzinfo is None else triggered_at
        fire_at = fire_time.astimezone(UTC).isoformat()
        async with async_session_factory() as db:
            identity = uuid.UUID(str(agent_id))
            issue = await self.admission_error(db, workspace_id=workspace_id, agent_id=identity)
            if issue is not None:
                raise _AgentScheduleAdmissionError(issue)
            service = TaskControlService(
                db,
                store=suite.store,
                recorder=suite.recorder,
                backend=suite.backend,
                ledger_source=suite.ledger_source,
                session_factory=async_session_factory,
            )
            outcome = await EntryExecutionService.submit_task(
                service,
                workspace_id=workspace_id,
                user_id=None,
                goal=message[:200] or "scheduled agent run",
                agent_id=identity,
                input={
                    "messages": [{"role": "user", "content": message}],
                    "controller_loop": True,
                    "approval_wait": True,
                    "schedule_trigger": {"schedule_id": str(task_id), "fired_at": fire_at},
                },
                idempotency_key=f"schedule:{task_id}:{fire_at}",
                verified_schedule_trigger=True,
            )
        return {
            "status": "queued",
            "submitted": True,
            "fired_at": fire_at,
            "durable": {
                "task_ref": f"{outcome.task_ref.issuer_domain}/{outcome.task_ref.id}",
                "run_ref": f"{outcome.run_ref.issuer_domain}/{outcome.run_ref.id}",
            },
        }

    async def _run_via_entry_service(
        self,
        db: Any,
        agent: Any,
        message: str,
        *,
        workspace_id: uuid.UUID | None,
    ) -> str:
        """Run one execution through the platform entry service."""
        from hecate_llm.service import llm_service

        from hecate.core.composition.entry_assembly import (
            build_tool_registry,
            get_shared_event_store,
            load_agent_tools,
        )
        from hecate.core.composition.guardrail_platform import assemble_guardrails
        from hecate.core.composition.runtime_port_adapter import create_runtime_port
        from hecate.execution.entry_service import CorrelationInput, EntryExecutionService

        effective_workspace = workspace_id or agent.workspace_id
        session_id = uuid.uuid4()

        tool_registry = None
        effective_tools: list[dict[str, Any]] = []
        bundle = None
        event_store = None
        if agent.tools:
            event_store = get_shared_event_store()
            tool_registry = build_tool_registry(
                db, skill_ref_manifest=getattr(agent, "_resolved_ref_manifest", None), workspace_id=agent.workspace_id
            )
            effective_tools = await load_agent_tools(db, agent.tools or [], workspace_id=agent.workspace_id)
            if effective_tools:
                bundle = await assemble_guardrails(
                    db,
                    workspace_id=effective_workspace,
                    agent_id=agent.id,
                    guardrail_config=getattr(agent, "guardrail_config", None),
                    event_store=event_store,
                    session_id=session_id,
                    dlp_scanner=None,
                )

        model_name = (
            agent.model_config_db.get("model", "gpt-4o") if isinstance(agent.model_config_db, dict) else "gpt-4o"
        )
        port = create_runtime_port(
            db,
            llm_service,
            tool_registry=tool_registry,
            workspace_id=effective_workspace,
            agent_id=agent.id,
        )
        entry = EntryExecutionService(
            port=port,
            entry_name="scheduled-agent",
            db=db,
            event_store=event_store,
            access_policy=bundle.access_policy if bundle else None,
            approval_callback=bundle.approval_callback if bundle else None,
            tool_policy_rules=bundle.rules if bundle else None,
            middleware_chains=bundle.middleware_chains if bundle else None,
            denial_tracker=bundle.denial_tracker if bundle else None,
        )
        correlation = CorrelationInput(
            workspace_id=effective_workspace,
            agent_id=agent.id,
            user_id=None,
            session_id=session_id,
            goal=message[:200] or None,
        )
        # agent_id makes the execution service resolve persona/skills from
        # the live agent row; model and tools are caller-resolved inputs.
        outcome = await entry.execute(
            session_id=session_id,
            agent_mode="chat",
            messages=[{"role": "user", "content": message}],
            model=model_name,
            tools=effective_tools or None,
            stream=False,
            agent_id=agent.id,
            workspace_id=effective_workspace,
            correlation=correlation,
        )
        if not outcome.correlated:
            logger.warning("Scheduled agent entry correlation missing (%s)", outcome.correlation.reason)
        result = outcome.result
        if not isinstance(result, dict):
            msg = f"Expected dict result for scheduled agent execution, got {type(result)}"
            raise TypeError(msg)
        return result.get("content", "") or ""


class WorkflowExecutor(TaskExecutor):
    """Submit a handler-bound fixed process to the durable dispatch.

    M1-T2 graph retirement: this executor NEVER submits the refused
    ``workflow`` mode — the graph stack is gone. A schedule whose
    ``execution_config`` pins a versioned handler binding (``handler:
    {"name", "version", "digest", "inputs"}``) submits that pinned fixed
    process as a durable Task per trigger (unique, retryable execution
    identity under the trigger's idempotency key): the recorded
    name/version/digest resolve through the registry, so publishing a
    newer handler version never re-binds a schedule pinned to an older
    one, and a redefined or withdrawn pin fails closed instead of
    silently reinterpreting it. External writes flow through the durable
    worker fleet's governed tool pipeline (policies, the fenced SQL Action
    Ledger, durable approval waits and receipt replay).

    Any other graph-era target (a workflow binding with no pinned
    handler — baseline-generated legacy records) is refused with the
    stable auditable reason ``graph_workflow_retired`` and flagged
    ``retired`` so the trigger persists the schedule's deactivation
    instead of projecting another run. Execution history rows are never
    touched.

    Expected task_config keys:

    - ``handler`` (dict): the pinned versioned handler binding.
    - ``agent_id`` (str, optional): dispatch agent fallback for the
      durable Task/Run identity when the row carries none.
    - ``workflow_id`` (str, optional): legacy graph-era target — refused
      unless a handler binding is pinned.
    """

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
        """Submit the pinned fixed process to the durable Task/Run dispatch.

        Each trigger submits ONE durable task under a stable per-trigger
        idempotency key (schedule id + scheduled fire time): the durable
        worker fleet executes it through the platform's fixed-process
        dispatch (pinned binding freeze, fenced SQL Action Ledger, durable
        approval waits and receipt replay), so a scheduling-process crash
        at an approval wait or after an external write leaves the trigger
        recoverable by any other process, and re-submitting the same fire
        never mints a second execution identity or a second external write.
        """
        del workflow_id
        from hecate.execution.fixed_process import normalize_handler_declaration
        from hecate.execution.scheduling.retirement import GRAPH_SCHEDULE_RETIRED

        raw_handler = task_config.get("handler")
        if raw_handler is None:
            return {
                "status": "failed",
                "reason": GRAPH_SCHEDULE_RETIRED,
                "retired": True,
                "error": (
                    "scheduled workflow targets the retired graph stack "
                    f"(reason: {GRAPH_SCHEDULE_RETIRED}); bind a versioned handler to migrate"
                ),
            }
        try:
            declared = normalize_handler_declaration(raw_handler, source=f"schedule {task_id}")
        except ValueError as exc:
            return {"status": "failed", "error": str(exc), "reason": "handler_binding_unresolved"}

        recorded = {
            "handler": declared["name"],
            "handler_version": declared["version"],
            "handler_digest": declared["digest"],
        }
        try:
            from hecate.execution.fixed_process import default_fixed_process_registry, resolve_pinned_binding

            resolve_pinned_binding(default_fixed_process_registry, recorded)
        except Exception as exc:  # noqa: BLE001 — any unresolved pin fails closed
            return {
                "status": "failed",
                "error": f"pinned handler binding no longer resolves: {exc}",
                "reason": "handler_binding_unresolved",
            }

        workspace = uuid.UUID(str(workspace_id)) if workspace_id is not None else None
        resolved_agent = agent_id or task_config.get("agent_id")
        if resolved_agent is None or workspace is None:
            # The durable dispatch confirms the deployment and tenant
            # binding at submission; without both there is no confirmed
            # identity to submit under, so fail closed instead of
            # fabricating a schedule-local run identity.
            return {
                "status": "failed",
                "reason": "fixed_process_dispatch_identity_unconfirmed",
                "error": (
                    "scheduled fixed process needs a workspace and dispatch agent binding "
                    "for the durable Task/Run dispatch (bind one in the upgrade mapping)"
                ),
                "handler_binding": recorded,
            }
        try:
            from hecate.execution.task_control import KillSwitchRefusedError

            outcome = await self._submit_fixed_process_trigger(
                task_id, workspace, resolved_agent, declared, recorded, triggered_at
            )
        except KillSwitchRefusedError as exc:
            # M2-T4: refused fire, recorded honestly; the schedule stays
            # enabled and retries at its next fire after the release.
            logger.warning("WorkflowExecutor fire for task %s refused by kill switch: %s", task_id, exc.reason)
            return {
                "status": "failed",
                "error": str(exc),
                "reason": exc.reason,
                "frozen": True,
                "handler_binding": recorded,
            }
        except Exception as e:
            logger.error("WorkflowExecutor failed for task %s: %s", task_id, e)
            return {"status": "failed", "error": str(e), "handler_binding": recorded}
        logger.info(
            "WorkflowExecutor submitted fixed process %s v%s for task %s (trigger %s)",
            recorded["handler"],
            recorded["handler_version"],
            task_id,
            outcome.get("fired_at"),
        )
        return {
            "status": "queued",
            "result": outcome,
            "handler_binding": recorded,
            "submitted": True,
            # The durable Task/Run association: the schedule execution
            # projects its terminal state from exactly this run.
            "durable": {"task_ref": outcome["task_ref"], "run_ref": outcome["run_ref"]},
        }

    async def _submit_fixed_process_trigger(
        self,
        task_id: uuid.UUID,
        workspace_id: uuid.UUID,
        agent_id: Any,
        declared: dict[str, Any],
        recorded: dict[str, Any],
        triggered_at: datetime | None,
    ) -> dict[str, Any]:
        """One idempotent durable Task submission per scheduled trigger.

        The submission enters the platform's persistent Task/Run dispatch
        (``TaskControlService.submit``): the durable worker fleet executes
        the pinned fixed process with the fenced SQL Action Ledger,
        durable approval waits and receipt replay. ``idempotency_key`` is
        the trigger's retryable identity — re-submitting the same fire
        replays the same task instead of minting a second one.
        """

        from hecate.core.composition.durable_platform import POSTGRES_BACKEND, get_durable_suite
        from hecate.core.database import async_session_factory
        from hecate.execution.entry_service import EntryExecutionService
        from hecate.execution.task_control import TaskControlService

        fire_time = triggered_at or datetime.now(UTC)
        if fire_time.tzinfo is None:
            # SQLite returns timezone-naive UTC timestamps for the same
            # database field that PostgreSQL returns with an offset.
            fire_time = fire_time.replace(tzinfo=UTC)
        fire_at = fire_time.astimezone(UTC).isoformat()
        suite = get_durable_suite()
        if suite.backend != POSTGRES_BACKEND:
            raise RuntimeError("scheduled fixed process requires HECATE_DURABLE_BACKEND=postgres")
        async with async_session_factory() as db:
            service = TaskControlService(
                db,
                store=suite.store,
                recorder=suite.recorder,
                backend=suite.backend,
                ledger_source=suite.ledger_source,
                session_factory=async_session_factory,
            )
            result = await EntryExecutionService.submit_task(
                service,
                workspace_id=workspace_id,
                user_id=None,
                goal=f"scheduled fixed process {recorded['handler']} v{recorded['handler_version']}",
                agent_id=uuid.UUID(str(agent_id)),
                input={
                    "handler": {
                        "name": declared["name"],
                        "version": declared["version"],
                        "digest": declared["digest"],
                        "inputs": dict(declared.get("inputs") or {}),
                    },
                    # Policy-required approvals park durably (the step5e
                    # opt-in): a scheduling-process exit at the approval
                    # wait leaves a recoverable wait, never an inline ask.
                    "approval_wait": True,
                    "schedule_trigger": {"schedule_id": str(task_id), "fired_at": fire_at},
                },
                idempotency_key=f"schedule:{task_id}:{fire_at}",
                verified_schedule_trigger=True,
            )
        return {
            "content": f"durable trigger {fire_at} submitted for {recorded['handler']} v{recorded['handler_version']}",
            "fired_at": fire_at,
            "task_ref": f"{result.task_ref.issuer_domain}/{result.task_ref.id}",
            "run_ref": f"{result.run_ref.issuer_domain}/{result.run_ref.id}",
            "lifecycle_state": result.lifecycle_state,
            "replayed": result.replayed,
        }


class ExecutorRegistry:
    """Registry mapping task_type strings to executor instances.

    Usage::

        registry = ExecutorRegistry()
        registry.register("agent", AgentExecutor())
        registry.register("workflow", WorkflowExecutor())

        executor = registry.get("agent")
        result = await executor.execute(task_id, config)
    """

    def __init__(self) -> None:
        self._executors: dict[str, TaskExecutor] = {}

    def register(self, task_type: str, executor: TaskExecutor) -> None:
        """Register an executor for a task type."""
        self._executors[task_type] = executor

    def get(self, task_type: str) -> TaskExecutor | None:
        """Return the executor for the given task type, or None."""
        return self._executors.get(task_type)

    @property
    def registered_types(self) -> list[str]:
        """Return all registered task types."""
        return list(self._executors.keys())


def create_default_registry() -> ExecutorRegistry:
    """Create an ExecutorRegistry with built-in executors registered."""
    registry = ExecutorRegistry()
    registry.register("agent", AgentExecutor())
    registry.register("workflow", WorkflowExecutor())
    return registry
