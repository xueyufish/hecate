"""SCIM User endpoints — CRUD, filtering, pagination for /scim/v2/Users."""

from __future__ import annotations

import logging
import secrets
import uuid
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, Query, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.core.config import settings
from hecate.core.database import get_db
from hecate.models.audit import AuditLogModel
from hecate.models.organization import OrganizationModel
from hecate.models.user import UserModel
from hecate_enterprise.scim.auth import verify_scim_organization
from hecate_enterprise.scim.authority import directory_subject_taken
from hecate_enterprise.scim.authority import router as authority_router
from hecate_enterprise.scim.filter_parser import apply_scim_filter
from hecate_enterprise.scim.models import from_scim_user, make_error, make_list_response, to_scim_user
from hecate_enterprise.scim.restrictions import record_directory_restriction, restriction_audit_details

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/scim/v2/Users", tags=["scim-users"])
router.include_router(authority_router)

SCIM_CONTENT_TYPE = "application/scim+json"


def _scim_response(content: dict, status_code: int = 200) -> JSONResponse:
    """Create a SCIM JSON response."""
    return JSONResponse(content=content, status_code=status_code, media_type=SCIM_CONTENT_TYPE)


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_user(
    request: Request,
    db: AsyncSession = Depends(get_db),  # noqa: B008
    organization_id: uuid.UUID = Depends(verify_scim_organization),  # noqa: B008
) -> JSONResponse:
    """Create a new SCIM user."""
    organization = await db.get(OrganizationModel, organization_id)
    if organization is None or organization.deleted:
        return _scim_response(make_error(403, "SCIM organization unavailable"), 403)
    body = await request.json()
    active = body.get("active", True)
    if type(active) is not bool:
        return _scim_response(make_error(400, "active must be boolean", "invalidValue"), 400)

    email = body.get("userName", "")
    if not email:
        return _scim_response(make_error(400, "userName is required", "invalidSyntax"), 400)

    # Check for duplicate
    existing = await db.execute(select(UserModel).where(UserModel.email == email))
    if existing.scalar_one_or_none() is not None:
        return _scim_response(make_error(409, f"User with userName '{email}' already exists", "uniqueness"), 409)

    user_data = from_scim_user(body)
    subject = user_data.get("external_id")
    if subject is not None and (not isinstance(subject, str) or not 0 < len(subject) <= 255):
        return _scim_response(make_error(400, "Invalid directory subject", "invalidValue"), 400)
    if subject is not None and await directory_subject_taken(db, organization_id, subject):
        return _scim_response(make_error(409, "Directory subject already exists", "uniqueness"), 409)
    user = UserModel(
        email=user_data["email"],
        hashed_password=secrets.token_urlsafe(32),
        external_id=user_data.get("external_id"),
        display_name=user_data.get("display_name"),
        given_name=user_data.get("given_name"),
        family_name=user_data.get("family_name"),
        active=active,
        scim_organization_id=organization_id,
        scim_subject=subject,
        sso_id=email,
    )
    _record_active(user, active, initial=True)
    try:
        async with db.begin_nested():
            db.add(user)
            await db.flush()
    except IntegrityError:
        return _scim_response(make_error(409, "User or directory subject already exists", "uniqueness"), 409)

    _audit_user_state(db, user, organization_id, "SCIM_USER_CREATED")
    location = str(request.url) + f"/{user.id}"
    return _scim_response(to_scim_user(user, location), 201)


@router.get("")
async def list_users(
    request: Request,
    startIndex: int = Query(1, ge=1),  # noqa: N803
    count: int = Query(100, ge=0, le=1000),
    filter: str | None = Query(None),
    db: AsyncSession = Depends(get_db),  # noqa: B008
    organization_id: uuid.UUID = Depends(verify_scim_organization),  # noqa: B008
) -> JSONResponse:
    """List users with filtering and pagination."""
    stmt = select(UserModel).where(UserModel.deleted.is_(False), UserModel.scim_organization_id == organization_id)
    stmt = apply_scim_filter(stmt, filter)

    # Count total
    count_stmt = select(func.count()).select_from(stmt.subquery())
    total = (await db.execute(count_stmt)).scalar_one()

    # Paginate
    offset = startIndex - 1  # SCIM startIndex is 1-based
    stmt = stmt.offset(offset).limit(count).order_by(UserModel.created_at.desc())
    result = await db.execute(stmt)
    users = result.scalars().all()

    resources = [to_scim_user(u, str(request.url) + f"/{u.id}") for u in users]
    return _scim_response(make_list_response(resources, total, startIndex, count))


@router.get("/{user_id}")
async def get_user(
    user_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),  # noqa: B008
    organization_id: uuid.UUID = Depends(verify_scim_organization),  # noqa: B008
) -> JSONResponse:
    """Get a user by ID."""
    try:
        uid = uuid.UUID(user_id)
    except ValueError:
        return _scim_response(make_error(404, f"User {user_id} not found"), 404)

    user = await _find_user(db, uid, organization_id)
    if user is None:
        return _scim_response(make_error(404, f"User {user_id} not found"), 404)

    return _scim_response(to_scim_user(user, str(request.url)))


@router.put("/{user_id}")
async def replace_user(
    user_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),  # noqa: B008
    organization_id: uuid.UUID = Depends(verify_scim_organization),  # noqa: B008
) -> JSONResponse:
    """Replace a user (full replacement)."""
    try:
        uid = uuid.UUID(user_id)
    except ValueError:
        return _scim_response(make_error(404, f"User {user_id} not found"), 404)
    user = await _find_user(db, uid, organization_id, for_update=True)
    if user is None:
        return _scim_response(make_error(404, f"User {user_id} not found"), 404)

    body = await request.json()
    user_data = from_scim_user(body)

    active = body.get("active")
    if "active" in body and type(active) is not bool:
        return _scim_response(make_error(400, "active must be boolean", "invalidValue"), 400)
    _replace_attributes(user, user_data)
    if isinstance(active, bool):
        _record_active(user, active)
        _audit_user_state(
            db,
            user,
            organization_id,
            "SCIM_USER_AUTHORITY_OBSERVED",
            decision="unversioned_active_ignored" if active else "restriction_applied",
        )

    await db.flush()
    await db.refresh(user, ["updated_at"])
    return _scim_response(to_scim_user(user, str(request.url)))


@router.patch("/{user_id}")
async def patch_user(
    user_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),  # noqa: B008
    organization_id: uuid.UUID = Depends(verify_scim_organization),  # noqa: B008
) -> JSONResponse:
    """Partially update a user."""
    try:
        uid = uuid.UUID(user_id)
    except ValueError:
        return _scim_response(make_error(404, f"User {user_id} not found"), 404)
    user = await _find_user(db, uid, organization_id, for_update=True)
    if user is None:
        return _scim_response(make_error(404, f"User {user_id} not found"), 404)

    body = await request.json()
    operations = body.get("Operations", [])

    # Validate the whole request before applying any changes.
    for op in operations:
        if op.get("op", "").lower() != "replace":
            continue
        path = op.get("path", "")
        value = op.get("value")
        if (
            path == "active"
            and type(value) is not bool
            or (not path and isinstance(value, dict) and "active" in value and type(value["active"]) is not bool)
        ):
            return _scim_response(make_error(400, "active must be boolean", "invalidValue"), 400)

    for op in operations:
        op_type = op.get("op", "").lower()
        path = op.get("path", "")
        value = op.get("value")

        if op_type == "replace":
            if path == "active":
                _record_active(user, value)
                _audit_user_state(
                    db,
                    user,
                    organization_id,
                    "SCIM_USER_AUTHORITY_OBSERVED",
                    decision="unversioned_active_ignored" if value else "restriction_applied",
                )
            elif path == "displayName":
                user.display_name = str(value)
            elif path == "name.givenName":
                user.given_name = str(value)
            elif path == "name.familyName":
                user.family_name = str(value)
            elif not path and isinstance(value, dict):
                _replace_attributes(user, from_scim_user(value))
                active = value.get("active")
                if isinstance(active, bool):
                    _record_active(user, active)
                    _audit_user_state(
                        db,
                        user,
                        organization_id,
                        "SCIM_USER_AUTHORITY_OBSERVED",
                        decision="unversioned_active_ignored" if active else "restriction_applied",
                    )

    await db.flush()
    await db.refresh(user, ["updated_at"])
    return _scim_response(to_scim_user(user, str(request.url)))


@router.delete("/{user_id}")
async def delete_user(
    user_id: str,
    db: AsyncSession = Depends(get_db),  # noqa: B008
    organization_id: uuid.UUID = Depends(verify_scim_organization),  # noqa: B008
) -> JSONResponse:
    """Delete (deactivate) a user."""
    try:
        uid = uuid.UUID(user_id)
    except ValueError:
        return _scim_response(make_error(404, f"User {user_id} not found"), 404)
    user = await _find_user(db, uid, organization_id, for_update=True)
    if user is None:
        return _scim_response(make_error(404, f"User {user_id} not found"), 404)

    _record_active(user, False)
    user.deleted = True
    user.deleted_at = datetime.now(UTC)
    _audit_user_state(db, user, organization_id, "SCIM_USER_DELETED")
    await db.flush()

    return _scim_response({}, 204)


async def _find_user(
    db: AsyncSession, user_id: uuid.UUID, organization_id: uuid.UUID, *, for_update: bool = False
) -> UserModel | None:
    stmt = select(UserModel).where(
        UserModel.id == user_id, UserModel.scim_organization_id == organization_id, UserModel.deleted.is_(False)
    )
    if for_update:
        stmt = stmt.with_for_update()
    return (await db.execute(stmt.execution_options(populate_existing=True))).scalar_one_or_none()


def _replace_attributes(user: UserModel, data: dict) -> None:
    if user.scim_subject is not None and data.get("external_id") is not None:
        user.external_id = data["external_id"]
    for key in ("email", "display_name", "given_name", "family_name"):
        value = data.get(key)
        if value is not None:
            setattr(user, key, value)


def _audit_user_state(
    db: AsyncSession,
    user: UserModel,
    organization_id: uuid.UUID,
    action: str,
    *,
    decision: str | None = None,
) -> None:
    db.add(
        AuditLogModel(
            org_id=organization_id,
            user_id=uuid.UUID(int=0),
            action=action,
            resource_type="user",
            resource_id=user.id,
            metadata_={
                "active": user.active,
                "observed_at": datetime.now(UTC).isoformat(),
                "source": "scim",
                "decision": decision,
                **restriction_audit_details(user),
                "valid_until": user.scim_valid_until.isoformat() if user.scim_valid_until else None,
            },
        )
    )


def _record_active(user: UserModel, active: bool, *, initial: bool = False) -> None:
    observed_at = datetime.now(UTC)
    if not active:
        record_directory_restriction(user, observed_at, initial=initial)
    elif initial:
        # Only first provisioning establishes positive evidence on this route.
        user.scim_valid_until = observed_at + timedelta(seconds=settings.SCIM_EVIDENCE_MAX_AGE_SECONDS)
