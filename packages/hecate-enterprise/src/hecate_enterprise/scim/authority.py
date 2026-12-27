"""Legacy SCIM enrollment and authenticated directory confirmation."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import AwareDatetime, BaseModel, Field, StrictBool, ValidationError
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.core.auth_context import AuthContext
from hecate.core.config import settings
from hecate.core.database import get_db
from hecate.core.deps_workspace import require_workspace_admin
from hecate.models.audit import AuditLogModel
from hecate.models.organization import OrganizationModel
from hecate.models.user import UserModel
from hecate.models.workspace import WorkspaceModel
from hecate.models.workspace_member import WorkspaceMemberModel, WorkspaceRole
from hecate_enterprise.scim.auth import verify_scim_organization
from hecate_enterprise.scim.restrictions import (
    preserve_local_restriction,
    project_active,
    record_directory_restriction,
    restriction_audit_details,
    utc,
)

router = APIRouter()
Db = Annotated[AsyncSession, Depends(get_db)]
Admin = Annotated[AuthContext, Depends(require_workspace_admin)]
DirectoryOrg = Annotated[UUID, Depends(verify_scim_organization)]


class EnrollmentRequest(BaseModel):
    """Explicitly authorize a verified historical pairing."""

    confirm: Literal[True]


class DirectoryProof(BaseModel):
    """One current identity observation from the configured directory."""

    organization_id: UUID
    subject: Annotated[str, Field(min_length=1, max_length=255)]
    version: Annotated[int, Field(strict=True, ge=0, le=2**63 - 1)]
    active: StrictBool
    effective_at: AwareDatetime
    valid_until: AwareDatetime


def _audit(db: AsyncSession, user_id: UUID, org: UUID, action: str, *, actor: UUID | None = None, **details) -> None:
    db.add(
        AuditLogModel(
            org_id=org,
            user_id=actor or UUID(int=0),
            action=action,
            resource_type="user",
            resource_id=user_id,
            metadata_=details,
        )
    )


async def _admin_workspace(db: AsyncSession, admin: AuthContext) -> tuple[UUID, UUID]:
    org, workspace = admin.org_id, admin.workspace_id
    if workspace is None or org is None or org != settings.SCIM_ORGANIZATION_ID or not settings.SCIM_ENABLED:
        raise HTTPException(403, "SCIM enrollment unavailable")
    permitted = await db.scalar(
        select(WorkspaceMemberModel.user_id)
        .join(WorkspaceModel, WorkspaceModel.id == WorkspaceMemberModel.workspace_id)
        .join(OrganizationModel, OrganizationModel.id == WorkspaceModel.org_id)
        .join(UserModel, UserModel.id == WorkspaceMemberModel.user_id)
        .where(
            WorkspaceMemberModel.user_id == admin.user_id,
            WorkspaceMemberModel.workspace_id == workspace,
            WorkspaceMemberModel.role == WorkspaceRole.ADMIN,
            WorkspaceMemberModel.deleted.is_(False),
            WorkspaceModel.org_id == org,
            WorkspaceModel.deleted.is_(False),
            OrganizationModel.deleted.is_(False),
            UserModel.deleted.is_(False),
            UserModel.active.is_(True),
            UserModel.scim_disabled_at.is_(None),
            or_(
                UserModel.scim_organization_id.is_(None),
                (UserModel.scim_organization_id == org) & (UserModel.scim_valid_until > datetime.now(UTC)),
            ),
        )
    )
    if permitted is None or (
        admin.user_id in settings.SCIM_LEGACY_BINDINGS
        and await db.scalar(select(UserModel.scim_organization_id).where(UserModel.id == admin.user_id)) is None
    ):
        raise HTTPException(403, "SCIM enrollment unavailable")
    return org, workspace


def _membership(workspace: UUID):
    return select(WorkspaceMemberModel.user_id).where(
        WorkspaceMemberModel.workspace_id == workspace, WorkspaceMemberModel.deleted.is_(False)
    )


@router.get("/legacy-enrollment")
async def list_legacy_enrollment(
    db: Db, admin: Admin, offset: Annotated[int, Query(ge=0)] = 0, limit: Annotated[int, Query(ge=1, le=100)] = 100
) -> dict:
    """Preview approved local account candidates without exposing directory identifiers."""
    _, workspace = await _admin_workspace(db, admin)
    rows = await db.execute(
        select(UserModel.id, UserModel.active)
        .where(
            UserModel.id.in_(settings.SCIM_LEGACY_BINDINGS),
            UserModel.id.in_(_membership(workspace)),
            UserModel.deleted.is_(False),
            UserModel.scim_subject.is_(None),
            or_(
                UserModel.scim_organization_id.is_(None),
                UserModel.scim_organization_id == settings.SCIM_ORGANIZATION_ID,
            ),
        )
        .order_by(UserModel.id)
        .offset(offset)
        .limit(limit)
    )
    return {"candidates": [{"id": str(user_id), "active": active} for user_id, active in rows]}


@router.post("/{user_id}/legacy-enrollment")
async def enroll_legacy_user(user_id: UUID, request: EnrollmentRequest, db: Db, admin: Admin) -> dict:
    """Claim a legacy identity from the deployment's verified mapping."""
    org, workspace = await _admin_workspace(db, admin)
    subject = settings.SCIM_LEGACY_BINDINGS.get(user_id)
    if subject is None:
        raise HTTPException(404, "SCIM enrollment candidate unavailable")
    user = await db.scalar(
        select(UserModel)
        .where(UserModel.id == user_id, UserModel.id.in_(_membership(workspace)), UserModel.deleted.is_(False))
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if user is None:
        raise HTTPException(404, "SCIM enrollment candidate unavailable")
    if (user.scim_organization_id, user.scim_subject) == (org, subject):
        return {"state": "enrolled"}
    duplicate_mapping = any(
        other != user_id and other_subject == subject for other, other_subject in settings.SCIM_LEGACY_BINDINGS.items()
    )
    if (
        user.scim_organization_id not in (None, org)
        or user.scim_subject is not None
        or user.external_id not in (None, subject)
        or duplicate_mapping
        or await directory_subject_taken(db, org, subject, user_id)
    ):
        _audit(db, user_id, org, "SCIM_ENROLLMENT_CONFLICT", actor=admin.user_id, workspace_id=str(workspace))
        return {"state": "conflict"}

    try:
        async with db.begin_nested():
            if user.scim_organization_id is None:
                user.scim_valid_until = None
            preserve_local_restriction(user)
            user.scim_organization_id = org
            user.scim_subject = subject
            _audit(db, user_id, org, "SCIM_LEGACY_ENROLLED", actor=admin.user_id, workspace_id=str(workspace))
            await db.flush()
    except IntegrityError:
        _audit(db, user_id, org, "SCIM_ENROLLMENT_CONFLICT", actor=admin.user_id, workspace_id=str(workspace))
        return {"state": "conflict"}
    return {"state": "enrolled"}


async def directory_subject_taken(db: AsyncSession, org: UUID, subject: str, user_id: UUID | None = None) -> bool:
    """Detect conflicts with both normalized and provisioned legacy bindings."""
    return (
        await db.scalar(
            select(UserModel.id)
            .where(
                UserModel.id != user_id,
                UserModel.scim_organization_id == org,
                or_(
                    UserModel.scim_subject == subject,
                    UserModel.scim_subject.is_(None) & (UserModel.external_id == subject),
                ),
            )
            .limit(1)
        )
    ) is not None


async def _lookup_proof(org: UUID, subject: str) -> DirectoryProof:
    endpoint, token = settings.SCIM_DIRECTORY_CONFIRMATION_URL, settings.SCIM_DIRECTORY_CONFIRMATION_TOKEN
    if endpoint is None or not token:
        raise HTTPException(503, "SCIM directory confirmation unavailable")
    try:
        url = httpx.URL(endpoint)
        if url.scheme != "https" or not url.host or url.username or url.password:
            raise ValueError("Directory endpoint must use HTTPS")
        async with httpx.AsyncClient(timeout=5.0, follow_redirects=False, trust_env=False) as client:
            response = await client.post(
                url,
                json={"organization_id": str(org), "subject": subject},
                headers={"Authorization": f"Bearer {token.get_secret_value()}"},
            )
            response.raise_for_status()
        proof = DirectoryProof.model_validate_json(response.content)
        if proof.organization_id != org or proof.subject != subject:
            raise ValueError("Directory response scope mismatch")
    except (httpx.HTTPError, httpx.InvalidURL, ValidationError, ValueError) as exc:
        raise HTTPException(503, "SCIM directory confirmation unavailable") from exc
    return proof


@router.post("/{user_id}/authority-confirmation", response_model=None)
async def confirm_directory_user(user_id: UUID, db: Db, org: DirectoryOrg) -> dict | JSONResponse:
    """Fetch current evidence directly from the configured directory."""
    binding = (
        await db.execute(
            select(UserModel.scim_subject, UserModel.external_id, UserModel.scim_source_version)
            .join(OrganizationModel, OrganizationModel.id == UserModel.scim_organization_id)
            .where(
                UserModel.id == user_id,
                UserModel.scim_organization_id == org,
                UserModel.deleted.is_(False),
                OrganizationModel.deleted.is_(False),
            )
        )
    ).one_or_none()
    if binding is None:
        raise HTTPException(404, "SCIM user unavailable")
    subject = binding.scim_subject or binding.external_id
    if not subject:
        raise HTTPException(409, "SCIM directory subject unavailable")
    try:
        proof = await _lookup_proof(org, subject)
    except HTTPException as exc:
        user = await _locked_binding(db, org, user_id, subject)
        if user.scim_source_version == binding.scim_source_version:
            user.scim_valid_until = None
        _audit(
            db,
            user_id,
            org,
            "SCIM_DIRECTORY_CONFIRMATION",
            source="configured_directory",
            decision="directory_unavailable",
            observed_at=datetime.now(UTC).isoformat(),
        )
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
    user = await _locked_binding(db, org, user_id, subject)
    if not user.scim_subject and await directory_subject_taken(db, org, subject, user_id):
        _audit(
            db,
            user_id,
            org,
            "SCIM_DIRECTORY_CONFIRMATION",
            source="configured_directory",
            decision="subject_conflict",
            observed_at=datetime.now(UTC).isoformat(),
        )
        return {"decision": "subject_conflict"}
    observed = datetime.now(UTC)
    before = restriction_audit_details(user)
    try:
        async with db.begin_nested():
            decision = _apply_proof(user, proof, observed)
            if decision == "accepted":
                user.scim_subject = subject
            _audit(
                db,
                user_id,
                org,
                "SCIM_DIRECTORY_CONFIRMATION",
                decision=decision,
                source="configured_directory",
                version=proof.version,
                effective_at=proof.effective_at.isoformat(),
                observed_at=observed.isoformat(),
                valid_until=user.scim_valid_until.isoformat() if user.scim_valid_until else None,
                prior_restriction=before,
                **restriction_audit_details(user),
            )
            await db.flush()
    except IntegrityError:
        _audit(
            db,
            user_id,
            org,
            "SCIM_DIRECTORY_CONFIRMATION",
            source="configured_directory",
            decision="subject_conflict",
            observed_at=datetime.now(UTC).isoformat(),
        )
        return {"decision": "subject_conflict"}
    return {"decision": decision}


async def _locked_binding(db: AsyncSession, org: UUID, user_id: UUID, subject: str) -> UserModel:
    user = await db.scalar(
        select(UserModel)
        .join(OrganizationModel, OrganizationModel.id == UserModel.scim_organization_id)
        .where(UserModel.id == user_id, UserModel.scim_organization_id == org, OrganizationModel.deleted.is_(False))
        .with_for_update(of=UserModel)
        .execution_options(populate_existing=True)
    )
    if user is None or user.deleted or (user.scim_subject or user.external_id) != subject:
        raise HTTPException(404, "SCIM user unavailable")
    return user


def _apply_proof(user: UserModel, proof: DirectoryProof, now: datetime) -> str:
    if proof.effective_at > now or proof.valid_until <= proof.effective_at:
        return "invalid_source_time"
    if user.scim_source_version is not None and proof.version <= user.scim_source_version:
        return "replayed_or_older"
    if user.scim_source_effective_at is not None and proof.effective_at < utc(user.scim_source_effective_at):
        return "older_source_time"
    expires = min(proof.valid_until, proof.effective_at + timedelta(seconds=settings.SCIM_EVIDENCE_MAX_AGE_SECONDS))
    if proof.active:
        if expires <= now:
            return "expired_proof"
        boundary = user.scim_last_restriction_at or user.scim_disabled_at
        if boundary is not None and proof.effective_at <= utc(boundary):
            return "precedes_restriction"
        if not user.active and user.scim_disabled_at is None and not user.local_restricted:
            return "locally_inactive"
        user.scim_disabled_at = None
        user.scim_last_restriction_at = None
        user.scim_valid_until = expires
        project_active(user)
    else:
        record_directory_restriction(user, proof.effective_at)
    user.scim_source_version = proof.version
    user.scim_source_effective_at = proof.effective_at
    return "accepted"
