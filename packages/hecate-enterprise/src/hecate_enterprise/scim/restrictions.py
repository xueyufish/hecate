"""Persist independent local and directory restrictions on a locked user row."""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.models.audit import AuditLogModel
from hecate.models.user import UserModel


def utc(value: datetime) -> datetime:
    """Normalize a source timestamp or a UTC timestamp loaded from SQLite."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def project_active(user: UserModel) -> None:
    """Update the effective disable flag consumed by existing authentication paths."""
    user.active = not (user.deleted or user.local_restricted or user.scim_disabled_at is not None)


def preserve_local_restriction(user: UserModel) -> None:
    """Carry forward an inactive flag with no recorded directory restriction."""
    if not user.active and user.scim_disabled_at is None:
        user.local_restricted = True


def record_directory_restriction(user: UserModel, effective_at: datetime, *, initial: bool = False) -> None:
    """Record both bounds of the current suspension and invalidate positive evidence."""
    if not initial:
        preserve_local_restriction(user)
    effective_at = utc(effective_at)
    first = utc(user.scim_disabled_at) if user.scim_disabled_at is not None else effective_at
    latest = utc(user.scim_last_restriction_at) if user.scim_last_restriction_at is not None else first
    user.scim_disabled_at = min(first, effective_at)
    user.scim_last_restriction_at = max(latest, effective_at)
    user.scim_valid_until = None
    project_active(user)


def restriction_audit_details(user: UserModel) -> dict[str, bool | str | None]:
    """Return timestamps and flags without exporting the directory subject."""
    return {
        "restriction_effective_at": utc(user.scim_disabled_at).isoformat() if user.scim_disabled_at else None,
        "latest_restriction_at": utc(user.scim_last_restriction_at).isoformat()
        if user.scim_last_restriction_at
        else None,
        "local_restricted": user.local_restricted,
        "local_disabled_at": utc(user.local_disabled_at).isoformat() if user.local_disabled_at else None,
    }


async def set_local_restriction(
    db: AsyncSession,
    user_id: UUID,
    *,
    restricted: bool,
    operator_id: UUID,
    audit_org_id: UUID,
) -> bool:
    """Apply a deployment operator's approved decision in the caller's transaction.

    The caller must hold deployment-wide user management authority and supply
    the operator and audit scope from trusted context. This internal operation
    has no HTTP route and grants no authority to a workspace administrator.
    """
    user = await db.scalar(
        select(UserModel)
        .where(UserModel.id == user_id, UserModel.deleted.is_(False))
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if user is None:
        return False
    preserve_local_restriction(user)
    if user.local_restricted == restricted:
        return False

    observed_at = datetime.now(UTC)
    if not restricted and user.local_disabled_at is None and user.scim_organization_id is not None:
        # Historical overlap can hide later directory events. Establish a new
        # directory boundary at review time and require fresh proof after it.
        record_directory_restriction(user, observed_at)
    user.local_restricted = restricted
    user.local_disabled_at = observed_at if restricted else None
    project_active(user)
    db.add(
        AuditLogModel(
            org_id=audit_org_id,
            user_id=operator_id,
            action="LOCAL_USER_RESTRICTION_CHANGED",
            resource_type="user",
            resource_id=user_id,
            metadata_={
                "source": "local_admin",
                "observed_at": observed_at.isoformat(),
                "decision": "restricted" if restricted else "released",
                **restriction_audit_details(user),
            },
        )
    )
    await db.flush()
    return True
