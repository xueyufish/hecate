"""Platform dispatch callback for the durable worker (step6 worker change).

The worker claims a queued task and invokes this callback; the callback owns
everything execution-shaped:

- loading the persisted input payload (the submit path stores it on the
  durable task row, so a restart re-dispatches from durable state, not from
  a lost in-process closure);
- resolving the run attempt. The first dispatch (task revision 0 at claim
  time) executes the run minted at submit; every later dispatch — retry,
  reconciliation of an interrupted attempt, or a wake from a durable wait —
  creates a NEW attempt run (the plan rule: a retry is a new Run, never a
  reused run_id). A latest run that already carries a terminal projection
  but left the task non-terminal (crash window between the two writes) is
  backfilled without re-executing.
- running the execution through the entry service and persisting the run
  stream exactly like the previous in-process dispatch did;
- driving the lifecycle onward through the durable seam so every transition
  and its governance event commit in the same transaction as the state
  change. Terminal outcomes append the durable ``run_terminal`` event; the
  outbox relay projects it into the platform read model.

A :class:`TaskWaitingSignalError` parks the task in a durable wait instead of a
terminal state — the wake path lives on the task-control command surface.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from hecate_durable.storage import SqlDurableStore
from hecate_runtime.action_ledger import tool_arguments_digest
from hecate_runtime.tool_call_executor import AcceptedToolCallOutcome, ToolCallExecutor
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from hecate.contracts.execution.durable import CommandState, ControlCommandKind, TaskLifecycleState, TaskStateRecord
from hecate.contracts.execution.references import BackendRef, RefKind
from hecate.contracts.execution.request import TaskAuthorizationSnapshot
from hecate.execution import dispatch_lifecycle, dispatch_orchestration, dispatch_waits
from hecate.execution.agent_child import (
    AGENT_CHILD_CONTRACT_KIND,
    DELEGATE_AGENT_TOOL_NAME,
    AgentChildDelegateTool,
    agent_child_acceptance,
    agent_child_policy,
    agent_child_stamp,
)
from hecate.execution.child_tools import (
    ChildToolRegistry,
    child_input_capabilities,
    child_tool_definitions,
    child_tool_names,
    remove_policy_denied_tools,
    restrict_child_access_policy,
    verify_child_version,
)
from hecate.execution.dispatch_lifecycle import (
    PLATFORM_ISSUER,
)
from hecate.execution.dispatch_lifecycle import (
    _definition_digest as _definition_digest,
)
from hecate.execution.dispatch_lifecycle import (
    run_row_ref as run_row_ref,
)
from hecate.execution.dispatch_waits import (
    AgentChildWaitSignalError as AgentChildWaitSignalError,
)
from hecate.execution.dispatch_waits import (
    TaskWaitingSignalError as TaskWaitingSignalError,
)
from hecate.execution.dispatch_waits import (
    TimerWaitSignalError as TimerWaitSignalError,
)
from hecate.execution.governance_revocation import uuid_or_none
from hecate.execution.task_authorization import TaskAuthorizationPolicy
from hecate.execution.task_input import human_input_contract, input_wait_timeout
from hecate.execution.task_run_registry import TaskRunRegistry
from hecate.execution.timer_wait import (
    TIMER_WAIT_CONTRACT_KIND,
    timer_wait_declaration,
    timer_wait_policy,
)
from hecate.execution.wake_authorization import UNVERIFIED, WakeAuthority, fail_revoked_task, read_task_authority
from hecate.execution.workflow_child import WorkflowChildTaskAdapter, WorkflowPlan
from hecate.models.agent import AgentModel
from hecate.models.run import RunModel

logger = logging.getLogger(__name__)


_RUN_TERMINAL_EVENT = "run_terminal"

# Between-turns park reason the platform host injects through the loop's
# ``boundary_check``: a live supplement was received but not yet bound. The
# host binds it at that exact not-yet-started decision boundary and re-enters
# the loop; the in-flight call and accepted decisions keep their original
# facts.
LIVE_INPUT_STOP_REASON = "input_revision_pending"
_LIVE_INPUT_READ_FAILED = "input_revision_read_failed"


class _ControllerAgentChildWatch:
    """Observe the delegation tool's durable acceptance envelopes.

    A candidate becomes a request only when the task opted in (the watch
    exists), the envelope is the delegation tool's own structured
    acceptance, and the envelope's ``call_id`` equals the observing
    action's execution id — a copied envelope under another action never
    parks a wait. Refusal envelopes stay inert model data.
    """

    def __init__(self, acknowledged: list[str]) -> None:
        self.requested: dict[str, Any] | None = None
        self._acknowledged = frozenset(acknowledged)

    def observe_result(self, execution_id: str, tool_name: str, arguments: dict[str, Any], result: Any) -> None:
        if self.requested is not None or execution_id in self._acknowledged:
            return
        if tool_name != DELEGATE_AGENT_TOOL_NAME:
            return
        call = agent_child_acceptance(result)
        if call is None or call.get("call_id") != execution_id:
            return
        self.requested = {
            "call_id": execution_id,
            "tool": tool_name,
            "arguments_digest": tool_arguments_digest(arguments),
            "call": call,
        }

    def stop_reason(self) -> str | None:
        return "agent_child_wait_requested" if self.requested is not None else None


class _ControllerInputWait:
    """Observe governed outcomes, including replay, by durable action identity."""

    def __init__(self, acknowledged: list[str]) -> None:
        self.requested: dict[str, Any] | None = None
        self._acknowledged = frozenset(acknowledged)

    def observe_result(self, execution_id: str, tool_name: str, arguments: dict[str, Any], result: Any) -> None:
        """Park an unacknowledged explicit request after outcome persistence."""
        if execution_id in self._acknowledged:
            return
        if not isinstance(result, dict) or result.get("status") != "input_required":
            return
        contract = human_input_contract(result.get("contract"))
        if contract is None:
            return
        self.requested = {
            "execution_id": execution_id,
            "tool": tool_name,
            "arguments_digest": tool_arguments_digest(arguments),
            "contract": contract,
        }

    def stop_reason(self) -> str | None:
        """Stop remaining actions before they acquire a claim."""
        return "input_wait_requested" if self.requested is not None else None


class _ControllerTimerWait:
    """Observe versioned timer wait declarations on settled readonly actions.

    A candidate only becomes a request when the task opted in (the watch is
    constructed at all), the envelope matches the declared version, the
    action is not an already-acknowledged settled wait, the task's wait
    bound is not exhausted, and the host confirms via the durable ledger
    that the declaring action is readonly. Model text, undeclared tools and
    write actions can never park a timer wait — their envelopes stay inert
    data the loop reads like any other result.
    """

    def __init__(
        self,
        *,
        max_waits: int,
        acknowledged: list[str],
        readonly_lookup: Any,
        base_count: int,
    ) -> None:
        self.requested: dict[str, Any] | None = None
        self._max_waits = max_waits
        self._acknowledged = frozenset(acknowledged)
        self._readonly_lookup = readonly_lookup
        # The honored-wait count seeds from the durable per-task facts so a
        # wake's fresh dispatch neither resets nor double-counts the bound.
        self._count = base_count

    async def observe_result(self, execution_id: str, tool_name: str, arguments: dict[str, Any], result: Any) -> None:
        """Record a verified declaration after its outcome settled."""

        if self.requested is not None or execution_id in self._acknowledged:
            return
        if self._count >= self._max_waits:
            return
        declaration = timer_wait_declaration(result)
        if declaration is None:
            return
        confirmed = await self._readonly_lookup(execution_id)
        if not confirmed:
            return
        self._count += 1
        self.requested = {
            "execution_id": execution_id,
            "tool": tool_name,
            "arguments_digest": tool_arguments_digest(arguments),
            "wake_seconds": declaration["wake_seconds"],
            "declaration": declaration["declaration"],
        }

    def stop_reason(self) -> str | None:
        """Stop remaining actions before they acquire a claim."""

        return "timer_wait_requested" if self.requested is not None else None


class _ControllerFieldProvenanceStop:
    """Observe the field provenance guard's typed refusals by action identity.

    The refusal is the blocked action's recorded outcome (zero business
    effect), so a first run and a ledger replay stop identically. Only an
    envelope bound to the observing action, its tool and the task's pinned
    profile counts; any other shape stays ordinary tool output.
    """

    def __init__(self, guard: Any) -> None:
        self.requested: dict[str, Any] | None = None
        self._guard = guard

    def observe_result(self, execution_id: str, tool_name: str, result: Any) -> None:
        if self.requested is not None:
            return
        from hecate.execution.field_provenance import field_provenance_refusal

        self.requested = field_provenance_refusal(
            result, execution_id=execution_id, tool=tool_name, profile=self._guard.profile
        )

    def stop_reason(self) -> str | None:
        """Stop remaining actions before they acquire a claim."""
        return f"field_provenance_{self.requested['reason']}" if self.requested is not None else None

    async def restore_source_result(self, execution_id: str, tool: str, content: Any) -> Any:
        """Preserve structured source receipts when applying result governance on replay."""

        return await self._guard.restore_source_result(execution_id, tool, content)

    async def observe_read(self, execution_id: str, tool: str, content: Any) -> None:
        await self._guard.observe_read(execution_id, tool, content)

    def outcome(self) -> dict[str, Any]:
        """The explicit terminal: unreadable facts need reconciliation."""
        refusal = dict(self.requested or {})
        reason = refusal.get("reason", "unavailable")
        return {
            "status": "awaiting_reconciliation" if reason == "unavailable" else "failed",
            "content": "",
            "error": f"protected field provenance {reason}; the write was not executed",
            "error_category": f"field_provenance_{reason}",
            "field_provenance": refusal,
        }


class _InputRequestExecutor(ToolCallExecutor):
    """Observe only confirmed, governed results of fresh and recovered actions."""

    def __init__(
        self,
        *,
        watch: _ControllerInputWait,
        timer_watch: _ControllerTimerWait | None = None,
        agent_child_watch: _ControllerAgentChildWatch | None = None,
        provenance_watch: _ControllerFieldProvenanceStop | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._watch = watch
        self._timer_watch = timer_watch
        self._agent_child_watch = agent_child_watch
        self._provenance_watch = provenance_watch

    async def _maybe_govern_recovery(
        self,
        recovery: dict[str, Any],
        *,
        name: str,
        tc_id: str,
        execution_id: str,
        base_context: dict | None,
    ) -> dict[str, Any]:
        if self._provenance_watch is not None and recovery.get("_replay_govern"):
            recovery = {
                **recovery,
                "content": await self._provenance_watch.restore_source_result(
                    execution_id, name, recovery.get("content")
                ),
            }
        return await super()._maybe_govern_recovery(
            recovery,
            name=name,
            tc_id=tc_id,
            execution_id=execution_id,
            base_context=base_context,
        )

    async def execute_accepted_call(
        self,
        tool_call: dict,
        context: dict,
        execution_context: dict,
        *,
        run_ref: Any,
        ownership: Any,
        node_id: str = "",
    ) -> AcceptedToolCallOutcome:
        """Recognize the envelope only after the shared executor has settled it."""
        outcome = await super().execute_accepted_call(
            tool_call,
            context,
            execution_context,
            run_ref=run_ref,
            ownership=ownership,
            node_id=node_id,
        )
        succeeded = outcome.status == "succeeded" and not outcome.result.get("is_error")
        content = outcome.result.get("content") if succeeded else None
        function = tool_call["function"]
        if self._provenance_watch is not None:
            await self._provenance_watch.observe_read(context["invocation_id"], function["name"], content)
        if succeeded:
            try:
                result = json.loads(content) if isinstance(content, str) else None
            except ValueError:
                result = None
            self._watch.observe_result(context["invocation_id"], function["name"], function["arguments"], result)
            if self._timer_watch is not None:
                await self._timer_watch.observe_result(
                    context["invocation_id"], function["name"], function["arguments"], result
                )
            if self._agent_child_watch is not None:
                self._agent_child_watch.observe_result(
                    context["invocation_id"], function["name"], function["arguments"], result
                )
            if self._provenance_watch is not None:
                self._provenance_watch.observe_result(context["invocation_id"], function["name"], result)
        return outcome


@dataclass(frozen=True)
class _DispatchContext:
    task_id: uuid.UUID
    workspace_id: uuid.UUID
    agent_id: uuid.UUID
    user_id: uuid.UUID | None
    goal: str
    messages: list[dict[str, Any]]
    model: str | None
    stream: bool
    provided: dict[str, Any] | None
    input_artifact_refs: tuple[dict[str, str], ...] = ()
    artifact_binding: str | None = None
    # step6e: declarative child-step plan (parent side) and the parent
    # stamp (child side). Both come from the persisted task input.
    workflow_plan: WorkflowPlan | None = None
    workflow_parent: dict[str, Any] | None = None
    workflow_step: dict[str, Any] | None = None
    workflow_controller_step: bool = False
    # M1-T2 fixed process: an explicit versioned handler binding from the
    # task input (``handler`` block). Present routes the run to the
    # model-free fixed-process execution, never the agent chat path.
    fixed_handler: dict[str, Any] | None = None
    # step5e: durable approval wait opt-in from the task input payload.
    approval_wait: bool = False
    # Agent-controller loop opt-in: the durable decision chain is the
    # continuation position, so re-dispatches continue the SAME run instead
    # of minting attempt runs or resuming a Pregel engine session.
    controller_loop: bool = False
    controller_max_turns: int | None = None
    controller_deadline: str | None = None
    controller_no_progress: dict[str, Any] | None = None
    controller_input_wait_timeout_seconds: float | None = None
    # Persistent timer waits: the validated opt-in declaration
    # (``controller.timer_wait``). Absent keeps original semantics — wait
    # declarations stay inert data.
    controller_timer_wait: dict[str, int] | None = None
    # Persistent Agent child calls: the validated target declaration
    # (``controller.agent_children``). Absent keeps original semantics —
    # the delegation tool does not exist for the model at all.
    controller_agent_children: dict[str, Any] | None = None
    # The child-side parent stamp (``agent_child_parent``): the durable
    # association a child's terminal path calls back through.
    agent_child_parent: dict[str, Any] | None = None
    # Explicit opt-in: freeze a governed skill catalog for this task
    # before its first model call (absent keeps original semantics).
    skill_catalog: bool = False
    # Bounded-continuation declaration: corrections after an
    # acceptance-failed candidate, persisted as durable trigger facts.
    # Validated at context build (shape + the acceptance co-requirement).
    controller_continuation: dict[str, Any] | None = None
    output_schema: dict[str, Any] | None = None
    platform_run_id: str | None = None
    # Versioned acceptance declaration: the goal/standard version plus the
    # deterministic required checks that gate task success.
    acceptance: dict[str, Any] | None = None
    # Frozen harness composition declaration (caller-authored semantic
    # sections). Absent for tasks submitted before the binding: those keep
    # the manually composed base input and replay byte-for-byte.
    harness: dict[str, Any] | None = None


class PlatformTaskDispatcher:
    """Execution callback handed to the durable worker; owns run attempts."""

    # The worker-facing class binds the durable lifecycle, wait and orchestration operations.
    _reconcile_harness_entry_task = dispatch_lifecycle._reconcile_harness_entry_task
    _resume_harness_entry = dispatch_lifecycle._resume_harness_entry
    _dispatch_harness_entry_owned = dispatch_lifecycle._dispatch_harness_entry_owned
    _entry_tool_surface = dispatch_lifecycle._entry_tool_surface
    _run = dispatch_orchestration._run
    _finish_reconciliation = dispatch_lifecycle._finish_reconciliation
    _finish_entry_outcome = dispatch_lifecycle._finish_entry_outcome
    _run_is_terminal = staticmethod(dispatch_lifecycle._run_is_terminal)
    _engine_session_of = staticmethod(dispatch_lifecycle._engine_session_of)
    _resume_run_chain = dispatch_lifecycle._resume_run_chain
    _resume_fixed_process = dispatch_lifecycle._resume_fixed_process
    _chain_has_decisions = dispatch_lifecycle._chain_has_decisions
    _new_attempt = dispatch_lifecycle._new_attempt
    _finish = dispatch_lifecycle._finish
    _park = dispatch_waits._park
    _park_timer = dispatch_waits._park_timer
    _park_agent_child = dispatch_waits._park_agent_child
    _park_approval = dispatch_waits._park_approval
    _wake_finished_child = dispatch_waits._wake_finished_child
    _execute_workflow = dispatch_orchestration._execute_workflow
    _issue_child_callback = dispatch_orchestration._issue_child_callback
    _issue_agent_child_callback = dispatch_orchestration._issue_agent_child_callback
    _execute_fixed_process = dispatch_orchestration._execute_fixed_process
    _execute = dispatch_orchestration._execute
    _child_result = staticmethod(dispatch_orchestration._child_result)
    _attach_slice_budget = staticmethod(dispatch_orchestration._attach_slice_budget)

    def __init__(
        self,
        store: Any,
        session_factory: async_sessionmaker[AsyncSession] | None = None,
        task_authorization_policy: TaskAuthorizationPolicy | None = None,
    ) -> None:
        self._store = store
        self._session_factory = session_factory
        # M1-T5a: server-side source of the task authorization surface used
        # to enforce an admitted run's frozen snapshot at action dispatch.
        self._task_authorization_policy = task_authorization_policy

    async def __call__(
        self,
        task_ref: BackendRef,
        record: TaskStateRecord,
        lease: Any,
        *,
        db: AsyncSession | None = None,
    ) -> None:
        payload = await asyncio.to_thread(self._store.get_task_input, task_ref) or {}
        context = self._context_of(task_ref, payload)
        if db is not None:
            # Inline (in-request) dispatch: run on the caller's session so
            # the execution lands on the same database the request used.
            await self._run(task_ref, db, record, context, lease=lease)
            return
        async with self._db() as session:
            await self._run(task_ref, session, record, context, lease=lease)

    async def can_claim_authority_hold(self, record: TaskStateRecord, *, db: AsyncSession | None = None) -> bool:
        """Recheck a held queue row without taking a lease or changing its revision."""
        if not record.extra.get("authority_hold_reason"):
            return True
        if db is None:
            async with self._db() as session:
                return await self.can_claim_authority_hold(record, db=session)
        payload = await asyncio.to_thread(self._store.get_task_input, record.task_ref) or {}
        context = self._context_of(record.task_ref, payload)
        runs = await TaskRunRegistry(db).list_runs_for_task(context.task_id, context.workspace_id)
        verdict = await self._dispatch_authority(db, record.task_ref, context, runs[-1].id if runs else None, True)
        # Let the normal fenced dispatch path terminate a confirmed revocation.
        return verdict.reason is None or verdict.revoked

    async def _dispatch_authority(
        self,
        db: AsyncSession,
        task_ref: BackendRef,
        context: _DispatchContext,
        run_id: uuid.UUID | None,
        verify_linkage: bool,
    ) -> WakeAuthority:
        if run_id is None:
            return WakeAuthority(UNVERIFIED)
        authority = await read_task_authority(
            db, workspace_id=context.workspace_id, task_id=context.task_id, run_id=run_id
        )
        if authority.reason is not None or not verify_linkage:
            return authority
        linked = await asyncio.to_thread(self._store.run_for_task, task_ref)
        if linked is None:
            return authority
        linked_id = uuid_or_none(linked.id)
        if linked.issuer_domain != PLATFORM_ISSUER or linked_id is None:
            return WakeAuthority(UNVERIFIED)
        if linked_id == run_id:
            return authority
        # A crash can leave the durable link pointing to an earlier attempt.
        # Both attempts must still resolve to the original authority.
        return await read_task_authority(
            db, workspace_id=context.workspace_id, task_id=context.task_id, run_id=linked_id
        )

    async def _authorize_continuation(
        self,
        db: AsyncSession,
        task_ref: BackendRef,
        record: TaskStateRecord,
        context: _DispatchContext,
        lease: Any,
        *,
        run_id: uuid.UUID | None,
        verify_linkage: bool = False,
    ) -> bool:
        if not isinstance(self._store, SqlDurableStore):
            return True
        authority = await self._dispatch_authority(db, task_ref, context, run_id, verify_linkage)
        if authority.reason is None:
            return True
        current = await asyncio.to_thread(self._store.get_task_state, task_ref)
        if (
            current is None
            or current.lifecycle_state is not TaskLifecycleState.RUNNING
            or current.revision != record.revision + 1
        ):
            return False
        if authority.revoked:
            await fail_revoked_task(self._store, current, authority, lease=lease)
            return False
        # The claim gate will recheck this hold without changing the task.
        # A short delay gives the authority source time to recover.
        await asyncio.to_thread(
            self._store.apply_task_state,
            task_ref,
            TaskLifecycleState.QUEUED,
            expected_revision=current.revision,
            extra_update={
                "dispatch_starts": int(record.extra.get("dispatch_starts", 0)),
                "next_dispatch_at": (datetime.now(UTC) + timedelta(seconds=5)).isoformat(),
                "authority_hold_reason": authority.reason,
            },
            lease=lease,
        )
        return False

    def _validate_step_artifacts(
        self,
        db: AsyncSession,
        task_ref: BackendRef,
        step: dict[str, Any],
        child_outcome: dict[str, Any],
    ) -> str | None:
        """Validate the delivered child facts against the step declaration.

        Returns the first violation message, or None when the step declared
        no contract. Output schema checks the delivered content (JSON when it
        parses); artifact checks the expected key in the child's artifacts.
        """
        from hecate.core.output_schema import output_schema_error

        output_schema = step.get("output_schema")
        if output_schema is not None:
            content = child_outcome.get("content", "")
            import json as _json

            try:
                document = _json.loads(content) if isinstance(content, str) else content
            except _json.JSONDecodeError as exc:
                return f"delivered content is not valid JSON: {exc.msg}"
            error = output_schema_error(document, output_schema)
            if error is not None:
                return f"delivered output violates the declared schema: {error}"
        artifact_key = step.get("artifact")
        if artifact_key is not None:
            artifacts = child_outcome.get("artifacts") or {}
            if not isinstance(artifacts, dict) or artifact_key not in artifacts or artifacts[artifact_key] is None:
                return f"expected artifact {artifact_key!r} missing from the child outcome"
        return None

    def _controller_should_cancel(self, task_ref: BackendRef, context: _DispatchContext) -> bool:
        current = self._store.get_task_state(task_ref)
        if current is None or current.lifecycle_state is not TaskLifecycleState.RUNNING:
            return True
        if context.agent_child_parent is not None or context.workflow_controller_step:
            raw = (context.agent_child_parent or context.workflow_parent or {}).get("task_ref") or {}
            parent = self._store.get_task_state(
                BackendRef(RefKind.TASK, str(raw.get("issuer_domain")), str(raw.get("id")))
            )
            # A waiting parent is active while its child runs.
            if parent is None and context.workflow_controller_step:
                return True
            if parent is not None and parent.lifecycle_state in {
                TaskLifecycleState.CANCELLED,
                TaskLifecycleState.SUCCEEDED,
                TaskLifecycleState.FAILED,
                TaskLifecycleState.RECONCILIATION_REQUIRED,
            }:
                return True
        return self._requested_cancel(task_ref, context.workspace_id) is not None

    def _requested_cancel(self, task_ref: BackendRef, workspace_id: uuid.UUID) -> Any:
        commands, _total = self._store.list_task_commands(str(workspace_id), task_ref, 20, 0)
        return next(
            (
                command
                for command in commands
                if command.kind is ControlCommandKind.CANCEL and command.state is CommandState.REQUESTED
            ),
            None,
        )

    def _task_control(self, db: AsyncSession) -> Any:
        # Lazy import: task_control imports this module at its own module
        # level (the dispatch spawn), so the reverse edge stays function-local.
        from hecate.execution.task_control import TaskControlService

        return TaskControlService(
            db,
            store=self._store,
            recorder=self._store,
            backend="postgres",
            ledger_source="core",
            session_factory=self._session_factory,
        )

    # -- internals -------------------------------------------------------------

    def _db(self) -> AsyncSession:
        from hecate.core.database import async_session_factory

        factory = self._session_factory or async_session_factory
        return factory()

    async def _task_authorization_grant(self, db: AsyncSession, context: _DispatchContext) -> Any:
        """Resolve the server-side task authorization grant for one dispatch.

        Returns ``None`` when the server context no longer declares a task
        authorization for the agent (fail-closed signal for admitted
        snapshots).
        """
        from hecate.execution.task_authorization import PrincipalTaskAuthorizationPolicy

        policy = self._task_authorization_policy or PrincipalTaskAuthorizationPolicy()
        return await policy.derive(
            db, workspace_id=context.workspace_id, agent_id=context.agent_id, user_id=context.user_id
        )

    def _source_scope_resolver(self, context: _DispatchContext) -> Any:
        """Resolve current evidence access within the admitted task and parent ceilings."""
        from hecate.execution.task_authorization import PrincipalTaskAuthorizationPolicy

        policy = self._task_authorization_policy or PrincipalTaskAuthorizationPolicy()

        async def admitted_scopes(session: AsyncSession, run_id: str | None, task_id: uuid.UUID) -> set[str]:
            if run_id is None:
                return set()
            run = await session.get(RunModel, uuid.UUID(run_id))
            if run is None or run.deleted or run.task_id != task_id or run.workspace_id != context.workspace_id:
                return set()
            snapshot = (run.execution_snapshot or {}).get("authorization_snapshot")
            return set() if snapshot is None else set(TaskAuthorizationSnapshot.from_dict(snapshot).source_scopes)

        async def live_scopes(session: AsyncSession, agent_id: uuid.UUID) -> set[str]:
            grant = await policy.derive(
                session, workspace_id=context.workspace_id, agent_id=agent_id, user_id=context.user_id
            )
            return set() if grant is None else set(grant.snapshot.source_scopes)

        async def resolve() -> list[str] | None:
            try:
                factory = self._session_factory
                if factory is None:
                    from hecate.core.database import async_session_factory

                    factory = async_session_factory
                async with factory() as session:
                    scopes = await admitted_scopes(session, context.platform_run_id, context.task_id)
                    scopes &= await live_scopes(session, context.agent_id)
                    parent_stamp = context.agent_child_parent or context.workflow_parent
                    if scopes and parent_stamp is not None:
                        parent_ref = BackendRef.from_dict(parent_stamp["task_ref"])
                        parent_input = await asyncio.to_thread(self._store.get_task_input, parent_ref) or {}
                        parent_agent = uuid_or_none(parent_input.get("agent_id"))
                        if (
                            parent_ref.kind is not RefKind.TASK
                            or parent_agent is None
                            or uuid_or_none(parent_input.get("workspace_id")) != context.workspace_id
                            or uuid_or_none(parent_input.get("user_id")) != context.user_id
                            or (
                                "parent_agent_id" in parent_stamp
                                and uuid_or_none(parent_stamp["parent_agent_id"]) != parent_agent
                            )
                        ):
                            return None
                        parent_run_id = parent_input.get("platform_run_id")
                        scopes &= await admitted_scopes(session, parent_run_id, uuid.UUID(parent_ref.id))
                        if scopes and context.input_artifact_refs and parent_run_id is not None:
                            from hecate.execution.governance_revocation import read_freeze_verdict

                            parent_run = await session.get(RunModel, uuid.UUID(parent_run_id))
                            if parent_run is None:
                                return None
                            parent_authority = await read_task_authority(
                                session,
                                workspace_id=context.workspace_id,
                                task_id=uuid.UUID(parent_ref.id),
                                run_id=parent_run.id,
                            )
                            parent_freeze = await read_freeze_verdict(
                                session,
                                workspace_id=context.workspace_id,
                                agent_id=parent_agent,
                                deployment_id=parent_run.deployment_id,
                            )
                            if parent_authority.reason is not None or parent_freeze.frozen:
                                return None
                        scopes &= await live_scopes(session, parent_agent)
                    return sorted(scopes)
            except Exception:  # noqa: BLE001 — unreadable authority cannot release protected evidence
                logger.warning("Source-scope resolution failed for task dispatch", exc_info=True)
                return None

        return resolve

    def _allowed_source_scopes(self, context: _DispatchContext) -> Any:
        """Return the live, task-bounded evidence resolver for dispatch."""
        return self._source_scope_resolver(context)

    async def _bind_artifact_port(
        self,
        db: AsyncSession,
        port: Any,
        context: _DispatchContext,
        run_id: uuid.UUID,
        tools: list[Any],
        *,
        controlled_rest_tool: str | None,
    ) -> Any:
        from hecate.execution.entry_service import (
            ArtifactInputError,
            ArtifactProjectionPort,
            guard_artifact_surface,
            read_artifact_projection,
        )

        task_ref = BackendRef(RefKind.TASK, PLATFORM_ISSUER, str(context.task_id))
        list_revisions = getattr(self._store, "list_input_revisions", None)
        revisions = (
            await asyncio.to_thread(list_revisions, task_ref)
            if list_revisions and context.controller_agent_children
            else []
        )
        deliveries = [
            row["content"]["child_task_id"]
            for row in revisions
            if row.get("source") == "agent_child_result" and row["content"].get("artifact_delivery") is True
        ]
        if not context.input_artifact_refs and not deliveries:
            return port
        await guard_artifact_surface(db, context.workspace_id, tools, controlled_rest_tool=controlled_rest_tool)

        async def project() -> list[dict[str, Any]]:
            from hecate.execution.governance_revocation import read_freeze_verdict

            scopes = await self._allowed_source_scopes(context)()
            if scopes is None:
                raise ArtifactInputError("Artifact authority is unavailable")
            async with self._db() as session:
                run = await session.get(RunModel, run_id)
                if run is None or run.workspace_id != context.workspace_id or run.task_id != context.task_id:
                    raise ArtifactInputError("Artifact authority is unavailable")
                freeze = await read_freeze_verdict(
                    session,
                    workspace_id=context.workspace_id,
                    agent_id=context.agent_id,
                    deployment_id=run.deployment_id,
                )
                authority = await read_task_authority(
                    session, workspace_id=context.workspace_id, task_id=context.task_id, run_id=run_id
                )
                if freeze.frozen or authority.reason is not None:
                    raise ArtifactInputError("Artifact authority is unavailable")
                values: list[dict[str, Any]] = []
                if context.input_artifact_refs:
                    if context.artifact_binding is None:
                        raise ArtifactInputError("Artifact authority is unavailable")
                    values = (
                        await read_artifact_projection(
                            session,
                            context.workspace_id,
                            context.input_artifact_refs,
                            scopes,
                            expected_binding=context.artifact_binding,
                        )
                    ).fields
                for child_id in deliveries:
                    child_ref = BackendRef(RefKind.TASK, task_ref.issuer_domain, child_id)
                    payload = await asyncio.to_thread(self._store.get_task_input, child_ref) or {}
                    child = self._context_of(child_ref, payload)
                    stamp = child.agent_child_parent or {}
                    if (
                        child.workspace_id != context.workspace_id
                        or stamp.get("task_ref") != task_ref.to_dict()
                        or not child.input_artifact_refs
                        or child.artifact_binding is None
                    ):
                        raise ArtifactInputError("Artifact authority is unavailable")
                    child_authority = await read_task_authority(
                        session, workspace_id=context.workspace_id, task_id=child.task_id
                    )
                    child_run_id = uuid_or_none(child.platform_run_id)
                    if child_run_id is None:
                        raise ArtifactInputError("Artifact authority is unavailable")
                    child_run = await session.get(RunModel, child_run_id)
                    if child_authority.reason is not None or child_run is None:
                        raise ArtifactInputError("Artifact authority is unavailable")
                    child_freeze = await read_freeze_verdict(
                        session,
                        workspace_id=context.workspace_id,
                        agent_id=child.agent_id,
                        deployment_id=child_run.deployment_id,
                    )
                    if child_freeze.frozen:
                        raise ArtifactInputError("Artifact authority is unavailable")
                    child_scopes = await self._allowed_source_scopes(child)()
                    if child_scopes is None:
                        raise ArtifactInputError("Artifact authority is unavailable")
                    child_projection = await read_artifact_projection(
                        session,
                        context.workspace_id,
                        child.input_artifact_refs,
                        set(scopes) & set(child_scopes),
                        expected_binding=child.artifact_binding,
                    )
                    values.extend(child_projection.fields)
                return values

        async def guard_tool(name: str) -> None:
            async with self._db() as session:
                await guard_artifact_surface(
                    session,
                    context.workspace_id,
                    [*tools, name],
                    controlled_rest_tool=controlled_rest_tool,
                )

        wrapped = ArtifactProjectionPort(port, project, guard_tool)
        await wrapped.verify()
        return wrapped

    def _evidence_tracker(self, context: _DispatchContext, snapshot: dict[str, Any], engine_session: str) -> Any:
        """Build the persisting evidence tracker for one dispatch (M1-T5a S07).

        Runs admitted with a task authorization snapshot capture tool
        outcomes into an ``EvidenceModel``-persisting tracker stamped with
        the frozen ``source_scopes`` — trusted provenance at production
        write time, readable through the per-principal evidence boundary.
        Runs without a snapshot keep the legacy in-memory behavior (no
        tracker is injected).
        """
        stored = (snapshot or {}).get("authorization_snapshot")
        if stored is None:
            return None
        from hecate_runtime.evidence import EvidenceTracker

        from hecate.contracts.execution.request import TaskAuthorizationSnapshot
        from hecate.execution.evidence_capture import PersistingEvidenceTracker

        factory = self._session_factory
        if factory is None:
            from hecate.core.database import async_session_factory

            factory = async_session_factory
        return PersistingEvidenceTracker(
            EvidenceTracker(engine_session),
            session_factory=factory,
            session_id=engine_session,
            workspace_id=context.workspace_id,
            source_scopes=list(TaskAuthorizationSnapshot.from_dict(stored).source_scopes),
        )

    async def _authorized_access_policy(
        self, db: AsyncSession, context: _DispatchContext, snapshot: dict[str, Any], inner: Any
    ) -> Any:
        """Wrap the workspace access policy with the run's frozen task
        authorization limits (M1-T5a S01).

        A run admitted with a task authorization snapshot hard-denies
        actions exceeding ``max_grantable_scope`` or violating
        ``egress_policy`` BEFORE any dispatch decision: the denial carries
        a structured receipt and never creates an approval record, and
        legal steps of the same task continue. The enforcement surface is
        the surface FROZEN WITH THE SNAPSHOT at admission — the live
        principal configuration can never reinterpret the frozen limits.
        Runs without a snapshot are returned unchanged.

        M2-T3: this is the executor's pre-filter. The same frozen ceiling is
        bound to the authoritative boundary (``_governance_with_task_ceiling``)
        so a dispatch that reaches the port without the executor is covered.
        """
        stored = (snapshot or {}).get("authorization_snapshot")
        if stored is None:
            return inner
        from hecate.execution.task_authorization import (
            TaskAuthorizationSurface,
            TaskAuthorizedAccessPolicy,
        )

        stored_surface = (snapshot or {}).get("authorization_surface")
        if stored_surface is None:
            # The snapshot and its enforcement surface freeze together;
            # admission validated them, so a missing surface here is drift.
            raise ValueError("task authorization surface is missing for the admitted snapshot")
        try:
            surface = TaskAuthorizationSurface.from_dict(stored_surface)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"task authorization surface is invalid: {exc}") from exc
        return TaskAuthorizedAccessPolicy(inner, TaskAuthorizationSnapshot.from_dict(stored), surface)

    @staticmethod
    def _child_tool_grant(context: _DispatchContext, snapshot: dict[str, Any], deployment_id: Any) -> set[str] | None:
        stamp = context.agent_child_parent
        if stamp is None:
            return None
        verify_child_version(stamp, deployment_id, snapshot["agent_version_id"])
        return child_tool_names((snapshot.get("config_snapshot") or {}).get("tools"), stamp, snapshot)

    def _governance_with_task_ceiling(
        self,
        governance: Any,
        db: AsyncSession,
        context: _DispatchContext,
        snapshot: dict[str, Any] | None,
        agent_id: Any,
    ) -> Any:
        """Bind the run's frozen task authorization ceiling to the boundary (M2-T3).

        Runs without a snapshot keep ``governance`` exactly as given; a run
        with one never dispatches through a facade that lacks the ceiling.
        """
        stored = (snapshot or {}).get("authorization_snapshot")
        if stored is None:
            return governance
        from hecate.contracts.execution.request import TaskAuthorizationSnapshot
        from hecate.core.composition.governance import build_platform_governance
        from hecate.execution.task_authorization import TaskAuthorizationSurface

        if governance is None:
            governance = build_platform_governance(db, agent_id=agent_id, workspace_id=context.workspace_id)
        return governance.with_task_authorization(
            TaskAuthorizationSnapshot.from_dict(stored),
            TaskAuthorizationSurface.from_dict((snapshot or {}).get("authorization_surface") or {}),
        )

    @staticmethod
    def _pre_approval_check_for(port: Any) -> Any:
        """The port's bound governance pre-approval evaluation, when the port carries one.

        M2-T3: the executor's hook is the port's bound facade
        (``PlatformGovernance.pre_approval_check``), so the same chain that
        judges at dispatch — on the same trusted registry metadata — runs
        before any approval callback.
        """
        from hecate.execution.controller_entry import port_pre_approval_check

        return port_pre_approval_check(port)

    @staticmethod
    def _preflight_for(port: Any) -> Any:
        """The port's bound governance preflight (receipt re-checks on recovery)."""
        from hecate.execution.controller_entry import port_preflight

        return port_preflight(port)

    @staticmethod
    def _context_of(task_ref: BackendRef, payload: dict[str, Any]) -> _DispatchContext:
        try:
            workspace_id = uuid.UUID(str(payload["workspace_id"]))
            agent_id = uuid.UUID(str(payload["agent_id"]))
        except (KeyError, ValueError) as exc:
            raise ValueError(f"task {task_ref.id} input payload is missing agent/workspace attribution") from exc
        user_raw = payload.get("user_id")
        messages = payload.get("messages")
        handler_decl = payload.get("handler")
        fixed_handler: dict[str, Any] | None = None
        if handler_decl is not None:
            # M1-T2 fixed process: an explicit versioned handler binding.
            if not isinstance(handler_decl, dict):
                raise ValueError(f"task {task_ref.id} handler declaration must be an object")
            handler_name = handler_decl.get("name")
            handler_version = handler_decl.get("version")
            handler_digest = handler_decl.get("digest")
            if not isinstance(handler_name, str) or not handler_name.strip():
                raise ValueError(f"task {task_ref.id} handler declaration needs a nonblank name")
            if type(handler_version) is not int or handler_version < 1:
                raise ValueError(f"task {task_ref.id} handler declaration needs a positive integer version")
            if handler_digest is not None and (not isinstance(handler_digest, str) or not handler_digest):
                raise ValueError(f"task {task_ref.id} handler digest must be a nonblank string")
            handler_inputs = handler_decl.get("inputs")
            if handler_inputs is not None and not isinstance(handler_inputs, dict):
                raise ValueError(f"task {task_ref.id} handler inputs must be an object")
            fixed_handler = {
                "handler": handler_name,
                "handler_version": handler_version,
                "handler_digest": handler_digest,
                "inputs": handler_inputs if isinstance(handler_inputs, dict) else {},
            }
        if not isinstance(messages, list):
            if fixed_handler is not None:
                # Model-free fixed processes carry inputs, not chat messages.
                messages = []
            else:
                raise ValueError(f"task {task_ref.id} input payload has no messages list")
        from hecate_runtime.agent_harness import validate_harness_declaration

        harness = payload.get("harness")
        validate_harness_declaration(harness, allowed_types=frozenset({"instructions", "skills", "memory"}))
        controller = payload.get("controller") if isinstance(payload.get("controller"), dict) else {}
        child_stamp = agent_child_stamp(payload.get("agent_child_parent"))
        if child_stamp is None and payload.get("agent_child_parent") is not None:
            raise ValueError("agent child authorization stamp is malformed")
        controller_continuation = controller.get("continuation")
        if controller_continuation is not None:
            # Fail fast on a malformed declaration (positive integer bound,
            # no bool, no unknown fields) and refuse the combination with a
            # missing acceptance block: corrections without a frozen
            # standard would be an unbounded revision channel. Accepted
            # only with an explicitly declared standard — a bare
            # output_schema pins nothing on decisions.
            from hecate_runtime.agent_controller import ControllerContinuationPolicy

            ControllerContinuationPolicy.from_declaration(controller_continuation)
            if not isinstance(payload.get("acceptance"), dict):
                raise ValueError("controller.continuation requires a declared acceptance block")
        from hecate.execution.entry_events import normalize_artifact_refs

        return _DispatchContext(
            task_id=uuid.UUID(task_ref.id),
            workspace_id=workspace_id,
            agent_id=agent_id,
            user_id=uuid.UUID(str(user_raw)) if user_raw else None,
            goal=str(payload.get("goal") or ""),
            messages=messages,
            model=payload.get("model"),
            stream=bool(payload.get("stream")),
            provided=payload.get("provided"),
            input_artifact_refs=tuple(normalize_artifact_refs(payload.get("input_artifact_refs", []))),
            artifact_binding=payload.get("artifact_binding")
            if isinstance(payload.get("artifact_binding"), str)
            else None,
            fixed_handler=fixed_handler,
            workflow_plan=WorkflowChildTaskAdapter.plan(payload),
            workflow_parent=(payload["workflow_parent"] if isinstance(payload.get("workflow_parent"), dict) else None),
            workflow_step=payload.get("workflow_step"),
            workflow_controller_step=payload.get("workflow_controller_step") is True,
            agent_child_parent=child_stamp,
            approval_wait=payload.get("approval_wait") is True,
            controller_loop=payload.get("controller_loop") is True,
            skill_catalog=controller.get("skill_catalog") is True,
            controller_max_turns=controller.get("max_turns") if isinstance(controller.get("max_turns"), int) else None,
            controller_deadline=controller.get("deadline") if isinstance(controller.get("deadline"), str) else None,
            controller_no_progress=controller.get("no_progress"),
            controller_input_wait_timeout_seconds=input_wait_timeout(controller.get("input_wait_timeout_seconds")),
            controller_timer_wait=timer_wait_policy(controller.get("timer_wait")),
            controller_agent_children=agent_child_policy(controller.get("agent_children")),
            controller_continuation=controller_continuation,
            output_schema=payload.get("output_schema") if isinstance(payload.get("output_schema"), dict) else None,
            platform_run_id=payload.get("platform_run_id") if isinstance(payload.get("platform_run_id"), str) else None,
            acceptance=payload.get("acceptance") if isinstance(payload.get("acceptance"), dict) else None,
            harness=harness,
        )

    _last_resume_refusal: str | None = None

    async def _execute_controller(
        self,
        db: AsyncSession,
        context: _DispatchContext,
        *,
        engine_session: uuid.UUID,
        task_ref: BackendRef,
        run_ref: BackendRef,
        lease: Any = None,
        resume_interrupted: bool = False,
        run: RunModel | None = None,
        live_revision: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        """Run the opt-in agent-controller loop over the shared assembly.

        Same assembly as the entry-service path (frozen agent version,
        resolved tools, guardrail bundle, runtime port, durable action
        hook); the execution mechanism is the graph-free controller whose
        continuation is the durable accepted-decision chain keyed by the
        task's stable run. A durable approval wait propagates its signal
        to the caller's park path; the final answer is delivery-checked
        against the task's declared output schema before the task may
        succeed — an accepted answer is never by itself a completion fact.
        """

        from hecate_durable.runtime_hook import SqlAcceptedDecisionStore
        from hecate_llm.service import llm_service
        from hecate_runtime.accepted_decision import DecisionOwnership, RunRef
        from hecate_runtime.agent_controller import (
            AgentController,
            ControllerExecutionDriver,
            ControllerLimits,
            ControllerRunSpec,
            PortTurnResponderSource,
        )
        from hecate_runtime.agent_harness import HarnessSection, declared_harness
        from hecate_runtime.agent_turn import AgentTurn
        from hecate_runtime.context_policy import ContextChainFactory
        from hecate_runtime.delivery_acceptance import declared_acceptance
        from hecate_runtime.execution_service import (
            RuntimeEventDecision,
            RuntimeExecutionRequest,
            RuntimeScheduleCancelledError,
            runtime_execution_service,
        )
        from hecate_runtime.harness_turn import HarnessTurnPipeline

        from hecate.core.composition.entry_assembly import (
            build_tool_registry,
            get_shared_event_store,
            load_agent_tools,
        )
        from hecate.core.composition.guardrail_platform import assemble_guardrails
        from hecate.core.composition.runtime_port_adapter import create_runtime_port
        from hecate.models.agent_version import AgentVersionModel

        agent = await db.get(AgentModel, context.agent_id)
        if agent is None:
            raise ValueError(f"agent {context.agent_id} no longer resolves for task {task_ref.id}")
        run = await TaskRunRegistry(db).get_run(uuid.UUID(run_ref.id), context.workspace_id)
        snapshot = run.execution_snapshot or {}
        version = await db.get(AgentVersionModel, uuid.UUID(snapshot["agent_version_id"]))
        if version is None or version.deleted:
            raise ValueError("the frozen agent version no longer resolves")
        config = snapshot.get("config_snapshot") or {}
        child_grant = self._child_tool_grant(context, snapshot, run.deployment_id)
        tool_refs = (config.get("tools") or []) if child_grant is None else sorted(child_grant)
        field_provenance = None
        if config.get("field_provenance") is not None:
            # The host-declared profile is frozen with the version. A broken
            # declaration or a store without the durable source facts stops
            # before any model call instead of running protected writes
            # unguarded.
            from hecate.execution.field_provenance import FieldProvenanceDeclarationError, FieldProvenanceProfile

            try:
                field_provenance = FieldProvenanceProfile.from_declaration(config["field_provenance"])
            except FieldProvenanceDeclarationError as exc:
                return {
                    "status": "failed",
                    "content": "",
                    "error": f"field provenance profile is invalid: {exc}",
                    "error_category": "field_provenance_invalid",
                }
            if context.platform_run_id is None or not all(
                hasattr(self._store, name)
                for name in ("list_accepted_actions", "get_run_action", "list_input_revisions")
            ):
                return {
                    "status": "failed",
                    "content": "",
                    "error": "field provenance requires the platform decision, action and input stores",
                    "error_category": "field_provenance_unsupported",
                }
        event_store = get_shared_event_store()
        tool_registry = None
        rest_executor = None
        controlled_rest_tool = None
        if config.get("rest_write") is not None:
            # The host-declared REST write profile is frozen with the
            # version. A broken declaration stops before any model call
            # instead of running gateway writes unguarded.
            from hecate.execution.rest_write import (
                RestWriteDeclarationError,
                RestWriteExecutor,
                parse_rest_write_declaration,
            )

            try:
                rest_write = parse_rest_write_declaration(config["rest_write"])
                if rest_write.tool not in (config.get("tools") or []):
                    raise RestWriteDeclarationError("rest_write.tool is not in the frozen tool surface")
                rest_executor = RestWriteExecutor(rest_write, workspace_id=context.workspace_id)
                await rest_executor.validate_setup(db)
                controlled_rest_tool = rest_write.tool
            except RestWriteDeclarationError as exc:
                return {
                    "status": "failed",
                    "content": "",
                    "error": f"rest write profile is invalid: {exc}",
                    "error_category": "rest_write_invalid",
                }
        effective_tools: list[dict[str, Any]] = []
        # Explicit skill-catalog opt-in: freeze the governed skill surface
        # (rendered catalog, advertised L2 membership, version pins,
        # unversioned snapshots) BEFORE any model usage. The first dispatch
        # commits the row; every later dispatch of the same task reuses it
        # verbatim, so recovery and wakes never silently swap the surface.
        skill_catalog_row = None
        skill_loader = None
        if (child_grant is None or child_grant & {"load_skill", "execute_skill_script"}) and (
            context.skill_catalog
            or any(
                entry.get("resource_type") == "skill" and entry.get("package_sha256")
                for entry in snapshot.get("ref_manifest") or []
            )
        ):
            from hecate.execution.skill_catalog import (
                ControllerSkillLoader,
                SkillCatalogFreezeError,
                SkillHarnessTurnPipeline,
                freeze_controller_skill_catalog,
            )

            try:
                skill_catalog_row = await freeze_controller_skill_catalog(
                    db,
                    task_id=context.task_id,
                    workspace_id=context.workspace_id,
                    agent_id=agent.id,
                    agent_version_snapshot={
                        **config,
                        "tools": tool_refs,
                        "skills": config.get("skills") or [],
                        "ref_manifest": snapshot.get("ref_manifest") or [],
                        "agent_version_id": snapshot.get("agent_version_id"),
                    },
                    session_id=engine_session,
                    controlled_rest_tool=controlled_rest_tool,
                    require_existing=(
                        await SqlAcceptedDecisionStore(self._store).lookup(
                            RunRef(issuer_domain=PLATFORM_ISSUER, run_id=context.platform_run_id), "agent-turn-000001"
                        )
                    )
                    is not None,
                )
                await db.commit()
            except SkillCatalogFreezeError as exc:
                logger.warning("task %s skill catalog freeze failed", task_ref.id, exc_info=True)
                return {
                    "status": "awaiting_reconciliation" if exc.reconciliation else "failed",
                    "content": "",
                    "error": str(exc),
                    "error_category": "skill_catalog_corrupt" if exc.reconciliation else "skill_catalog_freeze_failed",
                }
        agent_child_tool_map: dict[str, AgentChildDelegateTool] | None = None
        if context.controller_agent_children is not None and child_grant is None:
            # The durable delegation tool exists ONLY for opted-in tasks:
            # the model cannot address agents the declaration never named.
            delegate_tool = AgentChildDelegateTool(
                policy=context.controller_agent_children,
                parent_ref=task_ref,
                parent_goal=context.goal,
                initiator_user_id=str(context.user_id) if context.user_id else None,
                parent_agent_id=agent.id,
                workspace_id=str(context.workspace_id),
                session_factory=self._db,
                store=self._store,
                engine_backed=hasattr(self._store, "engine"),
                parent_config=config,
                parent_manifest=snapshot.get("ref_manifest"),
            )
            agent_child_tool_map = {DELEGATE_AGENT_TOOL_NAME: delegate_tool}
        if tool_refs or skill_catalog_row is not None or agent_child_tool_map is not None:
            # Opt-in tasks always get a wired registry: load_skill must be
            # executable (and L2-pinned) even with zero business tools, and
            # a delegating task needs the registry to route its host tool.
            rest_options = {"rest_executor": rest_executor} if rest_executor is not None else {}
            if skill_catalog_row is not None:
                skill_loader = ControllerSkillLoader(
                    db,
                    skill_catalog_row,
                    tools=[*tool_refs, "load_skill"] if child_grant is None else tool_refs,
                    knowledge_base_ids=config.get("knowledge_base_ids"),
                    controlled_rest_tool=controlled_rest_tool,
                )
                tool_registry = build_tool_registry(
                    db,
                    skill_loader=skill_loader,
                    workspace_id=context.workspace_id,
                    host_tools=agent_child_tool_map,
                    **rest_options,
                )
            else:
                tool_registry = build_tool_registry(
                    db, workspace_id=context.workspace_id, host_tools=agent_child_tool_map, **rest_options
                )
            effective_tools = await load_agent_tools(db, tool_refs, workspace_id=context.workspace_id)
            effective_tools = [
                tool for tool in effective_tools if tool.get("function", {}).get("name") != "execute_skill_script"
            ]
        bundle = await assemble_guardrails(
            db,
            workspace_id=context.workspace_id,
            agent_id=agent.id,
            guardrail_config=config.get("guardrail_config"),
            event_store=event_store,
            session_id=engine_session,
            user_id=context.user_id,
            dlp_scanner=None,
        )
        if context.agent_child_parent is not None:
            # The delegation grant is the parent ∧ target rule intersection:
            # the engine is deny-wins (DENY → ASK → ALLOW tiers), so the
            # merged rule set enforces the intersection at runtime for
            # every child action.
            from hecate.core.composition.guardrail_platform import assemble_guardrails as _assemble_rules

            parent_rules = await _assemble_rules(
                db,
                workspace_id=context.workspace_id,
                agent_id=uuid.UUID(str(context.agent_child_parent.get("parent_agent_id"))),
                guardrail_config=None,
            )
            bundle.rules = list(bundle.rules or []) + list(parent_rules.rules or [])
            if child_grant is not None:
                child_grant = remove_policy_denied_tools(child_grant, bundle.rules)
        effective_tools = child_tool_definitions(effective_tools, child_grant)
        skill_script_enabled = skill_loader is not None and await skill_loader.advertise_script_tool(
            tool_registry, effective_tools, child_grant
        )
        slice_budget: Any = None
        slice_ledger: Any = None
        child_call_budget = 0
        slice_allocation = 0
        if context.agent_child_parent is not None:
            slice_allocation = context.agent_child_parent.get("budget_units")
        elif context.workflow_controller_step and context.workflow_step is not None:
            # A controller workflow step's declared slice bounds the same
            # metered model usage on the SAME durable slice ledger: a
            # recovered step dispatch re-seeds its spent and unknown budget.
            slice_allocation = context.workflow_step.get("budget_units")
        if isinstance(slice_allocation, int) and not isinstance(slice_allocation, bool) and slice_allocation > 0:
            # The declared slice bounds the child's metered model usage:
            # every controller turn reserves and settles against this gate
            # (actual usage settles, unknown usage holds — the same
            # semantics the platform budget gate applies).
            per_call = slice_allocation
            from hecate_governance.usage import BudgetGate

            from hecate.execution.agent_child import DurableSliceLedger

            # The slice ledger persists on the child's durable row: a
            # recovered dispatch re-seeds its spent and unknown budget,
            # so a fresh dispatch can never mint a new slice.
            slice_ledger = DurableSliceLedger(
                store=self._store,
                task_ref=task_ref,
                allocation=per_call,
                lease=lease,
                on_revision_advance=lambda rev: (
                    live_revision.__setitem__("value", rev) if live_revision is not None else None
                ),
            )
            slice_budget = BudgetGate(slice_ledger)
            child_call_budget = per_call
        governance_for_port = None
        if slice_budget is not None:
            from hecate.core.composition.governance import build_platform_governance

            governance_for_port = build_platform_governance(
                db,
                agent_id=agent.id,
                workspace_id=context.workspace_id,
                model_budget=slice_budget,
                override_model_budget=True,
            )
        field_guard = None
        if field_provenance is not None:
            # The guard is bound to this dispatch's trusted Task and Run
            # identities and consulted by the governed execution boundary
            # itself — at layer 3 of the fixed-order chain, before any
            # approval is requested or consumed (M2-T3).
            from hecate.core.composition.governance import build_platform_governance
            from hecate.execution.field_provenance import ControllerFieldProvenanceGuard

            field_guard = ControllerFieldProvenanceGuard(
                field_provenance,
                store=self._store,
                task_ref=task_ref,
                run_ref=run_ref,
                controller_run=RunRef(issuer_domain=PLATFORM_ISSUER, run_id=str(context.platform_run_id)),
            )
            if governance_for_port is None:
                governance_for_port = build_platform_governance(
                    db, agent_id=agent.id, workspace_id=context.workspace_id
                )
            governance_for_port = governance_for_port.with_field_guard(field_guard)
        if rest_executor is not None:
            from hecate.core.composition.governance import build_platform_governance

            if governance_for_port is None:
                governance_for_port = build_platform_governance(
                    db, agent_id=agent.id, workspace_id=context.workspace_id
                )
            governance_for_port = governance_for_port.with_rest_write_guard(rest_executor)
        # M2-T3: the run's frozen task authorization ceiling is bound to the
        # authoritative boundary as layer 2 as well as to the executor's
        # pre-filter, so a direct port dispatch cannot bypass it.
        governance_for_port = self._governance_with_task_ceiling(governance_for_port, db, context, snapshot, agent.id)
        await self._wire_approval_backend(db, context, bundle, resume_interrupted=resume_interrupted)

        # The slice gate and the field provenance guard ride an explicit
        # governance override ONLY when declared; without either the port is
        # built exactly as before (composition doubles patch this factory
        # signature).
        port_kwargs: dict[str, Any] = {"governance": governance_for_port} if governance_for_port is not None else {}
        if skill_script_enabled and skill_loader is not None:
            port_kwargs["skill_bundle_resolver"] = skill_loader.resolve_script_bundle
        tool_definitions = {
            definition["function"]["name"]: definition
            for definition in effective_tools
            if isinstance(definition, dict) and isinstance(definition.get("function"), dict)
        }
        if skill_catalog_row is not None and (child_grant is None or "load_skill" in child_grant):
            # The frozen catalog advertises load_skill itself, even for
            # agents with no other business tools: definitions, the
            # executor and the trusted agent/workspace/session context
            # are all wired by the assembly below. The builtin entry is
            # converted to the function-calling shape the same way the
            # chat path's tool assembly converts it.
            from hecate_llm.tool_calling import format_tools_for_llm

            from hecate.tools.tool.builtin import BUILTIN_TOOL_DEFINITIONS

            converted = format_tools_for_llm([{"name": "load_skill", **BUILTIN_TOOL_DEFINITIONS["load_skill"]}])
            if converted:
                tool_definitions["load_skill"] = converted[0]
        if child_grant is not None:
            tool_definitions = {
                name: definition for name, definition in tool_definitions.items() if name in child_grant
            }
            child_grant = set(tool_definitions)
            if tool_registry is not None:
                tool_registry = ChildToolRegistry(tool_registry, child_grant)
        tool_definition_refs = sorted(tool_definitions)
        if agent_child_tool_map is not None:
            from hecate_llm.tool_calling import format_tools_for_llm

            converted = format_tools_for_llm([{"name": DELEGATE_AGENT_TOOL_NAME, **delegate_tool.definition}])
            if converted:
                tool_definitions[DELEGATE_AGENT_TOOL_NAME] = converted[0]
            delegate_tool.bind_parent_tools(set(tool_definitions), snapshot)
        controller_allowed_scopes = self._allowed_source_scopes(context)
        controller_evidence_tracker = self._evidence_tracker(context, snapshot, str(engine_session))
        port = create_runtime_port(
            db,
            llm_service,
            tool_registry=tool_registry,
            workspace_id=context.workspace_id,
            agent_id=agent.id,
            identity={
                "actor": str(context.user_id) if context.user_id else f"agent:{agent.id}",
                "agent_principal": str(agent.id),
                "task_scope": str(context.task_id) if context.approval_wait else None,
                # M1-T5a S07: live retrieval grant for evidence reads.
                "resolve_source_scopes": controller_allowed_scopes,
                # M2-T3: Task/Run correlation of the boundary's decision evidence.
                "task_ref": str(context.task_id) if context.task_id else None,
                "run_deployment_id": getattr(run, "deployment_id", None),
                "run_ref": str(context.platform_run_id) if context.platform_run_id else None,
            },
            **port_kwargs,
        )
        unbound_port = port
        port = await self._bind_artifact_port(
            db, port, context, run.id, list(tool_definitions.values()), controlled_rest_tool=controlled_rest_tool
        )
        prefetch_scopes = controller_allowed_scopes if port is unbound_port else None
        hook = None
        if hasattr(self._store, "claim_ex"):
            from hecate_durable.runtime_hook import SqlActionLedgerHook

            hook = SqlActionLedgerHook(
                self._store,
                task_ref=task_ref,
                run_ref=run_ref,
                holder=lease.holder if lease is not None else "platform-inline",
                lease=lease,
            )
        if context.platform_run_id is None:
            raise ValueError("controller tasks require the platform run stamped at submission")
        if agent_child_tool_map is not None:
            await agent_child_tool_map[DELEGATE_AGENT_TOOL_NAME].recover_submission_receipts(run_ref, lease)
        controller_run = RunRef(issuer_domain=PLATFORM_ISSUER, run_id=context.platform_run_id)
        ownership = (
            DecisionOwnership(lease_key=lease.lease_key, fence_token=lease.fencing_token, holder=lease.holder)
            if lease is not None
            else None
        )
        model_name = context.model or (config.get("model_config") or {}).get("model", "gpt-4o")
        from hecate.execution.skill_catalog import validate_skill_dispatch

        error = await validate_skill_dispatch(
            db,
            context.workspace_id,
            config,
            snapshot,
            list(tool_definitions.values()),
            skill_loader,
            extra_capabilities=child_input_capabilities(context.agent_child_parent),
            controlled_rest_tool=controlled_rest_tool,
        )
        if error is not None:
            return {"status": "failed", "content": "", "error": error, "error_category": "skill_governance_blocked"}
        base_refs = {
            "task": str(context.task_id),
            "agent_version": str(version.id),
            "agent_version_no": version.version,
            "model": model_name,
            "tools": tool_definition_refs,
            # Frozen goal/acceptance references: every committed decision
            # pins the goal and acceptance version it ran under (the spec's
            # declared standard adds the full declaration digest), so a
            # re-presented chain under a different standard conflicts.
            "goal": context.goal,
            "acceptance_version": (context.acceptance or {}).get("version"),
            **({"timer_wait_policy": dict(context.controller_timer_wait)} if context.controller_timer_wait else {}),
            **(
                {"agent_children_policy": dict(context.controller_agent_children)}
                if context.controller_agent_children
                else {}
            ),
            **(
                {"skill_catalog_version": 1, "skill_catalog_sha256": skill_catalog_row.content_sha256}
                if skill_catalog_row is not None
                else {}
            ),
            # The field provenance profile rides every decision: the guard
            # admits sources only for decisions taken under this exact pin.
            **({"field_provenance": field_provenance.pin()} if field_provenance is not None else {}),
        }
        store = SqlAcceptedDecisionStore(self._store)
        # Acknowledgements commit with the wake and its causal revision.
        # They suppress only replay of that exact settled request, never a
        # fresh action with the same tool and arguments.
        persisted_payload = await asyncio.to_thread(self._store.get_task_input, task_ref) or {}
        input_watch = _ControllerInputWait(persisted_payload.get("_input_wait_acknowledgements", []))
        timer_watch: _ControllerTimerWait | None = None
        if (
            context.controller_timer_wait is not None
            and hasattr(self._store, "get_run_action")
            and hasattr(self._store, "action_receipt_time")
        ):
            # Opt-in timer waits need the durable ledger reads (readonly
            # confirmation, receipt anchoring); without them the declaration
            # stays inert instead of parking a wait nothing can wake.
            state = await asyncio.to_thread(self._store.get_task_state, task_ref)
            timer_watch = _ControllerTimerWait(
                max_waits=context.controller_timer_wait["max_waits"],
                acknowledged=persisted_payload.get("_input_wait_acknowledgements", []),
                readonly_lookup=self._readonly_confirmation(run_ref),
                base_count=int((state.extra or {}).get("timer_waits") or 0) if state else 0,
            )
        elif context.controller_timer_wait is not None:
            raise ValueError("controller.timer_wait requires the platform SQL action ledger")
        agent_child_watch: _ControllerAgentChildWatch | None = None
        if agent_child_tool_map is not None:
            agent_child_watch = _ControllerAgentChildWatch(persisted_payload.get("_input_wait_acknowledgements", []))
        provenance_watch = _ControllerFieldProvenanceStop(field_guard) if field_guard is not None else None

        executor = _InputRequestExecutor(
            watch=input_watch,
            timer_watch=timer_watch,
            agent_child_watch=agent_child_watch,
            provenance_watch=provenance_watch,
            port=port,
            event_store=event_store,
            access_policy=await self._authorized_access_policy(
                db,
                context,
                snapshot,
                restrict_child_access_policy(bundle.access_policy if bundle else None, child_grant),
            ),
            approval_callback=bundle.approval_callback if bundle else None,
            # M2-T3: the port's bound governance facade runs the whole
            # authoritative chain — hard deny, ceiling, parameters and
            # provenance on the registry's trusted metadata, sandbox
            # feasibility — before the approval callback, so no human is
            # asked to approve an action any layer is going to refuse.
            pre_approval_check=self._pre_approval_check_for(port),
            tool_rules=bundle.rules if bundle else None,
            middleware_chains=bundle.middleware_chains if bundle else None,
            denial_tracker=bundle.denial_tracker if bundle else None,
            action_hook=hook,
        )
        # Per-turn harness pipeline: the same semantic order the graph path
        # applies — pre-call guard chains (rejection before model usage),
        # the context processor chain's non-destructive projection under
        # the agent's frozen processor policy, provider shaping, and output
        # governance. Model guards apply independently of whether this
        # agent has any registered tools. Legacy tasks without a harness
        # binding keep their original model-input path.
        context_chain_factory = ContextChainFactory(
            agent_policy=config.get("context_processors"),
        )
        turn_pipeline = (
            HarnessTurnPipeline(
                context_chain=context_chain_factory,
                middleware_chains=bundle.middleware_chains if bundle else None,
                port=port,
                session_id=str(engine_session),
                model=model_name,
            )
            if context.harness is not None
            else None
        )
        if skill_loader is not None:
            turn_pipeline = SkillHarnessTurnPipeline(
                skill_loader=skill_loader,
                context_chain=context_chain_factory,
                middleware_chains=bundle.middleware_chains if bundle else None,
                port=port,
                session_id=str(engine_session),
                model=model_name,
            )
        source = PortTurnResponderSource(
            port,
            config={**(config.get("model_config") or {}), "model": model_name},
            tool_definitions=tool_definitions,
            base_refs=base_refs,
            pipeline=turn_pipeline,
        )
        limits = ControllerLimits(
            max_turns=context.controller_max_turns or 16,
            deadline=context.controller_deadline,
        )
        from hecate_runtime.agent_controller import ControllerContinuationPolicy, NoProgressPolicy

        no_progress = NoProgressPolicy.from_declaration(context.controller_no_progress)
        continuation_policy = ControllerContinuationPolicy.from_declaration(context.controller_continuation)
        revisions, revisions_error = await self._controller_input_revisions(context, task_ref, controller_run)
        if revisions_error is not None:
            return {
                "status": "awaiting_reconciliation",
                "content": "",
                "error": revisions_error,
                "error_category": "input_history_unavailable",
            }
        # Harness context composition: a declared block composes the frozen
        # base input through the shared module — caller semantic sections,
        # then persona/output-schema/task sections derived from facts that
        # were already frozen at submission (the version's config snapshot
        # and the durable payload), so a re-dispatch rebuilds byte-identical
        # messages and every decision pins the composition digest. An absent
        # block (tasks submitted before the binding) keeps the manual
        # composition below and replays byte-for-byte.
        harness_spec = None
        harness_declaration = declared_harness(context.harness)
        if harness_declaration is not None:
            derived_sections = []
            if skill_catalog_row is not None and skill_catalog_row.catalog_rendered:
                derived_sections.append(HarnessSection("skills", {"catalog": skill_catalog_row.catalog_rendered}))
            derived_sections.append(HarnessSection("persona", config.get("persona") or "You are a helpful assistant."))
            if context.output_schema is not None:
                derived_sections.append(HarnessSection("output_schema", context.output_schema))
            derived_sections.append(HarnessSection("task", context.messages))
            harness_spec = harness_declaration.compose_spec(*derived_sections)
            messages = harness_spec.compose_messages()
        else:
            messages = [
                {"role": "system", "content": config.get("persona") or "You are a helpful assistant."},
                *(
                    [
                        {
                            "role": "system",
                            "content": "Return final output as JSON satisfying this schema: "
                            + json.dumps(context.output_schema),
                        }
                    ]
                    if context.output_schema is not None
                    else []
                ),
                *context.messages,
            ]

        async def live_input_boundary() -> str | None:
            try:
                pending = await asyncio.to_thread(
                    self._store.count_pending_live_input_revisions,
                    task_ref,
                    BackendRef(RefKind.RUN, controller_run.issuer_domain, controller_run.run_id),
                )
            except Exception as exc:
                logger.warning("task %s live-input boundary read failed (%s)", task_ref.id, type(exc).__name__)
                return _LIVE_INPUT_READ_FAILED
            return LIVE_INPUT_STOP_REASON if pending else None

        spec = ControllerRunSpec(
            run_ref=controller_run,
            base_messages=messages,
            ownership=ownership,
            limits=limits,
            # Trusted host facts the governed tool surface reads from the
            # tool context (load_skill resolves its frozen catalog per
            # task; the catalog membership check needs agent/workspace).
            context={"task_id": str(context.task_id)} if skill_catalog_row is not None else None,
            execution_context={
                "session_id": str(engine_session),
                "agent_id": str(agent.id),
                "workspace_id": str(context.workspace_id),
                "on_behalf_of_user": str(context.user_id) if context.user_id else None,
                # M1-T5a S07: live retrieval grant for the prefetch channel
                # and the persisting evidence capture.
                "resolve_source_scopes": prefetch_scopes,
                "evidence_tracker": controller_evidence_tracker,
            },
            # Consumed input wakes ride as durable revisions at their causal
            # turn boundaries — never folded into the frozen base, and every
            # decision pins the revision ids it consumed.
            input_revisions=revisions,
            # An explicitly declared acceptance standard pins its version
            # and digest on every decision; the delivery gate below then
            # evaluates under the same frozen declaration.
            acceptance=declared_acceptance(context.acceptance),
            # An explicitly declared harness composition pins its version
            # and digest on every decision; the controller additionally
            # verifies the base messages equal the frozen composition.
            harness=harness_spec,
            # An explicitly declared no-progress policy pins its version and
            # digest on every decision; absent keeps the loop's prior
            # behavior (no observation, no stop).
            no_progress=no_progress,
            # A recorded input request or a verified timer declaration stops
            # the turn's remaining actions BEFORE their ledger claim — the
            # request rides as the real outcome of the action that produced
            # it.
            stop_check=(
                input_watch.stop_reason
                if timer_watch is None and agent_child_watch is None and provenance_watch is None
                else (
                    lambda: (
                        input_watch.stop_reason()
                        or (timer_watch.stop_reason() if timer_watch is not None else None)
                        or (agent_child_watch.stop_reason() if agent_child_watch is not None else None)
                        or (provenance_watch.stop_reason() if provenance_watch is not None else None)
                    )
                )
            ),
            boundary_check=live_input_boundary
            if context.workflow_parent is None
            and context.agent_child_parent is None
            and hasattr(self._store, "count_pending_live_input_revisions")
            else None,
            continuation_policy=continuation_policy,
        )
        # Persisted trigger facts are the durable authority for the
        # continuation position: rebuilt BEFORE the first pass so a
        # redelivery replays committed turns, skips already-rejected
        # candidates and projects their feedback deterministically.
        try:
            continuations = self._persisted_continuations(
                task_ref, continuation_policy, spec.acceptance, controller_run
            )
        except (ValueError, TypeError, KeyError) as exc:
            return {
                "status": "awaiting_reconciliation",
                "content": "",
                "error": f"continuation history is unverifiable: {exc}",
                "error_category": "continuation_history_unavailable",
            }
        if continuations:
            spec = replace(spec, continuations=continuations)
        first_responder = source.responder_for(messages, {**base_refs, "controller": "agent-loop/1", "turn": 1})
        controller = AgentController(AgentTurn(store, first_responder, executor), source)

        def should_cancel() -> bool:
            return self._controller_should_cancel(task_ref, context)

        def observe(event: dict[str, Any]) -> Any:
            # A recorded input request, a verified timer declaration or an
            # accepted agent call parks at the turn boundary instead of
            # deciding the next turn without the awaited fact.
            if input_watch.stop_reason() is not None:
                return RuntimeEventDecision.STOP_UNKNOWN
            if timer_watch is not None and timer_watch.stop_reason() is not None:
                return RuntimeEventDecision.STOP_UNKNOWN
            if agent_child_watch is not None and agent_child_watch.stop_reason() is not None:
                return RuntimeEventDecision.STOP_UNKNOWN
            return RuntimeEventDecision.CONTINUE

        last_delivery: dict[str, Any] = {}
        if spec.continuations:
            entry = spec.continuations[-1]
            try:
                candidate = await store.lookup(controller_run, entry.candidate_decision_step_id)
            except Exception as exc:  # noqa: BLE001 - unavailable history cannot resume
                return {
                    "status": "awaiting_reconciliation",
                    "content": "",
                    "error": f"continuation candidate is unavailable: {exc}",
                    "error_category": "decision_history_unavailable",
                }
            if candidate is not None:
                last_delivery = {
                    "content": candidate.accepted_output.get("text", ""),
                    "acceptance": entry.acceptance_record,
                }
        dispatch_task = asyncio.current_task()
        while True:
            driver = ControllerExecutionDriver(controller, spec, should_cancel=should_cancel)
            cancellations_before_schedule = dispatch_task.cancelling() if dispatch_task is not None else 0
            try:
                result = await runtime_execution_service.execute(
                    RuntimeExecutionRequest(
                        runtime=driver,
                        session_id=engine_session,
                        initial_input={},
                        should_cancel=should_cancel,
                        observer=observe,
                    )
                )
            except RuntimeScheduleCancelledError as exc:
                # An upstream interruption keeps the worker's failure recovery.
                # A previous, handled cancellation can leave the count nonzero.
                if dispatch_task is not None and dispatch_task.cancelling() > cancellations_before_schedule:
                    raise asyncio.CancelledError from exc
                raise
            if input_watch.requested is not None:
                # Both fresh execution and ledger replay reach this boundary.
                # No process-local observation is required to recover the wait.
                request = input_watch.requested
                raise TaskWaitingSignalError(
                    ControlCommandKind.PROVIDE_INPUT,
                    {
                        "tool": request["tool"],
                        "execution_id": request["execution_id"],
                        "arguments_digest": request["arguments_digest"],
                        "kind": "input",
                        "contract": request["contract"],
                        **({"run_id": str(run.id)} if run is not None else {}),
                        "engine_session_id": str(engine_session),
                    },
                )
            if timer_watch is not None and timer_watch.requested is not None:
                # The declaration was verified against the durable ledger at
                # observation time; the park anchors the deadline on the
                # declaring action's receipt, so this raise carries no clock.
                request = timer_watch.requested
                raise TimerWaitSignalError(
                    {
                        "kind": TIMER_WAIT_CONTRACT_KIND,
                        "tool": request["tool"],
                        "execution_id": request["execution_id"],
                        "arguments_digest": request["arguments_digest"],
                        "wake_seconds": request["wake_seconds"],
                        "declaration": request["declaration"],
                        **({"run_id": str(run.id)} if run is not None else {}),
                        "engine_session_id": str(engine_session),
                    },
                )
            if agent_child_watch is not None and agent_child_watch.requested is not None:
                # The acceptance envelope's call identity was verified
                # against the observing action; the submitted child task is
                # already durable. The park binds the wait to the child —
                # only the child's verified terminal callback wakes it.
                request = agent_child_watch.requested
                call = request["call"]
                raise AgentChildWaitSignalError(
                    {
                        "kind": AGENT_CHILD_CONTRACT_KIND,
                        "tool": request["tool"],
                        "alias": call["alias"],
                        "call_id": call["call_id"],
                        "child_task_ref": call["child_task_ref"],
                        "target": call["target"],
                        "input_digest": call["input_digest"],
                        "arguments_digest": request["arguments_digest"],
                        **({"budget_units": call["budget_units"]} if isinstance(call.get("budget_units"), int) else {}),
                        **({"run_id": str(run.id)} if run is not None else {}),
                        "engine_session_id": str(engine_session),
                    },
                )
            if provenance_watch is not None and provenance_watch.requested is not None:
                # The blocked action's recorded refusal is the stop fact:
                # first runs and ledger replays end here identically, with
                # zero business effect for the refused write.
                return provenance_watch.outcome()
            if result.state.value == "failed":
                if result.detail.get("requires_reconciliation"):
                    return {
                        "status": "awaiting_reconciliation",
                        "content": "",
                        "error": result.error or "accepted decision history is unavailable",
                        "error_category": "decision_history_unavailable",
                    }
                raise RuntimeError(result.error or "controller execution failed")
            if result.state.value in ("unknown", "cancelled"):
                # A cooperative stop whose task never left RUNNING is a real
                # cancellation (the pending cancel command or a cancelled
                # parent): the terminal is CANCELLED, not reconciliation.
                # When the task already moved, its fact wins and the run
                # stays pending reconciliation exactly as before.
                current = self._store.get_task_state(task_ref)
                if (
                    result.state.value == "cancelled"
                    and current is not None
                    and (current.lifecycle_state is TaskLifecycleState.RUNNING)
                ):
                    return {"status": "cancelled", "content": "", "error": "controller execution cancelled"}
                return {"status": "unknown", "content": "", "error": f"controller execution {result.state.value}"}
            outcome = driver.outcome
            if outcome is None:  # pragma: no cover - a completed stream always carries one
                return {"status": "unknown", "content": "", "error": "controller stream ended without an outcome"}
            if outcome.is_final_answer:
                evaluated = self._evaluate_delivery(
                    outcome.final_text or "",
                    context,
                    task_ref=task_ref,
                    run_ref=controller_run,
                    final_decision_step_id=outcome.final_decision_step_id,
                    final_decision_digest=outcome.final_decision_digest,
                )
                if context.workflow_controller_step and evaluated["status"] == "succeeded":
                    evaluated["artifacts"] = self._child_result(evaluated, context)["artifacts"]
                last_delivery = {"content": evaluated["content"], "acceptance": evaluated["acceptance"]}
                if evaluated.get("status") == "succeeded" or continuation_policy is None:
                    evaluated = await self._attach_slice_budget(evaluated, slice_ledger, child_call_budget)
                    return evaluated
                # A rejected answer at the last turn has no correction budget.
                # Preserve its delivery and verdict without consuming a trigger.
                if outcome.turns >= limits.max_turns:
                    evaluated = await self._attach_slice_budget(evaluated, slice_ledger, child_call_budget)
                    return evaluated
                if limits.deadline:
                    deadline = datetime.fromisoformat(limits.deadline)
                    if datetime.now(UTC) >= (deadline if deadline.tzinfo else deadline.replace(tzinfo=UTC)):
                        evaluated = await self._attach_slice_budget(evaluated, slice_ledger, child_call_budget)
                    return evaluated
                # Bounded continuation: only an acceptance record whose
                # checks are ALL verifiable with at least one explicit
                # failure may consume a persisted trigger. Unverified
                # checks, checker outages and malformed records never
                # continue — they keep their real classification.
                advanced = await self._advance_continuation(
                    task_ref,
                    evaluated,
                    policy=continuation_policy,
                    attempts=list(spec.continuations),
                    lease=lease,
                    r_ref=run_ref,
                    live_revision=live_revision,
                )
                if advanced is None:
                    evaluated = await self._attach_slice_budget(evaluated, slice_ledger, child_call_budget)
                    return evaluated
                if advanced == "cancelled":
                    # The task moved off RUNNING while the trigger was being
                    # persisted: the cancel won the race and keeps its real
                    # classification.
                    return {"status": "cancelled", "content": "", "error": "controller loop cancelled"}
                spec = replace(spec, continuations=(*spec.continuations, advanced))
                continue
            if outcome.reason == _LIVE_INPUT_READ_FAILED:
                return {
                    "status": "awaiting_reconciliation",
                    "content": "",
                    "error": "live input queue is unreadable; manual reconciliation required",
                    "error_category": "input_history_unavailable",
                }
            if outcome.reason == LIVE_INPUT_STOP_REASON:
                # The loop parked before a not-yet-started model call with
                # received live supplements: bind them at this boundary
                # (durable, leased, no in-flight call) and re-enter — the
                # rebuilt replay consumes them at the recorded boundary.
                try:
                    bound = await self._bind_pending_input_revisions(task_ref, controller_run, lease)
                except Exception as exc:
                    logger.warning("task %s live-input binding failed (%s)", task_ref.id, type(exc).__name__)
                    return {
                        "status": "awaiting_reconciliation",
                        "content": "",
                        "error": "live input binding could not be verified; manual reconciliation required",
                        "error_category": "input_history_unavailable",
                    }
                if not bound:
                    # Either the task moved off RUNNING (cancel won the
                    # race) or the durable facts disagree with the boundary
                    # gate; both classify deterministically instead of
                    # livelocking empty passes.
                    current = self._store.get_task_state(task_ref)
                    if current is None or current.lifecycle_state is not TaskLifecycleState.RUNNING:
                        return {"status": "cancelled", "content": "", "error": "controller loop cancelled"}
                    return {
                        **last_delivery,
                        "status": "failed",
                        "content": last_delivery.get("content", ""),
                        "error": "controller loop parked for live input but no pending revision bound",
                        "error_category": "input_revision_bind_empty",
                    }
                revisions, revisions_error = await self._controller_input_revisions(context, task_ref, controller_run)
                if revisions_error is not None:
                    return {
                        "status": "awaiting_reconciliation",
                        "content": "",
                        "error": revisions_error,
                        "error_category": "input_history_unavailable",
                    }
                spec = replace(spec, input_revisions=revisions)
                continue
            if outcome.reason == "cancel_requested":
                return {"status": "cancelled", "content": "", "error": "controller loop cancelled"}
            return {
                **last_delivery,
                "status": "failed",
                "content": last_delivery.get("content", ""),
                "error": f"controller loop stopped: {outcome.reason}",
                "error_category": f"controller_{outcome.reason}",
                **({"no_progress": outcome.no_progress} if outcome.no_progress is not None else {}),
            }

    def _run_harness_binding(self, run: RunModel | None) -> dict[str, Any] | None:
        """The run's frozen harness binding snapshot entry, if any."""
        if not isinstance(run, RunModel):
            return None
        stored = (run.execution_snapshot or {}).get("harness_binding")
        return stored if isinstance(stored, dict) else None

    async def _select_harness_dispatch(
        self,
        db: AsyncSession,
        context: _DispatchContext,
        *,
        run: RunModel | None,
        resume_interrupted: bool,
        lease: Any,
    ) -> bool:
        """Whether THIS controller dispatch executes on the Deep Agents harness.

        Explicit selection rules (task book §M2-T1c-1 迁移策略, all
        server-side — client input never names a harness):

        - a run frozen to the harness binding keeps executing on it, even
          after the gate turns off (在途 Run 按已冻结绑定继续执行);
        - otherwise the gate must be on (global setting / workspace flag);
        - a task whose stable run already committed accepted decisions
          keeps its original controller chain (历史任务兼容);
        - durable harness execution requires the task dispatch lease.
        """

        from hecate.core.composition.harness import resolve_harness_enabled, task_has_committed_decisions

        binding = self._run_harness_binding(run)
        if binding is not None:
            return binding.get("harness_type") == "deepagents"
        if not await resolve_harness_enabled(db, context.workspace_id):
            return False
        if context.platform_run_id is None:
            return False
        if task_has_committed_decisions(self._store, str(context.platform_run_id)):
            return False
        return lease is not None

    async def _bridge_harness_approval(
        self,
        db: AsyncSession,
        context: _DispatchContext,
        task_ref: BackendRef,
        controller_run: Any,
        approval_ref: str,
        lease: Any,
    ) -> None:
        """Bridge an approved platform decision into the harness ledger.

        The platform approval surface (binding + decision APIs) is the
        authority a human answered; the resumed harness gateway arbitrates
        dispatch through the durable local-approval entry keyed by the
        ORIGINAL action's stable execution id. Only an authorized wake whose
        consumed wait contract matches the presented reference bridges —
        anything else stops before submission (fail closed).
        """

        from hecate_governance.approval import ApprovalJudgment

        state = await asyncio.to_thread(self._store.get_task_state, task_ref)
        wait = (state.extra or {}).get("wait") or {} if state else {}
        contract = wait.get("contract_ref") or {}
        if state is None or wait.get("consumed") is not True or contract.get("approval_ref") != approval_ref:
            from hecate_runtime.errors import ExecutionStoppedError

            raise ExecutionStoppedError("approval_mismatch", "approval does not match the consumed wait")
        execution_id = contract.get("invocation_id")
        if not isinstance(execution_id, str) or not execution_id:
            from hecate_runtime.errors import ExecutionStoppedError

            raise ExecutionStoppedError("approval_mismatch", "harness wait contract carries no action identity")
        ledger = self._approval_ledger(db)
        if ledger is None:
            from hecate_runtime.errors import ExecutionStoppedError

            raise ExecutionStoppedError("approval_unavailable", "approval authority is unavailable")
        binding = await ledger.get(approval_ref)
        if binding is None or binding.judgment is ApprovalJudgment.PENDING:
            from hecate_runtime.errors import ExecutionStoppedError

            raise ExecutionStoppedError("approval_pending", "approval decision is not recorded")
        judgment = "approved" if binding.judgment is ApprovalJudgment.APPROVED else "denied"
        await asyncio.to_thread(
            self._store.record_local_approval,
            f"harness:{controller_run.issuer_domain}:{controller_run.run_id}:{execution_id}",
            tool_name=str(contract.get("tool_name") or ""),
            arguments_digest=str(contract.get("arguments_digest") or ""),
            judgment=judgment,
            decided_by="platform-approval",
            task_ref=f"{task_ref.issuer_domain}:{task_ref.id}",
        )

    async def _execute_harness(
        self,
        db: AsyncSession,
        context: _DispatchContext,
        *,
        engine_session: uuid.UUID,
        task_ref: BackendRef,
        run_ref: BackendRef,
        lease: Any = None,
        resume_interrupted: bool = False,
        run: RunModel | None = None,
        live_revision: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        """Run the autonomous execution on the Deep Agents harness (M2-T1c).

        The platform keeps every business fact: the frozen agent version,
        persona/skills/output-schema composition, tool surface with the
        delegation and skill-catalog opt-ins, field-provenance and REST
        write guards, the budget slice, and the delivery acceptance gate.
        The harness owns the reasoning loop. Waits ride the governed
        gateway's pause payloads (approval, input supplement, timer, agent
        child) and propagate as the dispatcher's park signals; a re-dispatch
        re-submits the SAME idempotency key so the backend's durable record
        arbitrates cross-process resume under the live lease.
        """

        from hecate_deepagents.recovery import ADAPTER_VERSION
        from hecate_llm.service import llm_service
        from hecate_runtime.accepted_decision import RunRef

        from hecate.contracts.execution.request import ExecutionRequest, TraceCorrelation
        from hecate.core.composition.entry_assembly import (
            build_tool_registry,
            get_shared_event_store,
            load_agent_tools,
        )
        from hecate.core.composition.guardrail_platform import assemble_guardrails
        from hecate.core.composition.harness import (
            assemble_platform_harness,
            build_platform_offload_storage,
        )
        from hecate.core.composition.runtime_port_adapter import create_runtime_port
        from hecate.execution.harness_migration import (
            HarnessRunController,
            harness_idempotency_key,
            load_harness_binding,
            persist_harness_binding,
        )
        from hecate.models.agent_version import AgentVersionModel

        if lease is None:
            raise ValueError("harness dispatch requires the task dispatch lease")
        if context.platform_run_id is None:
            raise ValueError("harness tasks require the platform run stamped at submission")
        agent = await db.get(AgentModel, context.agent_id)
        if agent is None:
            raise ValueError(f"agent {context.agent_id} no longer resolves for task {task_ref.id}")
        run = await TaskRunRegistry(db).get_run(uuid.UUID(run_ref.id), context.workspace_id)
        snapshot = run.execution_snapshot or {}
        version = await db.get(AgentVersionModel, uuid.UUID(snapshot["agent_version_id"]))
        if version is None or version.deleted:
            raise ValueError("the frozen agent version no longer resolves")
        config = snapshot.get("config_snapshot") or {}
        child_grant = self._child_tool_grant(context, snapshot, run.deployment_id)
        tool_refs = (config.get("tools") or []) if child_grant is None else sorted(child_grant)
        controller_run = RunRef(issuer_domain=PLATFORM_ISSUER, run_id=str(context.platform_run_id))
        model_name = context.model or (config.get("model_config") or {}).get("model", "gpt-4o")
        model_config = {**(config.get("model_config") or {}), "model": model_name}

        # -- field provenance / REST write guards (the same frozen profiles
        # the controller dispatch enforces; a broken declaration stops
        # before any model call instead of running protected writes
        # unguarded).
        field_provenance = None
        if config.get("field_provenance") is not None:
            from hecate.execution.field_provenance import FieldProvenanceDeclarationError, FieldProvenanceProfile

            try:
                field_provenance = FieldProvenanceProfile.from_declaration(config["field_provenance"])
            except FieldProvenanceDeclarationError as exc:
                return {
                    "status": "failed",
                    "content": "",
                    "error": f"field provenance profile is invalid: {exc}",
                    "error_category": "field_provenance_invalid",
                }
            if not all(
                hasattr(self._store, name)
                for name in ("list_accepted_actions", "get_run_action", "list_input_revisions")
            ):
                return {
                    "status": "failed",
                    "content": "",
                    "error": "field provenance requires the platform decision, action and input stores",
                    "error_category": "field_provenance_unsupported",
                }
        rest_executor = None
        controlled_rest_tool = None
        if config.get("rest_write") is not None:
            from hecate.execution.rest_write import (
                RestWriteDeclarationError,
                RestWriteExecutor,
                parse_rest_write_declaration,
            )

            try:
                rest_write = parse_rest_write_declaration(config["rest_write"])
                if rest_write.tool not in (config.get("tools") or []):
                    raise RestWriteDeclarationError("rest_write.tool is not in the frozen tool surface")
                rest_executor = RestWriteExecutor(rest_write, workspace_id=context.workspace_id)
                await rest_executor.validate_setup(db)
                controlled_rest_tool = rest_write.tool
            except RestWriteDeclarationError as exc:
                return {
                    "status": "failed",
                    "content": "",
                    "error": f"rest write profile is invalid: {exc}",
                    "error_category": "rest_write_invalid",
                }

        # -- skill catalog freeze / delegation tool / tool registry (the
        # same governed surface the controller dispatch wires).
        event_store = get_shared_event_store()
        tool_registry = None
        effective_tools: list[dict[str, Any]] = []
        skill_catalog_row = None
        skill_loader = None
        if (child_grant is None or child_grant & {"load_skill", "execute_skill_script"}) and (
            context.skill_catalog
            or any(
                entry.get("resource_type") == "skill" and entry.get("package_sha256")
                for entry in snapshot.get("ref_manifest") or []
            )
        ):
            from hecate.execution.skill_catalog import (
                ControllerSkillLoader,
                SkillCatalogFreezeError,
                freeze_controller_skill_catalog,
            )

            try:
                skill_catalog_row = await freeze_controller_skill_catalog(
                    db,
                    task_id=context.task_id,
                    workspace_id=context.workspace_id,
                    agent_id=agent.id,
                    agent_version_snapshot={
                        **config,
                        "tools": tool_refs,
                        "skills": config.get("skills") or [],
                        "ref_manifest": snapshot.get("ref_manifest") or [],
                        "agent_version_id": snapshot.get("agent_version_id"),
                    },
                    session_id=engine_session,
                    controlled_rest_tool=controlled_rest_tool,
                    require_existing=False,
                )
                await db.commit()
            except SkillCatalogFreezeError as exc:
                logger.warning("task %s skill catalog freeze failed", task_ref.id, exc_info=True)
                return {
                    "status": "awaiting_reconciliation" if exc.reconciliation else "failed",
                    "content": "",
                    "error": str(exc),
                    "error_category": "skill_catalog_corrupt" if exc.reconciliation else "skill_catalog_freeze_failed",
                }
        agent_child_tool_map: dict[str, AgentChildDelegateTool] | None = None
        if context.controller_agent_children is not None and child_grant is None:
            delegate_tool = AgentChildDelegateTool(
                policy=context.controller_agent_children,
                parent_ref=task_ref,
                parent_goal=context.goal,
                initiator_user_id=str(context.user_id) if context.user_id else None,
                parent_agent_id=agent.id,
                workspace_id=str(context.workspace_id),
                session_factory=self._db,
                store=self._store,
                engine_backed=hasattr(self._store, "engine"),
                parent_config=config,
                parent_manifest=snapshot.get("ref_manifest"),
            )
            agent_child_tool_map = {DELEGATE_AGENT_TOOL_NAME: delegate_tool}

        offload_storage = build_platform_offload_storage()
        admitted_authorization = snapshot.get("authorization_snapshot")
        offload_source_scopes: tuple[str, ...] = ()
        if admitted_authorization is not None:
            offload_source_scopes = tuple(TaskAuthorizationSnapshot.from_dict(admitted_authorization).source_scopes)
        allowed_scopes = self._allowed_source_scopes(context)
        scoped_resolver = allowed_scopes
        host_reader_tool = None
        if (
            offload_storage is not None
            and tool_refs
            and config.get("offload_read") is True
            and admitted_authorization is not None
            and (child_grant is None or "read_offloaded_result" in child_grant)
        ):
            from hecate.core.composition.deepagents import build_run_offload_read_tool

            async def resolve_offload_scopes() -> list[str] | None:
                current = await allowed_scopes()
                return sorted(set(offload_source_scopes).intersection(current)) if current is not None else None

            scoped_resolver = resolve_offload_scopes
            host_reader_tool = build_run_offload_read_tool(
                offload_storage,
                workspace_id=str(context.workspace_id),
                task_id=str(context.task_id),
                run_id=controller_run.run_id,
                resolve_scopes=resolve_offload_scopes,
            )
        if tool_refs or skill_catalog_row is not None or agent_child_tool_map is not None or host_reader_tool:
            rest_options = {"rest_executor": rest_executor} if rest_executor is not None else {}
            host_tools = dict(agent_child_tool_map or {})
            if host_reader_tool is not None:
                host_tools["read_offloaded_result"] = host_reader_tool
            if skill_catalog_row is not None:
                skill_loader = ControllerSkillLoader(
                    db,
                    skill_catalog_row,
                    tools=[*tool_refs, "load_skill"] if child_grant is None else tool_refs,
                    knowledge_base_ids=config.get("knowledge_base_ids"),
                    controlled_rest_tool=controlled_rest_tool,
                )
                tool_registry = build_tool_registry(
                    db,
                    skill_loader=skill_loader,
                    workspace_id=context.workspace_id,
                    host_tools=host_tools or None,
                    **rest_options,
                )
            else:
                tool_registry = build_tool_registry(
                    db, workspace_id=context.workspace_id, host_tools=host_tools or None, **rest_options
                )
            effective_tools = await load_agent_tools(db, tool_refs, workspace_id=context.workspace_id)
            effective_tools = [
                tool for tool in effective_tools if tool.get("function", {}).get("name") != "execute_skill_script"
            ]
            if host_reader_tool is not None:
                from hecate_llm.tool_calling import format_tools_for_llm

                effective_tools = [
                    tool for tool in effective_tools if tool.get("function", {}).get("name") != "read_offloaded_result"
                ]
                effective_tools.extend(format_tools_for_llm([host_reader_tool.definition]))
        bundle = await assemble_guardrails(
            db,
            workspace_id=context.workspace_id,
            agent_id=agent.id,
            guardrail_config=config.get("guardrail_config"),
            event_store=event_store,
            session_id=engine_session,
            user_id=context.user_id,
            dlp_scanner=None,
        )
        if context.agent_child_parent is not None:
            from hecate.core.composition.guardrail_platform import assemble_guardrails as _assemble_rules

            parent_rules = await _assemble_rules(
                db,
                workspace_id=context.workspace_id,
                agent_id=uuid.UUID(str(context.agent_child_parent.get("parent_agent_id"))),
                guardrail_config=None,
            )
            bundle.rules = list(bundle.rules or []) + list(parent_rules.rules or [])
            if child_grant is not None:
                child_grant = remove_policy_denied_tools(child_grant, bundle.rules)
        if agent_child_tool_map is not None:
            from hecate_llm.tool_calling import format_tools_for_llm

            converted_delegate = format_tools_for_llm([{"name": DELEGATE_AGENT_TOOL_NAME, **delegate_tool.definition}])
            if converted_delegate:
                effective_tools.append(converted_delegate[0])
        if skill_catalog_row is not None and (child_grant is None or "load_skill" in child_grant):
            from hecate_llm.tool_calling import format_tools_for_llm

            from hecate.tools.tool.builtin import BUILTIN_TOOL_DEFINITIONS

            converted = format_tools_for_llm([{"name": "load_skill", **BUILTIN_TOOL_DEFINITIONS["load_skill"]}])
            if converted:
                effective_tools.append(converted[0])
        effective_tools = child_tool_definitions(effective_tools, child_grant)
        skill_script_enabled = skill_loader is not None and await skill_loader.advertise_script_tool(
            tool_registry, effective_tools, child_grant
        )
        from hecate.execution.skill_catalog import validate_skill_dispatch
        from hecate.tools.skill.governance import tool_names

        effective_tools = child_tool_definitions(effective_tools, child_grant)
        if child_grant is not None:
            child_grant = tool_names(effective_tools)
            if tool_registry is not None:
                tool_registry = ChildToolRegistry(tool_registry, child_grant)
        if agent_child_tool_map is not None:
            delegate_tool.bind_parent_tools(tool_names(effective_tools), snapshot)
        error = await validate_skill_dispatch(
            db,
            context.workspace_id,
            config,
            snapshot,
            effective_tools,
            skill_loader,
            extra_capabilities=child_input_capabilities(context.agent_child_parent),
            controlled_rest_tool=controlled_rest_tool,
        )
        if error is not None:
            return {"status": "failed", "content": "", "error": error, "error_category": "skill_governance_blocked"}
        if agent_child_tool_map is not None:
            await agent_child_tool_map[DELEGATE_AGENT_TOOL_NAME].recover_submission_receipts(run_ref, lease)

        # -- budget slice + governance overrides (the same metered gate the
        # controller dispatch applies; every harness model call reserves and
        # settles against it through the shared port).
        slice_budget: Any = None
        slice_ledger: Any = None
        child_call_budget = 0
        if context.agent_child_parent is not None:
            slice_allocation = context.agent_child_parent.get("budget_units")
        elif context.workflow_controller_step and context.workflow_step is not None:
            slice_allocation = context.workflow_step.get("budget_units")
        else:
            slice_allocation = None
        if isinstance(slice_allocation, int) and not isinstance(slice_allocation, bool) and slice_allocation > 0:
            from hecate_governance.usage import BudgetGate

            from hecate.execution.agent_child import DurableSliceLedger

            slice_ledger = DurableSliceLedger(
                store=self._store,
                task_ref=task_ref,
                allocation=slice_allocation,
                lease=lease,
                on_revision_advance=lambda rev: (
                    live_revision.__setitem__("value", rev) if live_revision is not None else None
                ),
            )
            slice_budget = BudgetGate(slice_ledger)
            child_call_budget = slice_allocation
        governance_for_port = None
        if slice_budget is not None:
            from hecate.core.composition.governance import build_platform_governance

            governance_for_port = build_platform_governance(
                db,
                agent_id=agent.id,
                workspace_id=context.workspace_id,
                model_budget=slice_budget,
                override_model_budget=True,
            )
        field_guard = None
        if field_provenance is not None:
            from hecate.core.composition.governance import build_platform_governance
            from hecate.execution.field_provenance import ControllerFieldProvenanceGuard

            field_guard = ControllerFieldProvenanceGuard(
                field_provenance,
                store=self._store,
                task_ref=task_ref,
                run_ref=run_ref,
                controller_run=controller_run,
                harness=True,
            )
            if governance_for_port is None:
                governance_for_port = build_platform_governance(
                    db, agent_id=agent.id, workspace_id=context.workspace_id
                )
            governance_for_port = governance_for_port.with_field_guard(field_guard)
        if rest_executor is not None:
            from hecate.core.composition.governance import build_platform_governance

            if governance_for_port is None:
                governance_for_port = build_platform_governance(
                    db, agent_id=agent.id, workspace_id=context.workspace_id
                )
            governance_for_port = governance_for_port.with_rest_write_guard(rest_executor)
        # M2-T3: the frozen task ceiling rides the authoritative boundary,
        # and the gateway consults the boundary's layer-3 gate before its
        # approval gate (same fixed order as the controller executor).
        governance_for_port = self._governance_with_task_ceiling(governance_for_port, db, context, snapshot, agent.id)

        # -- the governed tool executor port (business dispatch behind the
        # gateway; the identity carries the actor, the live retrieval grant
        # and the workspace scope).
        port_kwargs: dict[str, Any] = {"governance": governance_for_port} if governance_for_port is not None else {}
        if skill_script_enabled and skill_loader is not None:
            port_kwargs["skill_bundle_resolver"] = skill_loader.resolve_script_bundle
        port = create_runtime_port(
            db,
            llm_service,
            tool_registry=tool_registry,
            workspace_id=context.workspace_id,
            agent_id=agent.id,
            identity={
                "actor": str(context.user_id) if context.user_id else f"agent:{agent.id}",
                "agent_principal": str(agent.id),
                "task_scope": str(context.task_id),
                "resolve_source_scopes": scoped_resolver,
                # M2-T3: Task/Run correlation of the boundary's decision evidence.
                "task_ref": str(context.task_id) if context.task_id else None,
                "run_deployment_id": getattr(run, "deployment_id", None),
                "run_ref": str(context.platform_run_id) if context.platform_run_id else None,
            },
            **port_kwargs,
        )

        # -- harness assembly: gateway, checkpoint store, run records,
        # backend and config. Re-submissions assemble the SAME facts; a
        # drift against the run's frozen binding is refused before any
        # model call (配置冻结, never a silent upgrade).
        acknowledged = frozenset(
            id
            for id in (await asyncio.to_thread(self._store.get_task_input, task_ref) or {}).get(
                "_input_wait_acknowledgements", []
            )
            if isinstance(id, str)
        )
        record_waits: list[dict[str, Any]] = []

        async def _record_wait(wait: dict[str, Any]) -> None:
            # The durable approval-wait journal: the gateway requires the
            # recorder before pausing; the dispatcher's park persists the
            # authoritative task wait from the pause payload itself.
            record_waits.append(dict(wait))

        from hecate_runtime.tool_access import ToolAccessPolicy

        base_policy = (bundle.access_policy if bundle is not None else None) or ToolAccessPolicy()
        access_policy = await self._authorized_access_policy(
            db, context, snapshot, restrict_child_access_policy(base_policy, child_grant)
        )
        policy, approval_gate = self._harness_gateway_policy_and_gate(
            bundle,
            record_waits,
            access_policy=access_policy,
            evaluation_context={
                "session_id": str(engine_session),
                "workspace_id": str(context.workspace_id),
                "agent_id": str(context.agent_id),
                "on_behalf_of_user": str(context.user_id) if context.user_id else None,
            },
            tool_meta=await self._harness_tool_meta(db, context, config),
        )

        allow_timer_wait = False
        if context.controller_timer_wait is not None:
            state = await asyncio.to_thread(self._store.get_task_state, task_ref)
            waits = int((state.extra or {}).get("timer_waits") or 0) if state else 0
            allow_timer_wait = waits < context.controller_timer_wait["max_waits"]

        from hecate_durable.harness_continuation import DurableHarnessContinuation
        from hecate_runtime.agent_controller import ControllerContinuationPolicy, NoProgressPolicy
        from hecate_runtime.delivery_acceptance import declared_acceptance

        continuation_policy = ControllerContinuationPolicy.from_declaration(context.controller_continuation)
        acceptance = declared_acceptance(context.acceptance)
        continuation = None
        if continuation_policy is not None:
            if acceptance is None:
                raise ValueError("controller.continuation requires a declared acceptance block")
            continuation = DurableHarnessContinuation(
                store=self._store,
                task_ref=task_ref,
                run_ref=controller_run,
                lease=lease,
                policy=continuation_policy,
                acceptance=acceptance,
                evaluator={
                    "host": "platform",
                    "workspace_id": str(context.workspace_id),
                    "submitted_by": str(context.user_id) if context.user_id else None,
                },
                max_model_calls=self._harness_limits(context).max_model_calls,
                deadline=datetime.fromisoformat(context.controller_deadline) if context.controller_deadline else None,
            )
        no_progress = NoProgressPolicy.from_declaration(context.controller_no_progress)
        if no_progress is not None:
            no_progress.validate_observations()

        async def correction_authorized() -> bool:
            stored = snapshot.get("authorization_snapshot")
            if stored is None:
                return True
            try:
                async with self._db() as session:
                    grant = await self._task_authorization_grant(session, context)
                return (
                    grant is not None
                    and grant.snapshot.to_dict() == stored
                    and grant.surface.to_dict() == snapshot.get("authorization_surface")
                )
            except Exception:
                logger.warning("Could not verify live correction authorization for task %s", task_ref.id, exc_info=True)
                return False

        def correction_should_cancel() -> bool:
            return self._controller_should_cancel(task_ref, context)

        port = await self._bind_artifact_port(
            db, port, context, run.id, effective_tools, controlled_rest_tool=controlled_rest_tool
        )
        assembled = assemble_platform_harness(
            port=port,
            model_config=model_config,
            effective_tools=effective_tools,
            system_prompt=self._harness_system_prompt(context, config, skill_catalog_row),
            agent_version=f"{version.id}:{version.version}",
            limits=self._harness_limits(context),
            store=self._store,
            workspace_id=str(context.workspace_id),
            task_ref=task_ref,
            controller_run=controller_run,
            lease=lease,
            policy=policy,
            approval_gate=approval_gate,
            record_wait=_record_wait,
            tool_schemas=self._harness_tool_schemas(effective_tools),
            input_refs={
                "task": str(context.task_id),
                "agent_version": str(version.id),
                "model": model_name,
                "tools": sorted(tool["function"]["name"] for tool in effective_tools),
                "goal": context.goal,
                "adapter_version": ADAPTER_VERSION,
            },
            thread_files=False,
            acknowledged_execution_ids=acknowledged,
            deadline=context.controller_deadline,
            allow_timer_wait=allow_timer_wait,
            field_guard=field_guard,
            # M2-T3: the port's bound governance facade is the gateway's
            # authoritative pre-approval evaluation — consulted before the
            # approval gate and before any durable approval is consumed.
            pre_approval_check=self._pre_approval_check_for(port),
            preflight=self._preflight_for(port),
            tool_policy_rules=list(bundle.rules or ()) if bundle is not None else None,
            no_progress=no_progress,
            continuation_digest=continuation_policy.sha256 if continuation_policy is not None else None,
            acceptance_digest=acceptance.sha256 if acceptance is not None else None,
            correction_authorized=correction_authorized if continuation_policy is not None else None,
            correction_should_cancel=correction_should_cancel if continuation_policy is not None else None,
            compaction=self._harness_compaction(config),
            offload=offload_storage,
            offload_source_scopes=offload_source_scopes,
        )
        backend = assembled["backend"]
        config_ns = assembled["config"]
        if continuation is not None:
            config_ns["continuation"] = continuation
        binding = assembled["binding"]
        idempotency_key = harness_idempotency_key(context.workspace_id, task_ref, str(context.platform_run_id))

        frozen = await load_harness_binding(db, str(run.id), context.workspace_id)
        if resume_interrupted and frozen is not None:
            drift = binding.drift(frozen)
            if drift:
                return {
                    "status": "awaiting_reconciliation",
                    "content": "",
                    "error": f"harness binding drifted from the frozen original: {sorted(drift)}",
                    "error_category": "harness_binding_drift",
                }
            # Pending LIVE supplements bind at the platform boundary before
            # re-submission — leased, no in-flight model call (the
            # controller loop's live-input contract). The run-record
            # store's bind flow then carries them (and every wake-answer
            # revision) to the resumed thread; the delivery journal
            # delivers each exactly once.
            try:
                await self._bind_pending_input_revisions(task_ref, controller_run, lease)
            except Exception as exc:
                logger.warning("task %s harness supplement binding failed (%s)", task_ref.id, type(exc).__name__)
                return {
                    "status": "awaiting_reconciliation",
                    "content": "",
                    "error": "harness supplement binding could not be verified; manual reconciliation required",
                    "error_category": "input_history_unavailable",
                }
        else:
            # First possible side effect is still ahead: freeze the
            # platform↔backend↔thread association before submission.
            await persist_harness_binding(db, str(run.id), context.workspace_id, binding)
            # The backend and ledger write on separate connections. Make
            # the binding durable before the backend can start executing.
            await db.commit()

        request = ExecutionRequest(
            contract_version="0.1",
            task_ref=BackendRef(RefKind.TASK, task_ref.issuer_domain, task_ref.id),
            run_ref=BackendRef(RefKind.RUN, PLATFORM_ISSUER, str(context.platform_run_id)),
            deployment_ref=BackendRef(
                RefKind.DEPLOYMENT, PLATFORM_ISSUER, str(snapshot.get("deployment_id") or run.deployment_id)
            ),
            authorization_ref=BackendRef(RefKind.AUTHORIZATION, PLATFORM_ISSUER, str(context.task_id)),
            input={"messages": self._harness_messages(context, config, skill_catalog_row)},
            idempotency_key=idempotency_key,
            trace_correlation=TraceCorrelation(trace_id=str(context.task_id)),
            backend_config_ns={"deepagents": config_ns},
        )
        provided = context.provided if isinstance(context.provided, dict) else {}
        if resume_interrupted and provided.get("approval_ref"):
            await self._bridge_harness_approval(
                db, context, task_ref, controller_run, str(provided["approval_ref"]), lease
            )

        async def should_cancel() -> bool:
            return await asyncio.to_thread(self._controller_should_cancel, task_ref, context)

        controller = HarnessRunController(
            backend=backend,
            request=request,
            config=config_ns,
            idempotency_key=idempotency_key,
            should_cancel=should_cancel,
            deadline=(datetime.fromisoformat(context.controller_deadline) if context.controller_deadline else None),
        )
        try:
            outcome = await controller.run()
        finally:
            # The harness run's own durable writes (decision commits, the
            # pending-action reference sync) advanced the task row while
            # the loop executed; every later CAS (park or finish) must
            # compare against the CURRENT revision, never the stale
            # dispatch-start one.
            if live_revision is not None:
                state = await asyncio.to_thread(self._store.get_task_state, task_ref)
                if state is not None:
                    live_revision["value"] = state.revision
        if field_guard is not None and config_ns["gateway"].provenance_refusal is not None:
            watch = _ControllerFieldProvenanceStop(field_guard)
            watch.requested = config_ns["gateway"].provenance_refusal
            return watch.outcome()
        if outcome.get("status") == "succeeded":
            evaluated = self._evaluate_delivery(
                outcome.get("content") or "",
                context,
                task_ref=task_ref,
                run_ref=controller_run,
                final_decision_step_id=(outcome.get("final_decision") or {}).get("decision_step_id"),
                final_decision_digest=(outcome.get("final_decision") or {}).get("content_digest"),
            )
            if context.workflow_controller_step and evaluated["status"] == "succeeded":
                evaluated["artifacts"] = self._child_result(evaluated, context)["artifacts"]
            evaluated = await self._attach_slice_budget(evaluated, slice_ledger, child_call_budget)
            usage = outcome.get("usage")
            if isinstance(usage, dict) and usage:
                evaluated["usage"] = usage
            evaluated["harness"] = {
                "thread_ref": outcome.get("thread_ref"),
                "binding_digest": outcome.get("binding_digest"),
                "model_calls": outcome.get("model_calls") or 0,
            }
            return evaluated
        return outcome

    async def _harness_tool_meta(
        self, db: AsyncSession, context: _DispatchContext, config: dict[str, Any]
    ) -> dict[str, dict[str, Any]]:
        """The frozen tool rows' real risk metadata for policy evaluation."""
        from sqlalchemy import select as _select

        from hecate.models.tool import ToolModel

        names = [name for name in (config.get("tools") or []) if isinstance(name, str) and name]
        if not names:
            return {}
        try:
            rows = (
                await db.execute(
                    _select(ToolModel).where(
                        ToolModel.name.in_(names),
                        ToolModel.workspace_id == context.workspace_id,
                        ~ToolModel.deleted,
                    )
                )
            ).scalars()
        except Exception:
            return {}
        return {
            row.name: {
                "name": row.name,
                "risk_level": str(row.risk_level or "LOW").lower(),
                "approval_required": bool(row.approval_required),
                "sandbox_enabled": bool(row.sandbox_enabled),
            }
            for row in rows
        }

    def _harness_compaction(self, config: dict[str, Any]) -> Any | None:
        """The frozen compaction declaration mapped to the adapter options.

        The agent version's frozen declaration carries the trigger and
        retention bounds; managed summarization rides the SAME managed
        model path, so its usage is metered and tracked like any other
        harness model call.
        """
        declaration = config.get("compaction")
        if not isinstance(declaration, dict) or not declaration:
            return None
        from hecate_deepagents import CompactionOptions

        trigger = declaration.get("trigger_messages")
        keep = declaration.get("keep_messages", 2)
        if type(trigger) is not int or trigger < 1 or type(keep) is not int or keep < 0:
            return None
        return CompactionOptions(trigger_messages=trigger, keep_messages=keep)

    def _harness_gateway_policy_and_gate(
        self,
        bundle: Any,
        record_waits: list[dict[str, Any]],
        *,
        access_policy: Any,
        evaluation_context: dict[str, Any],
        tool_meta: dict[str, dict[str, Any]] | None = None,
    ) -> tuple[Any | None, Any]:
        """The governed gateway policy callback and its verdict gate.

        The rule engine decides per proposal with the tool rows' REAL
        risk metadata (deny rules, ask rules, approval-required flags, the
        bypass-immune dangerous-pattern layer); unmatched tools allow —
        the platform governance facade still judges every business
        dispatch at the port. The gate turns the SAME policy verdict into
        the T1b verdict vocabulary: an ask-classified action parks with a
        committed decision and a recorded wait (审批前零派发), an allowed
        action dispatches, and the resumed pass arbitrates through the
        durable approval ledger.
        """
        from hecate_runtime.action_ledger import tool_arguments_digest
        from hecate_runtime.tool_access import AccessDecision

        metadata = tool_meta or {}
        verdicts: dict[tuple[str, str], str] = {}

        async def policy(tool: str, arguments: dict[str, Any], action_key: str) -> str:
            decision = access_policy.evaluate(
                metadata.get(tool)
                or {"name": tool, "risk_level": "low", "approval_required": False, "sandbox_enabled": False},
                list(bundle.rules or []) if bundle is not None else [],
                {**evaluation_context, "tool_name": tool, "action_key": action_key},
                arguments,
            )
            if decision == AccessDecision.DENY:
                verdict = "deny"
            elif decision is AccessDecision.REQUIRE_APPROVAL:
                verdict = "ask"
            else:
                verdict = "allow"
            verdicts[tool, tool_arguments_digest(arguments)] = verdict
            return verdict

        async def gate(action_view: dict[str, Any]) -> str:
            verdict = verdicts.get((str(action_view.get("tool") or ""), str(action_view.get("arguments_digest") or "")))
            if verdict == "ask" or action_view.get("policy") == "ask":
                record_waits.append({"pending": dict(action_view)})
                return "pending"
            return "approved"

        return policy, gate

    def _harness_limits(self, context: _DispatchContext) -> Any:
        """Adapter execution limits from the frozen controller declaration.

        The wall-clock deadline is NOT part of the adapter limits: it is
        recomputed per dispatch from the frozen absolute deadline and
        enforced at the dispatch boundary, so a deadline-bearing resume
        assembles the identical configuration (配置冻结).
        """
        from hecate_deepagents import ExecutionLimits

        return ExecutionLimits(max_model_calls=context.controller_max_turns or 16)

    def _harness_tool_schemas(self, effective_tools: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """The frozen tool parameter schemas for pre-commit validation."""
        schemas: dict[str, dict[str, Any]] = {}
        for tool in effective_tools:
            if isinstance(tool, dict) and isinstance(tool.get("function"), dict):
                schemas[tool["function"]["name"]] = tool["function"].get("parameters") or {
                    "type": "object",
                    "properties": {},
                }
        return schemas

    def _harness_system_prompt(self, context: _DispatchContext, config: dict[str, Any], skill_catalog_row: Any) -> str:
        """The composed system prompt: caller sections, persona, schema, skills.

        Mirrors ``compose_messages``' system rendering without building a
        :class:`HarnessSpec` (which requires the trailing task section that
        the prompt deliberately omits — task content is model input, not
        instructions).
        """
        sections: list[str] = []
        from hecate_runtime.agent_harness import declared_harness

        persona = config.get("persona") or "You are a helpful assistant."
        schema_instruction = (
            "Return final output as JSON satisfying this schema: " + json.dumps(context.output_schema)
            if context.output_schema is not None
            else None
        )
        harness_declaration = declared_harness(context.harness)
        if harness_declaration is not None:
            for section in harness_declaration.sections:
                if section.type == "persona":
                    sections.append(str(section.content))
                else:
                    sections.append(json.dumps({"section": section.type, "content": section.content}))
        if skill_catalog_row is not None and skill_catalog_row.catalog_rendered:
            sections.append(json.dumps({"section": "skills", "catalog": skill_catalog_row.catalog_rendered}))
        sections.append(persona)
        if schema_instruction:
            sections.append(schema_instruction)
        return "\n\n".join(sections)

    def _harness_messages(
        self, context: _DispatchContext, config: dict[str, Any], skill_catalog_row: Any
    ) -> list[dict[str, Any]]:
        """The stable base input messages (byte-identical across re-dispatch).

        The harness declaration's composed task messages win when present;
        otherwise the task's own messages are the input exactly as the
        controller loop receives them. Only frozen facts participate, so a
        resume rebuilds the identical content digest.
        """
        from hecate_runtime.agent_harness import HarnessSection, declared_harness

        harness_declaration = declared_harness(context.harness)
        if harness_declaration is not None:
            persona = config.get("persona") or "You are a helpful assistant."
            derived = []
            if skill_catalog_row is not None and skill_catalog_row.catalog_rendered:
                derived.append(HarnessSection("skills", {"catalog": skill_catalog_row.catalog_rendered}))
            derived.append(HarnessSection("persona", persona))
            if context.output_schema is not None:
                derived.append(HarnessSection("output_schema", context.output_schema))
            derived.append(HarnessSection("task", context.messages))
            composed = harness_declaration.compose_spec(*derived).compose_messages()
            return [message for message in composed if message.get("role") != "system"]
        return list(context.messages)

    def _persisted_continuations(
        self,
        task_ref: BackendRef,
        policy: Any,
        acceptance: Any,
        controller_run: Any,
    ) -> tuple[Any, ...]:
        """Restore the validated continuation trail without rerunning checks."""
        from hecate_runtime.agent_controller import ControllerContinuation

        state = self._store.get_task_state(task_ref)
        block = (state.extra or {}).get("continuation") if state else None
        return ControllerContinuation.from_block(
            block,
            policy,
            acceptance,
            task_ref={"issuer": task_ref.issuer_domain, "id": task_ref.id},
            run_ref={"issuer": controller_run.issuer_domain, "id": controller_run.run_id},
        )

    async def _advance_continuation(
        self,
        task_ref: BackendRef,
        evaluated: dict[str, Any],
        *,
        policy: Any,
        attempts: list[Any],
        lease: Any,
        r_ref: BackendRef,
        live_revision: dict[str, int] | None = None,
    ) -> Any | None:
        """Persist the next trigger fact and return its loop entry.

        Returns ``None`` when the delivery record is ineligible (unverified
        checks) or the declared bound is already reached — the caller keeps
        the evaluated outcome as the task's real terminal classification.
        A lost CAS re-reads the durable state: a task that moved off
        RUNNING (cancel won the race) yields a cancelled outcome, and an
        already-recorded candidate is the idempotent replay path.
        """

        from hecate_runtime.agent_controller import ControllerContinuation
        from hecate_runtime.delivery_acceptance import continuation_feedback_payload

        record = evaluated.get("acceptance")
        if not isinstance(record, dict) or record.get("status") != "acceptance_failed":
            return None
        checks = record.get("checks") or []
        verifiable = all(check.get("status") in ("passed", "failed") for check in checks if isinstance(check, dict))
        explicitly_failed = any(check.get("status") == "failed" for check in checks if isinstance(check, dict))
        if not verifiable or not explicitly_failed:
            return None
        if len(attempts) >= policy.max_continuations:
            return None
        candidate = record.get("final_decision") or {}
        candidate_id = candidate.get("decision_step_id")
        if not isinstance(candidate_id, str) or not candidate_id.strip():
            return None
        if any(entry.candidate_decision_step_id == candidate_id for entry in attempts):
            # The loop exited at a candidate that already carries a
            # persisted trigger: the durable facts and the replay disagree.
            raise ValueError("continuation candidate already recorded but the loop re-proposed it")
        candidate_turn = int(candidate_id.rsplit("-", 1)[1])
        attempt = {
            "attempt": len(attempts) + 1,
            "candidate_decision_step_id": candidate_id,
            "candidate_digest": str(candidate.get("content_digest")),
            "effective_turn": candidate_turn + 1,
            "standard_version": record.get("version"),
            "standard_sha256": record.get("declaration_sha256"),
            "status": record.get("status"),
            "policy_sha256": policy.sha256,
            "acceptance_record": record,
            "feedback": continuation_feedback_payload(
                record, attempt=len(attempts) + 1, max_continuations=policy.max_continuations
            ),
        }
        while True:
            current = await asyncio.to_thread(self._store.get_task_state, task_ref)
            if current is None or current.lifecycle_state is not TaskLifecycleState.RUNNING:
                return "cancelled"
            try:
                state = await asyncio.to_thread(
                    self._store.record_continuation_trigger,
                    task_ref,
                    attempt,
                    policy_sha256=policy.sha256,
                    max_continuations=policy.max_continuations,
                    expected_revision=current.revision,
                    **({"lease": lease} if lease is not None else {}),
                    **({"event_run_ref": r_ref} if hasattr(self._store, "engine") else {}),
                )
            except ValueError:
                # Either the task moved between the read and the CAS or the
                # stored block refuses this attempt. Re-read once: a stored
                # identical trigger (crash-replay race) is consumed already.
                latest = await asyncio.to_thread(self._store.get_task_state, task_ref)
                if latest is None or latest.lifecycle_state is not TaskLifecycleState.RUNNING:
                    return "cancelled"
                raise
            if live_revision is not None:
                live_revision["value"] = state.revision
            stored = (state.extra or {}).get("continuation") or {}
            return ControllerContinuation.from_record(stored["attempts"][-1])

    async def _bind_pending_input_revisions(
        self, task_ref: BackendRef, controller_run: Any, lease: Any
    ) -> list[dict[str, Any]]:
        """Bind received live supplements at the parked decision boundary.

        The caller re-enters the loop only when this returns non-empty; the
        store's boundary derivation (committed decision count + 1 under the
        task row lock and the dispatch lease) is valid exactly because the
        loop is parked and no model call is in flight.
        """

        if not hasattr(self._store, "bind_pending_input_revisions"):
            return []
        if lease is None:
            raise ValueError("live input binding requires a dispatch lease")
        return await asyncio.to_thread(
            self._store.bind_pending_input_revisions,
            task_ref,
            BackendRef(RefKind.RUN, controller_run.issuer_domain, controller_run.run_id),
            lease=lease,
        )

    async def _controller_input_revisions(
        self, context: _DispatchContext, task_ref: BackendRef, controller_run: Any
    ) -> tuple[tuple[Any, ...], str | None]:
        """The task's durable input history, or an explicit-stop reason.

        Recorded revisions are the authority: replay folds each one at its
        causal turn boundary and committed decisions restore by the revision
        ids they pinned. Business data in ``provided`` is pre-revision
        history without its own causal binding, even if later revision
        rows exist. Refuse to fabricate or silently drop that history.
        """

        from hecate_runtime.agent_controller import ControllerInputRevision

        try:
            rows = await asyncio.to_thread(
                self._store.list_input_revisions,
                task_ref,
                BackendRef(RefKind.RUN, controller_run.issuer_domain, controller_run.run_id),
            )
        except Exception:
            return (), "input revision history is unreadable; manual reconciliation required"
        provided = context.provided
        content = {k: v for k, v in provided.items() if k != "approval_ref"} if isinstance(provided, dict) else {}
        if content:
            return (), "legacy provided input has no causal revision binding; manual reconciliation required"
        return tuple(
            ControllerInputRevision(row["revision_id"], dict(row["content"]), int(row["effective_turn"]))
            for row in rows
        ), None

    @classmethod
    def _evaluate_delivery(
        cls,
        text: str,
        context: _DispatchContext,
        *,
        task_ref: BackendRef,
        run_ref: Any,
        final_decision_step_id: str | None = None,
        final_decision_digest: str | None = None,
    ) -> dict[str, Any]:
        """Delivery gate: execution, delivery and acceptance stay separate facts.

        An accepted final answer is the delivered content; it submits the
        task as succeeded only when every declared required check passes
        under the declared acceptance standard (the same shared evaluation
        the Runner applies — one declaration, one delivery, one verdict in
        either host). The record binds the full task/run namespace, the
        final decision's identity and digest, the standard's version and
        digest, the content digest, the checker version, each check's
        verdict and the platform identity accountable for the evaluation.
        A failed or unverified check keeps the delivered content visible
        and never grants success; a task without any acceptance
        declaration succeeds on its delivery but its record says
        ``not_declared`` — never a completed business-goal acceptance.
        """

        from hecate_runtime.delivery_acceptance import evaluate_delivery, evaluation_declaration

        declaration = evaluation_declaration(context.acceptance, context.output_schema)
        final_decision = (
            {"decision_step_id": final_decision_step_id, "content_digest": final_decision_digest}
            if final_decision_step_id is not None and final_decision_digest is not None
            else None
        )
        record = evaluate_delivery(
            text,
            declaration,
            final_decision=final_decision,
            evaluator={
                "host": "platform",
                "workspace_id": str(context.workspace_id),
                "submitted_by": str(context.user_id) if context.user_id else None,
            },
            task_ref={"issuer": task_ref.issuer_domain, "id": task_ref.id},
            run_ref={"issuer": run_ref.issuer_domain, "id": run_ref.run_id},
        )
        if record["status"] in ("passed", "not_declared"):
            return {"status": "succeeded", "content": text, "acceptance": record}
        problem = next(check["detail"] for check in record["checks"] if check["status"] != "passed")
        return {
            "status": "failed",
            "content": text,
            "error": problem,
            "error_category": record["status"],
            "acceptance": record,
        }

    def _readonly_confirmation(self, run_ref: BackendRef) -> Any:
        """The host's readonly confirmation: the action's durable ledger intent.

        The declaring action must have been recorded readonly by the shared
        ledger at claim time — the same arbitration record recovery reads.
        Constructed only for stores with the ledger query (the watch gate).
        """

        async def _confirmed(execution_id: str) -> bool:
            row = await asyncio.to_thread(self._store.get_run_action, run_ref, execution_id)
            return bool(row) and (row.get("intent") or {}).get("side_effect_class") == "readonly"

        return _confirmed

    def _approval_ledger(self, db: AsyncSession) -> Any | None:
        """The approval authority for this dispatch, or ``None`` when the
        session cannot host one (stub sessions fail closed at the caller)."""

        from hecate.enterprise.approval_wait_ledger import task_approval_ledger

        return task_approval_ledger(db)

    async def _wire_approval_backend(
        self,
        db: AsyncSession,
        context: _DispatchContext,
        bundle: Any | None,
        *,
        resume_interrupted: bool,
    ) -> None:
        """Swap the approval callback's answerer for the durable-wait pair.

        First dispatch (opt-in via the task payload): the inner backend
        raises the wait signal so the dispatcher parks. Authorized wake: the
        inner backend consumes the approved binding at the protected action's
        dispatch; a different protected call re-signals (a new park).
        Crash-recovery resumes of an opt-in task without an approved ref also
        re-signal — the parked action is still undecided.
        """

        if bundle is None or not context.approval_wait:
            return
        callback = bundle.approval_callback
        if callback is None:
            return
        from hecate_runtime.security.approval import FailingClosedApprovalCallback

        # The authority already exists. The chat wrapper would mint a second,
        # differently scoped grant and lose revocation/consumption linkage.
        callback = FailingClosedApprovalCallback(
            event_store=callback.event_store,
            session_id=callback.session_id,
            workspace_id=callback.workspace_id,
            agent_id=callback.agent_id,
        )
        bundle.approval_callback = callback
        approval_ref: str | None = None
        if resume_interrupted and isinstance(context.provided, dict):
            raw = context.provided.get("approval_ref")
            approval_ref = str(raw) if raw else None
        if approval_ref:
            from hecate.execution.approval_wait import DurableBindingConsumer

            ledger = self._approval_ledger(db)
            if ledger is None:
                from hecate_runtime.errors import ExecutionStoppedError

                raise ExecutionStoppedError("approval_unavailable", "approval authority is unavailable")
            binding = await ledger.get(approval_ref)
            state = await asyncio.to_thread(
                self._store.get_task_state, BackendRef(RefKind.TASK, PLATFORM_ISSUER, str(context.task_id))
            )
            wait = (state.extra or {}).get("wait") or {} if state else {}
            contract = wait.get("contract_ref") or {}
            if state is not None and (wait.get("consumed") is not True or contract.get("approval_ref") != approval_ref):
                from hecate_runtime.errors import ExecutionStoppedError

                raise ExecutionStoppedError("approval_mismatch", "approval does not match the consumed wait")
            callback._inner_backend = DurableBindingConsumer(
                ledger,
                approval_ref=approval_ref,
                task_id=context.task_id,
                actor=str(context.user_id) if context.user_id else f"agent:{context.agent_id}",
                agent_principal=str(context.agent_id),
                binding_tool_name=binding.tool_name if binding else None,
                binding_arguments_digest=binding.arguments_digest if binding else None,
                binding_invocation_id=contract.get("invocation_id"),
            )
            return
        from hecate.execution.approval_wait import DurableWaitApprovalBackend

        callback._inner_backend = DurableWaitApprovalBackend()
