"""Current identity decisions for platform-owned durable execution."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from uuid import UUID

from hecate_durable.storage.models import TaskStateRow
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.contracts.execution.durable import InvalidTaskTransitionError, TaskLifecycleState, TaskStateRecord
from hecate.execution.governance_revocation import uuid_or_none
from hecate.execution.principal_status import (
    SPONSOR_ROLES,
    AuthorityState,
    PrincipalAuthoritySnapshot,
    read_principal_authority,
)
from hecate.models.agent_deployment import AgentDeploymentModel
from hecate.models.agent_principal import AgentPrincipalModel, PrincipalLifecycle
from hecate.models.run import RunModel
from hecate.models.task import TaskModel
from hecate.models.workspace_member import WorkspaceRole

if TYPE_CHECKING:
    from hecate_durable.storage import SqlDurableStore
    from hecate_durable.storage.lease import LeaseHandle

logger = logging.getLogger(__name__)
_MAX_OBSERVATION_AGE = timedelta(minutes=1)
UNVERIFIED = "revocation_unverified"


@dataclass(frozen=True, slots=True)
class WakeAuthority:
    """An identity decision that either permits further checks, holds or terminates."""

    reason: str | None = None
    revoked: bool = False


def _decide(facts: PrincipalAuthoritySnapshot, *, initiator_required: bool, now: datetime) -> WakeAuthority:
    states = {"principal": facts.principal_state, "sponsor": facts.sponsor_state}
    if initiator_required:
        states["initiator"] = facts.initiator_state
    for subject, state in states.items():
        if state is AuthorityState.REVOKED:
            return WakeAuthority(f"{subject}_revoked", revoked=True)
    for subject, state in states.items():
        if state is AuthorityState.SUSPENDED:
            return WakeAuthority(f"{subject}_suspended")
    if any(code.endswith("_evidence_expired") for code in facts.reason_codes):
        return WakeAuthority("identity_evidence_expired")
    if "authority_unavailable" in facts.reason_codes:
        return WakeAuthority(UNVERIFIED)
    for subject, state in states.items():
        if state is not AuthorityState.ACTIVE:
            return WakeAuthority(f"{subject}_unverified")
    if facts.sponsor_user_id is None or facts.sponsor_role not in SPONSOR_ROLES:
        return WakeAuthority("sponsor_membership_unverified")
    observed = facts.observed_at
    expires = facts.valid_until
    if observed.utcoffset() is None or expires is None or expires.utcoffset() is None:
        return WakeAuthority(UNVERIFIED)
    if observed > now or now - observed > _MAX_OBSERVATION_AGE or now >= expires:
        return WakeAuthority("identity_evidence_expired")
    if initiator_required and facts.initiator_role not in (WorkspaceRole.EDITOR, WorkspaceRole.ADMIN):
        return WakeAuthority("initiator_role_insufficient")
    return WakeAuthority()


async def read_task_authority(
    db: AsyncSession,
    *,
    workspace_id: UUID,
    task_id: UUID,
    run_id: UUID | None = None,
) -> WakeAuthority:
    """Resolve the original identity binding and re-read current authority.

    The original attempt is the identity anchor. A successor may hold the
    lease, but using it cannot change the initiator, principal or deployment.
    This decision is only the identity layer of the execution checks.
    """
    try:
        task = (
            await db.execute(
                select(TaskModel.initiator_ref, TaskModel.issuer_domain).where(
                    TaskModel.id == task_id, TaskModel.workspace_id == workspace_id, TaskModel.deleted.is_(False)
                )
            )
        ).one_or_none()
        if task is None:
            return WakeAuthority(UNVERIFIED)
        run_query = select(
            RunModel.id,
            RunModel.issuer_domain,
            RunModel.deployment_id,
            RunModel.identity_chain,
            RunModel.execution_snapshot,
            RunModel.deleted,
        ).where(RunModel.task_id == task_id, RunModel.workspace_id == workspace_id)
        original = (await db.execute(run_query.order_by(RunModel.attempt_no).limit(1))).one_or_none()
        if original is None or original.deleted:
            return WakeAuthority(UNVERIFIED)
        if run_id is not None and original.id != run_id:
            current = (await db.execute(run_query.where(RunModel.id == run_id))).one_or_none()
            if (
                current is None
                or current.deleted
                or current.deployment_id != original.deployment_id
                or current.issuer_domain != original.issuer_domain
                or any(
                    current.identity_chain.get(name) != original.identity_chain.get(name)
                    for name in ("initiator", "principal_id")
                )
            ):
                return WakeAuthority(UNVERIFIED)
        deployment = (
            await db.execute(
                select(AgentDeploymentModel.agent_id).where(
                    AgentDeploymentModel.id == original.deployment_id,
                    AgentDeploymentModel.workspace_id == workspace_id,
                    AgentDeploymentModel.deleted.is_(False),
                )
            )
        ).scalar_one_or_none()
        if deployment is None:
            return WakeAuthority(UNVERIFIED)
        principal = (
            await db.execute(
                select(
                    AgentPrincipalModel.id,
                    AgentPrincipalModel.lifecycle,
                    AgentPrincipalModel.deleted,
                    AgentPrincipalModel.sponsor_bound_at,
                    AgentPrincipalModel.identity_provider,
                    AgentPrincipalModel.idp_subject,
                ).where(
                    AgentPrincipalModel.agent_id == deployment,
                    AgentPrincipalModel.workspace_id == workspace_id,
                )
            )
        ).one_or_none()
        chain = original.identity_chain
        protected = (original.execution_snapshot or {}).get("authorization_snapshot") is not None
        legacy = principal is not None and not (
            protected
            or principal.sponsor_bound_at is not None
            or principal.identity_provider is not None
            or principal.idp_subject is not None
        )
        if (
            principal is None
            or str(principal.id) != chain.get("principal_id")
            or any(task.initiator_ref.get(name) != chain.get(name) for name in ("initiator", "principal_id"))
        ):
            return WakeAuthority(UNVERIFIED)
        if principal.deleted or principal.lifecycle is PrincipalLifecycle.REVOKED:
            return WakeAuthority("principal_revoked", revoked=True)
        if legacy:
            # HECA-36 leaves preexisting, ungoverned principals unbound.
            # Explicit grants and enterprise bindings always use live authority.
            if principal.lifecycle is PrincipalLifecycle.SUSPENDED:
                return WakeAuthority("principal_suspended")
            return WakeAuthority()
        initiator = uuid_or_none(chain.get("initiator"))
        if initiator is None and (
            chain.get("initiator") is not None
            or not await _has_system_trigger(db, task.issuer_domain, task_id, workspace_id, original.id, chain)
        ):
            return WakeAuthority("initiator_unverified")
        facts = await read_principal_authority(
            db, workspace_id=workspace_id, agent_id=deployment, principal_id=principal.id, initiator_user_id=initiator
        )
        if (facts.workspace_id, facts.agent_id, facts.principal_id, facts.initiator_user_id) != (
            workspace_id,
            deployment,
            principal.id,
            initiator,
        ):
            return WakeAuthority(UNVERIFIED)
        verdict = _decide(facts, initiator_required=initiator is not None, now=datetime.now(UTC))
        if verdict.reason is not None:
            logger.info("Task %s authority decision %s (facts %s)", task_id, verdict.reason, facts.reason_codes)
        return verdict
    except Exception:  # noqa: BLE001 — authority errors hold execution
        logger.warning("Could not verify authority for task %s", task_id)
        return WakeAuthority(UNVERIFIED)


async def _has_system_trigger(
    db: AsyncSession,
    issuer: str,
    task_id: UUID,
    workspace_id: UUID,
    original_run_id: UUID,
    identity: dict[str, object],
) -> bool:
    # Submission only persists these stamps for the trusted scheduler or event entry.
    payload = await db.scalar(
        select(TaskStateRow.input_payload).where(
            TaskStateRow.task_issuer == issuer,
            TaskStateRow.task_id == str(task_id),
            TaskStateRow.workspace_id == str(workspace_id),
        )
    )
    return bool(
        isinstance(payload, dict)
        and payload.get("platform_run_id") == str(original_run_id)
        and payload.get("identity_chain") == identity
        and (payload.get("event_trigger") or payload.get("schedule_trigger"))
    )


async def fail_revoked_task(
    store: SqlDurableStore, record: TaskStateRecord, verdict: WakeAuthority, *, lease: LeaseHandle | None = None
) -> bool:
    """Fail the current task revision without settling or rewriting its actions."""
    if not verdict.revoked or verdict.reason is None:
        raise ValueError("an authoritative revocation is required")
    task_ref = record.task_ref
    run_ref = await asyncio.to_thread(store.run_for_task, task_ref)
    outcome = {"status": "failed", "content": "", "error": verdict.reason, "error_category": verdict.reason}
    try:
        await asyncio.to_thread(
            store.apply_task_state,
            task_ref,
            TaskLifecycleState.FAILED,
            expected_revision=record.revision,
            extra_update={"last_error": verdict.reason, "result": outcome},
            event_run_ref=run_ref,
            terminal_payload=outcome if run_ref is not None else None,
            lease=lease,
        )
    except (InvalidTaskTransitionError, ValueError):
        return False
    logger.info("Task %s stopped on authority decision %s", task_ref.id, verdict.reason)
    return True
