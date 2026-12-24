"""Three-level kill switch: management operations and the dispatch admission gate (M2-T4).

The authoritative freeze STATE lives in ``kill_switch_freezes`` and is read
by :mod:`hecate.execution.governance_revocation`; this module owns the
management side:

- :class:`KillSwitchService` — activate / release one scope, read the
  current state, read the management audit receipts. Operations are
  idempotent per (workspace, operation id), verify the actor against the
  persisted workspace administrator membership, verify that the target
  really belongs to the caller's workspace, and leave one audit receipt per
  performed operation (no-ops included).
- :class:`KillSwitchDispatchGate` — the pre-claim gate the durable worker
  consults before claiming a queued task: a task bound to a frozen scope
  stays queued (no lease, no retry budget spent) and is dispatched by the
  normal recovery gates once the freeze is released.

New-task admission and the wake refusal live in
:mod:`hecate.execution.task_control`.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from hecate.contracts.execution.durable import (
    TaskStateRecord,
    canonical_request_digest,
)
from hecate.execution.governance_revocation import (
    freeze_summary,
    list_workspace_freezes,
    read_freeze_verdict,
    uuid_or_none,
)
from hecate.execution.registry_support import is_workspace_admin, registry_audit
from hecate.execution.task_control import TaskControlError, TaskControlValidationError
from hecate.models.agent import AgentModel
from hecate.models.kill_switch import (
    OPERATION_ID_MAX_LENGTH,
    REASON_MAX_LENGTH,
    KillSwitchAuditModel,
    KillSwitchFreezeModel,
    KillSwitchOperation,
    KillSwitchOutcome,
    KillSwitchScope,
    freeze_target,
)
from hecate.models.workspace import WorkspaceModel

logger = logging.getLogger(__name__)

KILL_SWITCH_RESOURCE = "kill_switch"

_last_performed: datetime = datetime.min.replace(tzinfo=UTC)


def _performed_now() -> datetime:
    """A strictly increasing timestamp within this process.

    Coarse platform clocks (Windows' ~15 ms tick) can stamp two management
    operations with the same instant; the audit page orders by
    ``performed_at`` and must never present a later operation as earlier.
    """

    global _last_performed
    now = datetime.now(UTC)
    if now <= _last_performed:
        now = _last_performed + timedelta(microseconds=1)
    _last_performed = now
    return now


class KillSwitchError(TaskControlError):
    """Base error for kill switch management operations."""


class KillSwitchAuthorizationError(KillSwitchError):
    """The actor is not an active workspace administrator (403 semantics)."""


class KillSwitchTargetNotFoundError(KillSwitchError):
    """Missing/foreign-workspace freeze target (404 semantics)."""


class KillSwitchConflictError(KillSwitchError):
    """An operation id replayed with a different request (409 semantics)."""


@dataclass(frozen=True)
class KillSwitchReceipt:
    """One management operation's receipt: what was asked, what changed, by whom."""

    operation: str
    operation_id: str
    scope: str
    agent_id: uuid.UUID | None
    deployment_id: uuid.UUID | None
    outcome: str
    actor_id: uuid.UUID
    reason: str
    performed_at: datetime
    replayed: bool
    freeze: dict[str, Any] | None

    def to_dict(self) -> dict[str, Any]:
        """Return the whitelisted API projection of the receipt."""
        return {
            "operation": self.operation,
            "operation_id": self.operation_id,
            "scope": self.scope,
            "agent_id": str(self.agent_id) if self.agent_id else None,
            "deployment_id": str(self.deployment_id) if self.deployment_id else None,
            "outcome": self.outcome,
            "actor_id": str(self.actor_id),
            "reason": self.reason,
            "performed_at": self.performed_at.isoformat(),
            "replayed": self.replayed,
            "freeze": self.freeze,
        }


def kill_switch_audit_summary(row: Any) -> dict[str, Any]:
    """Whitelisted projection of one management audit row."""

    return {
        "operation_id": row.operation_id,
        "operation": row.operation.value,
        "scope": row.scope.value,
        "target": row.target,
        "agent_id": str(row.agent_id) if row.agent_id else None,
        "deployment_id": str(row.deployment_id) if row.deployment_id else None,
        "outcome": row.outcome.value,
        "actor_id": str(row.actor_id),
        "reason": row.reason,
        "performed_at": row.performed_at.isoformat() if row.performed_at else None,
    }


def _unverified_status(workspace_id: uuid.UUID, agent_id: uuid.UUID | None, deployment_id: uuid.UUID | None) -> dict:
    return {
        "workspace_id": str(workspace_id),
        "agent_id": str(agent_id) if agent_id else None,
        "deployment_id": str(deployment_id) if deployment_id else None,
        "frozen": None,
        "reason": "revocation_unverified",
        "active_scopes": [],
        "new_tasks_blocked": None,
        "new_actions_blocked": None,
        "freezes": [],
        "unverified": True,
    }


class KillSwitchService:
    """Management surface of the three-level emergency stop (M2-T4).

    ``activate`` / ``release`` are idempotent per (workspace, operation
    id): the same operation replays its recorded receipt, the same id with
    a different request conflicts, activating a frozen target is the no-op
    ``already_active`` and releasing an unfrozen one the no-op
    ``not_frozen``. Every performed operation — no-ops included — leaves one
    audit receipt. Targets must really belong to the caller's workspace: a
    foreign or missing agent/deployment is indistinguishable from a missing
    one. Only an active workspace administrator may operate the switch;
    rejected attempts are audited in the caller's workspace.
    """

    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def activate(
        self,
        *,
        workspace_id: uuid.UUID,
        actor_id: uuid.UUID | None,
        scope: str,
        reason: str,
        operation_id: str,
        agent_id: uuid.UUID | None = None,
        deployment_id: uuid.UUID | None = None,
    ) -> KillSwitchReceipt:
        """Freeze one scope; the freeze is effective once this method returns."""

        return await self._operate(
            KillSwitchOperation.ACTIVATE,
            workspace_id=workspace_id,
            actor_id=actor_id,
            scope=scope,
            reason=reason,
            operation_id=operation_id,
            agent_id=agent_id,
            deployment_id=deployment_id,
        )

    async def release(
        self,
        *,
        workspace_id: uuid.UUID,
        actor_id: uuid.UUID | None,
        scope: str,
        reason: str,
        operation_id: str,
        agent_id: uuid.UUID | None = None,
        deployment_id: uuid.UUID | None = None,
    ) -> KillSwitchReceipt:
        """Release one scope; other active freezes on it stay in effect."""

        return await self._operate(
            KillSwitchOperation.RELEASE,
            workspace_id=workspace_id,
            actor_id=actor_id,
            scope=scope,
            reason=reason,
            operation_id=operation_id,
            agent_id=agent_id,
            deployment_id=deployment_id,
        )

    async def status(
        self,
        workspace_id: uuid.UUID,
        *,
        agent_id: uuid.UUID | None = None,
        deployment_id: uuid.UUID | None = None,
    ) -> dict[str, Any]:
        """The current freeze state of the workspace and of one optional scope pair.

        Read-only. ``frozen`` is the effective verdict for the requested
        scope triple (the workspace's, the agent's and the deployment's
        freezes); ``freezes`` lists every active freeze row of the
        workspace so stacked granularities stay visible. An unreadable
        state is reported as ``unverified`` instead of an empty "not
        frozen" answer.
        """

        if not await self._db.scalar(select(WorkspaceModel.id).where(WorkspaceModel.id == workspace_id)):
            raise KillSwitchTargetNotFoundError("workspace not found")
        if agent_id is not None:
            await self._agent_in_workspace(agent_id, workspace_id)
        if deployment_id is not None:
            owner = await self._deployment_agent(deployment_id, workspace_id)
            if agent_id is not None and agent_id != owner:
                raise KillSwitchTargetNotFoundError("deployment not found for this agent in workspace")
            agent_id = owner
        try:
            rows = await list_workspace_freezes(self._db, workspace_id)
            verdict = await read_freeze_verdict(
                self._db, workspace_id=workspace_id, agent_id=agent_id, deployment_id=deployment_id
            )
        except Exception:  # noqa: BLE001 — the view reports an unreadable state, never a clean one
            logger.warning("kill switch status unreadable for workspace %s", workspace_id, exc_info=True)
            return _unverified_status(workspace_id, agent_id, deployment_id)
        return {
            "workspace_id": str(workspace_id),
            "agent_id": str(agent_id) if agent_id else None,
            "deployment_id": str(deployment_id) if deployment_id else None,
            "frozen": verdict.frozen,
            "reason": verdict.reason,
            "active_scopes": list(verdict.scopes),
            "new_tasks_blocked": verdict.frozen,
            "new_actions_blocked": verdict.frozen,
            "freezes": [freeze_summary(row) for row in rows],
            "unverified": False,
        }

    async def audit_log(self, workspace_id: uuid.UUID, *, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        """Read-only page of management receipts, newest first."""

        if not 1 <= limit <= 200 or offset < 0:
            raise TaskControlValidationError("Invalid kill switch audit pagination")
        base = select(KillSwitchAuditModel).where(
            KillSwitchAuditModel.workspace_id == workspace_id, KillSwitchAuditModel.deleted.is_(False)
        )
        total = (await self._db.execute(select(func.count()).select_from(base.subquery()))).scalar_one()
        rows = (
            (
                await self._db.execute(
                    base.order_by(KillSwitchAuditModel.performed_at.desc(), KillSwitchAuditModel.id)
                    .limit(limit)
                    .offset(offset)
                )
            )
            .scalars()
            .all()
        )
        return {"items": [kill_switch_audit_summary(row) for row in rows], "total": total}

    # -- internals ------------------------------------------------------------

    async def _operate(
        self,
        operation: KillSwitchOperation,
        *,
        workspace_id: uuid.UUID,
        actor_id: uuid.UUID | None,
        scope: str,
        reason: str,
        operation_id: str,
        agent_id: uuid.UUID | None,
        deployment_id: uuid.UUID | None,
    ) -> KillSwitchReceipt:
        reason = reason.strip()
        operation_id = operation_id.strip()
        if not reason:
            raise TaskControlValidationError("reason must be a non-empty string")
        if len(reason) > REASON_MAX_LENGTH:
            raise TaskControlValidationError(f"reason must be at most {REASON_MAX_LENGTH} characters")
        if not operation_id or len(operation_id) > OPERATION_ID_MAX_LENGTH:
            raise TaskControlValidationError(
                f"operation_id must be a non-empty string of at most {OPERATION_ID_MAX_LENGTH} characters"
            )
        try:
            parsed_scope = KillSwitchScope(scope)
        except ValueError as exc:
            raise TaskControlValidationError(f"unknown kill switch scope {scope!r}") from exc
        self._validate_shape(parsed_scope, agent_id, deployment_id)
        if actor_id is None or not await is_workspace_admin(self._db, workspace_id, actor_id):
            await self._reject(
                workspace_id,
                actor_id,
                operation,
                operation_id,
                parsed_scope,
                agent_id,
                deployment_id,
                "operator must be an active workspace administrator",
            )
            raise KillSwitchAuthorizationError("operator must be an active workspace administrator")
        target, owner_agent = await self._resolve_target(
            workspace_id, actor_id, operation, operation_id, parsed_scope, agent_id, deployment_id
        )
        digest = canonical_request_digest(
            {
                "operation": operation.value,
                "scope": parsed_scope.value,
                "workspace_id": str(workspace_id),
                "agent_id": str(agent_id) if agent_id else None,
                "deployment_id": str(deployment_id) if deployment_id else None,
                "reason": reason,
                "actor_id": str(actor_id),
            }
        )
        replay = await self._replayed(workspace_id, operation_id, digest)
        if replay is not None:
            return await self._receipt(replay, workspace_id, replayed=True)
        # Serialize management operations of one workspace on PostgreSQL:
        # the workspace row lock orders concurrent activations and releases
        # so the read-modify-write below never interleaves. SQLite ignores
        # the hint; its single writer plus the target uniqueness constraint
        # keep the row consistent (the race is reconciled below).
        await self._db.execute(select(WorkspaceModel.id).where(WorkspaceModel.id == workspace_id).with_for_update())
        row = await self._row(workspace_id, target, for_update=True)
        now = _performed_now()
        if operation is KillSwitchOperation.ACTIVATE:
            outcome = self._apply_activation(row, operation_id, reason, actor_id, now) if row is not None else None
            if row is None:
                self._db.add(
                    KillSwitchFreezeModel(
                        workspace_id=workspace_id,
                        scope=parsed_scope,
                        target=target,
                        agent_id=agent_id if parsed_scope is KillSwitchScope.AGENT else None,
                        deployment_id=deployment_id if parsed_scope is KillSwitchScope.DEPLOYMENT else None,
                        reason=reason,
                        activated_by=actor_id,
                        activated_at=now,
                        activation_id=operation_id,
                        activation_count=1,
                    )
                )
                outcome = KillSwitchOutcome.ACTIVATED
        else:
            outcome = (
                self._apply_release(row, operation_id, reason, actor_id, now)
                if row is not None
                else KillSwitchOutcome.NOT_FROZEN
            )
        audit = KillSwitchAuditModel(
            workspace_id=workspace_id,
            operation_id=operation_id,
            operation=operation,
            scope=parsed_scope,
            target=target,
            agent_id=owner_agent,
            deployment_id=deployment_id if parsed_scope is KillSwitchScope.DEPLOYMENT else None,
            outcome=outcome,
            actor_id=actor_id,
            reason=reason,
            request_digest=digest,
            performed_at=now,
        )
        self._db.add(audit)
        try:
            await self._db.commit()
        except IntegrityError:
            await self._db.rollback()
            raced = await self._replayed(workspace_id, operation_id, digest)
            if raced is not None:
                # The same operation id landed concurrently: its receipt is
                # the recorded fact.
                return await self._receipt(raced, workspace_id, replayed=True)
            if operation is KillSwitchOperation.ACTIVATE:
                # A concurrent activation of the same target under another
                # operation id won the uniqueness race: this one is the no-op.
                current = await self._row(workspace_id, target)
                if current is not None and current.released_at is None:
                    return await self._record_noop(
                        workspace_id=workspace_id,
                        outcome=KillSwitchOutcome.ALREADY_ACTIVE,
                        operation=operation,
                        operation_id=operation_id,
                        scope=parsed_scope,
                        target=target,
                        owner_agent=owner_agent,
                        deployment_id=deployment_id,
                        actor_id=actor_id,
                        reason=reason,
                        digest=digest,
                    )
            raise
        return await self._receipt(audit, workspace_id, replayed=False)

    @staticmethod
    def _validate_shape(scope: KillSwitchScope, agent_id: uuid.UUID | None, deployment_id: uuid.UUID | None) -> None:
        """A scope may only carry the ids its granularity is defined by."""

        if scope is KillSwitchScope.WORKSPACE:
            if agent_id is not None or deployment_id is not None:
                raise TaskControlValidationError("a workspace freeze takes no agent_id or deployment_id")
        elif scope is KillSwitchScope.AGENT:
            if agent_id is None or deployment_id is not None:
                raise TaskControlValidationError("an agent freeze requires agent_id and no deployment_id")
        elif deployment_id is None or agent_id is not None:
            raise TaskControlValidationError("a deployment freeze requires deployment_id and no agent_id")

    @staticmethod
    def _apply_activation(
        row: KillSwitchFreezeModel, operation_id: str, reason: str, actor: uuid.UUID, now: datetime
    ) -> KillSwitchOutcome:
        if row.released_at is None:
            # Already frozen: the first activation's facts stand; this
            # request is an idempotent no-op and is audited as such.
            return KillSwitchOutcome.ALREADY_ACTIVE
        row.reason = reason
        row.activated_by = actor
        row.activated_at = now
        row.activation_id = operation_id
        row.released_at = None
        row.released_by = None
        row.release_reason = None
        row.release_id = None
        row.activation_count = int(row.activation_count or 0) + 1
        return KillSwitchOutcome.ACTIVATED

    @staticmethod
    def _apply_release(
        row: KillSwitchFreezeModel, operation_id: str, reason: str, actor: uuid.UUID, now: datetime
    ) -> KillSwitchOutcome:
        if row.released_at is not None:
            return KillSwitchOutcome.NOT_FROZEN
        row.released_at = now
        row.released_by = actor
        row.release_reason = reason
        row.release_id = operation_id
        return KillSwitchOutcome.RELEASED

    async def _record_noop(
        self,
        *,
        workspace_id: uuid.UUID,
        outcome: KillSwitchOutcome,
        operation: KillSwitchOperation,
        operation_id: str,
        scope: KillSwitchScope,
        target: str,
        owner_agent: uuid.UUID | None,
        deployment_id: uuid.UUID | None,
        actor_id: uuid.UUID,
        reason: str,
        digest: str,
    ) -> KillSwitchReceipt:
        audit = KillSwitchAuditModel(
            workspace_id=workspace_id,
            operation_id=operation_id,
            operation=operation,
            scope=scope,
            target=target,
            agent_id=owner_agent,
            deployment_id=deployment_id if scope is KillSwitchScope.DEPLOYMENT else None,
            outcome=outcome,
            actor_id=actor_id,
            reason=reason,
            request_digest=digest,
            performed_at=_performed_now(),
        )
        self._db.add(audit)
        try:
            await self._db.commit()
        except IntegrityError:
            await self._db.rollback()
            raced = await self._replayed(workspace_id, operation_id, digest)
            if raced is None:
                raise
            return await self._receipt(raced, workspace_id, replayed=True)
        return await self._receipt(audit, workspace_id, replayed=False)

    async def _reject(
        self,
        workspace_id: uuid.UUID,
        actor_id: uuid.UUID | None,
        operation: KillSwitchOperation,
        operation_id: str,
        scope: KillSwitchScope,
        agent_id: uuid.UUID | None,
        deployment_id: uuid.UUID | None,
        why: str,
    ) -> None:
        """Audit a rejected management attempt in the caller's workspace."""

        try:
            await registry_audit(
                self._db,
                workspace_id=workspace_id,
                action=f"KILL_SWITCH_{operation.value.upper()}_REJECTED",
                resource_type=KILL_SWITCH_RESOURCE,
                resource_id=agent_id or deployment_id,
                detail={
                    "operation_id": operation_id,
                    "scope": scope.value,
                    "agent_id": str(agent_id) if agent_id else None,
                    "deployment_id": str(deployment_id) if deployment_id else None,
                    "reason": why,
                },
                actor=actor_id,
                success=False,
            )
            # The rejection is a recorded fact; commit it before raising so
            # the caller's error handling does not roll the audit back.
            await self._db.commit()
        except Exception:  # noqa: BLE001 — an audit failure never masks the refusal
            await self._db.rollback()
            logger.warning("kill switch rejection audit could not be recorded", exc_info=True)

    async def _resolve_target(
        self,
        workspace_id: uuid.UUID,
        actor_id: uuid.UUID,
        operation: KillSwitchOperation,
        operation_id: str,
        scope: KillSwitchScope,
        agent_id: uuid.UUID | None,
        deployment_id: uuid.UUID | None,
    ) -> tuple[str, uuid.UUID | None]:
        """Verify the target really belongs to the workspace and build its identity."""

        if scope is KillSwitchScope.WORKSPACE:
            if not await self._db.scalar(select(WorkspaceModel.id).where(WorkspaceModel.id == workspace_id)):
                raise KillSwitchTargetNotFoundError("workspace not found")
            return freeze_target(scope, agent_id=None, deployment_id=None), None
        if scope is KillSwitchScope.AGENT:
            agent = await self._db.get(AgentModel, agent_id)
            if agent is None or agent.deleted or agent.workspace_id != workspace_id:
                await self._reject(
                    workspace_id,
                    actor_id,
                    operation,
                    operation_id,
                    scope,
                    agent_id,
                    deployment_id,
                    "target not found in workspace",
                )
                raise KillSwitchTargetNotFoundError(f"agent {agent_id} not found in workspace")
            return freeze_target(scope, agent_id=agent_id, deployment_id=None), agent_id
        from hecate.execution.deployment_registry import DeploymentRegistry

        try:
            deployment = await DeploymentRegistry(self._db).get_for_workspace(deployment_id, workspace_id)
        except Exception as exc:  # noqa: BLE001 — foreign and missing are one answer
            await self._reject(
                workspace_id,
                actor_id,
                operation,
                operation_id,
                scope,
                agent_id,
                deployment_id,
                "target not found in workspace",
            )
            raise KillSwitchTargetNotFoundError(f"deployment {deployment_id} not found in workspace") from exc
        return freeze_target(scope, agent_id=None, deployment_id=deployment_id), deployment.agent_id

    async def _agent_in_workspace(self, agent_id: uuid.UUID, workspace_id: uuid.UUID) -> None:
        agent = await self._db.get(AgentModel, agent_id)
        if agent is None or agent.deleted or agent.workspace_id != workspace_id:
            raise KillSwitchTargetNotFoundError(f"agent {agent_id} not found in workspace")

    async def _deployment_agent(self, deployment_id: uuid.UUID, workspace_id: uuid.UUID) -> uuid.UUID:
        from hecate.execution.deployment_registry import DeploymentNotFoundError, DeploymentRegistry

        try:
            deployment = await DeploymentRegistry(self._db).get_for_workspace(deployment_id, workspace_id)
            return deployment.agent_id
        except DeploymentNotFoundError as exc:
            raise KillSwitchTargetNotFoundError(f"deployment {deployment_id} not found in workspace") from exc

    async def _row(
        self, workspace_id: uuid.UUID, target: str, *, for_update: bool = False
    ) -> KillSwitchFreezeModel | None:
        statement = select(KillSwitchFreezeModel).where(
            KillSwitchFreezeModel.workspace_id == workspace_id,
            KillSwitchFreezeModel.target == target,
            KillSwitchFreezeModel.deleted.is_(False),
        )
        if for_update:
            statement = statement.with_for_update()
        return (await self._db.execute(statement)).scalar_one_or_none()

    async def _replayed(self, workspace_id: uuid.UUID, operation_id: str, digest: str) -> KillSwitchAuditModel | None:
        row = (
            await self._db.execute(
                select(KillSwitchAuditModel).where(
                    KillSwitchAuditModel.workspace_id == workspace_id,
                    KillSwitchAuditModel.operation_id == operation_id,
                    KillSwitchAuditModel.deleted.is_(False),
                )
            )
        ).scalar_one_or_none()
        if row is not None and row.request_digest != digest:
            raise KillSwitchConflictError("operation_id is bound to a different request")
        return row

    async def _receipt(
        self, audit: KillSwitchAuditModel, workspace_id: uuid.UUID, *, replayed: bool
    ) -> KillSwitchReceipt:
        row = await self._row(workspace_id, audit.target)
        return KillSwitchReceipt(
            operation=audit.operation.value,
            operation_id=audit.operation_id,
            scope=audit.scope.value,
            agent_id=audit.agent_id,
            deployment_id=audit.deployment_id,
            outcome=audit.outcome.value,
            actor_id=audit.actor_id,
            reason=audit.reason,
            performed_at=audit.performed_at,
            replayed=replayed,
            freeze=freeze_summary(row) if row is not None else None,
        )


class KillSwitchDispatchGate:
    """Pre-claim admission for the durable worker (M2-T4 drain).

    The worker consults the gate before claiming a queued task. A task
    bound to a frozen scope is left queued — no lease, no ``dispatch_starts``
    churn, no retry budget spent — and the first worker cycle after the
    release dispatches it through the normal recovery gates (authorization,
    approval, lease). An unreadable freeze state also holds the task (fail
    closed) without counting a failure; a task without workspace
    attribution is not this gate's to judge (the dispatcher's own
    attribution check refuses it).
    """

    def __init__(self, store: Any, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._store = store
        self._session_factory = session_factory

    async def __call__(self, record: TaskStateRecord) -> bool:
        """``True`` when the task may be claimed; ``False`` holds it queued."""

        payload = await asyncio.to_thread(self._store.get_task_input, record.task_ref) or {}
        workspace_id = uuid_or_none(payload.get("workspace_id")) or uuid_or_none(
            (record.extra or {}).get("workspace_id")
        )
        if workspace_id is None:
            return True
        try:
            async with self._session_factory() as db:
                verdict = await read_freeze_verdict(
                    db,
                    workspace_id=workspace_id,
                    agent_id=uuid_or_none(payload.get("agent_id")),
                    deployment_id=uuid_or_none(payload.get("deployment_id")),
                )
        except Exception:  # noqa: BLE001 — an unreadable state holds the task, never runs it
            logger.warning("kill switch gate could not read the freeze state for task %s", record.task_ref.id)
            return False
        if verdict.frozen:
            logger.info("task %s held queued: %s active", record.task_ref.id, verdict.reason)
            return False
        return True
