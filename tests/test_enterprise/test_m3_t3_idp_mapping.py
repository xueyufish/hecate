"""Test enterprise workload introspection and the single-writer composition path."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

from hecate.core.composition.principal_identity import (
    refresh_enterprise_principal,
    register_enterprise_principal,
    resolve_enterprise_principal,
)
from hecate.core.config import AgentIdentityProviderSettings, settings
from hecate.enterprise.auth.workload_identity import WorkloadIdentityError
from hecate.execution.principal_registry import PrincipalRegistry, PrincipalValidationError
from hecate.execution.principal_status import AuthorityState, read_principal_authority
from hecate.models.agent import AgentModel
from hecate.models.audit import AuditLogModel
from hecate.models.user import UserModel
from hecate.models.workspace_member import WorkspaceMemberModel, WorkspaceRole


@pytest.fixture
async def workload_context(db_session, default_workspace, monkeypatch):
    """Configure an in-process IdP transport and one approved tenant binding."""
    ws, org = default_workspace.id, default_workspace.org_id
    agent = AgentModel(name="Workload", workspace_id=ws)
    admin = UserModel(email="workload-admin@example.com", hashed_password=uuid4().hex)
    db_session.add_all([agent, admin])
    await db_session.flush()
    db_session.add(WorkspaceMemberModel(user_id=admin.id, workspace_id=ws, role=WorkspaceRole.ADMIN))
    await db_session.flush()
    provider = AgentIdentityProviderSettings(
        issuer="https://idp.example",
        introspection_url="https://idp.example/introspect",
        audience="hecate-agent",
        client_id="hecate",
        client_secret="test-introspection",
        subjects={name: {"workspace_id": ws, "agent_id": agent.id} for name in ["workload-one", "workload-two"]},
    )
    monkeypatch.setattr(settings, "AGENT_IDENTITY_PROVIDERS", {org: provider})
    claims = {
        "active": True,
        "iss": "https://idp.example",
        "sub": "workload-one",
        "identity_type": "workload",
        "aud": ["hecate-agent"],
        "exp": int((datetime.now(UTC) + timedelta(hours=1)).timestamp()),
    }

    def introspect(request):
        assert request.url == httpx.URL("https://idp.example/introspect")
        assert request.headers["Authorization"].startswith("Basic ")
        assert request.content == b"token=workload-test-assertion"
        return httpx.Response(200, json=claims)

    async_client = httpx.AsyncClient

    def configured_client(**kwargs):
        assert kwargs["follow_redirects"] is False
        return async_client(transport=httpx.MockTransport(introspect), **kwargs)

    monkeypatch.setattr("hecate.enterprise.auth.workload_identity.httpx.AsyncClient", configured_client)
    arguments = {
        "workload_token": "workload-test-assertion",
        "workspace_id": ws,
        "organization_id": org,
        "agent_id": agent.id,
        "actor_id": admin.id,
    }
    return claims, arguments


async def test_workload_registry_accepts_current_tenant_evidence_and_audits_rebinding(db_session, workload_context):
    claims, args = workload_context
    pid = await register_enterprise_principal(db_session, sponsor_id=args["actor_id"], **args)
    assert (
        await resolve_enterprise_principal(
            db_session, **{key: value for key, value in args.items() if key != "actor_id"}
        )
        == pid
    )
    arguments = {
        "workspace_id": args["workspace_id"],
        "agent_id": args["agent_id"],
        "principal_id": pid,
        "initiator_user_id": None,
    }
    snapshot = await read_principal_authority(db_session, **arguments)
    assert snapshot.principal_state is AuthorityState.ACTIVE
    assert snapshot.sponsor_user_id == args["actor_id"]
    assert (
        await PrincipalRegistry(db_session).get_for_workspace(pid, args["workspace_id"])
    ).idp_subject == "workload-one"
    assert "workload-one" not in repr(snapshot)
    assert "workload-test-assertion" not in repr(snapshot)

    with pytest.raises(PrincipalValidationError, match="already has"):
        await register_enterprise_principal(db_session, sponsor_id=args["actor_id"], **args)

    claims["sub"] = "workload-two"
    with pytest.raises(PrincipalValidationError, match="explicit authorization"):
        await refresh_enterprise_principal(db_session, principal_id=pid, **args)
    await refresh_enterprise_principal(db_session, principal_id=pid, allow_rebind=True, **args)
    row = await PrincipalRegistry(db_session).get_for_workspace(pid, args["workspace_id"])
    assert row.idp_subject == "workload-two"
    audit = (await db_session.scalars(select(AuditLogModel).where(AuditLogModel.resource_id == pid))).all()
    assert [entry.action for entry in audit] == [
        "AGENT_PRINCIPAL_REGISTERED",
        "AGENT_PRINCIPAL_CONFLICT",
        "AGENT_PRINCIPAL_WORKLOAD_BOUND",
    ]
    assert all("workload-test-assertion" not in repr(entry.metadata_) for entry in audit)

    row.idp_valid_until = datetime.now(UTC)
    await db_session.flush()
    expired = await read_principal_authority(db_session, **arguments)
    assert expired.principal_state is AuthorityState.UNVERIFIED
    assert "principal_evidence_expired" in expired.reason_codes


@pytest.mark.parametrize(
    "claim,wrong_value",
    [
        ("active", False),
        ("iss", "https://other-idp.example"),
        ("sub", ""),
        ("identity_type", "human"),
        ("aud", ["other-audience"]),
        ("exp", 1),
    ],
)
async def test_workload_registry_rejects_untrusted_or_expired_assertions(
    db_session, workload_context, claim, wrong_value
):
    claims, args = workload_context
    claims[claim] = wrong_value
    with pytest.raises(WorkloadIdentityError):
        await register_enterprise_principal(db_session, sponsor_id=args["actor_id"], **args)


@pytest.mark.parametrize(
    "scope,reason",
    [
        ("organization_id", "workload_source_untrusted"),
        ("workspace_id", "workload_binding_untrusted"),
        ("agent_id", "workload_binding_untrusted"),
    ],
)
async def test_workload_registry_rejects_other_tenant_or_destination(db_session, workload_context, scope, reason):
    _, args = workload_context
    args[scope] = uuid4()
    with pytest.raises(WorkloadIdentityError, match=reason):
        await register_enterprise_principal(db_session, sponsor_id=args["actor_id"], **args)
