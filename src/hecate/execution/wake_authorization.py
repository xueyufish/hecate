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
    if (
        initiator_required
        and facts.initiator_state is AuthorityState.ACTIVE
        and facts.initiator_role
        not in (
            WorkspaceRole.EDITOR,
            WorkspaceRole.ADMIN,
        )
    ):
        return WakeAuthority("initiator_role_insufficient")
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
                or current.identity_chain != original.identity_chain
            ):
                return WakeAuthority(UNVERIFIED)
        deployment = (
            await db.execute(
                select(AgentDeploymentModel.agent_id, AgentDeploymentModel.issuer_domain).where(
                    AgentDeploymentModel.id == original.deployment_id,
                    AgentDeploymentModel.workspace_id == workspace_id,
                    AgentDeploymentModel.deleted.is_(False),
                )
            )
        ).one_or_none()
        if deployment is None:
            return WakeAuthority(UNVERIFIED)
        principal = (
            await db.execute(
                select(
                    AgentPrincipalModel.id,
                    AgentPrincipalModel.lifecycle,
                    AgentPrincipalModel.deleted,
                ).where(
                    AgentPrincipalModel.agent_id == deployment.agent_id,
                    AgentPrincipalModel.workspace_id == workspace_id,
                )
            )
        ).one_or_none()
        chain = original.identity_chain
        if (
            principal is None
            or str(principal.id) != chain.get("principal_id")
            or task.initiator_ref != chain
            or (chain.get("workload") or {}).get("deployment")
            != {"kind": "deployment", "issuer_domain": deployment.issuer_domain, "id": str(original.deployment_id)}
        ):
            return WakeAuthority(UNVERIFIED)
        if principal.deleted or principal.lifecycle is PrincipalLifecycle.REVOKED:
            return WakeAuthority("principal_revoked", revoked=True)
        initiator = uuid_or_none(chain.get("initiator"))
        source = WakeAuthority()
        if initiator is None:
            source = (
                WakeAuthority("initiator_unverified")
                if chain.get("initiator") is not None
                else await _system_trigger_authority(db, task.issuer_domain, task_id, workspace_id, original.id, chain)
            )
        facts = await read_principal_authority(
            db,
            workspace_id=workspace_id,
            agent_id=deployment.agent_id,
            principal_id=principal.id,
            initiator_user_id=initiator,
        )
        if (facts.workspace_id, facts.agent_id, facts.principal_id, facts.initiator_user_id) != (
            workspace_id,
            deployment.agent_id,
            principal.id,
            initiator,
        ):
            return WakeAuthority(UNVERIFIED)
        verdict = _decide(facts, initiator_required=initiator is not None, now=datetime.now(UTC))
        if not verdict.revoked and (source.revoked or source.reason is not None):
            verdict = source
        if verdict.reason is not None:
            logger.info("Task %s authority decision %s (facts %s)", task_id, verdict.reason, facts.reason_codes)
        return verdict
    except Exception:  # noqa: BLE001 — authority errors hold execution
        logger.warning("Could not verify authority for task %s", task_id)
        return WakeAuthority(UNVERIFIED)


async def _system_trigger_authority(
    db: AsyncSession,
    issuer: str,
    task_id: UUID,
    workspace_id: UUID,
    original_run_id: UUID,
    identity: dict[str, object],
) -> WakeAuthority:
    payload = await _durable_input(db, issuer, task_id, workspace_id)
    if (
        payload is None
        or payload.get("platform_run_id") != str(original_run_id)
        or payload.get("identity_chain") != identity
    ):
        return WakeAuthority("initiator_unverified")
    if payload.get("event_trigger") or payload.get("schedule_trigger"):
        return WakeAuthority()

    # Workflow and agent-child adapters stamp their own durable submissions.
    # Keep the child's system identity and verify the parent that authorized it.
    workflow = payload.get("workflow_parent")
    stamp = workflow or payload.get("agent_child_parent")
    parent_ref = stamp.get("task_ref") if isinstance(stamp, dict) else None
    if (
        not isinstance(parent_ref, dict)
        or parent_ref.get("kind") != "task"
        or parent_ref.get("issuer_domain") != issuer
    ):
        return WakeAuthority("initiator_unverified")
    parent_id = uuid_or_none(parent_ref.get("id"))
    if parent_id is None or parent_id == task_id:
        return WakeAuthority("initiator_unverified")
    parent = await _durable_input(db, issuer, parent_id, workspace_id)
    if (
        parent is None
        or parent.get("workflow_parent") is not None
        or parent.get("agent_child_parent") is not None
        or not isinstance(parent.get("workflow") if workflow else parent.get("controller"), dict)
    ):
        return WakeAuthority("initiator_unverified")
    parent_run_id = uuid_or_none(parent.get("platform_run_id"))
    if parent_run_id is None:
        return WakeAuthority("initiator_unverified")
    return await read_task_authority(db, workspace_id=workspace_id, task_id=parent_id, run_id=parent_run_id)


async def _durable_input(db: AsyncSession, issuer: str, task_id: UUID, workspace_id: UUID) -> dict[str, object] | None:
    payload = await db.scalar(
        select(TaskStateRow.input_payload).where(
            TaskStateRow.task_issuer == issuer,
            TaskStateRow.task_id == str(task_id),
            TaskStateRow.workspace_id == str(workspace_id),
        )
    )
    return payload if isinstance(payload, dict) else None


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
