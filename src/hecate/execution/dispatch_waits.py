"""Durable dispatch waits operations for the shared dispatcher."""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy.ext.asyncio import AsyncSession

from hecate.contracts.execution.durable import ControlCommandKind, TaskLifecycleState
from hecate.contracts.execution.references import BackendRef, RefKind
from hecate.execution.dispatch_lifecycle import _RUN_PROJECTION_TERMINAL
from hecate.execution.task_input import plain_human_input_wait
from hecate.execution.task_run_registry import TaskRunRegistry
from hecate.execution.timer_wait import (
    timer_deadline_for,
)

if TYPE_CHECKING:
    from hecate.execution.task_dispatcher import (
        PlatformTaskDispatcher,
        _DispatchContext,
    )

logger = logging.getLogger(__name__)


class AgentChildWaitSignalError(Exception):
    """Raised at a controller turn boundary to park a durable Agent child wait.

    The contract binds the accepting action's stable execution id, the
    submitted child task, the frozen target facts and the declared
    acceptance; the child's verified terminal callback is the only wake.
    """

    def __init__(self, contract_ref: dict[str, Any]) -> None:
        super().__init__(f"task waits for an agent child call: {contract_ref}")
        self.contract_ref = dict(contract_ref)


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


async def _park(
    self: PlatformTaskDispatcher,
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
    from hecate.execution.attended_edge import ATTENDED_EDGE_WAIT_KIND, parse_edge_wait

    if wait.contract_ref.get("kind") == ATTENDED_EDGE_WAIT_KIND:
        try:
            parsed = parse_edge_wait(wait.contract_ref)
            if parsed["task_ref"] != task_ref.to_dict() or parsed["run_ref"] != run_ref.to_dict():
                raise ValueError("attended edge wait binding does not match its dispatch")
            expires_at = parsed["deadline"]
        except ValueError as exc:
            await asyncio.to_thread(
                self._store.apply_task_state,
                task_ref,
                TaskLifecycleState.RECONCILIATION_REQUIRED,
                expected_revision=expected_revision,
                **({"lease": lease} if lease is not None else {}),
                extra_update={"reconciliation_reason": str(exc)},
            )
            return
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
    if wait.contract_ref.get("kind") == ATTENDED_EDGE_WAIT_KIND:
        cancel = await asyncio.to_thread(self._requested_cancel, task_ref, context.workspace_id)
        if cancel is not None:
            await self._task_control(db)._request_cancel(task_ref, cancel, context.workspace_id)
            return

    if context.workflow_plan is not None:
        if context.workflow_plan.has_controller_steps:
            cancel = await asyncio.to_thread(self._requested_cancel, task_ref, context.workspace_id)
            if cancel is not None:
                await self._task_control(db)._request_cancel(task_ref, cancel, context.workspace_id)
                return
        await self._wake_finished_child(db, task_ref, context, wait, token)


async def _park_timer(
    self: PlatformTaskDispatcher,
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
    self: PlatformTaskDispatcher,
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
    self: PlatformTaskDispatcher,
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


async def _wake_finished_child(
    self: PlatformTaskDispatcher,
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
