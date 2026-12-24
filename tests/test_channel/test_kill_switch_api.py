"""Kill switch management API (M2-T4): authorization, tenant ownership, idempotency and refusals.

Runs the mounted routes through a task-control-only app over the shared
test database. The entry execution boundary is stubbed; route semantics,
receipts and error mapping run for real.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from dataclasses import replace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.channel.api.tasks import (
    commands_router,
    kill_switch_router,
    reconciliation_router,
    runs_router,
)
from hecate.channel.api.tasks import router as tasks_router
from hecate.core.auth_context import AuthContext
from hecate.core.deps import get_db
from hecate.core.deps_workspace import get_auth_context
from hecate.models.agent import AgentModel
from hecate.models.agent_deployment import AccessMode, AgentDeploymentModel, BackendType
from hecate.models.agent_principal import AgentPrincipalModel
from hecate.models.agent_version import AgentVersionModel
from hecate.models.kill_switch import KillSwitchAuditModel, KillSwitchFreezeModel
from hecate.models.user import UserModel
from hecate.models.workspace_member import WorkspaceMemberModel, WorkspaceRole
from tests.conftest import DEFAULT_WORKSPACE_ID, test_session_factory
from tests.test_channel.test_task_control_api import (  # noqa: F401, F811 — shared fixture and helpers
    _body,
    _seed_agent,
    entry_stub,
)


def _app(auth: AuthContext) -> FastAPI:
    app = FastAPI()
    app.include_router(tasks_router, prefix="/api")
    app.include_router(runs_router, prefix="/api")
    app.include_router(commands_router, prefix="/api")
    app.include_router(reconciliation_router, prefix="/api")
    app.include_router(kill_switch_router, prefix="/api")

    async def override_get_db() -> AsyncGenerator[AsyncSession, None]:
        async with test_session_factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_auth_context] = lambda: auth
    return app


@pytest.fixture
async def client(auth_context: AuthContext, db_session) -> AsyncGenerator[AsyncClient, None]:
    db_session.add(
        UserModel(
            id=auth_context.user_id,
            email=f"{auth_context.user_id}@example.com",
            hashed_password=auth_context.user_id.hex,
        )
    )
    db_session.add(
        WorkspaceMemberModel(user_id=auth_context.user_id, workspace_id=DEFAULT_WORKSPACE_ID, role=WorkspaceRole.ADMIN)
    )
    await db_session.commit()
    app = _app(auth_context)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


async def _other_ws_agent(db: AsyncSession) -> uuid.UUID:
    """A second workspace with one agent; its ids must be invisible to the first tenant."""
    from hecate.models.organization import OrganizationModel
    from hecate.models.workspace import WorkspaceModel

    ws = uuid.uuid4()
    db.add(OrganizationModel(id=ws, name=f"org-{ws.hex[:6]}", slug=f"org-{ws.hex}", owner_id=uuid.UUID(int=7)))
    db.add(WorkspaceModel(id=ws, org_id=ws, name="other", slug=f"ws-{ws.hex}"))
    db.add(WorkspaceMemberModel(user_id=uuid.UUID(int=7), workspace_id=ws, role=WorkspaceRole.ADMIN))
    await db.flush()
    agent = AgentModel(workspace_id=ws, name="foreign-agent")
    db.add(agent)
    await db.flush()
    version = AgentVersionModel(agent_id=agent.id, version=1, config_snapshot={"model": "stub"}, content_hash="f" * 64)
    db.add(version)
    await db.flush()
    db.add(
        AgentPrincipalModel(
            id=agent.id,
            agent_id=agent.id,
            workspace_id=ws,
            organization_id=ws,
            owner_user_id=uuid.UUID(int=7),
        )
    )
    db.add(
        AgentDeploymentModel(
            agent_id=agent.id,
            agent_version_id=version.id,
            workspace_id=ws,
            backend_type=BackendType.BUILTIN,
            access_mode=AccessMode.IN_PROCESS,
            issuer_domain="hecate",
            capability_snapshot={},
            axes_harness="hecate",
            axes_environment="none",
            axes_tool_execution="hecate_gateway",
            is_default=True,
        )
    )
    await db.flush()
    return agent.id


def _operate(scope: str, operation_id: str, reason: str = "incident", **ids) -> dict:
    return {"scope": scope, "operation_id": operation_id, "reason": reason, **ids}


async def test_activate_status_release_round_trip(client: AsyncClient, db_session, auth_context: AuthContext):
    agent_id = await _seed_agent(db_session)
    deployment_id = (
        await db_session.execute(select(AgentDeploymentModel.id).where(AgentDeploymentModel.agent_id == agent_id))
    ).scalar_one()
    idle = await client.get("/api/kill-switch", params={"agent_id": str(agent_id), "deployment_id": str(deployment_id)})
    assert idle.status_code == 200
    assert idle.json()["frozen"] is False and idle.json()["freezes"] == [] and idle.json()["unverified"] is False

    activated = await client.post("/api/kill-switch/activate", json=_operate("agent", "op-1", agent_id=str(agent_id)))
    assert activated.status_code == 201, activated.text
    body = activated.json()
    assert body["outcome"] == "activated" and body["replayed"] is False and body["scope"] == "agent"
    assert body["actor_id"] == str(auth_context.user_id) and body["operation_id"] == "op-1"
    assert body["freeze"]["released_at"] is None and body["freeze"]["activation_id"] == "op-1"

    frozen = await client.get("/api/kill-switch", params={"agent_id": str(agent_id)})
    assert frozen.json()["frozen"] is True and frozen.json()["reason"] == "kill_switch_agent"
    assert frozen.json()["new_tasks_blocked"] is True and frozen.json()["new_actions_blocked"] is True
    assert [row["activation_id"] for row in frozen.json()["freezes"]] == ["op-1"]
    # Another agent of the same workspace is only workspace-frozen (not here).
    other_agent = await _seed_agent(db_session)
    untouched = await client.get("/api/kill-switch", params={"agent_id": str(other_agent)})
    assert untouched.json()["frozen"] is False
    deployment_status = await client.get("/api/kill-switch", params={"deployment_id": str(deployment_id)})
    assert deployment_status.json()["reason"] == "kill_switch_agent"
    mismatched = await client.get(
        "/api/kill-switch", params={"agent_id": str(other_agent), "deployment_id": str(deployment_id)}
    )
    assert mismatched.status_code == 404

    replay = await client.post("/api/kill-switch/activate", json=_operate("agent", "op-1", agent_id=str(agent_id)))
    assert replay.status_code == 200 and replay.json()["replayed"] is True
    noop = await client.post(
        "/api/kill-switch/activate", json=_operate("agent", "op-2", "again", agent_id=str(agent_id))
    )
    assert noop.status_code == 200 and noop.json()["outcome"] == "already_active"

    released = await client.post(
        "/api/kill-switch/release", json=_operate("agent", "rel-1", "contained", agent_id=str(agent_id))
    )
    assert released.status_code == 200 and released.json()["outcome"] == "released"
    assert released.json()["freeze"]["released_at"] is not None and released.json()["freeze"]["release_id"] == "rel-1"
    after = await client.get("/api/kill-switch", params={"agent_id": str(agent_id)})
    assert after.json()["frozen"] is False
    again = await client.post(
        "/api/kill-switch/release", json=_operate("agent", "rel-2", "contained", agent_id=str(agent_id))
    )
    assert again.status_code == 200 and again.json()["outcome"] == "not_frozen"

    audit = await client.get("/api/kill-switch/audit")
    assert audit.status_code == 200
    assert [(item["operation_id"], item["operation"], item["outcome"]) for item in audit.json()["items"]] == [
        ("rel-2", "release", "not_frozen"),
        ("rel-1", "release", "released"),
        ("op-2", "activate", "already_active"),
        ("op-1", "activate", "activated"),
    ]
    assert audit.json()["total"] == 4
    assert all(item["actor_id"] == str(auth_context.user_id) for item in audit.json()["items"])
    page = await client.get("/api/kill-switch/audit", params={"limit": 2, "offset": 2})
    assert [item["operation_id"] for item in page.json()["items"]] == ["op-2", "op-1"]


async def test_only_workspace_admins_manage_the_switch(db_session, auth_context: AuthContext):
    await _seed_agent(db_session)
    for role in (WorkspaceRole.EDITOR, WorkspaceRole.VIEWER):
        ctx = replace(auth_context, role=role)
        async with AsyncClient(transport=ASGITransport(app=_app(ctx)), base_url="http://test") as c:
            for method, path in (
                ("post", "/api/kill-switch/activate"),
                ("post", "/api/kill-switch/release"),
                ("get", "/api/kill-switch"),
                ("get", "/api/kill-switch/audit"),
            ):
                response = await c.request(
                    method, path, json=_operate("workspace", "op-x") if method == "post" else None
                )
                assert response.status_code == 403, (role, path, response.text)
                assert response.json()["detail"]["error"]["code"] == "FORBIDDEN"
    # A system-scoped identity has no tenant and never operates the switch.
    system = replace(auth_context, workspace_id=None, role=None, auth_method="api_key", api_key_scope="system")
    async with AsyncClient(transport=ASGITransport(app=_app(system)), base_url="http://test") as c:
        response = await c.post("/api/kill-switch/activate", json=_operate("workspace", "op-x"))
        assert response.status_code == 403 and response.json()["detail"]["error"]["code"] == "NO_WORKSPACE"
    # An ADMIN role on the context is not enough without the persisted membership.
    db_session.add(
        WorkspaceMemberModel(user_id=auth_context.user_id, workspace_id=DEFAULT_WORKSPACE_ID, role=WorkspaceRole.ADMIN)
    )
    await db_session.commit()
    stranger = replace(auth_context, user_id=uuid.uuid4())
    async with AsyncClient(transport=ASGITransport(app=_app(stranger)), base_url="http://test") as c:
        response = await c.post("/api/kill-switch/activate", json=_operate("workspace", "op-x"))
        assert response.status_code == 403 and "administrator" in response.json()["detail"]["error"]["message"]
    assert not (await db_session.execute(select(KillSwitchFreezeModel))).scalars().all()


async def test_cross_tenant_targets_are_404(client: AsyncClient, db_session):
    foreign_agent = await _other_ws_agent(db_session)
    await db_session.commit()

    foreign_deployment = (
        await db_session.execute(select(AgentDeploymentModel.id).where(AgentDeploymentModel.agent_id == foreign_agent))
    ).scalar_one()
    for body in (
        _operate("agent", "op-a", agent_id=str(foreign_agent)),
        _operate("deployment", "op-d", deployment_id=str(foreign_deployment)),
        _operate("agent", "op-m", agent_id=str(uuid.uuid4())),
    ):
        response = await client.post("/api/kill-switch/activate", json=body)
        assert response.status_code == 404, response.text
        assert response.json()["detail"]["error"]["code"] == "NOT_FOUND"
    status = await client.get("/api/kill-switch", params={"agent_id": str(foreign_agent)})
    assert status.status_code == 404
    # Nothing froze in either tenant, and the rejection is audited in the caller's workspace.
    assert not (await db_session.execute(select(KillSwitchFreezeModel))).scalars().all()
    assert not (await db_session.execute(select(KillSwitchAuditModel))).scalars().all()


@pytest.mark.parametrize(
    "body",
    [
        {"scope": "workspace", "operation_id": "x", "reason": "r", "agent_id": str(uuid.uuid4())},
        {"scope": "agent", "operation_id": "x", "reason": "r"},
        {"scope": "deployment", "operation_id": "x", "reason": "r"},
        {
            "scope": "deployment",
            "operation_id": "x",
            "reason": "r",
            "agent_id": str(uuid.uuid4()),
            "deployment_id": str(uuid.uuid4()),
        },
        {"scope": "tenant", "operation_id": "x", "reason": "r"},
        {"scope": "workspace", "operation_id": "", "reason": "r"},
        {"scope": "workspace", "operation_id": "x", "reason": "   "},
        {"scope": "workspace", "operation_id": "x", "reason": "r", "workspace_id": str(uuid.uuid4())},
        {"scope": "workspace", "operation_id": "x", "reason": "r", "actor_id": str(uuid.uuid4())},
    ],
)
async def test_forged_or_malformed_requests_are_rejected(client: AsyncClient, db_session, body):
    response = await client.post("/api/kill-switch/activate", json=body)
    assert response.status_code in (404, 422), response.text
    detail = response.json()["detail"]
    if response.status_code == 404:
        assert detail["error"]["code"] == "NOT_FOUND"
    elif isinstance(detail, list):
        assert detail  # request-schema rejection (unknown scope, extra identity fields, blank ids)
    else:
        assert detail["error"]["code"] == "INVALID_REQUEST"
    assert not (await db_session.execute(select(KillSwitchFreezeModel))).scalars().all()


async def test_operation_id_bound_to_another_request_is_409(client: AsyncClient, db_session):
    agent_id = await _seed_agent(db_session)
    assert (
        await client.post("/api/kill-switch/activate", json=_operate("agent", "op-1", agent_id=str(agent_id)))
    ).status_code == 201
    for changed in (_operate("agent", "op-1", "other reason", agent_id=str(agent_id)), _operate("workspace", "op-1")):
        conflict = await client.post("/api/kill-switch/activate", json=changed)
        assert conflict.status_code == 409
        assert conflict.json()["detail"]["error"]["code"] == "OPERATION_CONFLICT"
    # A release reusing the activation's id is a different operation: conflict too.
    conflict = await client.post("/api/kill-switch/release", json=_operate("agent", "op-1", agent_id=str(agent_id)))
    assert conflict.status_code == 409


async def test_submit_under_freeze_is_423_with_replay_and_cancel_still_available(
    client: AsyncClient,
    db_session,
    entry_stub,  # noqa: F811 — shared fixture
):
    agent_id = await _seed_agent(db_session)
    first = await client.post("/api/tasks", json=_body(agent_id, idempotency_key="k-1"))
    assert first.status_code == 201, first.text
    assert (await client.post("/api/kill-switch/activate", json=_operate("workspace", "op-ws"))).status_code == 201

    refused = await client.post("/api/tasks", json=_body(agent_id, idempotency_key="k-2"))
    assert refused.status_code == 423, refused.text
    error = refused.json()["detail"]["error"]
    assert error["code"] == "KILL_SWITCH_REFUSED"
    assert error["details"] == {"reason": "kill_switch_workspace", "frozen_scopes": ["kill_switch_workspace"]}
    assert "task submission refused" in error["message"]
    event = await client.post(
        "/api/tasks/events",
        json={
            "source": "s",
            "event_id": "e",
            "goal": "g",
            "agent_id": str(agent_id),
            "input": {"messages": [{"role": "user", "content": "x"}]},
        },
    )
    assert event.status_code == 423 and event.json()["detail"]["error"]["code"] == "KILL_SWITCH_REFUSED"
    assert len(entry_stub) == 1

    replay = await client.post("/api/tasks", json=_body(agent_id, idempotency_key="k-1"))
    assert replay.status_code == 200 and replay.json()["replayed"] is True
    conflict = await client.post("/api/tasks", json=_body(agent_id, idempotency_key="k-1", goal="changed"))
    assert conflict.status_code == 409 and conflict.json()["detail"]["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    assert len(entry_stub) == 1

    # Queries, receipts and cancellation stay available during the freeze.
    task_id = first.json()["task_id"]
    detail = await client.get(f"/api/tasks/{task_id}")
    assert detail.status_code == 200
    assert detail.json()["kill_switch"] == {
        "workspace_id": str(DEFAULT_WORKSPACE_ID),
        "agent_id": str(agent_id),
        "deployment_id": detail.json()["kill_switch"]["deployment_id"],
        "frozen": True,
        "reason": "kill_switch_workspace",
        "active_scopes": ["kill_switch_workspace"],
        "new_tasks_blocked": True,
        "new_actions_blocked": True,
        "unverified": False,
    }
    commands = await client.get(f"/api/tasks/{task_id}/commands")
    assert commands.status_code == 200
    cancel = await client.post(f"/api/tasks/{task_id}/cancel")
    # The stub already completed the task, so the cancel is honestly rejected — never 423.
    assert cancel.status_code == 200 and cancel.json()["state"] == "rejected"
    assert (await client.get(f"/api/commands/{cancel.json()['command_id']}")).status_code == 200

    assert (await client.post("/api/kill-switch/release", json=_operate("workspace", "rel-ws"))).status_code == 200
    admitted = await client.post("/api/tasks", json=_body(agent_id, idempotency_key="k-2"))
    assert admitted.status_code == 201 and admitted.json()["task_id"] != task_id
    assert (await client.get(f"/api/tasks/{task_id}")).json()["kill_switch"]["frozen"] is False


async def test_command_wake_is_423_and_records_nothing(
    client: AsyncClient,
    db_session,
    entry_stub,  # noqa: F811 — shared fixture
):
    agent_id = await _seed_agent(db_session)
    created = await client.post("/api/tasks", json=_body(agent_id, idempotency_key="w-1"))
    task_id = created.json()["task_id"]
    assert (
        await client.post("/api/kill-switch/activate", json=_operate("agent", "op-a", agent_id=str(agent_id)))
    ).status_code == 201
    refused = await client.post(
        f"/api/tasks/{task_id}/commands",
        json={
            "kind": "resume",
            "command_id": "resume-1",
            "payload": {"approval_ref": "x"},
            "payload_schema_ref": "urn:hecate:t/0",
            "detail_ns": {"wait_token": "t"},
        },
    )
    assert refused.status_code == 423 and refused.json()["detail"]["error"]["code"] == "KILL_SWITCH_REFUSED"
    receipts = await client.get(f"/api/tasks/{task_id}/commands")
    assert receipts.json()["items"] == []
    missing = await client.get("/api/commands/resume-1")
    assert missing.status_code == 404
