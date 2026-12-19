"""Durable dispatch lifecycle operations prepared for the shared dispatcher."""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import TYPE_CHECKING, Any

from sqlalchemy.ext.asyncio import AsyncSession

from hecate.contracts.execution.durable import TaskLifecycleState, TaskStateRecord
from hecate.contracts.execution.events import ActorKind, ActorRef
from hecate.contracts.execution.identity import IdentityChain, WorkloadIdentity
from hecate.contracts.execution.references import BackendRef, deployment_ref, run_ref
from hecate.contracts.execution.request import TaskAuthorizationSnapshot
from hecate.execution.governance_events import PlatformEventService
from hecate.execution.task_run_registry import EXECUTION_MECHANISM, TaskRunRegistry, TaskRunRegistryError
from hecate.models.run import RunModel

if TYPE_CHECKING:
    from hecate.execution.task_dispatcher import PlatformTaskDispatcher, _DispatchContext

logger = logging.getLogger(__name__)


def _run_is_terminal(run: RunModel) -> bool:
    from hecate.execution.task_dispatcher import _RUN_PROJECTION_TERMINAL

    return (run.projection or {}).get("state") in _RUN_PROJECTION_TERMINAL


def _engine_session_of(run: RunModel) -> uuid.UUID:
    backend = run.backend_ref if isinstance(run.backend_ref, dict) else {}
    return uuid.UUID(str(backend.get("id")))


async def _resume_run_chain(
    self: PlatformTaskDispatcher,
    db: AsyncSession,
    latest: RunModel,
    context: _DispatchContext,
    *,
    approval_wake: bool = False,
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

    from hecate.execution.task_dispatcher import _RUN_PROJECTION_TERMINAL, _definition_digest, run_row_ref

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
    self: PlatformTaskDispatcher,
    db: AsyncSession,
    latest: RunModel,
    context: _DispatchContext,
    *,
    approval_wake: bool = False,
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

    from hecate.execution.task_dispatcher import _RUN_PROJECTION_TERMINAL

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
            "re-dispatch blocked: task declaration conflicts with the pinned handler binding (graph_workflow_retired)"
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


async def _chain_has_decisions(self: PlatformTaskDispatcher, latest: RunModel) -> bool:
    """Whether the run's accepted-decision chain carries committed turns."""

    from hecate.execution.task_dispatcher import run_row_ref

    count = getattr(self._store, "count_accepted_decisions", None)
    if count is None:
        return False
    try:
        return await asyncio.to_thread(count, run_row_ref(latest)) > 0
    except Exception:  # noqa: BLE001 — unavailable history cannot prove a chain exists
        return False


async def _new_attempt(
    self: PlatformTaskDispatcher, db: AsyncSession, task: Any, latest: RunModel | None, context: _DispatchContext
) -> RunModel:
    """A re-dispatch executes under a NEW attempt run (new run_id)."""

    from hecate.execution.task_dispatcher import PLATFORM_ISSUER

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


async def _finish(
    self: PlatformTaskDispatcher,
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
                **({"terminal_payload": outcome} if terminal is not TaskLifecycleState.RECONCILIATION_REQUIRED else {}),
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


async def _finish_entry_outcome(
    self: PlatformTaskDispatcher,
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


async def _finish_reconciliation(
    self: PlatformTaskDispatcher,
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


async def _reconcile_harness_entry_task(
    self: PlatformTaskDispatcher, task_ref: BackendRef, record: TaskStateRecord, lease: Any
) -> None:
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
