"""Live identity facts for execution admission and reauthorization."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from uuid import UUID

from sqlalchemy import and_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from hecate.core.config import settings
from hecate.models.agent import AgentModel
from hecate.models.agent_principal import AgentPrincipalModel, PrincipalLifecycle
from hecate.models.organization import OrganizationModel
from hecate.models.user import UserModel
from hecate.models.workspace import WorkspaceModel
from hecate.models.workspace_member import WorkspaceMemberModel, WorkspaceRole

SPONSOR_ROLES = frozenset({WorkspaceRole.ADMIN, WorkspaceRole.EDITOR})
_AUTHORITY_WINDOW = timedelta(seconds=30)


class AuthorityState(StrEnum):
    """Current authority of a principal or human identity."""

    ACTIVE = "active"
    SUSPENDED = "suspended"
    REVOKED = "revoked"
    UNVERIFIED = "unverified"


@dataclass(frozen=True, slots=True)
class PrincipalAuthoritySnapshot:
    """Bound identity facts observed together in one database statement."""

    workspace_id: UUID
    agent_id: UUID
    principal_id: UUID
    initiator_user_id: UUID | None
    sponsor_user_id: UUID | None

    principal_state: AuthorityState
    initiator_state: AuthorityState
    sponsor_state: AuthorityState

    initiator_role: str | None
    sponsor_role: str | None

    observed_at: datetime
    valid_until: datetime | None
    revoked_at: datetime | None
    reason_codes: tuple[str, ...]


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    # SQLite drops the UTC offset when loading timezone-aware columns.
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class _HumanAuthority:
    state: AuthorityState
    reason: str | None = None
    role: WorkspaceRole | None = None
    denied_at: datetime | None = None
    expires_at: datetime | None = None


def _human_authority(
    *,
    kind: str,
    user_id: UUID | None,
    deleted: bool | None,
    deleted_at: datetime | None,
    active: bool | None,
    role: WorkspaceRole | None,
    membership_deleted: bool | None,
    membership_deleted_at: datetime | None,
    scim_org_id: UUID | None,
    scim_expires_at: datetime | None,
    scim_disabled_at: datetime | None,
    local_disabled_at: datetime | None,
    local_restricted: bool | None,
    organization_id: UUID,
    observed_at: datetime,
) -> _HumanAuthority:
    if user_id is None:
        return _HumanAuthority(AuthorityState.UNVERIFIED, f"{kind}_missing")
    if deleted:
        return _HumanAuthority(AuthorityState.REVOKED, f"{kind}_deleted", denied_at=_utc(deleted_at))
    if role is None or membership_deleted:
        return _HumanAuthority(
            AuthorityState.REVOKED, f"{kind}_membership_missing", denied_at=_utc(membership_deleted_at)
        )
    if kind == "sponsor" and role not in SPONSOR_ROLES:
        return _HumanAuthority(AuthorityState.REVOKED, "sponsor_role_ineligible", role=role)
    if not active or local_restricted or scim_disabled_at is not None:
        denied_at = min(
            (time for time in (_utc(local_disabled_at), _utc(scim_disabled_at)) if time is not None),
            default=None,
        )
        return _HumanAuthority(AuthorityState.SUSPENDED, f"{kind}_inactive", role, denied_at)
    if scim_org_id is None and user_id in settings.SCIM_LEGACY_BINDINGS:
        return _HumanAuthority(AuthorityState.UNVERIFIED, f"{kind}_enrollment_pending", role)
    if scim_org_id is not None:
        expires_at = _utc(scim_expires_at)
        if scim_org_id != organization_id:
            return _HumanAuthority(AuthorityState.UNVERIFIED, f"{kind}_source_mismatch", role)
        if expires_at is None or expires_at <= observed_at:
            return _HumanAuthority(AuthorityState.UNVERIFIED, f"{kind}_evidence_expired", role)
        return _HumanAuthority(AuthorityState.ACTIVE, role=role, expires_at=expires_at)
    return _HumanAuthority(AuthorityState.ACTIVE, role=role)


async def read_principal_authority(
    db: AsyncSession,
    *,
    workspace_id: UUID,
    agent_id: UUID,
    principal_id: UUID,
    initiator_user_id: UUID | None,
) -> PrincipalAuthoritySnapshot:
    """Read authority in the caller's transaction without autoflush or ORM row caching.

    Use PostgreSQL READ COMMITTED or open a new transaction for a fresh view.
    A missing initiator remains unverified with its own reason; the caller
    must separately establish whether a system trigger is permitted.
    """
    principal = AgentPrincipalModel
    sponsor = aliased(UserModel)
    initiator = aliased(UserModel)
    sponsor_member = aliased(WorkspaceMemberModel)
    initiator_member = aliased(WorkspaceMemberModel)
    stmt = (
        select(
            principal.owner_user_id,
            principal.organization_id,
            principal.lifecycle,
            principal.lifecycle_changed_at,
            principal.deleted,
            principal.deleted_at,
            principal.sponsor_bound_at,
            principal.identity_provider,
            principal.idp_subject,
            principal.idp_valid_until,
            sponsor.id.label("sponsor_id"),
            sponsor.deleted.label("sponsor_deleted"),
            sponsor.deleted_at.label("sponsor_deleted_at"),
            sponsor.active.label("sponsor_active"),
            sponsor.scim_organization_id.label("sponsor_scim_org"),
            sponsor.scim_valid_until.label("sponsor_scim_expires"),
            sponsor.scim_disabled_at.label("sponsor_scim_disabled"),
            sponsor.local_disabled_at.label("sponsor_local_disabled"),
            sponsor.local_restricted.label("sponsor_local_restricted"),
            sponsor_member.role.label("sponsor_role"),
            sponsor_member.deleted.label("sponsor_member_deleted"),
            sponsor_member.deleted_at.label("sponsor_member_deleted_at"),
            initiator.id.label("initiator_id"),
            initiator.deleted.label("initiator_deleted"),
            initiator.deleted_at.label("initiator_deleted_at"),
            initiator.active.label("initiator_active"),
            initiator.scim_organization_id.label("initiator_scim_org"),
            initiator.scim_valid_until.label("initiator_scim_expires"),
            initiator.scim_disabled_at.label("initiator_scim_disabled"),
            initiator.local_disabled_at.label("initiator_local_disabled"),
            initiator.local_restricted.label("initiator_local_restricted"),
            initiator_member.role.label("initiator_role"),
            initiator_member.deleted.label("initiator_member_deleted"),
            initiator_member.deleted_at.label("initiator_member_deleted_at"),
        )
        .select_from(principal)
        .join(AgentModel, and_(AgentModel.id == principal.agent_id, AgentModel.workspace_id == workspace_id))
        .join(
            WorkspaceModel, and_(WorkspaceModel.id == workspace_id, WorkspaceModel.org_id == principal.organization_id)
        )
        .join(OrganizationModel, OrganizationModel.id == WorkspaceModel.org_id)
        .outerjoin(sponsor, sponsor.id == principal.owner_user_id)
        .outerjoin(
            sponsor_member, and_(sponsor_member.user_id == sponsor.id, sponsor_member.workspace_id == workspace_id)
        )
        .outerjoin(
            initiator, initiator.id == initiator_user_id if initiator_user_id is not None else initiator.id.is_(None)
        )
        .outerjoin(
            initiator_member,
            and_(initiator_member.user_id == initiator.id, initiator_member.workspace_id == workspace_id),
        )
        .where(
            principal.id == principal_id,
            principal.agent_id == agent_id,
            principal.workspace_id == workspace_id,
            AgentModel.deleted.is_(False),
            WorkspaceModel.deleted.is_(False),
            OrganizationModel.deleted.is_(False),
        )
    )
    reason = "principal_binding_unverified"
    try:
        with db.no_autoflush:
            row = (await db.execute(stmt)).one_or_none()
    except SQLAlchemyError:
        row = None
        reason = "authority_unavailable"

    observed_at = datetime.now(UTC)
    if row is None:
        return PrincipalAuthoritySnapshot(
            workspace_id,
            agent_id,
            principal_id,
            initiator_user_id,
            None,
            AuthorityState.UNVERIFIED,
            AuthorityState.UNVERIFIED,
            AuthorityState.UNVERIFIED,
            None,
            None,
            observed_at,
            None,
            None,
            (reason,),
        )

    principal_state = AuthorityState.ACTIVE
    principal_reason = None
    principal_denied_at = None
    principal_expires_at = _utc(row.idp_valid_until)
    if row.deleted or row.lifecycle is PrincipalLifecycle.REVOKED:
        principal_state, principal_reason = AuthorityState.REVOKED, "principal_revoked"
        principal_denied_at = _utc(row.deleted_at if row.deleted else row.lifecycle_changed_at)
    elif row.lifecycle is PrincipalLifecycle.SUSPENDED:
        principal_state, principal_reason = AuthorityState.SUSPENDED, "principal_suspended"
        principal_denied_at = _utc(row.lifecycle_changed_at)
    elif row.sponsor_bound_at is None:
        principal_state, principal_reason = AuthorityState.UNVERIFIED, "sponsor_binding_unverified"
    elif row.identity_provider is not None or row.idp_subject is not None:
        if not row.identity_provider or not row.idp_subject or principal_expires_at is None:
            principal_state, principal_reason = AuthorityState.UNVERIFIED, "principal_evidence_missing"
        elif principal_expires_at <= observed_at:
            principal_state, principal_reason = AuthorityState.UNVERIFIED, "principal_evidence_expired"

    sponsor_fact = _human_authority(
        kind="sponsor",
        user_id=row.sponsor_id,
        deleted=row.sponsor_deleted,
        deleted_at=row.sponsor_deleted_at,
        active=row.sponsor_active,
        role=row.sponsor_role,
        membership_deleted=row.sponsor_member_deleted,
        membership_deleted_at=row.sponsor_member_deleted_at,
        scim_org_id=row.sponsor_scim_org,
        scim_expires_at=row.sponsor_scim_expires,
        scim_disabled_at=row.sponsor_scim_disabled,
        local_disabled_at=row.sponsor_local_disabled,
        local_restricted=row.sponsor_local_restricted,
        organization_id=row.organization_id,
        observed_at=observed_at,
    )
    initiator_fact = _HumanAuthority(AuthorityState.UNVERIFIED, "initiator_unspecified")
    if initiator_user_id is not None:
        initiator_fact = _human_authority(
            kind="initiator",
            user_id=row.initiator_id,
            deleted=row.initiator_deleted,
            deleted_at=row.initiator_deleted_at,
            active=row.initiator_active,
            role=row.initiator_role,
            membership_deleted=row.initiator_member_deleted,
            membership_deleted_at=row.initiator_member_deleted_at,
            scim_org_id=row.initiator_scim_org,
            scim_expires_at=row.initiator_scim_expires,
            scim_disabled_at=row.initiator_scim_disabled,
            local_disabled_at=row.initiator_local_disabled,
            local_restricted=row.initiator_local_restricted,
            organization_id=row.organization_id,
            observed_at=observed_at,
        )

    valid_until = None
    if (
        principal_state is AuthorityState.ACTIVE
        and sponsor_fact.state is AuthorityState.ACTIVE
        and (initiator_user_id is None or initiator_fact.state is AuthorityState.ACTIVE)
    ):
        valid_until = min(
            value
            for value in (
                observed_at + _AUTHORITY_WINDOW,
                principal_expires_at,
                sponsor_fact.expires_at,
                initiator_fact.expires_at,
            )
            if value is not None
        )
    return PrincipalAuthoritySnapshot(
        workspace_id=workspace_id,
        agent_id=agent_id,
        principal_id=principal_id,
        initiator_user_id=initiator_user_id,
        sponsor_user_id=row.owner_user_id,
        principal_state=principal_state,
        initiator_state=initiator_fact.state,
        sponsor_state=sponsor_fact.state,
        initiator_role=initiator_fact.role,
        sponsor_role=sponsor_fact.role,
        observed_at=observed_at,
        valid_until=valid_until,
        revoked_at=min(
            (
                time
                for time in (principal_denied_at, sponsor_fact.denied_at, initiator_fact.denied_at)
                if time is not None
            ),
            default=None,
        ),
        reason_codes=tuple(
            code for code in (principal_reason, initiator_fact.reason, sponsor_fact.reason) if code is not None
        ),
    )


async def read_execution_binding(
    db: AsyncSession, *, workspace_id: UUID, agent_id: UUID
) -> tuple[int | None, UUID | None] | None:
    """Resolve the principal primary key and publication state of a live agent."""
    statement = (
        select(AgentModel.published_version, AgentPrincipalModel.id)
        .outerjoin(AgentPrincipalModel, AgentPrincipalModel.agent_id == AgentModel.id)
        .where(
            AgentModel.id == agent_id,
            AgentModel.workspace_id == workspace_id,
            AgentModel.deleted.is_(False),
        )
    )
    with db.no_autoflush:
        row = (await db.execute(statement)).one_or_none()
    return (row[0], row[1]) if row is not None else None
