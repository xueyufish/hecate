"""Verify independent source transitions and effective authentication."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from hecate_enterprise.scim.restrictions import record_directory_restriction, set_local_restriction
from hecate_enterprise.services.auth.service import AuthService

from hecate.enterprise.auth.password import hash_password
from hecate.enterprise.auth.token import create_refresh_token
from hecate.models.user import UserModel


async def test_local_release_preserves_directory_and_deletion(db_session, default_workspace):
    service = AuthService()
    password = uuid4().hex
    user = UserModel(email="restriction-release@example.com", hashed_password=hash_password(password))
    db_session.add(user)
    await db_session.flush()
    org = default_workspace.org_id
    operator = uuid4()
    assert (await service.login(db_session, user.email, password))[0].id == user.id
    refresh = create_refresh_token(user.id)
    disabled = datetime.now(UTC) - timedelta(seconds=2)
    user.scim_organization_id = org
    record_directory_restriction(user, disabled)
    await db_session.flush()
    assert await set_local_restriction(db_session, user.id, restricted=True, operator_id=operator, audit_org_id=org)
    assert user.local_restricted and user.local_disabled_at is not None
    assert not await set_local_restriction(db_session, user.id, restricted=True, operator_id=operator, audit_org_id=org)
    assert await set_local_restriction(db_session, user.id, restricted=False, operator_id=operator, audit_org_id=org)
    assert not await set_local_restriction(
        db_session, user.id, restricted=False, operator_id=operator, audit_org_id=org
    )
    assert not user.active and not user.local_restricted
    assert user.scim_disabled_at.replace(tzinfo=UTC) == disabled
    with pytest.raises(ValueError, match="Invalid credentials"):
        await service.login(db_session, user.email, password)
    with pytest.raises(ValueError, match="User not found"):
        await service.refresh_tokens(db_session, refresh)
    user.deleted = True
    await db_session.flush()
    assert not await set_local_restriction(
        db_session, user.id, restricted=False, operator_id=operator, audit_org_id=org
    )
    assert user.deleted and not user.active


async def test_release_of_unknown_local_restriction_requires_new_directory_proof(db_session, default_workspace):
    org = default_workspace.org_id
    old_evidence = datetime.now(UTC) + timedelta(minutes=1)
    user = UserModel(
        email="unknown-local-restriction@example.com",
        hashed_password=uuid4().hex,
        active=False,
        local_restricted=True,
        scim_organization_id=org,
        scim_valid_until=old_evidence,
    )
    db_session.add(user)
    await db_session.flush()
    assert await set_local_restriction(db_session, user.id, restricted=False, operator_id=uuid4(), audit_org_id=org)
    assert user.local_disabled_at is None and not user.local_restricted
    assert user.scim_disabled_at == user.scim_last_restriction_at
    assert user.scim_last_restriction_at is not None and user.scim_valid_until is None and not user.active
