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

from hecate_runtime.action_ledger import tool_arguments_digest
from hecate_runtime.errors import ApprovalWaitSignal
from hecate_runtime.tool_call_executor import AcceptedToolCallOutcome, ToolCallExecutor
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from hecate.contracts.execution.durable import CommandState, ControlCommandKind, TaskLifecycleState, TaskStateRecord
from hecate.contracts.execution.events import ActorKind, ActorRef
from hecate.contracts.execution.identity import IdentityChain, WorkloadIdentity
from hecate.contracts.execution.references import BackendRef, RefKind, deployment_ref, run_ref
from hecate.contracts.execution.request import TaskAuthorizationSnapshot
from hecate.execution.agent_child import (
    AGENT_CHILD_CONTRACT_KIND,
    DELEGATE_AGENT_TOOL_NAME,
    AgentChildDelegateTool,
    agent_child_acceptance,
    agent_child_policy,
    agent_child_stamp,
)
from hecate.execution.entry_events import RunEventMapper
from hecate.execution.governance_events import PlatformEventService
from hecate.execution.task_authorization import TaskAuthorizationPolicy
from hecate.execution.task_input import human_input_contract, input_wait_timeout, plain_human_input_wait
from hecate.execution.task_run_registry import EXECUTION_MECHANISM, TaskRunRegistry, TaskRunRegistryError
from hecate.execution.timer_wait import (
    TIMER_WAIT_CONTRACT_KIND,
    timer_deadline_for,
    timer_wait_declaration,
    timer_wait_policy,
)
from hecate.execution.workflow_child import WorkflowChildTaskAdapter, WorkflowPlan
from hecate.models.agent import AgentModel
from hecate.models.run import RunModel

logger = logging.getLogger(__name__)

PLATFORM_ISSUER = "hecate"

_RUN_TERMINAL_EVENT = "run_terminal"
_RUN_PROJECTION_TERMINAL = {"succeeded", "failed", "cancelled"}

# Between-turns park reason the platform host injects through the loop's
# ``boundary_check``: a live supplement was received but not yet bound. The
# host binds it at that exact not-yet-started decision boundary and re-enters
# the loop; the in-flight call and accepted decisions keep their original
# facts.
LIVE_INPUT_STOP_REASON = "input_revision_pending"
_LIVE_INPUT_READ_FAILED = "input_revision_read_failed"


def _definition_digest(snapshot: dict[str, Any], effective_tools: list[dict[str, Any]], model_name: str) -> str:
    """Freeze the resolved execution definition of one dispatch (step6d).

    Covers tool ORDER plus each resolved tool's identity (name/permission/
    schema), the model reference, and the persona/guardrail/manifest refs
    from the frozen execution snapshot. Recorded on the run at first
    dispatch and recomputed at resume; a mismatch means the interrupted
    session would continue under a different definition than it started
    with, so the gate refuses instead of silently re-homing the run.
    """

    from hecate_durable.contracts.durable import canonical_request_digest

    return canonical_request_digest(
        {
            "tools": [
                {
                    "name": tool.get("name"),
                    "permission": tool.get("permission"),
                    "schema_ref": tool.get("schema_ref") or tool.get("schema"),
                }
                for tool in effective_tools
            ],
            "tool_refs": snapshot.get("config_snapshot", {}).get("tools") or [],
            "model": model_name,
            "guardrail_config": snapshot.get("config_snapshot", {}).get("guardrail_config"),
            "ref_manifest": snapshot.get("ref_manifest") or [],
        }
    )


class TaskWaitingSignalError(Exception):
    """Raised by an execution wrapper to park the task in a durable wait.

    ``wake_kind`` names the command that may resume the task
    (``provide_input`` for input waits, ``resume`` for approval waits —
    the closed command vocabulary keeps approval decisions on ``resume``;
    policy belongs to step7). ``contract_ref`` records what the wait is
    for; it is persisted with the state and surfaced on the task detail.
    """

    def __init__(
        self,
        wake_kind: ControlCommandKind,
        contract_ref: dict[str, Any],
        *,
        expires_in_seconds: float | None = None,
    ) -> None:
        if wake_kind not in (ControlCommandKind.PROVIDE_INPUT, ControlCommandKind.RESUME):
            raise ValueError(f"wake kind must be provide_input or resume, got {wake_kind!r}")
        super().__init__(f"task waits for {wake_kind.value}: {contract_ref}")
        self.wake_kind = wake_kind
        self.contract_ref = dict(contract_ref)
        self.expires_in_seconds = expires_in_seconds


class TimerWaitSignalError(Exception):
    """Raised at a controller turn boundary to park a durable timer wait.

    The contract names the settled readonly action that declared the wait
    (tool, execution id, arguments digest), the honored versioned
    declaration and the declared duration; the park derives the absolute
    deadline from that action's durable receipt anchor.
    """

    def __init__(self, contract_ref: dict[str, Any]) -> None:
        super().__init__(f"task declares a timer wait: {contract_ref}")
        self.contract_ref = dict(contract_ref)


class AgentChildWaitSignalError(Exception):
    """Raised at a controller turn boundary to park a durable Agent child wait.

    The contract binds the accepting action's stable execution id, the
    submitted child task, the frozen target facts and the declared
    acceptance; the child's verified terminal callback is the only wake.
    """

    def __init__(self, contract_ref: dict[str, Any]) -> None:
        super().__init__(f"task waits for an agent child call: {contract_ref}")
        self.contract_ref = dict(contract_ref)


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


def run_row_ref(run: RunModel) -> BackendRef:
    """Platform run-row reference for one execution attempt."""
    return BackendRef(RefKind.RUN, run.issuer_domain, str(run.id))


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

    async def _run(
        self, task_ref: BackendRef, db: AsyncSession, record: TaskStateRecord, context: _DispatchContext, *, lease: Any
    ) -> None:
        registry = TaskRunRegistry(db)
        payload = await asyncio.to_thread(self._store.get_task_input, task_ref) or {}
        if payload.get("harness_entry_owned") is True:
            # M2-T1c: an interactive entry OWNS driving this task — the
            # generic worker never re-executes it. A platform decision that
            # consumed the task's approval wait hands the paused run to THIS
            # worker (new-process takeover): the frozen interactive binding
            # re-assembles the harness and the original Run continues. Any
            # other claim reconciles from the harness run record:
            # succeeded/failed/paused mirror the record's durable state; a
            # still-running record (the entry lease died mid-conversation
            # without a terminal state) stays untouched for the entry's own
            # takeover semantics.
            wait_state = (record.extra or {}).get("wait") or {}
            contract = wait_state.get("contract_ref") if isinstance(wait_state.get("contract_ref"), dict) else {}
            if wait_state.get("consumed") is True and contract.get("approval_ref"):
                try:
                    await self._resume_harness_entry(db, task_ref, record, payload, contract, lease)
                except Exception:
                    logger.warning("task %s interactive resume failed", task_ref.id, exc_info=True)
                    raise
                return
            # The claimed record predates the claim CAS (it still reads
            # QUEUED): route the takeover by the HARNESS run record's own
            # durable state, not the task row's lifecycle.
            from hecate_durable.storage.harness_checkpoints import attach_harness_run_record_store

            entry_records = attach_harness_run_record_store(self._store)
            entry_durable = (
                await asyncio.to_thread(
                    entry_records.load_by_idempotency_key_sync,
                    payload.get("harness_idempotency_key") or "",
                    str(context.workspace_id),
                )
                or {}
            )
            if entry_durable.get("state") in ("running", "resuming"):
                # C09: the entry died MID-RUN (its lease is gone, the run
                # never reached a terminal fact). When the SDK checkpoint
                # survives, the frozen binding reassembles the same harness
                # and the ORIGINAL run continues under this worker's lease —
                # zero duplicate side effects (the ledger arbitrates the
                # interrupted turn). A missing checkpoint is a confirmed
                # loss: reconciliation, never a blind re-execution.
                try:
                    await self._resume_harness_entry(db, task_ref, record, payload, None, lease)
                except Exception:
                    logger.warning("task %s interactive takeover failed", task_ref.id, exc_info=True)
                    raise
                return
            await self._reconcile_harness_entry_task(task_ref, record, lease)
            return
        if "identity_chain" in payload:
            from hecate.execution.task_registration import ensure_submission_registration

            try:
                await ensure_submission_registration(db, task_ref, payload, sql_store=hasattr(self._store, "engine"))
            except (TaskRunRegistryError, ValueError) as exc:
                # M1-T5a: registration verifies the admitted authorization
                # basis against the durable submission; a diverging basis is
                # a tampered admission, not a transient dispatch error —
                # converge conservatively instead of retrying forever.
                await db.rollback()
                await asyncio.to_thread(
                    self._store.apply_task_state,
                    task_ref,
                    TaskLifecycleState.RECONCILIATION_REQUIRED,
                    expected_revision=record.revision + 1,
                    extra_update={"reconciliation_reason": f"registered submission diverges: {exc}"},
                    **({"lease": lease} if lease is not None else {}),
                )
                return
        task = await registry.get_task(context.task_id, context.workspace_id)
        runs = await registry.list_runs_for_task(context.task_id, context.workspace_id)
        latest = runs[-1] if runs else None

        if context.workflow_controller_step and latest is not None:
            parent_stamp = context.workflow_parent or {}
            parent_ref = BackendRef.from_dict(parent_stamp["task_ref"])
            parent_state = await asyncio.to_thread(self._store.get_task_state, parent_ref)
            parent_wait = (parent_state.extra.get("wait") or {}) if parent_state else {}
            contract = parent_wait.get("contract_ref") or {}
            bound = (
                parent_state is not None
                and parent_state.lifecycle_state is TaskLifecycleState.WAITING_INPUT
                and not parent_wait.get("consumed")
                and contract.get("await_task_ref") == task_ref.to_dict()
                and contract.get("step_index") == parent_stamp.get("step_index")
            )
            if not bound:
                if parent_state is not None and parent_state.lifecycle_state in {
                    TaskLifecycleState.RUNNING,
                    TaskLifecycleState.QUEUED,
                }:
                    # A different worker may see the child before the
                    # parent's wait commits. Don't start model work yet.
                    await db.commit()
                    await asyncio.to_thread(
                        self._store.apply_task_state,
                        task_ref,
                        TaskLifecycleState.QUEUED,
                        expected_revision=record.revision + 1,
                        lease=lease,
                    )
                else:
                    await self._finish(
                        db,
                        task_ref,
                        run_row_ref(latest),
                        context,
                        {"status": "cancelled", "content": "", "error": "workflow parent no longer holds this step"},
                        run=latest,
                        expected_revision=record.revision + 1,
                        lease=lease,
                    )
                return

        if context.agent_child_parent is not None and latest is not None:
            # Recheck the parent before spending model usage. Cancellation
            # propagation can fail after the parent's terminal commit.
            parent_ref_raw = context.agent_child_parent.get("task_ref") or {}
            parent_ref = BackendRef(
                RefKind.TASK, str(parent_ref_raw.get("issuer_domain")), str(parent_ref_raw.get("id"))
            )
            parent_state = await asyncio.to_thread(self._store.get_task_state, parent_ref)
            parent_error = None
            if parent_state is None or parent_state.lifecycle_state in {
                TaskLifecycleState.SUCCEEDED,
                TaskLifecycleState.FAILED,
                TaskLifecycleState.RECONCILIATION_REQUIRED,
            }:
                parent_error = "parent_inactive"
            elif parent_state.lifecycle_state is TaskLifecycleState.CANCELLED:
                parent_error = "parent_cancelled"
            parent_input = await asyncio.to_thread(self._store.get_task_input, parent_ref) or {}
            parent_deadline = (parent_input.get("controller") or {}).get("deadline")
            if parent_deadline is not None and parent_error is None:
                try:
                    parsed = datetime.fromisoformat(parent_deadline)
                    if datetime.now(UTC) >= (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)):
                        parent_error = "parent_deadline"
                except (TypeError, ValueError):
                    parent_error = "parent_deadline_unverifiable"
            if parent_error is not None:
                await db.commit()
                # The finish CAS expects the live row revision: the caller's
                # record may predate the dispatch claim's own bump.
                fresh = await asyncio.to_thread(self._store.get_task_state, task_ref)
                await self._finish(
                    db,
                    task_ref,
                    run_row_ref(latest),
                    context,
                    {
                        "status": "failed",
                        "content": "",
                        "error": "parent task no longer permits child execution",
                        "error_category": parent_error,
                    },
                    run=latest,
                    expected_revision=fresh.revision if fresh is not None else record.revision + 1,
                    lease=lease,
                )
                return

        resume_interrupted = False
        # step5e: a consumed resume-wait contract IS the authorization fact
        # that this dispatch continues an approved approval park. The task
        # path records no run-projection stop category (the entry service's
        # shared-task correlation carries no run_ref), so the wait contract —
        # not the projection — routes the wake.
        wait_state = (record.extra or {}).get("wait") or {}
        approval_wake = (
            context.approval_wait
            and wait_state.get("consumed") is True
            and wait_state.get("wake_kind") == "resume"
            and bool((wait_state.get("contract_ref") or {}).get("approval_ref"))
            and latest is not None
            and (wait_state.get("contract_ref") or {}).get("run_id") == str(latest.id)
            and (
                not self._run_is_terminal(latest)
                or (latest.projection or {}).get("error_category") == "waiting_approval"
            )
        )
        if latest is not None and self._run_is_terminal(latest) and not approval_wake:
            projection = latest.projection or {}
            if projection.get("error_category") == "waiting_approval":
                # Defensive: a terminal waiting_approval projection without a
                # consumed wait would mean the park lost its contract — fail
                # closed instead of continuing.
                outcome: dict[str, str | None] = {
                    "status": "failed",
                    "content": "",
                    "error": "approval park lost its wait contract; fail closed",
                }
                await self._finish(
                    db,
                    task_ref,
                    run_row_ref(latest),
                    context,
                    outcome,
                    run=latest,
                    expected_revision=record.revision + 1,
                    lease=lease,
                )
                return
            # Crash window: the run finished but the task-terminal write
            # never landed. Backfill from the run projection; never
            # re-execute a finished attempt.
            raw_error = projection.get("error")
            outcome = {
                "status": projection.get("state", "failed"),
                "content": str(projection.get("result_preview") or ""),
                "error": str(raw_error) if raw_error is not None else None,
            }
            await self._finish(
                db,
                task_ref,
                run_row_ref(latest),
                context,
                outcome,
                run=latest,
                expected_revision=record.revision + 1,
                lease=lease,
            )
            return

        if latest is not None:
            try:
                await registry.validate_run_execution(latest)
                stored = (latest.execution_snapshot or {}).get("authorization_snapshot")
                stored_surface = (latest.execution_snapshot or {}).get("authorization_surface")
                # M1-T5a: the admitted authorization basis is the (snapshot,
                # surface) pair frozen with the durable submission — resume
                # verifies the attempt still carries exactly that pair, so a
                # persisted mutation (even a structurally valid one) closes
                # the dispatch.
                if "identity_chain" in payload and (
                    stored != payload.get("authorization_snapshot")
                    or stored_surface != payload.get("authorization_surface")
                ):
                    raise ValueError("attempt authorization basis differs from the admitted submission")
                if stored is not None and await self._task_authorization_grant(db, context) is None:
                    raise ValueError("task authorization policy no longer resolves for the admitted snapshot")
            except (TaskRunRegistryError, ValueError) as exc:
                await db.commit()
                await asyncio.to_thread(
                    self._store.apply_task_state,
                    task_ref,
                    TaskLifecycleState.RECONCILIATION_REQUIRED,
                    expected_revision=record.revision + 1,
                    extra_update={"reconciliation_reason": f"execution admission no longer valid: {exc}"},
                    **({"lease": lease} if lease is not None else {}),
                )
                return

        if record.revision == 0 and latest is not None and not (latest.projection or {}):
            run = latest  # the attempt minted at submit; never executed
        elif (
            context.fixed_handler is not None
            and latest is not None
            and (
                approval_wake
                or not (latest.projection or {})
                or (
                    hasattr(self._store, "list_run_actions")
                    and any(
                        (action.get("intent") or {}).get("side_effect_class") != "readonly"
                        for action in await asyncio.to_thread(self._store.list_run_actions, run_row_ref(latest))
                    )
                )
            )
        ):
            # M1-T2 fixed process: the continuation position is the attempt's
            # PINNED handler binding plus its Action Ledger receipts — never a
            # decision chain (a fixed process commits none) and never a fresh
            # attempt (its receipts are bound to this Run and cannot be
            # arbitrated elsewhere). Crash recovery, retry and the authorized
            # approval wake all continue the SAME attempt and replay the
            # deterministic handler: completed writes backfill from their
            # receipts, the parked approval resolves from its recorded
            # decision. The gate refuses drifted or unresolvable bindings
            # with auditable reasons.
            if not await self._resume_fixed_process(db, latest, context, approval_wake=approval_wake):
                reason = self._last_resume_refusal or "fixed process cannot continue on its pinned binding"
                await asyncio.to_thread(
                    self._store.apply_task_state,
                    task_ref,
                    TaskLifecycleState.RECONCILIATION_REQUIRED,
                    expected_revision=record.revision + 1,
                    extra_update={"reconciliation_reason": reason},
                    **({"lease": lease} if lease is not None else {}),
                )
                return
            run = latest
            engine_session = self._engine_session_of(latest)
            resume_interrupted = True
        elif latest is not None and self._run_harness_binding(latest) is not None:
            # M2-T1c: the run is frozen to the Deep Agents harness — its
            # continuation is the backend's durable run record (idempotent
            # re-submission under the same key), never the accepted-decision
            # chain and never a fresh attempt run.
            run = latest
            engine_session = self._engine_session_of(latest)
            resume_interrupted = True
        elif latest is not None and (
            context.controller_loop
            or (context.workflow_plan is not None and context.workflow_plan.has_controller_steps)
            or approval_wake
            or (
                hasattr(self._store, "list_run_actions")
                and any(
                    (action.get("intent") or {}).get("side_effect_class") != "readonly"
                    for action in await asyncio.to_thread(self._store.list_run_actions, run_row_ref(latest))
                )
            )
        ):
            # M1-T2: the continuation position is the durable
            # accepted-decision chain keyed by the task's stable run — never
            # a Pregel engine session. Re-dispatches (crash recovery, retry,
            # approval/input wake) continue the SAME run and replay the
            # chain from storage: completed actions backfill from their
            # ledger receipts and are never re-executed, undecided ones
            # stop claim-free. The resumption gate refuses graph-era
            # attempts and drifted definitions with auditable reasons.
            if not await self._resume_run_chain(db, latest, context, approval_wake=approval_wake):
                reason = self._last_resume_refusal or "attempt cannot continue its decision chain"
                await asyncio.to_thread(
                    self._store.apply_task_state,
                    task_ref,
                    TaskLifecycleState.RECONCILIATION_REQUIRED,
                    expected_revision=record.revision + 1,
                    extra_update={"reconciliation_reason": reason},
                    **({"lease": lease} if lease is not None else {}),
                )
                return
            run = latest
            engine_session = self._engine_session_of(latest)
            resume_interrupted = True
        else:
            if lease is not None and hasattr(self._store, "engine"):
                await db.run_sync(lambda session: self._store.leases.assert_valid(session, lease))
            if not resume_interrupted:
                # A gate-approved resume continues on ``latest``; minting a
                # fresh attempt here would re-home the interrupted session
                # onto a clean run and re-execute its protected actions.
                run = await self._new_attempt(db, task, latest, context)
        r_ref = run_row_ref(run)
        engine_session = self._engine_session_of(run)
        # The live lifecycle revision: starts at the post-claim value and is
        # advanced by dispatch-internal writes (continuation triggers) so
        # the park/finish CAS never races our own committed facts.
        live_revision = {"value": record.revision + 1}
        try:
            if context.workflow_plan is not None:
                outcome = await self._execute_workflow(db, context, task_ref=task_ref, lease=lease)
            elif context.fixed_handler is not None:
                outcome = await self._execute_fixed_process(
                    db,
                    context,
                    task_ref=task_ref,
                    run=run if isinstance(run, RunModel) else None,
                    run_ref=r_ref,
                    engine_session=engine_session,
                    lease=lease,
                    latest=latest,
                    resume_interrupted=resume_interrupted,
                )
            elif context.controller_loop:
                if await self._select_harness_dispatch(
                    db, context, run=run, resume_interrupted=resume_interrupted, lease=lease
                ):
                    outcome = await self._execute_harness(
                        db,
                        context,
                        engine_session=engine_session,
                        task_ref=task_ref,
                        run_ref=r_ref,
                        lease=lease,
                        resume_interrupted=resume_interrupted,
                        run=run,
                        live_revision=live_revision,
                    )
                else:
                    outcome = await self._execute_controller(
                        db,
                        context,
                        engine_session=engine_session,
                        task_ref=task_ref,
                        run_ref=r_ref,
                        lease=lease,
                        resume_interrupted=resume_interrupted,
                        run=run,
                        live_revision=live_revision,
                    )
            else:
                outcome = await self._execute(
                    db,
                    context,
                    engine_session=engine_session,
                    task_ref=task_ref,
                    run_ref=r_ref,
                    lease=lease,
                    resume_interrupted=resume_interrupted,
                    run=run if isinstance(run, RunModel) else None,
                )
        except TaskWaitingSignalError as wait:
            await db.commit()
            await self._park(
                db, task_ref, wait, context, run_ref=r_ref, expected_revision=live_revision["value"], lease=lease
            )
            return
        except TimerWaitSignalError as signal:
            await db.commit()
            await self._park_timer(
                db, task_ref, signal, context, run_ref=r_ref, expected_revision=live_revision["value"], lease=lease
            )
            return
        except AgentChildWaitSignalError as signal:
            await db.commit()
            await self._park_agent_child(
                db, task_ref, signal, context, run_ref=r_ref, expected_revision=live_revision["value"], lease=lease
            )
            return
        except ApprovalWaitSignal as signal:
            # step5e: the durable-wait callback has no synchronous answerer.
            # The run attempt is already finalized (waiting_approval stop
            # category) by the entry service; park the task under a PENDING
            # authority binding. Any persistence failure fails the task —
            # a protected action must never run without its wait contract.
            await db.commit()
            try:
                wait_error = await self._park_approval(db, context, task_ref, signal)
                if wait_error is None:
                    raise RuntimeError("approval authority unavailable")
                wait_error.contract_ref["run_id"] = str(run.id)
                wait_error.contract_ref["engine_session_id"] = str(engine_session)
                await self._park(
                    db,
                    task_ref,
                    wait_error,
                    context,
                    run_ref=r_ref,
                    expected_revision=live_revision["value"],
                    lease=lease,
                )
            except Exception:
                logger.warning("task %s could not persist approval wait", task_ref.id, exc_info=True)
                await db.rollback()
                run = await registry.get_run(uuid.UUID(r_ref.id), context.workspace_id)
                await self._finish(
                    db,
                    task_ref,
                    r_ref,
                    context,
                    {
                        "status": "failed",
                        "content": "",
                        "error": "approval wait could not be persisted; fail closed",
                        "error_category": "approval_wait_persistence_failed",
                    },
                    run=run,
                    expected_revision=live_revision["value"],
                    lease=lease,
                )
            return
        except Exception as exc:
            from hecate_runtime.errors import ExecutionStoppedError

            if isinstance(exc, ExecutionStoppedError) and exc.reason_category == "needs_review":
                if context.workflow_parent is not None or not hasattr(self._store, "list_run_actions"):
                    raise
                actions = await asyncio.to_thread(self._store.list_run_actions, r_ref)
                if not any(action.get("pending_reconciliation") or action.get("active_claim") for action in actions):
                    raise
                exc = ExecutionStoppedError("reconciliation_required", str(exc), exc.action_ref)
            if isinstance(exc, ExecutionStoppedError) and exc.reason_category.startswith("approval_"):
                await self._finish(
                    db,
                    task_ref,
                    r_ref,
                    context,
                    {
                        "status": "failed",
                        "content": "",
                        "error": exc.reason_category,
                        "error_category": exc.reason_category,
                    },
                    run=run,
                    expected_revision=live_revision["value"],
                    lease=lease,
                )
                return
            if (
                isinstance(exc, ExecutionStoppedError)
                and exc.reason_category == "reconciliation_required"
                and context.workflow_parent is None
            ):
                # A conservative stop settles immediately: the missing or
                # unestablished receipt can never be created by a
                # re-dispatch, so the task parks in reconciliation instead
                # of burning the retry budget on a deterministic stop.
                # Workflow children keep the deterministic failed
                # convergence below (the parent's on_failure is their
                # orchestration handling).
                await db.commit()
                await asyncio.to_thread(
                    self._store.apply_task_state,
                    task_ref,
                    TaskLifecycleState.RECONCILIATION_REQUIRED,
                    expected_revision=live_revision["value"],
                    extra_update={"reconciliation_reason": str(exc)[:512]},
                    **({"lease": lease} if lease is not None else {}),
                )
                return
            if context.workflow_parent is None:
                raise
            # A workflow child converges deterministically: an execution
            # failure becomes a failed terminal (which auto-calls the
            # parent) instead of the worker's retry budget — orchestration
            # handling is the parent's declared on_failure.
            await db.commit()
            await self._finish(
                db,
                task_ref,
                r_ref,
                context,
                {"status": "failed", "content": "", "error": str(exc)},
                run=run,
                expected_revision=live_revision["value"],
                lease=lease,
            )
            return
        if hasattr(self._store, "list_run_actions"):
            actions = await asyncio.to_thread(self._store.list_run_actions, r_ref)
            if any(action.get("pending_reconciliation") or action.get("active_claim") for action in actions):
                await db.commit()
                await asyncio.to_thread(
                    self._store.apply_task_state,
                    task_ref,
                    TaskLifecycleState.RECONCILIATION_REQUIRED,
                    expected_revision=live_revision["value"],
                    extra_update={"reconciliation_reason": "action outcome is not established"},
                    **({"lease": lease} if lease is not None else {}),
                )
                return
        await self._finish(
            db,
            task_ref,
            r_ref,
            context,
            outcome,
            run=run,
            expected_revision=live_revision["value"],
            lease=lease,
        )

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

    async def _execute_workflow(
        self,
        db: AsyncSession,
        context: _DispatchContext,
        *,
        task_ref: BackendRef,
        lease: Any,
    ) -> dict[str, Any]:
        """Drive one declarative workflow step (step6e named adapter).

        Progress derives exclusively from persisted facts: the wake payload
        (``provided``) carries the last completed step index and the child's
        verified outcome, so a restarted dispatcher re-derives the next step
        and never re-submits one. Each step is a REAL child task submitted
        through ``TaskControlService.submit``; the parent parks on the
        child's ``await_task_ref`` until the verified auto-callback wakes it.
        """

        plan = context.workflow_plan
        if plan is None:  # unreachable: the caller branches on the plan
            return {"status": "failed", "content": "", "error": "workflow plan missing"}
        if plan.has_controller_steps and await asyncio.to_thread(
            self._requested_cancel, task_ref, context.workspace_id
        ):
            return {"status": "cancelled", "content": "", "error": "workflow cancel requested"}
        provided = context.provided or {}
        done_index = provided.get("step_index")
        if done_index is not None:
            if type(done_index) is not int or not 0 <= done_index < len(plan.steps):
                return {"status": "failed", "content": "", "error": "invalid workflow callback step_index"}
            child_outcome = provided.get("child_outcome") or {}
            child_state = child_outcome.get("child_state")
            if child_state != "succeeded":
                # step5e: an approval rejection converges here through the
                # verified callback too — its category is distinguishable
                # from a plain execution failure on the committed facts.
                child_category = child_outcome.get("error_category")
                suffix = f" ({child_category})" if child_category else ""
                detail = f"workflow step {done_index} failed (source=execution): child ended {child_state}{suffix}"
                if plan.on_failure == "await":
                    return {"status": "awaiting_reconciliation", "content": detail, "failure_source": "execution"}
                return {"status": "failed", "content": "", "error": detail, "failure_source": "execution"}
            # step5e: artifact/output validation gates the parent's advance.
            # The parent never advances on the child's self-reported success
            # alone — the declared contract must hold on the delivered facts.
            validation_error = self._validate_step_artifacts(
                db, task_ref, plan.steps[int(done_index)], provided.get("child_outcome") or {}
            )
            if validation_error is not None:
                detail = f"workflow step {done_index} failed (source=validation): {validation_error}"
                if plan.on_failure == "await":
                    return {"status": "awaiting_reconciliation", "content": detail, "failure_source": "validation"}
                return {"status": "failed", "content": "", "error": detail, "failure_source": "validation"}
        next_index = 0 if done_index is None else int(done_index) + 1
        if next_index >= len(plan.steps):
            return {"status": "succeeded", "content": f"workflow completed {len(plan.steps)} step(s)"}
        if plan.deadline is not None:
            deadline = WorkflowChildTaskAdapter._parse_deadline(plan.deadline)
            now = datetime.now(UTC)
            if deadline is None or now >= deadline:
                # The declared workflow deadline gates every advance: a
                # deadline reached after a step converged never dispatches
                # the next one.
                detail = f"workflow deadline reached before step {next_index}"
                if plan.on_failure == "await":
                    return {"status": "awaiting_reconciliation", "content": detail, "failure_source": "deadline"}
                return {"status": "failed", "content": "", "error": detail, "failure_source": "deadline"}
        service = self._task_control(db)
        step = plan.steps[next_index]
        step_budget = step.get("budget_units")
        lookup = getattr(self._store, "submission_for_key", None) if step.get("mode") == "controller" else None
        submission_key = WorkflowChildTaskAdapter.submission_key(task_ref, next_index)
        existing = await asyncio.to_thread(lookup, submission_key) if lookup else None
        if existing is None and isinstance(step_budget, int) and not isinstance(step_budget, bool) and step_budget > 0:
            # The step's workspace hold is taken BEFORE the child exists, so
            # a refusal leaves neither. The reserve is idempotent per step
            # identity: a dispatcher crash between reserve and submit
            # replays the same hold instead of minting a second one. The
            # dispatch lease pre-flights the creation fence: an executor
            # that lost the parent's lease, or a step the reclaim sweep
            # already closed, never re-occupies quota.
            from hecate_governance.usage import ReservationStatus

            try:
                reserved = await service.reserve_workflow_step_budget(
                    workspace_id=context.workspace_id,
                    parent_task_id=uuid.UUID(task_ref.id),
                    step_index=next_index,
                    units=step_budget,
                    dispatch_lease=lease,
                )
            except ValueError as exc:
                detail = f"workflow step {next_index} refused: {exc}"
                if plan.on_failure == "await":
                    return {"status": "awaiting_reconciliation", "content": detail, "failure_source": "closed"}
                return {"status": "failed", "content": "", "error": detail, "failure_source": "closed"}
            if reserved.status is not ReservationStatus.RESERVED:
                detail = (
                    f"workflow step {next_index} refused: the workspace budget has no headroom for its declared slice"
                )
                if plan.on_failure == "await":
                    return {"status": "awaiting_reconciliation", "content": detail, "failure_source": "budget"}
                return {"status": "failed", "content": "", "error": detail, "failure_source": "budget"}
        try:
            child_ref = await WorkflowChildTaskAdapter.submit_step(
                service,
                context.workspace_id,
                context.agent_id,
                task_ref,
                step,
                next_index,
                initiator_user_id=str(context.user_id) if context.user_id else None,
                workflow_deadline=plan.deadline,
                dispatch_lease=lease,
            )
        except Exception:
            if isinstance(step_budget, int) and not isinstance(step_budget, bool) and step_budget > 0:
                try:
                    # Serialize with the next owner's reservation and check
                    # ownership before releasing a possibly reused hold.
                    await service.release_workflow_step_budget(
                        workspace_id=context.workspace_id,
                        parent_task_id=uuid.UUID(task_ref.id),
                        step_index=next_index,
                        dispatch_lease=lease,
                    )
                except Exception:  # noqa: BLE001 - retain the original submission error
                    logger.warning("workflow step %s hold cleanup failed", next_index, exc_info=True)
            raise
        raise TaskWaitingSignalError(
            ControlCommandKind.PROVIDE_INPUT,
            {"await_task_ref": child_ref.to_dict(), "step_index": next_index},
        )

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

    async def _issue_child_callback(
        self, db: AsyncSession, context: _DispatchContext, outcome: dict[str, Any], *, retry_errors: bool = False
    ) -> None:
        """Auto-callback: a workflow child's terminal fact wakes its parent.

        The child's input payload carries the parent reference (stamped at
        submit); the callback is issued through the REAL verified path
        (``submit_workflow_callback``) with the parent's live wait token —
        the platform trusts its own records, so no external caller is
        involved. The immediate path logs failures after the terminal commit;
        the outbox path propagates them to its durable retry cursor. Neither
        path undoes the child's committed terminal fact.
        """

        parent = context.workflow_parent or {}
        raw_ref = parent.get("task_ref") or {}
        declared = outcome.get("status")
        if not isinstance(raw_ref, dict) or declared not in ("succeeded", "failed", "cancelled"):
            return
        try:
            parent_ref = BackendRef(RefKind.TASK, str(raw_ref.get("issuer_domain")), str(raw_ref.get("id")))
            service = self._task_control(db)
            state = await asyncio.to_thread(self._store.get_task_state, parent_ref)
            wait = (state.extra or {}).get("wait") or {} if state else {}
            token = str(wait.get("wait_token") or "")
            if (
                not token
                or state.lifecycle_state is not TaskLifecycleState.WAITING_INPUT
                or wait.get("consumed")
                or (wait.get("contract_ref") or {}).get("await_task_ref")
                != BackendRef(RefKind.TASK, PLATFORM_ISSUER, str(context.task_id)).to_dict()
            ):
                if context.workflow_controller_step:
                    # Settlement is independent of whether the parent can wake.
                    await service.settle_workflow_step_budget(
                        workspace_id=context.workspace_id, child_task_id=context.task_id
                    )
                return
            receipt = await service.submit_workflow_callback(
                workspace_id=context.workspace_id,
                task_id=uuid.UUID(parent_ref.id),
                command_id=f"wf-callback-{context.task_id}-{token}",
                wait_token=token,
                child_task_id=context.task_id,
                declared_state=str(declared),
                payload={"step_index": parent.get("step_index")},
            )
            if retry_errors and receipt.record.state.value != "applied":
                current = await asyncio.to_thread(self._store.get_task_state, parent_ref)
                current_wait = (current.extra or {}).get("wait") or {} if current else {}
                if (
                    current is not None
                    and current.lifecycle_state is TaskLifecycleState.WAITING_INPUT
                    and current_wait.get("wait_token") == token
                    and not current_wait.get("consumed")
                ):
                    raise RuntimeError(f"workflow callback was not applied: {receipt.detail}")
        except Exception:  # noqa: BLE001 — the outbox retries without undoing the terminal
            if retry_errors:
                raise
            logger.warning("task %s workflow auto-callback deferred to outbox", context.task_id, exc_info=True)

    async def _issue_agent_child_callback(
        self, db: AsyncSession, context: _DispatchContext, outcome: dict[str, Any], *, retry_errors: bool = False
    ) -> None:
        """Auto-callback: an Agent child's terminal fact wakes its parent.

        The child's input payload carries the parent stamp (written at
        acceptance); the callback is issued through the REAL verified path
        (``submit_agent_child_callback``) with the parent's live wait
        token — the platform trusts its own records, so no external caller
        is involved and a forged caller cannot manufacture a child
        result. The immediate path logs failures after the terminal
        commit; the outbox path propagates them to its durable retry
        cursor. Neither path undoes the child's committed terminal fact.
        """

        parent = context.agent_child_parent or {}
        raw_ref = parent.get("task_ref") or {}
        declared = outcome.get("status")
        if not isinstance(raw_ref, dict) or declared not in ("succeeded", "failed", "cancelled"):
            return
        try:
            service = self._task_control(db)
            await service.settle_agent_child_budget(workspace_id=context.workspace_id, child_task_id=context.task_id)
            parent_ref = BackendRef(RefKind.TASK, str(raw_ref.get("issuer_domain")), str(raw_ref.get("id")))
            state = await asyncio.to_thread(self._store.get_task_state, parent_ref)
            wait = (state.extra or {}).get("wait") or {} if state else {}
            token = str(wait.get("wait_token") or "")
            contract = wait.get("contract_ref") or {}
            if (
                not token
                or state is None
                or state.lifecycle_state is not TaskLifecycleState.WAITING_INPUT
                or wait.get("consumed")
                or wait.get("wake_kind") != "agent_child"
                or (contract.get("child_task_ref") or {}).get("id") != str(context.task_id)
                or contract.get("call_id") != parent.get("call_id")
            ):
                return
            service = self._task_control(db)
            receipt = await service.submit_agent_child_callback(
                workspace_id=context.workspace_id,
                task_id=uuid.UUID(parent_ref.id),
                command_id=f"agent-child-callback-{parent.get('call_id')}-{token}",
                wait_token=token,
                child_task_id=context.task_id,
                declared_state=str(declared),
            )
            if retry_errors and receipt.record.state.value != "applied":
                current = await asyncio.to_thread(self._store.get_task_state, parent_ref)
                current_wait = (current.extra or {}).get("wait") or {} if current else {}
                if (
                    current is not None
                    and current.lifecycle_state is TaskLifecycleState.WAITING_INPUT
                    and current_wait.get("wait_token") == token
                    and not current_wait.get("consumed")
                ):
                    raise RuntimeError(f"agent child callback was not applied: {receipt.detail}")
        except Exception:  # noqa: BLE001 — the outbox retries without undoing the terminal
            if retry_errors:
                raise
            logger.warning("task %s agent child auto-callback deferred to outbox", context.task_id, exc_info=True)

    async def _execute_fixed_process(
        self,
        db: AsyncSession,
        context: _DispatchContext,
        *,
        task_ref: BackendRef,
        run_ref: BackendRef,
        engine_session: uuid.UUID,
        lease: Any = None,
        run: RunModel | None = None,
        latest: RunModel | None = None,
        resume_interrupted: bool = False,
    ) -> dict[str, Any]:
        """Run one pinned versioned-handler fixed process (M1-T2 review P1).

        The handler binding is frozen into the run's persisted snapshot
        BEFORE the first dispatch, and every dispatch re-resolves by the
        RECORDED name/version/digest: publishing a new handler version
        never re-binds a committed run, and a conflicting or unresolvable
        binding fails closed with an auditable reason. External writes flow
        through the same governed tool pipeline as agent runs (policies,
        approvals and the fenced Action Ledger) under execution identities
        derived from the attempt and the handler's stable business call
        ids, so a replayed dispatch resolves prior receipts instead of
        writing twice.
        """

        from hecate_llm.service import llm_service
        from hecate_runtime.accepted_decision import DecisionOwnership, RunRef
        from hecate_runtime.tool_call_executor import ToolCallExecutor

        from hecate.core.composition.entry_assembly import build_tool_registry, get_shared_event_store
        from hecate.core.composition.guardrail_platform import assemble_guardrails
        from hecate.core.composition.runtime_port_adapter import create_runtime_port
        from hecate.execution.controller_entry import InProcessActionLedger
        from hecate.execution.fixed_process import (
            FixedProcessContext,
            FixedProcessError,
            HandlerRedefinitionError,
            default_fixed_process_registry,
            execute_fixed_process,
            pinned_binding_facts,
        )

        declaration = context.fixed_handler or {}
        binding_facts = pinned_binding_facts(
            str(declaration.get("handler")),
            int(declaration.get("handler_version")),
            str(declaration.get("handler_digest") or ""),
        )
        run_row = (
            run if run is not None else await TaskRunRegistry(db).get_run(uuid.UUID(run_ref.id), context.workspace_id)
        )
        if run_row is None:
            raise ValueError(f"task {task_ref.id} fixed-process run record no longer resolves")
        snapshot = run_row.execution_snapshot or {}
        recorded = snapshot.get("handler_binding")
        if recorded is None and latest is not None and latest.id != run_row.id:
            # A fresh attempt inherits the pin committed on the task's prior
            # attempt: the RECORDED facts stay authoritative across attempts.
            recorded = (latest.execution_snapshot or {}).get("handler_binding")
        if recorded is not None and dict(recorded) != binding_facts:
            # The recorded pin wins: a mutated task input can never re-bind a
            # run that already committed under different binding facts.
            return {
                "status": "failed",
                "content": "",
                "error": (
                    "recorded handler binding conflicts with the task declaration (reason: graph_workflow_retired)"
                ),
                "error_category": "handler_binding_conflict",
            }
        if snapshot.get("handler_binding") is None:
            # First dispatch freezes the binding BEFORE the handler runs —
            # the same commit-now rule as ``definition_digest``: a crash
            # mid-run must leave the pin recorded, or recovery could
            # re-resolve against a different registry state.
            run_row.execution_snapshot = {**snapshot, "handler_binding": binding_facts}
            await db.commit()
        pinned = dict(recorded) if recorded is not None else binding_facts

        agent = await db.get(AgentModel, context.agent_id)
        if agent is None:
            raise ValueError(f"agent {context.agent_id} no longer resolves for task {task_ref.id}")
        config = snapshot.get("config_snapshot") or {}
        if config.get("field_provenance") is not None:
            return {
                "status": "failed",
                "content": "",
                "error": "field provenance profiles are enforced only for controller_loop tasks",
                "error_category": "field_provenance_unsupported",
            }
        if config.get("rest_write") is not None:
            return {
                "status": "failed",
                "content": "",
                "error": "rest write profiles are enforced only for controller_loop tasks",
                "error_category": "rest_write_unsupported",
            }
        event_store = get_shared_event_store()
        tool_registry = build_tool_registry(db, workspace_id=context.workspace_id)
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
        await self._wire_approval_backend(db, context, bundle, resume_interrupted=resume_interrupted)
        allowed_scopes = self._allowed_source_scopes(context)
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
                # M1-T5a S07: live retrieval grant for evidence reads.
                "resolve_source_scopes": allowed_scopes,
            },
        )
        # Fixed processes are durable callers of the tool seam: lease-backed
        # ownership with the fenced SQL ledger where the platform store is
        # durable, in-process fencing otherwise (the entry default).
        action_hook: Any = InProcessActionLedger()
        if lease is not None and hasattr(self._store, "claim_ex"):
            from hecate_durable.runtime_hook import SqlActionLedgerHook

            action_hook = SqlActionLedgerHook(
                self._store,
                task_ref=task_ref,
                run_ref=run_ref,
                holder=lease.holder,
                lease=lease,
            )
        if lease is not None:
            ownership = DecisionOwnership(
                lease_key=lease.lease_key, fence_token=lease.fencing_token, holder=lease.holder
            )
        else:
            ownership = DecisionOwnership(
                lease_key=f"fixed:{task_ref.id}", fence_token=1, holder=f"fixed:{task_ref.id}"
            )
        executor = ToolCallExecutor(
            port=port,
            access_policy=await self._authorized_access_policy(db, context, snapshot, bundle.access_policy),
            approval_callback=bundle.approval_callback,
            event_store=event_store,
            tool_rules=bundle.rules,
            middleware_chains=bundle.middleware_chains,
            denial_tracker=bundle.denial_tracker,
            action_hook=action_hook,
        )
        call_run_ref = RunRef(issuer_domain=run_ref.issuer_domain, run_id=run_ref.id)
        # The governed-write recovery identity derives from the ATTEMPT and
        # the handler's stable business call id: a replayed dispatch of the
        # same attempt resolves prior receipts (exactly-once external
        # writes), while a fresh attempt executes under fresh identities.
        write_session = str(engine_session)
        # M1-T5a S07: evidence captured on this attempt persists with the
        # frozen source scopes (production cited-evidence write path).
        evidence_tracker = self._evidence_tracker(context, snapshot, write_session)

        async def execute_tool(name: str, arguments: dict[str, Any], call_id: str) -> Any:
            if not isinstance(call_id, str) or not call_id.strip():
                raise FixedProcessError("fixed-process tool calls need a stable business call id")
            tool_call = {"id": call_id, "function": {"name": name, "arguments": dict(arguments)}}
            outcome = await executor.execute_accepted_call(
                tool_call,
                {},
                {
                    "session_id": write_session,
                    "workspace_id": str(context.workspace_id),
                    "agent_id": str(context.agent_id),
                    # M1-T5a S07: live retrieval grant for memory tools.
                    "resolve_source_scopes": allowed_scopes,
                    # M1-T5a S07: persisting evidence capture.
                    "evidence_tracker": evidence_tracker,
                },
                run_ref=call_run_ref,
                ownership=ownership,
            )
            return outcome.result

        async def should_cancel() -> bool:
            return bool(await asyncio.to_thread(self._requested_cancel, task_ref, context.workspace_id))

        handler_context = FixedProcessContext(
            inputs=dict(declaration.get("inputs") or {}),
            task_ref=task_ref,
            run_ref=call_run_ref,
            workspace_id=context.workspace_id,
            execute_tool=execute_tool,
            should_cancel=should_cancel,
        )
        try:
            return await execute_fixed_process(
                default_fixed_process_registry,
                pinned,
                dict(declaration.get("inputs") or {}),
                handler_context,
            )
        except (HandlerRedefinitionError, FixedProcessError) as exc:
            # The recorded binding no longer resolves (redefined, withdrawn
            # or incomplete): fail closed instead of reinterpreting.
            return {
                "status": "failed",
                "content": "",
                "error": str(exc),
                "error_category": "handler_binding_unresolved",
            }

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
        """A live resolver of the verified calling principal's retrieval scopes (M1-T5a S07).

        The returned zero-argument callable re-derives the grant from the
        server-side policy on EVERY invocation, on its own session: two
        calling principals on the same agent resolve their own scopes, and
        a mid-run revocation reaches the next retrieval without a
        re-dispatch. Returns ``None`` when the resolver itself fails —
        retrieval then shows only unclassified material (fail-closed).
        """
        from hecate.execution.task_authorization import PrincipalTaskAuthorizationPolicy

        policy = self._task_authorization_policy or PrincipalTaskAuthorizationPolicy()
        workspace_id = context.workspace_id
        agent_id = context.agent_id
        user_id = context.user_id

        async def resolve() -> list[str] | None:
            try:
                factory = self._session_factory
                if factory is not None:
                    session_cm = factory()
                else:
                    from hecate.core.database import async_session_factory

                    session_cm = async_session_factory()
                async with session_cm as session:
                    grant = await policy.derive(session, workspace_id=workspace_id, agent_id=agent_id, user_id=user_id)
            except Exception:  # noqa: BLE001 — a visibility stamp must never fail the read
                logger.warning("Source-scope resolution failed for task dispatch", exc_info=True)
                return None
            return None if grant is None else list(grant.snapshot.source_scopes)

        return resolve

    def _allowed_source_scopes(self, context: _DispatchContext) -> Any:
        """Alias kept for readability: the live per-principal scope resolver (M1-T5a S07)."""
        return self._source_scope_resolver(context)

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

    async def _reconcile_harness_entry_task(self, task_ref: BackendRef, record: TaskStateRecord, lease: Any) -> None:
        """Mirror a completed interactive harness run onto its durable task.

        The generic worker claimed an entry-owned task after the entry's
        lease died. The harness run record is the durable authority: a
        terminal record finalizes the task with its result; a paused
        record parks the approval wait (zero dispatch — the gateway never
        dispatched an unanswered action); a still-running record means the
        entry process died WITHOUT a terminal fact, so the task converges
        to reconciliation instead of being re-executed.
        """
        from hecate_durable.storage.harness_checkpoints import attach_harness_run_record_store

        payload = await asyncio.to_thread(self._store.get_task_input, task_ref) or {}
        workspace_id = payload.get("workspace_id")
        records = attach_harness_run_record_store(self._store)
        durable = await asyncio.to_thread(
            records.load_by_idempotency_key_sync,
            payload.get("harness_idempotency_key") or "",
            str(workspace_id) if workspace_id is not None else None,
        )
        durable = durable or {}
        state = durable.get("state")
        detail = durable.get("detail") or {}
        if state == "succeeded":
            outcome = {
                "status": "succeeded",
                "content": detail.get("final_text") or "",
                "error_category": None,
            }
            target = TaskLifecycleState.SUCCEEDED
        elif state == "failed":
            outcome = {
                "status": "failed",
                "content": detail.get("content") or "",
                "error": detail.get("reason") or "interactive harness failed",
                "error_category": "harness_execution_failed",
            }
            target = TaskLifecycleState.FAILED
        elif state == "cancelled":
            outcome = {"status": "cancelled", "content": ""}
            target = TaskLifecycleState.CANCELLED
        elif state == "paused":
            wait = durable.get("wait") or {}
            outcome = {
                "status": "waiting_approval",
                "content": "",
                "error_category": "waiting_approval",
            }
            target = TaskLifecycleState.WAITING_APPROVAL
            await asyncio.to_thread(
                self._store.apply_task_state,
                task_ref,
                target,
                expected_revision=record.revision + 1,
                extra_update={
                    "wait": {
                        "wake_kind": "resume",
                        "contract_ref": dict(wait.get("contract_ref") or {}),
                        "wait_token": wait.get("wait_token") or uuid.uuid4().hex,
                        "wait_expires_at": wait.get("wait_expires_at"),
                        "consumed": False,
                    },
                    "result": outcome,
                },
                **({"lease": lease} if lease is not None else {}),
            )
            return
        else:
            # running/resuming/unknown: the entry died without a terminal
            # fact — reconciliation, never a blind re-execution.
            outcome = {
                "status": "failed",
                "content": "",
                "error": "interactive harness run has no terminal record; human review required",
                "error_category": "harness_entry_unresolved",
            }
            target = TaskLifecycleState.RECONCILIATION_REQUIRED
        await asyncio.to_thread(
            self._store.apply_task_state,
            task_ref,
            target,
            expected_revision=record.revision + 1,
            extra_update={"result": outcome},
            **({"lease": lease} if lease is not None else {}),
        )

    async def _resume_harness_entry(
        self,
        db: AsyncSession,
        task_ref: BackendRef,
        record: TaskStateRecord,
        payload: dict[str, Any],
        contract: dict[str, Any] | None,
        lease: Any,
    ) -> None:
        """Drive a platform-woken or taken-over interactive run to its end.

        Two entries into this path: (a) the entry task's approval wait was
        consumed by a platform decision (``contract`` carries the answered
        ``approval_ref`` — the bridge records the judgment so the pending
        action dispatches exactly once; a rejected or revoked action
        dispatches zero times), or (b) the entry died MID-RUN (contract
        ``None`` — C09): the surviving SDK checkpoint continues the
        original run, the ledger arbitrates the interrupted turn, and an
        unverifiable run converges to reconciliation instead of
        re-executing. In both shapes the frozen interactive binding
        rebuilds the SAME durable assembly under the live claim lease and
        re-submits the entry's stable idempotency key so the backend's
        durable record arbitrates the claim; a drift against the frozen
        binding, or a missing binding, converges to reconciliation.
        """
        from hecate_deepagents import ExecutionLimits
        from hecate_llm.service import llm_service
        from hecate_runtime.accepted_decision import RunRef
        from hecate_runtime.tool_access import ToolAccessPolicy

        from hecate.contracts.execution.request import ExecutionRequest, TraceCorrelation
        from hecate.core.composition.entry_assembly import build_tool_registry, get_shared_event_store
        from hecate.core.composition.guardrail_platform import assemble_guardrails
        from hecate.core.composition.harness import assemble_platform_harness
        from hecate.core.composition.runtime_port_adapter import create_runtime_port
        from hecate.execution.harness_migration import HarnessRunController, load_harness_binding

        context = self._context_of(task_ref, payload)
        registry = TaskRunRegistry(db)
        runs = await registry.list_runs_for_task(context.task_id, context.workspace_id)
        latest = runs[-1] if runs else None
        reconciliation = {
            "status": "awaiting_reconciliation",
            "content": "",
            "error": "interactive harness resume could not verify its frozen facts",
            "error_category": "harness_entry_unresolved",
        }
        if latest is None:
            await self._finish_reconciliation(task_ref, record, lease, reconciliation)
            return
        frozen = await load_harness_binding(db, str(latest.id), context.workspace_id)
        if not isinstance(frozen, dict) or frozen.get("harness_type") != "deepagents":
            await self._finish_reconciliation(task_ref, record, lease, reconciliation)
            return
        provided = context.provided if isinstance(context.provided, dict) else {}
        controller_run = RunRef(issuer_domain=task_ref.issuer_domain, run_id=str(latest.id))
        if contract is not None:
            try:
                await self._bridge_harness_approval(
                    db, context, task_ref, controller_run, str(provided.get("approval_ref") or ""), lease
                )
            except Exception:
                logger.warning("task %s entry approval bridge refused", task_ref.id, exc_info=True)
                await self._finish_reconciliation(task_ref, record, lease, reconciliation)
                return

        event_store = get_shared_event_store()
        effective_tools = await self._entry_tool_surface(db, context, frozen)
        if effective_tools is None:
            await self._finish_reconciliation(task_ref, record, lease, reconciliation)
            return
        session_id = (
            uuid.UUID(str(latest.backend_ref.get("id"))) if isinstance(latest.backend_ref, dict) else context.task_id
        )
        bundle = await assemble_guardrails(
            db,
            workspace_id=context.workspace_id,
            agent_id=context.agent_id,
            guardrail_config=None,
            event_store=event_store,
            session_id=session_id,
            user_id=context.user_id,
            dlp_scanner=None,
        )
        record_waits: list[dict[str, Any]] = []
        policy, approval_gate = self._harness_gateway_policy_and_gate(
            bundle,
            record_waits,
            access_policy=ToolAccessPolicy(),
            evaluation_context={
                "session_id": str(session_id),
                "workspace_id": str(context.workspace_id),
                "agent_id": str(context.agent_id),
                "on_behalf_of_user": str(context.user_id) if context.user_id else None,
            },
            tool_meta=await self._harness_tool_meta(db, context, {"tools": list(frozen.get("tool_names") or [])}),
        )
        port = create_runtime_port(
            db,
            llm_service,
            tool_registry=build_tool_registry(db, workspace_id=context.workspace_id),
            workspace_id=context.workspace_id,
            agent_id=context.agent_id,
            identity={
                "actor": str(context.user_id) if context.user_id else f"agent:{context.agent_id}",
                "agent_principal": str(context.agent_id),
                "task_scope": str(context.task_id),
            },
        )
        assembled = assemble_platform_harness(
            port=port,
            model_config={"model": frozen.get("model") or ""},
            effective_tools=effective_tools,
            system_prompt=frozen.get("system_prompt") or "",
            agent_version=frozen.get("agent_version") or "unversioned",
            limits=ExecutionLimits(max_model_calls=int((frozen.get("limits") or {}).get("max_model_calls") or 10)),
            store=self._store,
            workspace_id=str(context.workspace_id),
            task_ref=task_ref,
            controller_run=controller_run,
            lease=lease,
            policy=policy,
            approval_gate=approval_gate,
            record_wait=lambda wait: record_waits.append(dict(wait)),
            thread_files=bool(frozen.get("thread_files")),
            offload_enabled=bool(frozen.get("offload_sink")),
        )
        drift = assembled["binding"].drift(frozen)
        if drift:
            logger.warning("task %s entry resume binding drifted: %s", task_ref.id, sorted(drift))
            await self._finish_reconciliation(task_ref, record, lease, reconciliation)
            return
        idempotency_key = f"harness-entry:{context.workspace_id}:{latest.id}"
        if contract is None:
            # A lost interactive owner must never restart the original model input.
            assembled["config"]["require_resume_checkpoint"] = True
        request = ExecutionRequest(
            contract_version="0.1",
            task_ref=BackendRef(RefKind.TASK, task_ref.issuer_domain, task_ref.id),
            run_ref=BackendRef(RefKind.RUN, task_ref.issuer_domain, str(latest.id)),
            # The resume digest covers the request identity: the deployment
            # and authorization refs mirror the interactive entry's own
            # assembly (the entry-scoped issuer over the workspace id), so
            # the resumed content digests identically to the paused run.
            deployment_ref=BackendRef(RefKind.DEPLOYMENT, "hecate-entry", str(context.workspace_id)),
            authorization_ref=BackendRef(RefKind.AUTHORIZATION, "hecate-entry", str(context.task_id)),
            input={"messages": context.messages or []},
            idempotency_key=idempotency_key,
            trace_correlation=TraceCorrelation(trace_id=str(context.task_id)),
            backend_config_ns={"deepagents": assembled["config"]},
        )

        async def should_cancel() -> bool:
            return await asyncio.to_thread(self._controller_should_cancel, task_ref, context)

        controller = HarnessRunController(
            backend=assembled["backend"],
            request=request,
            config=assembled["config"],
            idempotency_key=idempotency_key,
            should_cancel=should_cancel,
        )
        try:
            outcome = await controller.run()
        except ApprovalWaitSignal as signal:
            # The resumed pass hit a NEW protected action: park it under the
            # platform contract exactly like a first dispatch.
            await db.commit()
            wait_error = await self._park_approval(db, context, task_ref, signal)
            if wait_error is None:
                await self._finish_reconciliation(
                    task_ref,
                    record,
                    lease,
                    {
                        "status": "failed",
                        "content": "",
                        "error": "approval authority unavailable; protected action cannot wait unbound",
                        "error_category": "approval_wait_persistence_failed",
                    },
                )
                return
            wait_error.contract_ref["run_id"] = str(latest.id)
            current = await asyncio.to_thread(self._store.get_task_state, task_ref)
            await self._park(
                db,
                task_ref,
                wait_error,
                context,
                run_ref=BackendRef(RefKind.RUN, task_ref.issuer_domain, str(latest.id)),
                expected_revision=current.revision if current is not None else record.revision + 1,
                lease=lease,
            )
            return
        await self._finish_entry_outcome(db, task_ref, record, lease, latest, context, outcome)

    async def _entry_tool_surface(
        self, db: AsyncSession, context: _DispatchContext, frozen: Any
    ) -> list[dict[str, Any]] | None:
        """Reload the frozen interactive tool surface by name; drift is None.

        The definitions come from the entry assembly's standard loader (the
        same source the conversation's first dispatch used); the rebuilt
        name set must equal the frozen binding's, otherwise the surface
        changed under a paused conversation and the resume refuses.
        """
        from hecate.core.composition.entry_assembly import load_agent_tools

        names = [str(name) for name in (frozen.get("tool_names") or [])]
        if not names:
            return []
        try:
            tools = await load_agent_tools(db, names, workspace_id=context.workspace_id)
        except Exception:
            logger.warning("task %s entry tool reload failed", context.task_id, exc_info=True)
            return None
        rebuilt = sorted(
            tool["function"]["name"]
            for tool in tools
            if isinstance(tool, dict) and isinstance(tool.get("function"), dict)
        )
        if rebuilt != sorted(names):
            logger.warning(
                "task %s entry tool surface drifted: frozen=%s rebuilt=%s",
                context.task_id,
                sorted(names),
                rebuilt,
            )
            return None
        return list(tools)

    async def _finish_reconciliation(
        self,
        task_ref: BackendRef,
        record: TaskStateRecord,
        lease: Any,
        outcome: dict[str, Any],
    ) -> None:
        """Converge a refused resume to reconciliation (zero dispatch)."""
        current = await asyncio.to_thread(self._store.get_task_state, task_ref)
        expected_revision = (current.revision if current else record.revision) or 0
        await asyncio.to_thread(
            self._store.apply_task_state,
            task_ref,
            TaskLifecycleState.RECONCILIATION_REQUIRED,
            expected_revision=expected_revision,
            extra_update={"result": outcome},
            **({"lease": lease} if lease is not None else {}),
        )

    async def _finish_entry_outcome(
        self,
        db: AsyncSession,
        task_ref: BackendRef,
        record: TaskStateRecord,
        lease: Any,
        latest: RunModel,
        context: _DispatchContext,
        outcome: dict[str, Any],
    ) -> None:
        """Settle the woken entry task from the resumed run's outcome."""
        status = str(outcome.get("status") or "")
        if status == "succeeded":
            target = TaskLifecycleState.SUCCEEDED
            result: dict[str, Any] = {"status": "succeeded", "content": outcome.get("content") or ""}
            usage = outcome.get("usage")
            if isinstance(usage, dict) and usage:
                result["usage"] = usage
        elif status == "cancelled":
            target = TaskLifecycleState.CANCELLED
            result = {"status": "cancelled", "content": ""}
        elif status == "failed":
            target = TaskLifecycleState.FAILED
            result = {
                "status": "failed",
                "content": outcome.get("content") or "",
                "error": outcome.get("error") or "interactive harness resume failed",
                "error_category": outcome.get("error_category") or "harness_execution_failed",
            }
        else:
            result = {
                "status": "awaiting_reconciliation",
                "content": "",
                "error": outcome.get("error") or "interactive harness resume did not settle",
                "error_category": outcome.get("error_category") or "harness_entry_unresolved",
            }
            await self._finish_reconciliation(task_ref, record, lease, result)
            await TaskRunRegistry(db).update_projection(
                latest.id,
                context.workspace_id,
                projection={
                    **(latest.projection or {}),
                    "state": TaskLifecycleState.RECONCILIATION_REQUIRED.value,
                    "error_category": result["error_category"],
                },
            )
            await db.commit()
            return
        # The resumed run's own durable writes (decision commits, pending
        # reference syncs, event tail saves) advanced the task row while it
        # executed; the finish CAS must compare against the CURRENT
        # revision (the store's expected == current semantic), never the
        # dispatch-start one.
        current = await asyncio.to_thread(self._store.get_task_state, task_ref)
        expected_revision = (current.revision if current else record.revision) or 0
        await TaskRunRegistry(db).finalize_run(
            uuid.UUID(str(latest.id)),
            context.workspace_id,
            state=target.value,
            error_category=result.get("error_category"),
        )
        await db.commit()
        await asyncio.to_thread(
            self._store.apply_task_state,
            task_ref,
            target,
            expected_revision=expected_revision,
            extra_update={"result": result},
            **({"lease": lease} if lease is not None else {}),
        )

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
            fixed_handler=fixed_handler,
            workflow_plan=WorkflowChildTaskAdapter.plan(payload),
            workflow_parent=(payload["workflow_parent"] if isinstance(payload.get("workflow_parent"), dict) else None),
            workflow_step=payload.get("workflow_step"),
            workflow_controller_step=payload.get("workflow_controller_step") is True,
            agent_child_parent=agent_child_stamp(payload.get("agent_child_parent")),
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

    @staticmethod
    def _run_is_terminal(run: RunModel) -> bool:
        return (run.projection or {}).get("state") in _RUN_PROJECTION_TERMINAL

    @staticmethod
    def _engine_session_of(run: RunModel) -> uuid.UUID:
        backend = run.backend_ref if isinstance(run.backend_ref, dict) else {}
        return uuid.UUID(str(backend.get("id")))

    _last_resume_refusal: str | None = None

    async def _resume_run_chain(
        self, db: AsyncSession, latest: RunModel, context: _DispatchContext, *, approval_wake: bool = False
    ) -> bool:
        """Resumption gate for chain-replay continuation (M1-T2).

        The continuation position is the run's accepted-decision chain:
        completed actions backfill from their ledger receipts, undecided
        ones stop claim-free. The gate keeps the mechanism-agnostic
        admissions — frozen-definition drift and terminal projections —
        and refuses graph-era attempts (runs without the chain-era marker
        and without any committed decisions, whose only executable history
        lives on the retired Pregel stack) with an auditable stable reason.
        Their history stays readable and cancelable; they never re-execute.

        ``approval_wake`` lifts ONLY the terminal-projection refusal: a
        parked approval attempt finalizes its run with the waiting_approval
        stop category, and an authorized resume continues that same
        attempt and chain (the ledger's receipts demand it). Every other
        gate still applies.
        """

        self._last_resume_refusal = None
        snapshot = latest.execution_snapshot or {}
        chain_alive = await self._chain_has_decisions(latest)
        if not chain_alive:
            if snapshot.get("execution_mechanism") != EXECUTION_MECHANISM:
                self._last_resume_refusal = (
                    "re-dispatch blocked: attempt executed only on the retired graph stack (graph_run_retired)"
                )
                return False
            if hasattr(self._store, "list_run_actions") and any(
                (action.get("intent") or {}).get("side_effect_class") != "readonly"
                for action in await asyncio.to_thread(self._store.list_run_actions, run_row_ref(latest))
            ):
                # Protected-action intents that no committed decision
                # references cannot be arbitrated (nothing backfills or
                # stops them): keep the conservative reconciliation instead
                # of risking a second external write.
                self._last_resume_refusal = (
                    "re-dispatch blocked: protected actions have no committed decision chain (reconciliation_required)"
                )
                return False
        recorded = snapshot.get("definition_digest")
        if recorded:
            # Entry-path attempts pin their resolved definition; drift stops
            # the continuation instead of silently running a different one.
            from hecate.core.composition.entry_assembly import load_agent_tools

            config = snapshot.get("config_snapshot") or {}
            tool_refs = config.get("tools") or []
            effective_tools: list[dict[str, Any]] = []
            if tool_refs:
                try:
                    effective_tools = await load_agent_tools(db, tool_refs, workspace_id=context.workspace_id)
                except Exception as exc:  # noqa: BLE001 — drift/failure both refuse
                    self._last_resume_refusal = f"resume refused: tool resolution failed: {exc}"
                    return False
            model_name = config.get("model_config", {}).get("model", "gpt-4o")
            digest = _definition_digest(snapshot, effective_tools, model_name)
            if digest != recorded:
                self._last_resume_refusal = "resume refused: execution definition digest drifted"
                return False
        if (latest.projection or {}).get("state") in _RUN_PROJECTION_TERMINAL and not (
            approval_wake and (latest.projection or {}).get("error_category") == "waiting_approval"
        ):
            self._last_resume_refusal = "resume refused: run already reached a terminal projection"
            return False
        return True

    async def _resume_fixed_process(
        self, db: AsyncSession, latest: RunModel, context: _DispatchContext, *, approval_wake: bool = False
    ) -> bool:
        """Resumption gate for fixed-process continuation (M1-T2 review P1).

        A fixed process commits no accepted-decision chain; its continuation
        contract is the attempt's PINNED handler binding (frozen into the
        run snapshot before the first dispatch) plus its Action Ledger
        receipts. The gate re-resolves the recorded binding against the
        registry exactly the way the dispatch does: a declaration that
        conflicts with the pin, a redefined or withdrawn handler, or a
        graph-era attempt without a pin all refuse with auditable stable
        reasons. ``approval_wake`` lifts ONLY the terminal-projection
        refusal (a parked approval may finalize its run with the
        waiting_approval stop category).
        """

        self._last_resume_refusal = None
        from hecate.execution.fixed_process import (
            default_fixed_process_registry,
            pinned_binding_facts,
            resolve_pinned_binding,
        )

        snapshot = latest.execution_snapshot or {}
        recorded = snapshot.get("handler_binding")
        declaration = context.fixed_handler or {}
        if recorded is None:
            # A crash before the freeze commit leaves no pin: the submit-
            # persisted declaration is the pre-first-dispatch binding, and
            # the dispatch freezes it on this continuation. Graph-era
            # attempts never reach this gate (no handler declaration
            # routes them here).
            recorded = pinned_binding_facts(
                str(declaration.get("handler")),
                int(declaration.get("handler_version")),
                str(declaration.get("handler_digest") or ""),
            )
        declared = pinned_binding_facts(
            str(declaration.get("handler")),
            int(declaration.get("handler_version")),
            str(declaration.get("handler_digest") or ""),
        )
        if dict(recorded) != declared:
            self._last_resume_refusal = (
                "re-dispatch blocked: task declaration conflicts with the pinned handler binding "
                "(graph_workflow_retired)"
            )
            return False
        try:
            resolve_pinned_binding(default_fixed_process_registry, dict(recorded))
        except Exception as exc:  # noqa: BLE001 — any unresolved binding refuses
            self._last_resume_refusal = f"re-dispatch blocked: pinned handler binding no longer resolves: {exc}"
            return False
        if (latest.projection or {}).get("state") in _RUN_PROJECTION_TERMINAL and not (
            approval_wake and (latest.projection or {}).get("error_category") == "waiting_approval"
        ):
            self._last_resume_refusal = "resume refused: run already reached a terminal projection"
            return False
        return True

    async def _chain_has_decisions(self, latest: RunModel) -> bool:
        """Whether the run's accepted-decision chain carries committed turns."""

        count = getattr(self._store, "count_accepted_decisions", None)
        if count is None:
            return False
        try:
            return await asyncio.to_thread(count, run_row_ref(latest)) > 0
        except Exception:  # noqa: BLE001 — unavailable history cannot prove a chain exists
            return False

    async def _new_attempt(
        self, db: AsyncSession, task: Any, latest: RunModel | None, context: _DispatchContext
    ) -> RunModel:
        """A re-dispatch executes under a NEW attempt run (new run_id)."""

        engine_session = uuid.uuid4()
        deployment_id = latest.deployment_id if latest is not None else None
        if deployment_id is None:
            raise ValueError(f"task {task.id} has no prior run to derive the deployment from")
        if task.initiator_ref:
            chain = IdentityChain.from_dict(task.initiator_ref)
        else:
            chain = IdentityChain(
                initiator=None,
                principal_id="platform-system",
                workload=WorkloadIdentity(
                    deployment=deployment_ref("hecate", str(deployment_id)),
                    workload_id="hecate:task-control",
                ),
                audience="hecate:task-control",
            )
        stored = (latest.execution_snapshot or {}).get("authorization_snapshot") if latest is not None else None
        stored_surface = (latest.execution_snapshot or {}).get("authorization_surface") if latest is not None else None
        try:
            run = await TaskRunRegistry(db).create_run(
                task_id=task.id,
                workspace_id=context.workspace_id,
                deployment_id=deployment_id,
                identity_chain=chain,
                backend_run_ref=run_ref(PLATFORM_ISSUER, str(engine_session)),
                # M1-T5a: a fresh attempt continues under the SAME admitted
                # authorization basis — the frozen snapshot and its surface
                # binding are inherited verbatim, never re-derived.
                authorization_snapshot=TaskAuthorizationSnapshot.from_dict(stored) if stored is not None else None,
                authorization_surface=stored_surface,
            )
        except TaskRunRegistryError as exc:
            raise ValueError(f"task {task.id} attempt run could not be created: {exc}") from exc
        await db.commit()
        return run

    async def _execute(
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
    ) -> dict[str, Any]:
        """Run one execution through the platform entry service (shared assembly)."""

        from hecate_llm.service import llm_service

        from hecate.core.composition.entry_assembly import (
            build_tool_registry,
            get_shared_event_store,
            load_agent_tools,
        )
        from hecate.core.composition.guardrail_platform import assemble_guardrails
        from hecate.core.composition.runtime_port_adapter import create_runtime_port
        from hecate.execution.entry_service import CorrelationInput, EntryExecutionService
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
        if config.get("field_provenance") is not None:
            # Only the platform-local Controller dispatch enforces a field
            # provenance profile; refuse instead of running its protected
            # writes through a path that would silently skip it.
            return {
                "status": "failed",
                "content": "",
                "error": "field provenance profiles are enforced only for controller_loop tasks",
                "error_category": "field_provenance_unsupported",
            }
        if config.get("rest_write") is not None:
            # Same boundary for the REST write account profile: no other
            # entry wires a REST executor, so a declared profile must not
            # run where its account constraint would be skipped.
            return {
                "status": "failed",
                "content": "",
                "error": "rest write profiles are enforced only for controller_loop tasks",
                "error_category": "rest_write_unsupported",
            }
        tool_refs = config.get("tools") or []
        event_store = None
        tool_registry = None
        effective_tools: list[dict[str, Any]] = []
        bundle = None
        if tool_refs:
            event_store = get_shared_event_store()
            tool_registry = build_tool_registry(db, workspace_id=context.workspace_id)
            effective_tools = await load_agent_tools(db, tool_refs, workspace_id=context.workspace_id)
            if effective_tools:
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
            # The declared exact-name narrowing is the only delegation
            # grant: the child's surface is its own frozen tools ∩ the
            # declaration, enforced twice — the model never sees an
            # excluded tool, and a denied rule backstops the registry.
            from hecate_runtime.tool_access import RuleAction, ToolRule

            allowed = context.agent_child_parent.get("allowed_tools")
            if allowed is not None:
                allowed_set = set(allowed)
                effective_tools = [
                    tool
                    for tool in effective_tools
                    if isinstance(tool, dict) and tool.get("function", {}).get("name") in allowed_set
                ]
                if bundle is not None:
                    excluded = sorted(set(tool_refs) - allowed_set)
                    bundle.rules = list(bundle.rules or []) + [
                        ToolRule(action=RuleAction.DENY, pattern=name) for name in excluded
                    ]
        await self._wire_approval_backend(db, context, bundle, resume_interrupted=resume_interrupted)

        allowed_scopes = self._allowed_source_scopes(context)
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
                "resolve_source_scopes": allowed_scopes,
            },
        )
        action_hook = None
        if hasattr(self._store, "claim_ex"):
            from hecate_durable.runtime_hook import SqlActionLedgerHook

            action_hook = SqlActionLedgerHook(
                self._store,
                task_ref=task_ref,
                run_ref=run_ref,
                holder=lease.holder if lease is not None else "platform-inline",
                lease=lease,
            )
        entry = EntryExecutionService(
            port=port,
            entry_name="task-control",
            db=db,
            event_store=event_store,
            access_policy=await self._authorized_access_policy(
                db, context, snapshot, bundle.access_policy if bundle else None
            ),
            approval_callback=bundle.approval_callback if bundle else None,
            tool_policy_rules=bundle.rules if bundle else None,
            middleware_chains=bundle.middleware_chains if bundle else None,
            denial_tracker=bundle.denial_tracker if bundle else None,
            action_hook=action_hook,
            # Durable dispatch carries the fenced SQL action hook: the
            # accepted-decision chain must land in the SAME durable store,
            # or an approval wake/crash recovery finds no committed turn
            # to replay (re-running the model) and the resume gate sees
            # protected actions without a decision chain.
            durable_store=self._store if action_hook is not None else None,
        )
        correlation = CorrelationInput(
            workspace_id=context.workspace_id,
            agent_id=agent.id,
            user_id=context.user_id,
            session_id=engine_session,
            goal=context.goal[:200],
            existing_task_id=uuid.UUID(task_ref.id),
        )
        model_name = context.model or (config.get("model_config") or {}).get("model", "gpt-4o")
        digest = _definition_digest(snapshot, effective_tools, model_name)
        if run is not None and (run.execution_snapshot or {}).get("definition_digest") is None:
            # First dispatch of this attempt freezes the resolved definition
            # (step6d); the resume gate recomputes and compares it. The
            # commit is immediate ON PURPOSE: a crash mid-execution must
            # still leave the digest recorded, or the interrupted attempt
            # could never qualify for native continuation.
            run.execution_snapshot = {**snapshot, "definition_digest": digest}
            await db.commit()
        from hecate_runtime.accepted_decision import DecisionOwnership

        # The approval wake's authority reference is control data the
        # approval consumer resolves (see task_control's wake merge): it
        # must never surface as model-visible input. Keeping the resumed
        # turn's base input IDENTICAL is what lets its committed decision
        # replay (``base_input`` is pinned in the decision's input_refs)
        # instead of conflicting with a re-run under different input.
        provided_visible: Any = context.provided
        if isinstance(provided_visible, dict):
            provided_visible = {k: v for k, v in provided_visible.items() if k != "approval_ref"}
        # M1-T5a S07: the live per-principal retrieval grant and the
        # persisting evidence capture ride the engine execution context —
        # the cited-evidence production write path and the prefetch/tool
        # read entries resolve authorization on every use.
        entry_evidence_tracker = self._evidence_tracker(context, snapshot, str(engine_session))
        outcome = await entry.execute(
            resume_interrupted=resume_interrupted,
            execution_context={
                "session_id": str(engine_session),
                "agent_id": str(agent.id),
                "workspace_id": str(context.workspace_id),
                "resolve_source_scopes": allowed_scopes,
                "evidence_tracker": entry_evidence_tracker,
            },
            # M1-T2: the task's run is the controller chain identity, so a
            # resume or approval wake replays this run's committed decisions
            # (and their ledger receipts) instead of restoring a checkpoint.
            run_ref={"issuer_domain": run_ref.issuer_domain, "run_id": run_ref.id},
            agent_mode="chat",
            messages=[
                *(
                    [
                        {
                            "role": "system",
                            "content": "Return final output as JSON satisfying this schema: "
                            + json.dumps(context.workflow_step["output_schema"]),
                        }
                    ]
                    if context.workflow_step and context.workflow_step.get("output_schema") is not None
                    else []
                ),
                *context.messages,
                *(
                    [{"role": "user", "content": json.dumps({"provided_input": provided_visible}, ensure_ascii=False)}]
                    if context.provided is not None and provided_visible != {}
                    else []
                ),
            ],
            model=model_name,
            tools=effective_tools or None,
            stream=context.stream,
            session_id=engine_session,
            agent_id=agent.id,
            agent_version=version.version,
            skill_ref_manifest=snapshot.get("ref_manifest") or [],
            workspace_id=context.workspace_id,
            user_id=context.user_id,
            correlation=correlation,
            # Durable dispatch (task control) hands the engine its lease-backed
            # ownership, matching the fenced SQL action hook above; without it
            # the entry's in-process fence would disagree with the ledger and
            # every accepted write would fail closed as stale_ownership.
            ownership=(
                DecisionOwnership(lease_key=lease.lease_key, fence_token=lease.fencing_token, holder=lease.holder)
                if lease is not None
                else None
            ),
        )
        if action_hook is not None and action_hook.has_failed_outcomes:
            raise RuntimeError("action outcome persistence failed; reconciliation required")
        if context.stream:
            result_gen = outcome.result
            if isinstance(result_gen, dict):
                return {"status": "succeeded", "content": str(result_gen.get("content", "") or "")}
            mapper = RunEventMapper(task_ref, run_ref)
            events = PlatformEventService(db)
            content_parts: list[str] = []
            async for raw in result_gen:
                envelope = await mapper.map_stream_event(raw if isinstance(raw, dict) else {"type": "raw"})
                await events.append_resequenced(envelope, workspace_id=context.workspace_id)
                if envelope.payload.get("type") == "message" and envelope.payload.get("content"):
                    content_parts.append(str(envelope.payload["content"]))
            return {"status": "succeeded", "content": "".join(content_parts)}
        result = outcome.result
        if not isinstance(result, dict):
            raise ValueError(f"unexpected entry result type {type(result)}")
        if context.agent_child_parent is not None:
            from hecate_runtime.accepted_decision import RunRef

            return self._evaluate_delivery(
                str(result.get("content") or ""),
                context,
                task_ref=task_ref,
                run_ref=RunRef(issuer_domain=run_ref.issuer_domain, run_id=run_ref.id),
            )
        return self._child_result(result, context)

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
        tool_refs = config.get("tools") or []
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
                if rest_write.tool not in tool_refs:
                    raise RestWriteDeclarationError("rest_write.tool is not in the frozen tool surface")
                rest_executor = RestWriteExecutor(rest_write, workspace_id=context.workspace_id)
                await rest_executor.validate_setup(db)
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
        if context.skill_catalog:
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
                        "skills": config.get("skills") or [],
                        "ref_manifest": snapshot.get("ref_manifest") or [],
                        "agent_version_id": snapshot.get("agent_version_id"),
                    },
                    session_id=engine_session,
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
        if context.controller_agent_children is not None:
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
            )
            agent_child_tool_map = {DELEGATE_AGENT_TOOL_NAME: delegate_tool}
        if tool_refs or skill_catalog_row is not None or agent_child_tool_map is not None:
            # Opt-in tasks always get a wired registry: load_skill must be
            # executable (and L2-pinned) even with zero business tools, and
            # a delegating task needs the registry to route its host tool.
            rest_options = {"rest_executor": rest_executor} if rest_executor is not None else {}
            if skill_catalog_row is not None:
                skill_loader = ControllerSkillLoader(db, skill_catalog_row)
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
            # itself, after permission, approval and the ledger claim.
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
        await self._wire_approval_backend(db, context, bundle, resume_interrupted=resume_interrupted)

        # The slice gate and the field provenance guard ride an explicit
        # governance override ONLY when declared; without either the port is
        # built exactly as before (composition doubles patch this factory
        # signature).
        port_kwargs: dict[str, Any] = {"governance": governance_for_port} if governance_for_port is not None else {}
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
            },
            **port_kwargs,
        )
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
        tool_definitions = {
            definition["function"]["name"]: definition
            for definition in effective_tools
            if isinstance(definition, dict) and isinstance(definition.get("function"), dict)
        }
        if skill_catalog_row is not None:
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
        base_refs = {
            "task": str(context.task_id),
            "agent_version": str(version.id),
            "agent_version_no": version.version,
            "model": model_name,
            "tools": sorted(tool_definitions),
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
        if context.controller_agent_children is not None:
            agent_child_watch = _ControllerAgentChildWatch(persisted_payload.get("_input_wait_acknowledgements", []))
        if agent_child_watch is not None:
            # The delegation surface is frozen from the task's declaration:
            # the alias enum names exactly the declared targets.
            from hecate_llm.tool_calling import format_tools_for_llm

            converted_delegate = format_tools_for_llm([{"name": DELEGATE_AGENT_TOOL_NAME, **delegate_tool.definition}])
            if converted_delegate:
                tool_definitions[DELEGATE_AGENT_TOOL_NAME] = converted_delegate[0]
        provenance_watch = _ControllerFieldProvenanceStop(field_guard) if field_guard is not None else None

        executor = _InputRequestExecutor(
            watch=input_watch,
            timer_watch=timer_watch,
            agent_child_watch=agent_child_watch,
            provenance_watch=provenance_watch,
            port=port,
            event_store=event_store,
            access_policy=await self._authorized_access_policy(
                db, context, snapshot, bundle.access_policy if bundle else None
            ),
            approval_callback=bundle.approval_callback if bundle else None,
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
                "resolve_source_scopes": controller_allowed_scopes,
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
        tool_refs = config.get("tools") or []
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
        if config.get("rest_write") is not None:
            from hecate.execution.rest_write import (
                RestWriteDeclarationError,
                RestWriteExecutor,
                parse_rest_write_declaration,
            )

            try:
                rest_write = parse_rest_write_declaration(config["rest_write"])
                if rest_write.tool not in tool_refs:
                    raise RestWriteDeclarationError("rest_write.tool is not in the frozen tool surface")
                rest_executor = RestWriteExecutor(rest_write, workspace_id=context.workspace_id)
                await rest_executor.validate_setup(db)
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
        if context.skill_catalog:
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
                        "skills": config.get("skills") or [],
                        "ref_manifest": snapshot.get("ref_manifest") or [],
                        "agent_version_id": snapshot.get("agent_version_id"),
                    },
                    session_id=engine_session,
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
        if context.controller_agent_children is not None:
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
                skill_loader = ControllerSkillLoader(db, skill_catalog_row)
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
            # The declared exact-name narrowing is the child's only grant.
            allowed = context.agent_child_parent.get("allowed_tools")
            if allowed is not None:
                allowed_set = set(allowed)
                effective_tools = [
                    tool
                    for tool in effective_tools
                    if isinstance(tool, dict) and tool.get("function", {}).get("name") in allowed_set
                ]
        if agent_child_tool_map is not None:
            from hecate_llm.tool_calling import format_tools_for_llm

            converted_delegate = format_tools_for_llm([{"name": DELEGATE_AGENT_TOOL_NAME, **delegate_tool.definition}])
            if converted_delegate:
                effective_tools.append(converted_delegate[0])
        if skill_catalog_row is not None:
            from hecate_llm.tool_calling import format_tools_for_llm

            from hecate.tools.tool.builtin import BUILTIN_TOOL_DEFINITIONS

            converted = format_tools_for_llm([{"name": "load_skill", **BUILTIN_TOOL_DEFINITIONS["load_skill"]}])
            if converted:
                effective_tools.append(converted[0])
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

        # -- the governed tool executor port (business dispatch behind the
        # gateway; the identity carries the actor, the live retrieval grant
        # and the workspace scope).
        port_kwargs: dict[str, Any] = {"governance": governance_for_port} if governance_for_port is not None else {}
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
                "resolve_source_scopes": scoped_resolver,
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
        access_policy = await self._authorized_access_policy(db, context, snapshot, base_policy)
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

        async def correction_should_cancel() -> bool:
            return await asyncio.to_thread(self._controller_should_cancel, task_ref, context)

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
            if decision in (AccessDecision.DENY, AccessDecision.EXECUTE_SANDBOX):
                # This gateway dispatches through the business port, which cannot execute in the sandbox.
                verdict = "deny"
            elif decision is AccessDecision.REQUIRE_APPROVAL:
                verdict = "ask"
            else:
                verdict = "allow"
            verdicts[tool, tool_arguments_digest(arguments)] = verdict
            return verdict

        async def gate(action_view: dict[str, Any]) -> str:
            verdict = verdicts.get((str(action_view.get("tool") or ""), str(action_view.get("arguments_digest") or "")))
            if verdict == "ask":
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

    @staticmethod
    def _child_result(result: dict[str, Any], context: _DispatchContext) -> dict[str, Any]:
        content = str(result.get("content", "") or "")
        artifacts = dict(result.get("artifacts") or {})
        key = (context.workflow_step or {}).get("artifact")
        if key is not None:
            try:
                document = json.loads(content)
            except json.JSONDecodeError:
                document = None
            if isinstance(document, dict) and key in document:
                artifacts[key] = document[key]
        return {"status": "succeeded", "content": content, "artifacts": artifacts}

    async def _park(
        self,
        db: AsyncSession,
        task_ref: BackendRef,
        wait: TaskWaitingSignalError,
        context: _DispatchContext,
        *,
        run_ref: BackendRef,
        expected_revision: int,
        lease: Any,
    ) -> None:
        """Persist the durable wait: state + single-use token + deadline."""

        token = uuid.uuid4().hex
        expires_at = (
            (datetime.now(UTC) + timedelta(seconds=wait.expires_in_seconds)).isoformat()
            if wait.expires_in_seconds is not None
            else None
        )
        target = (
            TaskLifecycleState.WAITING_INPUT
            if wait.wake_kind is ControlCommandKind.PROVIDE_INPUT
            else TaskLifecycleState.WAITING_APPROVAL
        )
        record = await asyncio.to_thread(self._store.get_task_state, task_ref)
        if record is None or record.lifecycle_state is not TaskLifecycleState.RUNNING:
            return  # cancelled or otherwise moved while the execution ran
        if (
            target is TaskLifecycleState.WAITING_INPUT
            and context.controller_input_wait_timeout_seconds is not None
            and plain_human_input_wait(wait.contract_ref)
        ):
            # The declared timeout anchors on the input-requesting action's
            # durable receipt time, so the crash window between the outcome
            # commit and this wait commit never restarts the clock; a
            # recovered park re-derives the same absolute deadline. The
            # anchor is required: an unverifiable one fails the park into
            # reconciliation instead of inventing a deadline.
            try:
                contract = wait.contract_ref
                anchor_raw = await asyncio.to_thread(
                    self._store.action_receipt_time,
                    contract["execution_id"],
                    task_ref=task_ref,
                    run_ref=run_ref,
                    action_name=contract["tool"],
                    arguments_digest=contract["arguments_digest"],
                )
                anchor = datetime.fromisoformat(anchor_raw) if anchor_raw else None
                if anchor is not None and anchor.tzinfo is None:
                    anchor = anchor.replace(tzinfo=UTC)
                if anchor is None:
                    raise ValueError("input request receipt time is unavailable")
                now = await asyncio.to_thread(self._store.wait_now)
                if anchor > now + timedelta(seconds=1):
                    raise ValueError("input request receipt is in the future")
                expires_at = (anchor + timedelta(seconds=context.controller_input_wait_timeout_seconds)).isoformat()
                if context.controller_deadline:
                    task_deadline = datetime.fromisoformat(context.controller_deadline)
                    if task_deadline.tzinfo is None:
                        task_deadline = task_deadline.replace(tzinfo=UTC)
                    expires_at = min(datetime.fromisoformat(expires_at), task_deadline).isoformat()
            except (OverflowError, TypeError, ValueError) as exc:
                await asyncio.to_thread(
                    self._store.apply_task_state,
                    task_ref,
                    TaskLifecycleState.RECONCILIATION_REQUIRED,
                    expected_revision=expected_revision,
                    extra_update={
                        "reconciliation_reason": f"input wait anchor is unverifiable: {exc}",
                        "result": {
                            "status": "awaiting_reconciliation",
                            "content": "",
                            "error": "input wait deadline anchor is unverifiable",
                            "error_category": "input_wait_unverifiable",
                        },
                    },
                )
                logger.warning("task %s input wait parked for reconciliation: %s", task_ref.id, exc)
                return
        if (
            context.workflow_controller_step
            and context.controller_deadline
            and (target is TaskLifecycleState.WAITING_APPROVAL or plain_human_input_wait(wait.contract_ref))
        ):
            deadline = datetime.fromisoformat(context.controller_deadline)
            expires_at = (
                min(deadline, datetime.fromisoformat(expires_at)).isoformat() if expires_at else deadline.isoformat()
            )
        if context.approval_wait and target is TaskLifecycleState.WAITING_APPROVAL:
            await TaskRunRegistry(db).finalize_run(
                uuid.UUID(run_ref.id), context.workspace_id, state="failed", error_category="waiting_approval"
            )
            await db.commit()
        await asyncio.to_thread(
            self._store.apply_task_state,
            task_ref,
            target,
            expected_revision=expected_revision,
            **({"event_run_ref": run_ref} if hasattr(self._store, "engine") else {}),
            **({"lease": lease} if lease is not None else {}),
            extra_update={
                "wait": {
                    "wake_kind": wait.wake_kind.value,
                    "contract_ref": wait.contract_ref,
                    "wait_token": token,
                    "wait_expires_at": expires_at,
                    "consumed": False,
                }
            },
        )
        logger.info("task %s parked in %s (token issued)", task_ref.id, target.value)
        if context.workflow_plan is not None:
            if context.workflow_plan.has_controller_steps:
                cancel = await asyncio.to_thread(self._requested_cancel, task_ref, context.workspace_id)
                if cancel is not None:
                    await self._task_control(db)._request_cancel(task_ref, cancel, context.workspace_id)
                    return
            await self._wake_finished_child(db, task_ref, context, wait, token)

    @staticmethod
    async def _attach_slice_budget(outcome: dict[str, Any], slice_ledger: Any, allocated: int) -> dict[str, Any]:
        """Attach the durable slice snapshot to the delivery facts.

        The numbers come from the child's persisted slice state, never from
        an in-process accumulator: the verified callback re-derives its
        settlement from the same durable record.
        """

        if slice_ledger is None or allocated <= 0:
            return outcome
        snapshot = await slice_ledger.snapshot()
        return {**outcome, "budget": snapshot}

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

    async def _park_timer(
        self,
        db: AsyncSession,
        task_ref: BackendRef,
        wait: TimerWaitSignalError,
        context: _DispatchContext,
        *,
        run_ref: BackendRef,
        expected_revision: int,
        lease: Any,
    ) -> None:
        """Persist the durable timer wait: receipt-anchored absolute deadline.

        The anchor is mandatory and must be verifiable: the declaring
        action's first durable receipt time. An unverifiable anchor parks
        the task for reconciliation instead of inventing a deadline — a
        recovered park (crash between the receipt and this commit) re-derives
        the same absolute ``wait_expires_at``, never a restarted clock.
        """

        contract = wait.contract_ref
        record = await asyncio.to_thread(self._store.get_task_state, task_ref)
        if record is None or record.lifecycle_state is not TaskLifecycleState.RUNNING:
            return  # cancelled or otherwise moved while the execution ran
        try:
            anchor_raw = await asyncio.to_thread(
                self._store.action_receipt_time,
                contract["execution_id"],
                task_ref=task_ref,
                run_ref=run_ref,
                action_name=contract["tool"],
                arguments_digest=contract["arguments_digest"],
            )
            anchor = datetime.fromisoformat(anchor_raw) if anchor_raw else None
            if anchor is not None and anchor.tzinfo is None:
                anchor = anchor.replace(tzinfo=UTC)
            if anchor is None:
                raise ValueError("timer wait request receipt is unavailable")
            now = await asyncio.to_thread(self._store.wait_now)
            if anchor > now + timedelta(seconds=1):
                raise ValueError("timer wait request receipt is in the future")
            task_deadline = None
            if context.controller_deadline:
                task_deadline = datetime.fromisoformat(context.controller_deadline)
                if task_deadline.tzinfo is None:
                    task_deadline = task_deadline.replace(tzinfo=UTC)
            expires_at = timer_deadline_for(anchor, float(contract["wake_seconds"]), task_deadline)
        except (OverflowError, TypeError, ValueError) as exc:
            await asyncio.to_thread(
                self._store.apply_task_state,
                task_ref,
                TaskLifecycleState.RECONCILIATION_REQUIRED,
                expected_revision=expected_revision,
                **({"lease": lease} if lease is not None else {}),
                extra_update={
                    "reconciliation_reason": f"timer wait anchor is unverifiable: {exc}",
                    "result": {
                        "status": "awaiting_reconciliation",
                        "content": "",
                        "error": "timer wait deadline anchor is unverifiable",
                        "error_category": "timer_wait_unverifiable",
                    },
                },
            )
            logger.warning("task %s timer wait parked for reconciliation: %s", task_ref.id, exc)
            return
        await asyncio.to_thread(
            self._store.apply_task_state,
            task_ref,
            TaskLifecycleState.WAITING_INPUT,
            expected_revision=expected_revision,
            **({"event_run_ref": run_ref} if hasattr(self._store, "engine") else {}),
            **({"lease": lease} if lease is not None else {}),
            extra_update={
                "wait": {
                    "wake_kind": "timer",
                    "contract_ref": contract,
                    "wait_token": uuid.uuid4().hex,
                    "wait_expires_at": expires_at,
                    "consumed": False,
                },
                # The honored-wait count persists so a wake's fresh dispatch
                # continues the task's declared bound, not a fresh one.
                "timer_waits": int((record.extra or {}).get("timer_waits") or 0) + 1,
            },
        )
        logger.info("task %s parked in waiting_input (timer wait anchored)", task_ref.id)

    async def _park_agent_child(
        self,
        db: AsyncSession,
        task_ref: BackendRef,
        wait: AgentChildWaitSignalError,
        context: _DispatchContext,
        *,
        run_ref: BackendRef,
        expected_revision: int,
        lease: Any,
    ) -> None:
        """Persist the durable Agent child wait: state + single-use token.

        The contract binds the accepting action's execution id, the
        submitted child task, the frozen target facts and the declared
        output schema (re-read from the task's own declaration — the model
        can never widen it). The wait's deadline is the parent's own task
        deadline; the reconciler converges expiry and child dispatch checks
        it again before beginning model work.
        """

        contract = wait.contract_ref
        record = await asyncio.to_thread(self._store.get_task_state, task_ref)
        if record is None or record.lifecycle_state is not TaskLifecycleState.RUNNING:
            return  # cancelled or otherwise moved while the execution ran
        target = (context.controller_agent_children or {}).get("targets", {}).get(contract["alias"]) or {}
        expires_at = None
        if context.controller_deadline:
            deadline = datetime.fromisoformat(context.controller_deadline)
            expires_at = (deadline if deadline.tzinfo else deadline.replace(tzinfo=UTC)).isoformat()
        token = uuid.uuid4().hex
        await asyncio.to_thread(
            self._store.apply_task_state,
            task_ref,
            TaskLifecycleState.WAITING_INPUT,
            expected_revision=expected_revision,
            **({"event_run_ref": run_ref} if hasattr(self._store, "engine") else {}),
            **({"lease": lease} if lease is not None else {}),
            extra_update={
                "wait": {
                    "wake_kind": "agent_child",
                    "contract_ref": {
                        **contract,
                        "output_schema": target.get("output_schema"),
                    },
                    "wait_token": token,
                    "wait_expires_at": expires_at,
                    "consumed": False,
                },
                # The accepted-call count persists so a wake's fresh
                # dispatch continues the declared bound, not a fresh one.
                "agent_child_calls": int((record.extra or {}).get("agent_child_calls") or 0) + 1,
                "agent_child_calls_by_alias": {
                    **((record.extra or {}).get("agent_child_calls_by_alias") or {}),
                    contract["alias"]: int(
                        ((record.extra or {}).get("agent_child_calls_by_alias") or {}).get(contract["alias"], 0)
                    )
                    + 1,
                },
            },
        )
        logger.info("task %s parked in waiting_input (agent child %s)", task_ref.id, contract.get("alias"))
        # A fast child can finish before this park commits; recheck so the
        # child's skipped early callback is not lost to the poll cycle.
        child_raw = contract.get("child_task_ref") or {}
        child_ref = BackendRef(RefKind.TASK, str(child_raw.get("issuer_domain")), str(child_raw.get("id")))
        child_state = await asyncio.to_thread(self._store.get_task_state, child_ref)
        if child_state is not None and child_state.lifecycle_state.value in _RUN_PROJECTION_TERMINAL:
            try:
                await self._task_control(db).submit_agent_child_callback(
                    workspace_id=context.workspace_id,
                    task_id=uuid.UUID(task_ref.id),
                    command_id=f"agent-child-callback-{contract.get('call_id')}-{token}",
                    wait_token=token,
                    child_task_id=uuid.UUID(str(child_raw.get("id"))),
                    declared_state=child_state.lifecycle_state.value,
                )
            except Exception:  # noqa: BLE001 — the reconciler re-issues from durable facts
                logger.warning("task %s fast agent child callback failed", task_ref.id, exc_info=True)

    async def _park_approval(
        self,
        db: AsyncSession,
        context: _DispatchContext,
        task_ref: BackendRef,
        signal: Any,
    ) -> TaskWaitingSignalError | None:
        """Mint the PENDING binding, then build the approval wait signal.

        Returns ``None`` when the binding cannot be persisted — the caller
        fails the task (fail closed) instead of parking without an authority
        record. ``task_scope`` anchors to the durable task id (stable across
        attempts); the fingerprint derives from the same dispatch identity
        envelope the consumer will present, so ``check_binding`` matches
        byte-for-byte at resume.
        """

        from hecate.execution.approval_wait import DEFAULT_PARK_TTL_MINUTES, mint_pending_approval_binding

        ledger = self._approval_ledger(db)
        if ledger is None:
            return None
        actor = str(context.user_id) if context.user_id else f"agent:{context.agent_id}"
        try:
            ref, binding = mint_pending_approval_binding(
                ledger,
                task_id=context.task_id,
                actor=actor,
                agent_principal=str(context.agent_id),
                tool_name=signal.tool_name,
                arguments=signal.arguments,
            )
            await ledger.save(binding)
        except Exception:
            logger.warning("task %s approval binding mint failed; parking refused", task_ref.id, exc_info=True)
            return None
        ttl_seconds = DEFAULT_PARK_TTL_MINUTES * 60
        return TaskWaitingSignalError(
            ControlCommandKind.RESUME,
            {
                "approval_ref": ref,
                "tool_name": signal.tool_name,
                "arguments_digest": binding.arguments_digest,
                "principal_fingerprint": binding.principal_fingerprint,
                "target_resources": list(binding.target_resources),
                "task_scope": binding.task_scope,
                "invocation_id": signal.context.get("invocation_id"),
                "risk_level": signal.risk_level,
            },
            expires_in_seconds=ttl_seconds,
        )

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

    async def _wake_finished_child(
        self,
        db: AsyncSession,
        parent_ref: BackendRef,
        context: _DispatchContext,
        wait: TaskWaitingSignalError,
        token: str,
    ) -> None:
        # A fast child can finish before its parent commits the wait. Recheck
        # after that commit so the child's skipped early callback is not lost.
        raw = wait.contract_ref.get("await_task_ref")
        if not isinstance(raw, dict):
            return
        child_ref = BackendRef(RefKind.TASK, str(raw.get("issuer_domain")), str(raw.get("id")))
        child = await asyncio.to_thread(self._store.get_task_state, child_ref)
        if child is None:
            return
        if child.lifecycle_state is TaskLifecycleState.RECONCILIATION_REQUIRED:
            await self._task_control(db).converge_workflow_step_reconciliation(
                workspace_id=context.workspace_id, child_ref=child_ref
            )
            return
        if child.lifecycle_state.value not in _RUN_PROJECTION_TERMINAL:
            return
        try:
            await self._task_control(db).submit_workflow_callback(
                workspace_id=context.workspace_id,
                task_id=uuid.UUID(parent_ref.id),
                command_id=f"wf-callback-{child_ref.id}-{token}",
                wait_token=token,
                child_task_id=uuid.UUID(child_ref.id),
                declared_state=child.lifecycle_state.value,
                payload={"step_index": wait.contract_ref.get("step_index")},
            )
        except Exception:
            logger.warning("task %s completed child callback failed", parent_ref.id, exc_info=True)

    async def _finish(
        self,
        db: AsyncSession,
        task_ref: BackendRef,
        r_ref: BackendRef,
        context: _DispatchContext,
        outcome: dict[str, Any],
        *,
        run: RunModel,
        expected_revision: int,
        lease: Any,
    ) -> None:
        terminal = {
            "succeeded": TaskLifecycleState.SUCCEEDED,
            "failed": TaskLifecycleState.FAILED,
            "cancelled": TaskLifecycleState.CANCELLED,
        }.get(outcome.get("status"), TaskLifecycleState.RECONCILIATION_REQUIRED)
        # Stream-mode executions leave uncommitted event rows on this
        # session; close them before the seam store's own transaction.
        await db.commit()
        workflow_controller = context.workflow_controller_step or (
            context.workflow_plan is not None and context.workflow_plan.has_controller_steps
        )
        cancel = (
            await asyncio.to_thread(self._requested_cancel, task_ref, context.workspace_id)
            if terminal is TaskLifecycleState.CANCELLED and (workflow_controller or self._run_harness_binding(run))
            else None
        )
        await asyncio.to_thread(
            self._store.apply_task_state,
            task_ref,
            terminal,
            expected_revision=expected_revision,
            **({"lease": lease} if lease is not None else {}),
            extra_update={"result": outcome},
            **(
                {
                    "event_run_ref": r_ref,
                    **({"applied_command_id": cancel.command_id} if cancel is not None else {}),
                    **(
                        {"terminal_payload": outcome}
                        if terminal is not TaskLifecycleState.RECONCILIATION_REQUIRED
                        else {}
                    ),
                }
                if hasattr(self._store, "engine")
                else {}
            ),
        )
        try:
            await TaskRunRegistry(db).converge_terminal_projection(
                run.id,
                context.workspace_id,
                state=terminal.value,
                outcome=outcome,
            )
        except TaskRunRegistryError:
            logger.warning("task %s run projection update skipped", task_ref.id)
        if not hasattr(self._store, "engine") and terminal is not TaskLifecycleState.RECONCILIATION_REQUIRED:
            await PlatformEventService(db).emit(
                task_ref=task_ref,
                run_ref=r_ref,
                payload_schema_ref="hecate.platform.run_terminal/0",
                payload={"status": outcome["status"], "error": outcome.get("error")},
                actor=ActorRef(kind=ActorKind.PLATFORM, id="task-control"),
                workspace_id=context.workspace_id,
            )
        await db.commit()
        if context.workflow_parent is not None:
            # step6e: the child's terminal fact is committed — auto-callback
            # the waiting parent through the verified path.
            await self._issue_child_callback(db, context, outcome)
        elif context.agent_child_parent is not None:
            # The Agent child's terminal fact is committed — auto-callback
            # the waiting parent through the verified agent-child path.
            await self._issue_agent_child_callback(db, context, outcome)
