"""Current identity decisions for platform-owned durable execution."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from importlib import import_module
from typing import TYPE_CHECKING, Protocol, cast
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.contracts.execution.durable import InvalidTaskTransitionError, TaskLifecycleState, TaskStateRecord
from hecate.execution.governance_revocation import uuid_or_none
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


class _AuthorityFacts(Protocol):
    """Identity provider attributes consumed at the durable execution boundary."""

    workspace_id: UUID
    agent_id: UUID
    principal_id: UUID
    initiator_user_id: UUID | None
    sponsor_user_id: UUID | None
    principal_state: str
    initiator_state: str
    sponsor_state: str
    initiator_role: str | None
    sponsor_role: str | None
    observed_at: datetime
    valid_until: datetime | None


class AuthorityReader(Protocol):
    """Read authoritative identity facts for a server-owned task binding."""

    async def __call__(
        self,
        db: AsyncSession,
        *,
        workspace_id: UUID,
        agent_id: UUID,
        principal_id: UUID,
        initiator_user_id: UUID | None,
    ) -> _AuthorityFacts: ...


@dataclass(frozen=True, slots=True)
class WakeAuthority:
    """An identity decision that either permits further checks, holds or terminates."""

    reason: str | None = None
    revoked: bool = False


def _production_reader() -> AuthorityReader | None:
    # Phase one can run while HECA-36 owns and delivers the authority module.
    # A missing reader must hold any task admitted with a protected grant.
    name = "hecate.execution.principal_status"
    try:
        return cast(AuthorityReader, import_module(name).read_principal_authority)
    except ModuleNotFoundError as exc:
        if exc.name != name:
            raise
        return None


def _decide(facts: _AuthorityFacts, *, initiator_required: bool, now: datetime) -> WakeAuthority:
    states = {"principal": facts.principal_state, "sponsor": facts.sponsor_state}
    if initiator_required:
        states["initiator"] = facts.initiator_state
    for subject, state in states.items():
        if state == "revoked":
            return WakeAuthority(f"{subject}_revoked", revoked=True)
    for subject, state in states.items():
        if state == "suspended":
            return WakeAuthority(f"{subject}_suspended")
        if state != "active":
            return WakeAuthority(f"{subject}_unverified")
    if facts.sponsor_user_id is None or facts.sponsor_role not in set(WorkspaceRole):
        return WakeAuthority("sponsor_membership_unverified")
    observed = facts.observed_at
    expires = facts.valid_until
    if observed.utcoffset() is None or (expires is not None and expires.utcoffset() is None):
        return WakeAuthority(UNVERIFIED)
    if observed > now or now - observed > _MAX_OBSERVATION_AGE or (expires is not None and now >= expires):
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
    verified_system_trigger: bool = False,
    reader: AuthorityReader | None = None,
) -> WakeAuthority:
    """Resolve the original identity binding and re-read current authority.

    The original attempt is the identity anchor. A successor may hold the
    lease, but using it cannot change the initiator, principal or deployment.
    This decision is only the identity layer of the execution checks.
    """
    try:
        task = (
            await db.execute(
                select(TaskModel.initiator_ref).where(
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
                select(AgentPrincipalModel.id, AgentPrincipalModel.lifecycle).where(
                    AgentPrincipalModel.agent_id == deployment,
                    AgentPrincipalModel.workspace_id == workspace_id,
                    AgentPrincipalModel.deleted.is_(False),
                )
            )
        ).one_or_none()
        chain = original.identity_chain
        principal_bound = principal is not None and str(principal.id) == chain.get("principal_id")
        if principal_bound and principal.lifecycle is PrincipalLifecycle.REVOKED:
            return WakeAuthority("principal_revoked", revoked=True)
        provider = reader or _production_reader()
        protected = (original.execution_snapshot or {}).get("authorization_snapshot") is not None
        if provider is None and principal_bound and principal.lifecycle is PrincipalLifecycle.SUSPENDED:
            return WakeAuthority("principal_suspended")
        if provider is None and not protected:
            # The pre-M3 legacy scope keeps its existing execution policy.
            return WakeAuthority()
        if (
            provider is None
            or principal is None
            or str(principal.id) != chain.get("principal_id")
            or any(task.initiator_ref.get(name) != chain.get(name) for name in ("initiator", "principal_id"))
        ):
            return WakeAuthority(UNVERIFIED)
        initiator = uuid_or_none(chain.get("initiator"))
        if initiator is None and (chain.get("initiator") is not None or not verified_system_trigger):
            return WakeAuthority("initiator_unverified")
        facts = await provider(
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
        if not verdict.revoked and principal.lifecycle is PrincipalLifecycle.SUSPENDED:
            return WakeAuthority("principal_suspended")
        return verdict
    except Exception:  # noqa: BLE001 — authority errors hold execution
        logger.warning("Could not verify authority for task %s", task_id)
        return WakeAuthority(UNVERIFIED)


def verified_system_trigger(payload: dict[str, object]) -> bool:
    """Recognize trusted event or scheduler stamps from the stored submission."""
    return bool(payload.get("event_trigger") or payload.get("schedule_trigger"))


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
