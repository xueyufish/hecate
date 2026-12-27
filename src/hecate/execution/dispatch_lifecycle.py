"""Durable dispatch lifecycle operations for the shared dispatcher."""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import TYPE_CHECKING, Any

from hecate_runtime.errors import ApprovalWaitSignal
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.contracts.execution.durable import TaskLifecycleState, TaskStateRecord
from hecate.contracts.execution.events import ActorKind, ActorRef
from hecate.contracts.execution.identity import IdentityChain, WorkloadIdentity
from hecate.contracts.execution.references import BackendRef, RefKind, deployment_ref, run_ref
from hecate.contracts.execution.request import TaskAuthorizationSnapshot
from hecate.execution.governance_events import PlatformEventService
from hecate.execution.task_run_registry import EXECUTION_MECHANISM, TaskRunRegistry, TaskRunRegistryError
from hecate.models.run import RunModel

if TYPE_CHECKING:
    from hecate.execution.task_dispatcher import PlatformTaskDispatcher, _DispatchContext

logger = logging.getLogger(__name__)

PLATFORM_ISSUER = "hecate"
_RUN_PROJECTION_TERMINAL = {"succeeded", "failed", "cancelled"}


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


def run_row_ref(run: RunModel) -> BackendRef:
    """Platform run-row reference for one execution attempt."""
    return BackendRef(RefKind.RUN, run.issuer_domain, str(run.id))


def _run_is_terminal(run: RunModel) -> bool:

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
        if terminal is TaskLifecycleState.CANCELLED
        and (context.fixed_handler is not None or workflow_controller or self._run_harness_binding(run))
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
    from hecate.execution.entry_usage import provider_usage

    usage = provider_usage(outcome.get("usage"))
    status = str(outcome.get("status") or "")
    if status == "succeeded":
        target = TaskLifecycleState.SUCCEEDED
        result: dict[str, Any] = {"status": "succeeded", "content": outcome.get("content") or ""}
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
        if usage:
            result["usage"] = usage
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
    if usage:
        result["usage"] = usage
    payload = await asyncio.to_thread(self._store.get_task_input, task_ref) or {}
    structured = payload.get("output_schema") is not None
    summary = str(result["content"]).strip()[:500] or None if structured and status == "succeeded" else None

    async def finalize_projection() -> None:
        await TaskRunRegistry(db).finalize_run(
            uuid.UUID(str(latest.id)),
            context.workspace_id,
            state=target.value,
            error_category=result.get("error_category"),
            summary=summary,
        )
        await db.commit()

    if not structured:
        await finalize_projection()
    # The resumed run's own durable writes (decision commits, pending
    # reference syncs, event tail saves) advanced the task row while it
    # executed; the finish CAS must compare against the CURRENT
    # revision (the store's expected == current semantic), never the
    # dispatch-start one.
    current = await asyncio.to_thread(self._store.get_task_state, task_ref)
    expected_revision = (current.revision if current else record.revision) or 0
    await asyncio.to_thread(
        self._store.apply_task_state,
        task_ref,
        target,
        expected_revision=expected_revision,
        extra_update={"result": result},
        **({"terminal_payload": {**result, "entry_output": True}} if structured else {}),
        **({"lease": lease} if lease is not None else {}),
    )
    if structured:
        await finalize_projection()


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
    self: PlatformTaskDispatcher,
    task_ref: BackendRef,
    record: TaskStateRecord,
    lease: Any,
    *,
    db: AsyncSession | None = None,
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
    if state == "succeeded" and payload.get("output_schema") is not None and detail.get("output_accepted") is not True:
        # A terminal graph fact without its output acceptance fact is
        # insufficient to prove the declared delivery contract.
        state = None
    if state == "succeeded":
        outcome = {
            "status": "succeeded",
            "content": detail.get("final_text") or "",
            "error_category": None,
        }
        from hecate.execution.entry_usage import provider_usage

        usage = provider_usage(detail.get("usage"))
        if usage:
            outcome["usage"] = usage
        target = TaskLifecycleState.SUCCEEDED
    elif state == "failed":
        from hecate.execution.harness_migration import harness_failed_outcome

        outcome = harness_failed_outcome(detail)
        target = (
            TaskLifecycleState.RECONCILIATION_REQUIRED
            if outcome["status"] == "awaiting_reconciliation"
            else TaskLifecycleState.FAILED
        )
    elif state == "cancelled":
        from hecate.execution.entry_usage import provider_usage

        outcome = {"status": "cancelled", "content": ""}
        usage = provider_usage(detail.get("usage"))
        if usage:
            outcome["usage"] = usage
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
        **(
            {"terminal_payload": {**outcome, "entry_output": True}}
            if payload.get("output_schema") is not None and target is not TaskLifecycleState.RECONCILIATION_REQUIRED
            else {}
        ),
    )
    if (
        payload.get("output_schema") is not None
        and target is not TaskLifecycleState.RECONCILIATION_REQUIRED
        and db is not None
        and workspace_id is not None
    ):
        run_ref = await asyncio.to_thread(self._store.run_for_task, task_ref)
        if run_ref is not None:
            try:
                await TaskRunRegistry(db).converge_terminal_projection(
                    uuid.UUID(run_ref.id),
                    uuid.UUID(str(workspace_id)),
                    state=target.value,
                    outcome={**outcome, "entry_output": True},
                )
                await db.commit()
            except TaskRunRegistryError:
                logger.warning("task %s entry terminal projection unavailable", task_ref.id)
    if target is TaskLifecycleState.RECONCILIATION_REQUIRED and db is not None and workspace_id is not None:
        # The previous interactive owner may have died before projecting the
        # stop. The reconciled Task is authoritative for the original Run.
        run_ref = await asyncio.to_thread(self._store.run_for_task, task_ref)
        if run_ref is not None:
            try:
                registry = TaskRunRegistry(db)
                workspace = uuid.UUID(str(workspace_id))
                await registry.mark_entry_reconciliation(
                    uuid.UUID(run_ref.id),
                    workspace,
                    error_category=outcome["error_category"],
                )
                await db.commit()
            except (TaskRunRegistryError, ValueError):
                logger.warning("task %s entry reconciliation projection unavailable", task_ref.id)


async def _entry_tool_surface(
    self: PlatformTaskDispatcher, db: AsyncSession, context: _DispatchContext, frozen: Any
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
        tool["function"]["name"] for tool in tools if isinstance(tool, dict) and isinstance(tool.get("function"), dict)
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


async def _resume_harness_entry(
    self: PlatformTaskDispatcher,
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
    if not await self._authorize_continuation(
        db, task_ref, record, context, lease, run_id=latest.id, verify_linkage=True
    ):
        return
    frozen = await load_harness_binding(db, str(latest.id), context.workspace_id)
    if not isinstance(frozen, dict) or frozen.get("harness_type") != "deepagents":
        await self._finish_reconciliation(task_ref, record, lease, reconciliation)
        return
    from hecate.core.composition.runtime_port_adapter import _invoke_params

    model_options = frozen.get("model_options", {})
    if not isinstance(model_options, dict) or model_options != _invoke_params(model_options):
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
            "task_ref": str(context.task_id),
            "run_deployment_id": getattr(latest, "deployment_id", None),
            "run_ref": str(latest.id),
        },
    )

    async def record_wait(wait: dict[str, Any]) -> None:
        record_waits.append(dict(wait))

    assembled = assemble_platform_harness(
        port=port,
        model_config={"model": frozen.get("model") or "", **model_options},
        freeze_model_options="model_options" in frozen,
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
        record_wait=record_wait,
        pre_approval_check=self._pre_approval_check_for(port),
        preflight=self._preflight_for(port),
        tool_policy_rules=list(bundle.rules or ()) if bundle is not None else None,
        thread_files=bool(frozen.get("thread_files")),
        offload_enabled=bool(frozen.get("offload_sink")),
        correction_should_cancel=lambda: self._controller_should_cancel(task_ref, context),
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
        input={
            "messages": context.messages or [],
            **({"output_schema": payload["output_schema"]} if payload.get("output_schema") is not None else {}),
        },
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


async def _dispatch_harness_entry_owned(
    self: PlatformTaskDispatcher,
    db: AsyncSession,
    task_ref: BackendRef,
    record: TaskStateRecord,
    payload: dict[str, Any],
    context: _DispatchContext,
    lease: Any,
) -> None:
    """Arbitrate an entry-owned run from its durable record and wait contract."""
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
    await self._reconcile_harness_entry_task(task_ref, record, lease, db=db)
    return
