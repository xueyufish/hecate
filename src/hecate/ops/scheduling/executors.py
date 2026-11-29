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

        Returns:
            Dict with execution result (at minimum ``{"status": "success"}``).
        """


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

    async def execute(
        self,
        task_id: uuid.UUID,
        task_config: dict[str, Any],
        *,
        workspace_id: uuid.UUID | None = None,
        agent_id: uuid.UUID | str | None = None,
        workflow_id: uuid.UUID | str | None = None,
    ) -> dict[str, Any]:
        """Run an agent with the configured message."""
        del workflow_id  # agent executor has no workflow binding
        resolved_agent_id = agent_id or task_config.get("agent_id")
        message = task_config.get("message", "")

        if not resolved_agent_id:
            return {"status": "failed", "error": "Missing agent_id in task_config"}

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
    """Execute a handler-bound fixed process; refuse graph-era targets.

    M1-T2 graph retirement: this executor NEVER submits the refused
    ``workflow`` mode — the graph stack is gone. A schedule whose
    ``execution_config`` pins a versioned handler binding (``handler:
    {"name", "version", "digest", "inputs"}``) executes that pinned
    fixed process in-process: the recorded name/version/digest resolve
    through the registry, so publishing a newer handler version never
    re-binds a schedule pinned to an older one, and a redefined or
    withdrawn pin fails closed instead of silently reinterpreting it.
    External writes flow through the same governed tool pipeline as
    agent runs (policies and the Action Ledger) with in-process fencing.

    Any other graph-era target (a workflow binding with no pinned
    handler — baseline-generated legacy records) is refused with the
    stable auditable reason ``graph_workflow_retired`` and flagged
    ``retired`` so the trigger persists the schedule's deactivation
    instead of projecting another run. Execution history rows are never
    touched.

    Expected task_config keys:

    - ``handler`` (dict): the pinned versioned handler binding.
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
    ) -> dict[str, Any]:
        """Run the pinned fixed process, or refuse a graph-era target."""
        del agent_id, workflow_id
        from hecate.execution.fixed_process import normalize_handler_declaration
        from hecate.ops.scheduling.retirement import GRAPH_SCHEDULE_RETIRED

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
        try:
            outcome = await self._run_fixed_process(task_id, workspace, declared, recorded)
        except Exception as e:
            logger.error("WorkflowExecutor failed for task %s: %s", task_id, e)
            return {"status": "failed", "error": str(e), "handler_binding": recorded}
        ok = outcome.get("status") == "succeeded"
        logger.info(
            "WorkflowExecutor fixed process %s v%s for task %s: %s",
            recorded["handler"],
            recorded["handler_version"],
            task_id,
            outcome.get("status"),
        )
        return {
            "status": "success" if ok else "failed",
            "result": {"content": str(outcome.get("content", "") or "")[:2000], "status": outcome.get("status")},
            "handler_binding": recorded,
            **({} if ok else {"error": outcome.get("error") or f"fixed process {outcome.get('status')}"}),
        }

    async def _run_fixed_process(
        self,
        task_id: uuid.UUID,
        workspace_id: uuid.UUID | None,
        declared: dict[str, Any],
        recorded: dict[str, Any],
    ) -> dict[str, Any]:
        """Run the pinned handler over the governed write seam (in-process fencing)."""

        from hecate_llm.service import llm_service
        from hecate_runtime.accepted_decision import DecisionOwnership, RunRef
        from hecate_runtime.tool_call_executor import ToolCallExecutor

        from hecate.core.composition.entry_assembly import build_tool_registry, get_shared_event_store
        from hecate.core.composition.guardrail_platform import assemble_guardrails
        from hecate.core.composition.runtime_port_adapter import create_runtime_port
        from hecate.core.database import async_session_factory
        from hecate.execution.controller_entry import InProcessActionLedger
        from hecate.execution.fixed_process import (
            FixedProcessContext,
            FixedProcessError,
            default_fixed_process_registry,
            execute_fixed_process,
        )

        async with async_session_factory() as db:
            event_store = get_shared_event_store()
            bundle = await assemble_guardrails(
                db,
                workspace_id=workspace_id,
                agent_id=None,
                guardrail_config=None,
                event_store=event_store,
            )
            port = create_runtime_port(
                db,
                llm_service,
                tool_registry=build_tool_registry(db, workspace_id=workspace_id),
                workspace_id=workspace_id,
                agent_id=None,
                identity={"actor": f"schedule:{task_id}", "agent_principal": f"schedule:{task_id}"},
            )
            executor = ToolCallExecutor(
                port=port,
                access_policy=bundle.access_policy,
                approval_callback=bundle.approval_callback,
                event_store=event_store,
                tool_rules=bundle.rules,
                middleware_chains=bundle.middleware_chains,
                denial_tracker=bundle.denial_tracker,
                action_hook=InProcessActionLedger(),
            )
            # Scheduled fixed processes run without a durable lease: the
            # in-process fence is the entry default. Durable task-dispatched
            # fixed processes use the lease-backed SQL ledger instead.
            ownership = DecisionOwnership(lease_key=f"schedule:{task_id}", fence_token=1, holder=f"schedule:{task_id}")
            run_ref = RunRef("hecate-schedule", str(task_id))

            async def execute_tool(name: str, arguments: dict[str, Any], call_id: str) -> Any:
                if not isinstance(call_id, str) or not call_id.strip():
                    raise FixedProcessError("fixed-process tool calls need a stable business call id")
                outcome = await executor.execute_accepted_call(
                    {"id": call_id, "function": {"name": name, "arguments": dict(arguments)}},
                    {},
                    {"session_id": f"schedule:{task_id}", "workspace_id": str(workspace_id or "")},
                    run_ref=run_ref,
                    ownership=ownership,
                )
                return outcome.result

            async def should_cancel() -> bool:
                return await self._cancelled(task_id)

            handler_context = FixedProcessContext(
                inputs=dict(declared.get("inputs") or {}),
                task_ref=task_id,
                run_ref=run_ref,
                workspace_id=workspace_id,
                execute_tool=execute_tool,
                should_cancel=should_cancel,
            )
            return await execute_fixed_process(
                default_fixed_process_registry,
                recorded,
                handler_context.inputs,
                handler_context,
            )

    @staticmethod
    async def _cancelled(task_id: uuid.UUID) -> bool:
        """A disabled/removed schedule cancels its running process cooperatively."""

        from hecate.core.database import async_session_factory
        from hecate.models.scheduled_task import ScheduledTaskModel

        async with async_session_factory() as db:
            row = await db.get(ScheduledTaskModel, task_id)
            return row is None or not row.enabled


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
