"""Single-writer registration service for agent principals (plan step4).

All reads and writes of ``agent_principals`` go through this module: other
domains must not import the model directly (enforced by
``tests/test_layering_domain.py::TestDeploymentRegistryTablesAreExecutionOwned``).
The owner must resolve to a live organization and an active user; persona
strings never create or stand in for a principal. Agents without mappable
governance data are recorded as governance-pending audit rows instead of
being silently auto-mapped.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.core.config import settings
from hecate.execution.principal_status import SPONSOR_ROLES, AuthorityState, read_principal_authority
from hecate.execution.registry_support import registry_audit, require_workspace
from hecate.models.agent import AgentModel
from hecate.models.agent_principal import AgentPrincipalModel, PrincipalLifecycle
from hecate.models.organization import OrganizationModel
from hecate.models.user import UserModel
from hecate.models.workspace_member import WorkspaceMemberModel, WorkspaceRole

_ALLOWED_TRANSITIONS: dict[PrincipalLifecycle, set[PrincipalLifecycle]] = {
    PrincipalLifecycle.ACTIVE: {PrincipalLifecycle.SUSPENDED, PrincipalLifecycle.REVOKED},
    PrincipalLifecycle.SUSPENDED: {PrincipalLifecycle.ACTIVE, PrincipalLifecycle.REVOKED},
    # Revocation is terminal; a future replacement flow must explicitly preserve history.
    PrincipalLifecycle.REVOKED: set(),
}


class PrincipalRegistryError(Exception):
    """Base error for principal registration failures."""


class PrincipalNotFoundError(PrincipalRegistryError):
    """Raised for missing principals and cross-workspace reads alike."""


class PrincipalValidationError(PrincipalRegistryError):
    """Raised when owner/organization references do not resolve."""


class PrincipalTransitionError(PrincipalRegistryError):
    """Raised on lifecycle transitions the state machine forbids."""


@dataclass(frozen=True, slots=True)
class VerifiedWorkloadBinding:
    """Workload evidence supplied by the trusted identity composition root."""

    issuer: str
    subject: str
    organization_id: uuid.UUID
    workspace_id: uuid.UUID
    agent_id: uuid.UUID
    valid_until: datetime


class PrincipalRegistry:
    """The only writer of ``agent_principals``."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def register(
        self,
        agent_id: uuid.UUID,
        organization_id: uuid.UUID,
        owner_user_id: uuid.UUID,
        *,
        workspace_id: uuid.UUID | None = None,
        registered_by: uuid.UUID | None = None,
        identity_provider: str | None = None,
        idp_subject: str | None = None,
        workload: VerifiedWorkloadBinding | None = None,
    ) -> AgentPrincipalModel:
        """Bind one agent to a resolvable responsibility subject.

        The agent must exist and must not already carry a live principal;
        the organization and owner must resolve (owner to an active user).
        ``workspace_id`` defaults to the agent's own workspace.
        """
        agent = (
            await self._session.execute(
                select(AgentModel)
                .where(AgentModel.id == agent_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if agent is None or agent.deleted:
            raise PrincipalNotFoundError(f"agent {agent_id} not found")
        effective_workspace = workspace_id or agent.workspace_id
        if effective_workspace != agent.workspace_id:
            raise PrincipalNotFoundError(f"agent {agent_id} not found in workspace")
        try:
            workspace = await require_workspace(self._session, effective_workspace)
        except ValueError as exc:
            raise PrincipalNotFoundError("workspace not found") from exc

        organization = await self._session.get(OrganizationModel, organization_id)
        if organization is None or organization.deleted:
            raise PrincipalValidationError(f"organization {organization_id} does not resolve")
        if workspace.org_id != organization.id:
            raise PrincipalValidationError("organization does not belong to the agent workspace")
        owner = await self._session.get(UserModel, owner_user_id)
        if owner is None or owner.deleted or not owner.active:
            raise PrincipalValidationError(f"owner user {owner_user_id} does not resolve to an active user")
        member = (
            await self._session.execute(
                select(WorkspaceMemberModel).where(
                    WorkspaceMemberModel.workspace_id == workspace.id,
                    WorkspaceMemberModel.user_id == owner.id,
                    WorkspaceMemberModel.deleted.is_(False),
                )
            )
        ).scalar_one_or_none()
        if organization.owner_id != owner.id and member is None:
            raise PrincipalValidationError("owner does not belong to the organization/workspace")
        if (identity_provider is None) != (idp_subject is None) or identity_provider == "" or idp_subject == "":
            raise PrincipalValidationError("identity_provider and idp_subject must be provided together")
        if identity_provider is not None or idp_subject is not None:
            raise PrincipalValidationError("external identity requires verified workload evidence")

        now = datetime.now(UTC)
        if registered_by is not None:
            await self._require_sponsor_and_actor(effective_workspace, organization_id, owner_user_id, registered_by)
            now = datetime.now(UTC)
        if workload is not None:
            if registered_by is None:
                raise PrincipalValidationError("enterprise registration requires a workspace administrator")
            self._check_workload(workload, effective_workspace, organization_id, agent_id, now)

        existing = (
            await self._session.execute(select(AgentPrincipalModel).where(AgentPrincipalModel.agent_id == agent_id))
        ).scalar_one_or_none()
        if existing is not None:
            await self._audit(
                workspace_id=effective_workspace,
                actor=registered_by,
                action="AGENT_PRINCIPAL_CONFLICT",
                resource_id=existing.id,
                detail={"reason": "principal_already_bound"},
                success=False,
            )
            raise PrincipalValidationError(f"agent {agent_id} already has a live principal")

        principal = AgentPrincipalModel(
            agent_id=agent_id,
            workspace_id=effective_workspace,
            organization_id=organization_id,
            owner_user_id=owner_user_id,
            lifecycle=PrincipalLifecycle.ACTIVE,
            identity_provider=workload.issuer if workload else None,
            idp_subject=workload.subject if workload else None,
            idp_valid_until=workload.valid_until if workload else None,
            sponsor_bound_at=now if registered_by is not None else None,
            registered_by=registered_by,
        )
        try:
            async with self._session.begin_nested():
                self._session.add(principal)
                await self._session.flush()
        except IntegrityError:
            await self._audit(
                workspace_id=effective_workspace,
                actor=registered_by,
                action="AGENT_PRINCIPAL_CONFLICT",
                resource_id=agent_id,
                detail={"reason": "identity_binding_conflict"},
                success=False,
            )
            raise PrincipalValidationError("principal or workload is already bound") from None
        await self._audit(
            workspace_id=effective_workspace,
            actor=registered_by,
            action="AGENT_PRINCIPAL_REGISTERED",
            resource_id=principal.id,
            detail={
                "agent_id": str(agent_id),
                "organization_id": str(organization_id),
                "owner_user_id": str(owner_user_id),
                "enterprise_identity": "verified" if workload else "none",
            },
        )
        return principal

    async def transition(
        self,
        principal_id: uuid.UUID,
        to_lifecycle: PrincipalLifecycle,
        *,
        workspace_id: uuid.UUID,
        actor_id: uuid.UUID | None = None,
    ) -> AgentPrincipalModel:
        """Apply one explicit lifecycle transition; revocation is terminal."""
        principal = await self.get_for_workspace(principal_id, workspace_id, for_update=True)
        if to_lifecycle not in _ALLOWED_TRANSITIONS[principal.lifecycle]:
            raise PrincipalTransitionError(
                f"transition {principal.lifecycle.value} -> {to_lifecycle.value} is not allowed"
            )
        if to_lifecycle is PrincipalLifecycle.ACTIVE:
            if principal.sponsor_bound_at is None:
                raise PrincipalTransitionError("activation requires a verified sponsor binding")
            if actor_id is None:
                raise PrincipalTransitionError("activation requires explicit administrator authorization")
            await self._require_sponsor_and_actor(
                workspace_id, principal.organization_id, principal.owner_user_id, actor_id
            )
            if (principal.identity_provider is not None or principal.idp_subject is not None) and (
                not principal.identity_provider
                or not principal.idp_subject
                or principal.idp_valid_until is None
                or self._utc(principal.idp_valid_until) <= datetime.now(UTC)
            ):
                raise PrincipalTransitionError("workload evidence has expired")
        previous = principal.lifecycle
        principal.lifecycle = to_lifecycle
        principal.lifecycle_changed_at = datetime.now(UTC)
        await self._session.flush()
        await self._audit(
            workspace_id=principal.workspace_id,
            actor=actor_id,
            action="AGENT_PRINCIPAL_TRANSITION",
            resource_id=principal.id,
            detail={"from": previous.value, "to": to_lifecycle.value, "agent_id": str(principal.agent_id)},
        )
        return principal

    async def get_for_workspace(
        self, principal_id: uuid.UUID, workspace_id: uuid.UUID, *, for_update: bool = False
    ) -> AgentPrincipalModel:
        """Workspace-scoped read; missing and foreign rows are indistinguishable."""
        stmt = select(AgentPrincipalModel).where(
            AgentPrincipalModel.id == principal_id,
            AgentPrincipalModel.workspace_id == workspace_id,
            AgentPrincipalModel.deleted.is_(False),
        )
        if for_update:
            stmt = stmt.with_for_update()
        principal = (await self._session.execute(stmt.execution_options(populate_existing=True))).scalar_one_or_none()
        if principal is None or principal.deleted or principal.workspace_id != workspace_id:
            raise PrincipalNotFoundError(f"principal {principal_id} not found in workspace")
        return principal

    async def get_active_for_agent(
        self, agent_id: uuid.UUID, *, for_update: bool = False
    ) -> AgentPrincipalModel | None:
        """Live principal of an agent, whatever its lifecycle; ``None`` if unregistered."""
        stmt = select(AgentPrincipalModel).where(
            AgentPrincipalModel.agent_id == agent_id, AgentPrincipalModel.deleted.is_(False)
        )
        if for_update:
            stmt = stmt.with_for_update()
        return (await self._session.execute(stmt.execution_options(populate_existing=True))).scalar_one_or_none()

    async def replace_sponsor(
        self, principal_id: uuid.UUID, *, workspace_id: uuid.UUID, sponsor_id: uuid.UUID, actor_id: uuid.UUID
    ) -> AgentPrincipalModel:
        """Explicitly approve a new sponsor or enroll a legacy sponsor."""
        principal = await self.get_for_workspace(principal_id, workspace_id, for_update=True)
        if principal.lifecycle is PrincipalLifecycle.REVOKED:
            raise PrincipalTransitionError("revoked principal cannot be rebound")
        await self._require_sponsor_and_actor(workspace_id, principal.organization_id, sponsor_id, actor_id)
        previous = principal.owner_user_id
        principal.owner_user_id = sponsor_id
        principal.sponsor_bound_at = datetime.now(UTC)
        await self._session.flush()
        await self._audit(
            workspace_id=workspace_id,
            actor=actor_id,
            action="AGENT_PRINCIPAL_SPONSOR_BOUND",
            resource_id=principal.id,
            detail={"previous_sponsor": str(previous), "sponsor": str(sponsor_id)},
        )
        return principal

    async def bind_workload(
        self,
        principal_id: uuid.UUID,
        *,
        workspace_id: uuid.UUID,
        actor_id: uuid.UUID,
        workload: VerifiedWorkloadBinding,
        allow_rebind: bool = False,
    ) -> AgentPrincipalModel:
        """Refresh the evidence or make an authorized, audited mapping change."""
        principal = await self.get_for_workspace(principal_id, workspace_id, for_update=True)
        if principal.lifecycle is PrincipalLifecycle.REVOKED:
            raise PrincipalTransitionError("revoked principal cannot be rebound")
        await self._require_human(workspace_id, principal.organization_id, actor_id, admin=True)
        self._check_workload(workload, workspace_id, principal.organization_id, principal.agent_id, datetime.now(UTC))
        previous = (principal.identity_provider, principal.idp_subject)
        changing = previous != (workload.issuer, workload.subject)
        if changing and not allow_rebind:
            raise PrincipalValidationError("identity mapping change requires explicit authorization")
        try:
            async with self._session.begin_nested():
                principal.identity_provider = workload.issuer
                principal.idp_subject = workload.subject
                principal.idp_valid_until = workload.valid_until
                await self._session.flush()
        except IntegrityError:
            await self._audit(
                workspace_id=workspace_id,
                actor=actor_id,
                action="AGENT_PRINCIPAL_CONFLICT",
                resource_id=principal_id,
                detail={"reason": "identity_binding_conflict"},
                success=False,
            )
            raise PrincipalValidationError("workload is already bound") from None
        await self._audit(
            workspace_id=workspace_id,
            actor=actor_id,
            action="AGENT_PRINCIPAL_WORKLOAD_BOUND" if changing else "AGENT_PRINCIPAL_WORKLOAD_REFRESHED",
            resource_id=principal_id,
            detail={"agent_id": str(workload.agent_id)},
        )
        return principal

    async def resolve_workload(self, workload: VerifiedWorkloadBinding) -> uuid.UUID:
        """Resolve verified workload evidence to its live tenant principal."""
        principal = AgentPrincipalModel
        principal_id = await self._session.scalar(
            select(principal.id)
            .where(
                principal.agent_id == workload.agent_id,
                principal.workspace_id == workload.workspace_id,
                principal.organization_id == workload.organization_id,
                principal.identity_provider == workload.issuer,
                principal.idp_subject == workload.subject,
                principal.idp_valid_until.is_not(None),
            )
            .with_for_update()
        )
        if principal_id is None:
            raise PrincipalNotFoundError("enterprise principal binding not found")
        snapshot = await read_principal_authority(
            self._session,
            workspace_id=workload.workspace_id,
            agent_id=workload.agent_id,
            principal_id=principal_id,
            initiator_user_id=None,
        )
        if (
            snapshot.principal_state is not AuthorityState.ACTIVE
            or snapshot.sponsor_state is not AuthorityState.ACTIVE
            or workload.valid_until <= snapshot.observed_at
        ):
            raise PrincipalValidationError("enterprise principal authority unavailable")
        return principal_id

    async def activation_denials(self, agent_id: uuid.UUID, workspace_id: uuid.UUID) -> tuple[str, ...]:
        """Lock live authority rows through the caller's deployment transaction."""
        principal = await self.get_active_for_agent(agent_id, for_update=True)
        if principal is None or principal.workspace_id != workspace_id:
            return ("principal_missing",)
        if principal.lifecycle is not PrincipalLifecycle.ACTIVE:
            return (f"principal_{principal.lifecycle.value}",)
        await self._lock_human(workspace_id, principal.owner_user_id)
        snapshot = await read_principal_authority(
            self._session,
            workspace_id=workspace_id,
            agent_id=agent_id,
            principal_id=principal.id,
            initiator_user_id=None,
        )
        if snapshot.principal_state is AuthorityState.ACTIVE and snapshot.sponsor_state is AuthorityState.ACTIVE:
            return ()
        return tuple(code for code in snapshot.reason_codes if code != "initiator_unspecified")

    async def _lock_human(
        self, workspace_id: uuid.UUID, user_id: uuid.UUID
    ) -> tuple[UserModel | None, WorkspaceMemberModel | None]:
        user = await self._session.get(UserModel, user_id, with_for_update=True, populate_existing=True)
        member = (
            await self._session.execute(
                select(WorkspaceMemberModel)
                .where(WorkspaceMemberModel.user_id == user_id, WorkspaceMemberModel.workspace_id == workspace_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        return user, member

    async def _require_sponsor_and_actor(
        self, workspace_id: uuid.UUID, organization_id: uuid.UUID, sponsor_id: uuid.UUID, actor_id: uuid.UUID
    ) -> None:
        for user_id in sorted({sponsor_id, actor_id}):
            await self._require_human(workspace_id, organization_id, user_id, admin=user_id == actor_id)

    async def _require_human(
        self, workspace_id: uuid.UUID, organization_id: uuid.UUID, user_id: uuid.UUID, *, admin: bool = False
    ) -> None:
        user, member = await self._lock_human(workspace_id, user_id)
        roles = {WorkspaceRole.ADMIN} if admin else SPONSOR_ROLES
        if (
            user is None
            or not user.active
            or user.deleted
            or member is None
            or member.deleted
            or member.role not in roles
            or user.scim_organization_id is None
            and user.id in settings.SCIM_LEGACY_BINDINGS
            or user.scim_organization_id is not None
            and (
                user.scim_organization_id != organization_id
                or user.scim_disabled_at is not None
                or user.scim_valid_until is None
                or self._utc(user.scim_valid_until) <= datetime.now(UTC)
            )
        ):
            raise PrincipalValidationError(
                "current workspace administrator required" if admin else "current eligible workspace sponsor required"
            )

    @staticmethod
    def _utc(value: datetime) -> datetime:
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)

    @staticmethod
    def _check_workload(
        workload: VerifiedWorkloadBinding,
        workspace_id: uuid.UUID,
        organization_id: uuid.UUID,
        agent_id: uuid.UUID,
        now: datetime,
    ) -> None:
        if (
            (workload.workspace_id, workload.organization_id, workload.agent_id)
            != (workspace_id, organization_id, agent_id)
            or not 0 < len(workload.issuer) <= 255
            or not 0 < len(workload.subject) <= 500
            or workload.valid_until.tzinfo is None
            or workload.valid_until <= now
        ):
            raise PrincipalValidationError("verified workload binding is invalid or expired")

    async def _audit(
        self,
        *,
        workspace_id: uuid.UUID,
        actor: uuid.UUID | None,
        action: str,
        resource_id: uuid.UUID,
        detail: dict[str, str],
        success: bool = True,
    ) -> None:
        await registry_audit(
            self._session,
            workspace_id=workspace_id,
            actor=actor,
            action=action,
            resource_type="agent_principal",
            resource_id=resource_id,
            detail=detail,
            success=success,
        )
