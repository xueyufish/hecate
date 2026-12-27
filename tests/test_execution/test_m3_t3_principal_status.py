"""Exercise M3-T3 identity facts and deployment admission through their public services."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from hecate.core.config import settings
from hecate.execution.deployment_registry import DeploymentRegistry, DeploymentRegistryError
from hecate.execution.principal_registry import PrincipalRegistry, PrincipalTransitionError, PrincipalValidationError
from hecate.execution.principal_status import AuthorityState, read_principal_authority
from hecate.models.agent import AgentModel
from hecate.models.agent_deployment import AccessMode, BackendType
from hecate.models.agent_principal import PrincipalLifecycle
from hecate.models.audit import AuditLogModel
from hecate.models.user import UserModel
from hecate.models.workspace_member import WorkspaceMemberModel, WorkspaceRole
from tests.test_execution.test_deployment_registries import BUILTIN_AXES, _version


@pytest.fixture
async def authority_context(db_session, default_workspace):
    """Create an explicitly registered local principal with a current administrator sponsor."""
    user = UserModel(email="authority-admin@example.com", hashed_password=uuid4().hex)
    agent = AgentModel(name="Authority test", workspace_id=default_workspace.id)
    db_session.add_all([user, agent])
    await db_session.flush()
    member = WorkspaceMemberModel(user_id=user.id, workspace_id=default_workspace.id, role=WorkspaceRole.ADMIN)
    db_session.add(member)
    await db_session.flush()
    principal = await PrincipalRegistry(db_session).register(
        agent.id, default_workspace.org_id, user.id, registered_by=user.id
    )
    return principal, user, member


async def test_snapshot_uses_principal_id_membership_and_original_initiator(db_session, authority_context):
    principal, user, member = authority_context
    scope = {"workspace_id": principal.workspace_id, "agent_id": principal.agent_id}
    active = await read_principal_authority(db_session, **scope, principal_id=principal.id, initiator_user_id=user.id)
    assert active.sponsor_user_id == active.initiator_user_id == user.id
    assert active.principal_state is active.initiator_state is active.sponsor_state is AuthorityState.ACTIVE
    assert active.initiator_role == active.sponsor_role == "admin"
    assert active.observed_at.tzinfo is UTC and active.valid_until.tzinfo is UTC
    assert active.observed_at < active.valid_until and active.revoked_at is None

    missing = await read_principal_authority(
        db_session, **scope, principal_id=principal.agent_id, initiator_user_id=user.id
    )
    assert missing.principal_state is AuthorityState.UNVERIFIED
    assert missing.sponsor_user_id is None and missing.valid_until is None

    system_candidate = await read_principal_authority(
        db_session, **scope, principal_id=principal.id, initiator_user_id=None
    )
    assert system_candidate.initiator_state is AuthorityState.UNVERIFIED
    assert system_candidate.reason_codes == ("initiator_unspecified",)
    assert system_candidate.valid_until is not None

    member.role = WorkspaceRole.VIEWER
    await db_session.flush()
    changed = await read_principal_authority(db_session, **scope, principal_id=principal.id, initiator_user_id=user.id)
    assert changed.initiator_role == changed.sponsor_role == "viewer"
    assert changed.initiator_state is AuthorityState.ACTIVE
    assert changed.sponsor_state is AuthorityState.REVOKED
    assert changed.valid_until is None and changed.revoked_at is None

    member.deleted = True
    member.deleted_at = datetime.now(UTC)
    await db_session.flush()
    removed = await read_principal_authority(db_session, **scope, principal_id=principal.id, initiator_user_id=user.id)
    assert removed.revoked_at == member.deleted_at
    assert removed.initiator_role is None
    assert "sponsor_membership_missing" in removed.reason_codes


async def test_snapshot_has_no_autoflush_and_fails_closed(db_session, authority_context, monkeypatch):
    principal, sponsor, _ = authority_context
    arguments = {
        "workspace_id": principal.workspace_id,
        "agent_id": principal.agent_id,
        "principal_id": principal.id,
        "initiator_user_id": None,
    }
    sponsor.active = False
    fresh = await read_principal_authority(db_session, **arguments)
    assert sponsor in db_session.dirty
    assert fresh.sponsor_state is AuthorityState.ACTIVE
    await db_session.flush()
    suspended = await read_principal_authority(db_session, **arguments)
    assert suspended.sponsor_state is AuthorityState.SUSPENDED
    assert suspended.revoked_at is None

    async def failing_read(*args, **kwargs):
        raise OperationalError(None, None, RuntimeError("protected test detail"))

    monkeypatch.setattr(db_session, "execute", failing_read)
    unavailable = await read_principal_authority(db_session, **arguments)
    assert unavailable.valid_until is None
    assert unavailable.reason_codes == ("authority_unavailable",)
    assert unavailable.principal_state is AuthorityState.UNVERIFIED


async def test_legacy_or_suspended_principal_cannot_activate(db_session, authority_context):
    principal, sponsor, _ = authority_context
    ws = principal.workspace_id
    agent = AgentModel(name="Legacy", workspace_id=ws)
    db_session.add(agent)
    await db_session.flush()
    await _version(db_session, agent)
    registry = DeploymentRegistry(db_session)
    with pytest.raises(DeploymentRegistryError, match="principal_missing"):
        await registry.register(agent.id, BackendType.BUILTIN, AccessMode.IN_PROCESS, BUILTIN_AXES, workspace_id=ws)

    principals = PrincipalRegistry(db_session)
    legacy = await principals.register(agent.id, principal.organization_id, sponsor.id)
    with pytest.raises(DeploymentRegistryError, match="sponsor_binding_unverified"):
        await registry.register(agent.id, BackendType.BUILTIN, AccessMode.IN_PROCESS, BUILTIN_AXES, workspace_id=ws)
    await principals.transition(legacy.id, PrincipalLifecycle.SUSPENDED, workspace_id=ws)
    with pytest.raises(PrincipalTransitionError, match="verified sponsor binding"):
        await principals.transition(legacy.id, PrincipalLifecycle.ACTIVE, workspace_id=ws, actor_id=sponsor.id)
    await principals.replace_sponsor(legacy.id, workspace_id=ws, sponsor_id=sponsor.id, actor_id=sponsor.id)
    await principals.transition(legacy.id, PrincipalLifecycle.ACTIVE, workspace_id=ws, actor_id=sponsor.id)
    deployment = await registry.register(
        agent.id, BackendType.BUILTIN, AccessMode.IN_PROCESS, BUILTIN_AXES, workspace_id=ws
    )
    await principals.transition(legacy.id, PrincipalLifecycle.SUSPENDED, workspace_id=ws, actor_id=sponsor.id)
    with pytest.raises(DeploymentRegistryError, match="principal_suspended"):
        await registry.set_default(agent.id, deployment.id, workspace_id=ws)
    with pytest.raises(PrincipalTransitionError, match="explicit administrator"):
        await principals.transition(legacy.id, PrincipalLifecycle.ACTIVE, workspace_id=ws)
    await principals.transition(legacy.id, PrincipalLifecycle.REVOKED, workspace_id=ws, actor_id=sponsor.id)
    with pytest.raises(PrincipalTransitionError, match="not allowed"):
        await principals.transition(legacy.id, PrincipalLifecycle.ACTIVE, workspace_id=ws, actor_id=sponsor.id)


async def test_scim_disable_delete_and_replay_propagate_across_agents(
    client, db_session, default_workspace, authority_context, monkeypatch, record_property
):
    existing, admin, _ = authority_context
    ws = default_workspace.id
    org = default_workspace.org_id
    await db_session.commit()
    monkeypatch.setattr(settings, "SCIM_ENABLED", True)
    monkeypatch.setattr(settings, "SCIM_BEARER_TOKEN", "test-workload-directory")
    monkeypatch.setattr(settings, "SCIM_ORGANIZATION_ID", org)
    headers = {"Authorization": "Bearer test-workload-directory"}

    created = await client.post("/scim/v2/Users", json={"userName": "scim-sponsor@example.com"}, headers=headers)
    assert created.status_code == 201
    user_id = UUID(created.json()["id"])
    path = f"/scim/v2/Users/{user_id}"
    db_session.add(WorkspaceMemberModel(user_id=user_id, workspace_id=ws, role=WorkspaceRole.EDITOR))
    agents = [AgentModel(name=f"SCIM agent {index}", workspace_id=ws) for index in range(2)]
    db_session.add_all(agents)
    await db_session.flush()
    principals = PrincipalRegistry(db_session)
    bindings = [await principals.register(agent.id, org, user_id, registered_by=admin.id) for agent in agents]
    await _version(db_session, agents[0])
    await db_session.commit()

    async def snapshot(binding):
        return await read_principal_authority(
            db_session, workspace_id=ws, agent_id=binding.agent_id, principal_id=binding.id, initiator_user_id=None
        )

    loaded = await db_session.get(UserModel, user_id)
    assert loaded.active
    assert (await snapshot(bindings[0])).sponsor_state is AuthorityState.ACTIVE
    update = {"Operations": [{"op": "replace", "path": "active", "value": False}]}
    rejected = await client.patch(path, json=update)
    assert rejected.status_code == 401
    excluded = await client.patch(f"/scim/v2/Users/{admin.id}", json=update, headers=headers)
    assert excluded.status_code == 404

    before = datetime.now(UTC)
    disabled = await client.patch(path, json=update, headers=headers)
    assert disabled.status_code == 200 and disabled.json()["active"] is False
    after_response = datetime.now(UTC)
    for index, binding in enumerate(bindings):
        facts = await snapshot(binding)
        if index == 0:
            record_property("scim_patch_to_authority_ms", round((facts.observed_at - before).total_seconds() * 1000, 3))
            record_property(
                "scim_response_to_authority_ms", round((facts.observed_at - after_response).total_seconds() * 1000, 3)
            )
        assert facts.principal_state is AuthorityState.ACTIVE and facts.sponsor_state is AuthorityState.SUSPENDED
        assert before <= facts.revoked_at <= facts.observed_at
        assert facts.valid_until is None
    assert loaded.active  # The old ORM instance was never refreshed.
    assert (await snapshot(existing)).sponsor_state is AuthorityState.ACTIVE
    with pytest.raises(DeploymentRegistryError, match="sponsor_inactive"):
        await DeploymentRegistry(db_session).register(
            agents[0].id, BackendType.BUILTIN, AccessMode.IN_PROCESS, BUILTIN_AXES, workspace_id=ws
        )
    await db_session.commit()

    update["Operations"][0]["value"] = True
    replayed = await client.patch(path, json=update, headers=headers)
    assert replayed.status_code == 200 and replayed.json()["active"] is False
    assert (await client.delete(path, headers=headers)).status_code == 204
    facts = await snapshot(bindings[0])
    assert facts.sponsor_state is AuthorityState.REVOKED
    assert (await client.patch(path, json=update, headers=headers)).status_code == 404
    with pytest.raises(PrincipalValidationError, match="administrator"):
        await principals.replace_sponsor(bindings[0].id, workspace_id=ws, sponsor_id=admin.id, actor_id=user_id)
    await principals.replace_sponsor(bindings[0].id, workspace_id=ws, sponsor_id=admin.id, actor_id=admin.id)
    assert (await snapshot(bindings[0])).sponsor_state is AuthorityState.ACTIVE
    audit_actions = set((await db_session.scalars(select(AuditLogModel.action))).all())
    assert {"SCIM_USER_AUTHORITY_OBSERVED", "SCIM_USER_DELETED", "AGENT_PRINCIPAL_SPONSOR_BOUND"} <= audit_actions


async def test_expired_sponsor_evidence_preserves_principal_revocation(db_session, authority_context):
    principal, sponsor, _ = authority_context
    sponsor.scim_organization_id = principal.organization_id
    sponsor.scim_valid_until = datetime.now(UTC) - timedelta(seconds=1)
    await db_session.flush()

    arguments = {
        "workspace_id": principal.workspace_id,
        "agent_id": principal.agent_id,
        "principal_id": principal.id,
        "initiator_user_id": None,
    }
    expired = await read_principal_authority(db_session, **arguments)
    assert expired.sponsor_state is AuthorityState.UNVERIFIED
    assert expired.reason_codes[-1] == "sponsor_evidence_expired"
    assert expired.valid_until is None

    await PrincipalRegistry(db_session).transition(
        principal.id, PrincipalLifecycle.REVOKED, workspace_id=principal.workspace_id
    )
    revoked = await read_principal_authority(db_session, **arguments)
    assert revoked.principal_state is AuthorityState.REVOKED
    assert revoked.sponsor_state is AuthorityState.UNVERIFIED
    assert revoked.revoked_at == principal.lifecycle_changed_at


async def test_duplicate_scim_active_does_not_refresh_expired_evidence(
    client, db_session, default_workspace, monkeypatch
):
    monkeypatch.setattr(settings, "SCIM_ENABLED", True)
    monkeypatch.setattr(settings, "SCIM_BEARER_TOKEN", "test-workload-directory")
    monkeypatch.setattr(settings, "SCIM_ORGANIZATION_ID", default_workspace.org_id)
    headers = {"Authorization": "Bearer test-workload-directory"}
    await db_session.commit()
    created = await client.post("/scim/v2/Users", json={"userName": "replay@example.com"}, headers=headers)
    assert created.status_code == 201
    user_id = UUID(created.json()["id"])
    endpoint = f"/scim/v2/Users/{user_id}"
    active = {"Operations": [{"op": "replace", "path": "active", "value": True}]}
    assert (await client.patch(endpoint, json=active, headers=headers)).status_code == 200
    user = await db_session.get(UserModel, user_id)
    expired = datetime.now(UTC) - timedelta(seconds=1)
    user.scim_valid_until = expired
    await db_session.commit()
    replay = await client.patch(endpoint, json=active, headers=headers)
    assert replay.status_code == 200
    await db_session.refresh(user)
    assert user.scim_valid_until.replace(tzinfo=UTC) == expired


async def test_mapped_legacy_scim_sponsor_is_pending_until_claimed(client, db_session, authority_context, monkeypatch):
    principal, sponsor, _ = authority_context
    sponsor.sso_id = "legacy-sso"
    sponsor.external_id = "legacy-subject"
    await db_session.commit()
    monkeypatch.setattr(settings, "SCIM_ENABLED", True)
    monkeypatch.setattr(settings, "SCIM_BEARER_TOKEN", "test-workload-directory")
    monkeypatch.setattr(settings, "SCIM_ORGANIZATION_ID", principal.organization_id)
    monkeypatch.setitem(settings.__dict__, "SCIM_LEGACY_BINDINGS", {sponsor.id: "legacy-subject"})
    headers = {"Authorization": "Bearer test-workload-directory"}
    updated = await client.patch(
        f"/scim/v2/Users/{sponsor.id}",
        headers=headers,
        json={"Operations": [{"op": "replace", "path": "active", "value": False}]},
    )
    facts = await read_principal_authority(
        db_session,
        workspace_id=principal.workspace_id,
        agent_id=principal.agent_id,
        principal_id=principal.id,
        initiator_user_id=None,
    )
    assert (updated.status_code, facts.sponsor_state) == (404, AuthorityState.UNVERIFIED)
    assert "sponsor_enrollment_pending" in facts.reason_codes
