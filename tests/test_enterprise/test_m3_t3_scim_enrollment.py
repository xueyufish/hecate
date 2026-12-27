"""Verify historical directory claims through the administrative and SCIM routes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import select

from hecate.core.config import settings
from hecate.models.audit import AuditLogModel
from hecate.models.user import UserModel
from hecate.models.workspace_member import WorkspaceMemberModel, WorkspaceRole


async def test_administrator_can_claim_verified_legacy_mapping_and_propagate_revocation(
    client, db_session, default_workspace, test_user_id, monkeypatch
):
    admin = UserModel(id=test_user_id, email="claim-operator@example.com", hashed_password=uuid4().hex)
    legacy = UserModel(email="claim-candidate@example.com", hashed_password=uuid4().hex, external_id="directory-123")
    local = UserModel(email="claim-local@example.com", hashed_password=uuid4().hex, external_id="another-subject")
    db_session.add_all([admin, legacy, local])
    await db_session.flush()
    membership = WorkspaceMemberModel(user_id=admin.id, workspace_id=default_workspace.id, role=WorkspaceRole.VIEWER)
    db_session.add_all(
        [
            membership,
            WorkspaceMemberModel(user_id=legacy.id, workspace_id=default_workspace.id, role=WorkspaceRole.EDITOR),
            WorkspaceMemberModel(user_id=local.id, workspace_id=default_workspace.id, role=WorkspaceRole.EDITOR),
        ]
    )
    await db_session.commit()
    monkeypatch.setattr(settings, "SCIM_ENABLED", True)
    monkeypatch.setattr(settings, "SCIM_ORGANIZATION_ID", default_workspace.org_id)
    monkeypatch.setattr(settings, "SCIM_BEARER_TOKEN", "enrollment-test")
    monkeypatch.setattr(settings, "SCIM_LEGACY_BINDINGS", {legacy.id: "directory-123"})

    parent = "/scim/v2/Users"
    endpoint = f"{parent}/{legacy.id}"
    claim = f"{endpoint}/legacy-enrollment"
    assert (await client.post(claim, json={"confirm": True})).status_code == 403
    membership.role = WorkspaceRole.ADMIN
    await db_session.commit()

    candidates = await client.get(f"{parent}/legacy-enrollment")
    assert candidates.status_code == 200, candidates.text
    assert candidates.json() == {"candidates": [{"id": str(legacy.id), "active": True}]}
    assert legacy.email not in candidates.text and legacy.external_id not in candidates.text
    assert (await client.post(f"{parent}/{local.id}/legacy-enrollment", json={"confirm": True})).status_code == 404

    original = settings.SCIM_ORGANIZATION_ID
    monkeypatch.setattr(settings, "SCIM_ORGANIZATION_ID", uuid4())
    assert (await client.post(claim, json={"confirm": True})).status_code == 403
    monkeypatch.setattr(settings, "SCIM_ORGANIZATION_ID", original)

    monkeypatch.setattr(settings, "SCIM_LEGACY_BINDINGS", {legacy.id: "directory-123", local.id: "directory-123"})
    conflict = await client.post(claim, json={"confirm": True})
    assert conflict.json() == {"state": "conflict"}
    monkeypatch.setattr(settings, "SCIM_LEGACY_BINDINGS", {legacy.id: "directory-123"})
    assert (await client.post(claim, json={"confirm": False})).status_code == 422
    assert (await client.post(claim, json={"confirm": True})).json() == {"state": "enrolled"}
    assert (await client.post(claim, json={"confirm": True})).json() == {"state": "enrolled"}

    headers = {"Authorization": "Bearer enrollment-test"}
    disabled = await client.patch(
        endpoint, headers=headers, json={"Operations": [{"op": "replace", "path": "active", "value": False}]}
    )
    assert (disabled.status_code, disabled.json()["active"]) == (200, False)
    assert (await client.delete(endpoint, headers=headers)).status_code == 204
    await db_session.refresh(legacy)
    assert legacy.deleted and legacy.scim_disabled_at is not None and legacy.scim_valid_until is None
    audit = (await db_session.scalars(select(AuditLogModel).where(AuditLogModel.resource_id == legacy.id))).all()
    assert sum(row.action == "SCIM_LEGACY_ENROLLED" for row in audit) == 1
    assert {"SCIM_ENROLLMENT_CONFLICT", "SCIM_USER_AUTHORITY_OBSERVED", "SCIM_USER_DELETED"} <= {
        row.action for row in audit
    }
    assert "directory-123" not in repr([row.metadata_ for row in audit])


async def test_enrollment_preserves_historical_disable(
    client, db_session, default_workspace, test_user_id, monkeypatch
):
    operator = UserModel(id=test_user_id, email="legacy-admin@example.com", hashed_password=uuid4().hex)
    disabled_at = datetime.now(UTC) - timedelta(days=3)
    disabled = UserModel(
        email="legacy-disabled@example.com",
        hashed_password=uuid4().hex,
        active=False,
        scim_disabled_at=disabled_at,
    )
    db_session.add_all([operator, disabled])
    await db_session.flush()
    db_session.add_all(
        [
            WorkspaceMemberModel(user_id=operator.id, workspace_id=default_workspace.id, role=WorkspaceRole.ADMIN),
            WorkspaceMemberModel(user_id=disabled.id, workspace_id=default_workspace.id, role=WorkspaceRole.VIEWER),
        ]
    )
    await db_session.commit()
    monkeypatch.setattr(settings, "SCIM_ENABLED", True)
    monkeypatch.setattr(settings, "SCIM_ORGANIZATION_ID", default_workspace.org_id)
    monkeypatch.setattr(settings, "SCIM_LEGACY_BINDINGS", {disabled.id: "verified-disabled"})

    claimed = await client.post(f"/scim/v2/Users/{disabled.id}/legacy-enrollment", json={"confirm": True})
    assert claimed.json() == {"state": "enrolled"}
    await db_session.refresh(disabled)
    assert disabled.scim_disabled_at.replace(tzinfo=UTC) == disabled_at
    assert not disabled.active
    assert UUID(str(disabled.scim_organization_id)) == default_workspace.org_id
