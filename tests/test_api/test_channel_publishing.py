"""Tests for publishing channels (1.3.20).

Covers:
- Channel creation requires a published version; im requires provider config
- embed/webhook types are created as unwired placeholders
- Pinned bindings validate the target version exists
- published-mode channels follow new publishes; pinned channels do not
- X-Agent-Version / ?version= explicit debugging override (unknown → 404)
- The direct agent endpoint keeps serving the live draft
- Deleting a channel-pinned version is refused (VERSION_PINNED)
- Repointing and mode switches behave (published clears pinned_version)
- Disabled channels are not invokable
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from hecate_llm.service import LLMResponse
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from hecate.channel.ai_disclosure import AI_GENERATED_HEADER
from hecate.execution.principal_registry import PrincipalRegistry
from hecate.models.agent import AgentModel
from hecate.models.agent_principal import AgentPrincipalModel, PrincipalLifecycle
from hecate.models.user import UserModel
from hecate.models.workspace import WorkspaceModel
from hecate.models.workspace_member import WorkspaceMemberModel, WorkspaceRole
from tests.conftest import test_session_factory as _db_factory


@pytest.fixture(name="channel_sponsor")
async def channel_sponsor(default_workspace, db_session, test_user_id):
    """Seed a current administrator for production channel fixtures."""
    sponsor = UserModel(email="channel-sponsor@example.com", hashed_password=uuid.uuid4().hex)
    db_session.add_all(
        [sponsor, UserModel(id=test_user_id, email="channel-caller@example.com", hashed_password=uuid.uuid4().hex)]
    )
    await db_session.flush()
    db_session.add(
        WorkspaceMemberModel(workspace_id=default_workspace.id, user_id=sponsor.id, role=WorkspaceRole.ADMIN)
    )
    db_session.add(
        WorkspaceMemberModel(workspace_id=default_workspace.id, user_id=test_user_id, role=WorkspaceRole.ADMIN)
    )
    await db_session.commit()
    return sponsor.id


async def _register_channel_principal(agent_id: str, sponsor_id: uuid.UUID) -> None:
    async with _db_factory.begin() as db:
        agent = await db.get(AgentModel, uuid.UUID(agent_id))
        workspace = await db.get(WorkspaceModel, agent.workspace_id)
        await PrincipalRegistry(db).register(agent.id, workspace.org_id, sponsor_id, registered_by=sponsor_id)


async def _create_agent(client: AsyncClient, sponsor_id: uuid.UUID, persona: str = "Draft persona") -> dict:
    resp = await client.post(
        "/api/agents",
        json={
            "name": "Channel Agent",
            "model_config": {"model": "gpt-4o"},
            "mode": "chat",
            "persona": persona,
        },
    )
    assert resp.status_code == 201
    agent = resp.json()
    await _register_channel_principal(agent["id"], sponsor_id)
    return agent


async def _commit(client: AsyncClient, agent_id: str) -> dict:
    resp = await client.post(f"/api/agents/{agent_id}/versions/commit", json={})
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _publish(client: AsyncClient, agent_id: str, version: int) -> None:
    resp = await client.post(f"/api/agents/{agent_id}/publish/{version}")
    assert resp.status_code == 200, resp.text


async def _create_channel(client: AsyncClient, agent_id: str, **overrides: object) -> dict:
    payload: dict = {"name": "api-chan", "type": "api", "agent_id": agent_id}
    payload.update(overrides)
    return await client.post("/api/channels", json=payload)


async def test_create_channel_requires_published_version(client: AsyncClient, channel_sponsor) -> None:
    agent = await _create_agent(client, channel_sponsor)
    resp = await _create_channel(client, agent["id"])
    assert resp.status_code == 400
    assert "no published version" in resp.json()["detail"]["error"]["message"]


async def test_create_channel_wired_and_placeholder(client: AsyncClient, channel_sponsor) -> None:
    agent = await _create_agent(client, channel_sponsor)
    await _commit(client, agent["id"])
    await _publish(client, agent["id"], 1)

    api_resp = await _create_channel(client, agent["id"], name="api-main")
    assert api_resp.status_code == 201, api_resp.text
    assert api_resp.json()["status"] == "active"
    assert api_resp.json()["bind_mode"] == "published"

    embed_resp = await _create_channel(client, agent["id"], name="embed-hold", type="webhook")
    assert embed_resp.status_code == 201
    assert embed_resp.json()["status"] == "unwired"

    im_resp = await _create_channel(client, agent["id"], name="im-missing", type="im")
    assert im_resp.status_code == 400
    im_resp = await _create_channel(client, agent["id"], name="im-ok", type="im", config={"provider": "feishu"})
    assert im_resp.status_code == 201


async def test_pinned_create_requires_existing_version(client: AsyncClient, channel_sponsor) -> None:
    agent = await _create_agent(client, channel_sponsor)
    await _commit(client, agent["id"])
    await _publish(client, agent["id"], 1)

    resp = await _create_channel(client, agent["id"], bind_mode="pinned", pinned_version=99)
    assert resp.status_code == 400

    resp = await _create_channel(client, agent["id"], bind_mode="pinned")
    assert resp.status_code == 400

    resp = await _create_channel(client, agent["id"], name="pin-ok", bind_mode="pinned", pinned_version=1)
    assert resp.status_code == 201
    assert resp.json()["pinned_version"] == 1


async def _invoke_channel(
    client: AsyncClient,
    channel_id: str,
    *,
    json: dict | None = None,
    headers: dict | None = None,
    version: int | None = None,
) -> object:
    """Invoke a channel with ``_process_chat`` patched out; return the response.

    The patch captures the ``preloaded_agent`` the route resolved so tests
    assert on the frozen config without running the LLM stack.
    """
    url = f"/v1/channels/{channel_id}/chat/completions"
    if version is not None:
        url += f"?version={version}"
    with patch(
        "hecate.channel.api.v1.channels._process_chat",
        new=AsyncMock(return_value={"choices": []}),
    ) as mock_chat:
        resp = await client.post(
            url,
            json=json or {"model": "ignored", "messages": [{"role": "user", "content": "hi"}]},
            headers=headers or {},
        )
        return resp, mock_chat


async def test_published_channel_follows_new_publish(client: AsyncClient, channel_sponsor) -> None:
    agent = await _create_agent(client, channel_sponsor, persona="Persona V1")
    agent_id = agent["id"]
    await _commit(client, agent_id)
    await _publish(client, agent_id, 1)
    channel = (await _create_channel(client, agent_id, name="pub")).json()

    resp, mock = await _invoke_channel(client, channel["id"])
    assert resp.status_code == 200
    assert resp.headers[AI_GENERATED_HEADER] == "true"
    assert mock.call_args.kwargs["preloaded_agent"].persona == "Persona V1"

    await client.put(f"/api/agents/{agent_id}", json={"persona": "Persona V2"})
    await _commit(client, agent_id)
    await _publish(client, agent_id, 2)

    resp, mock = await _invoke_channel(client, channel["id"])
    assert resp.status_code == 200
    assert mock.call_args.kwargs["preloaded_agent"].persona == "Persona V2"


async def test_pinned_channel_ignores_new_publish(client: AsyncClient, channel_sponsor) -> None:
    agent = await _create_agent(client, channel_sponsor, persona="Persona V1")
    agent_id = agent["id"]
    await _commit(client, agent_id)
    await _publish(client, agent_id, 1)
    channel = (await _create_channel(client, agent_id, name="pin", bind_mode="pinned", pinned_version=1)).json()

    await client.put(f"/api/agents/{agent_id}", json={"persona": "Persona V2"})
    await _commit(client, agent_id)
    await _publish(client, agent_id, 2)

    resp, mock = await _invoke_channel(client, channel["id"])
    assert resp.status_code == 200
    assert mock.call_args.kwargs["preloaded_agent"].persona == "Persona V1"


async def test_explicit_version_override(client: AsyncClient, channel_sponsor) -> None:
    agent = await _create_agent(client, channel_sponsor, persona="Persona V1")
    agent_id = agent["id"]
    await _commit(client, agent_id)
    await _publish(client, agent_id, 1)
    channel = (await _create_channel(client, agent_id, name="pub")).json()

    # Header override pins the call to v1 even after v2 goes live.
    await client.put(f"/api/agents/{agent_id}", json={"persona": "Persona V2"})
    await _commit(client, agent_id)
    await _publish(client, agent_id, 2)

    resp, mock = await _invoke_channel(client, channel["id"], headers={"X-Agent-Version": "1"})
    assert resp.status_code == 200
    assert mock.call_args.kwargs["preloaded_agent"].persona == "Persona V1"

    resp, mock = await _invoke_channel(client, channel["id"], version=1)
    assert resp.status_code == 200
    assert mock.call_args.kwargs["preloaded_agent"].persona == "Persona V1"

    resp, _ = await _invoke_channel(client, channel["id"], headers={"X-Agent-Version": "99"})
    assert resp.status_code == 404

    resp, _ = await _invoke_channel(client, channel["id"], headers={"X-Agent-Version": "abc"})
    assert resp.status_code == 400


async def test_direct_agent_endpoint_serves_live_draft(client: AsyncClient, channel_sponsor) -> None:
    agent = await _create_agent(client, channel_sponsor, persona="Live draft")
    agent_id = agent["id"]
    await _commit(client, agent_id)
    await _publish(client, agent_id, 1)
    await client.put(f"/api/agents/{agent_id}", json={"persona": "Newer draft"})

    with patch(
        "hecate.channel.api.v1.agents._process_chat",
        new=AsyncMock(return_value={"choices": []}),
    ) as mock:
        resp = await client.post(
            f"/v1/agents/{agent_id}/chat/completions",
            json={"model": "ignored", "messages": [{"role": "user", "content": "hi"}]},
        )
    assert resp.status_code == 200
    assert mock.call_args.kwargs["preloaded_agent"].persona == "Newer draft"


async def test_delete_pinned_version_conflict(client: AsyncClient, channel_sponsor) -> None:
    agent = await _create_agent(client, channel_sponsor)
    agent_id = agent["id"]
    await _commit(client, agent_id)
    await _publish(client, agent_id, 1)
    await _commit(client, agent_id)  # v2 unpublished — pin this one

    await _create_channel(client, agent_id, name="pin", bind_mode="pinned", pinned_version=2)

    resp = await client.delete(f"/api/agents/{agent_id}/versions/2")
    assert resp.status_code == 409
    assert resp.json()["detail"]["error"]["code"] == "VERSION_PINNED"
    assert "pin" in resp.json()["detail"]["error"]["message"]

    # The published version is separately protected.
    resp = await client.delete(f"/api/agents/{agent_id}/versions/1")
    assert resp.status_code == 409
    assert resp.json()["detail"]["error"]["code"] == "VERSION_PUBLISHED"


async def test_repoint_and_mode_switch(client: AsyncClient, channel_sponsor) -> None:
    agent = await _create_agent(client, channel_sponsor)
    agent_id = agent["id"]
    await _commit(client, agent_id)
    await _publish(client, agent_id, 1)
    await _commit(client, agent_id)
    channel = (await _create_channel(client, agent_id, name="pin", bind_mode="pinned", pinned_version=1)).json()

    resp = await client.put(f"/api/channels/{channel['id']}", json={"pinned_version": 2})
    assert resp.status_code == 200
    assert resp.json()["pinned_version"] == 2

    resp = await client.put(f"/api/channels/{channel['id']}", json={"bind_mode": "published"})
    assert resp.status_code == 200
    assert resp.json()["bind_mode"] == "published"
    assert resp.json()["pinned_version"] is None

    resp = await client.put(f"/api/channels/{channel['id']}", json={"bind_mode": "pinned", "pinned_version": 99})
    assert resp.status_code == 400


async def test_disabled_channel_not_invokable(client: AsyncClient, channel_sponsor) -> None:
    agent = await _create_agent(client, channel_sponsor)
    agent_id = agent["id"]
    await _commit(client, agent_id)
    await _publish(client, agent_id, 1)
    channel = (await _create_channel(client, agent_id, name="off")).json()

    await client.put(f"/api/channels/{channel['id']}", json={"status": "disabled"})
    resp, _ = await _invoke_channel(client, channel["id"])
    assert resp.status_code == 409
    assert resp.json()["detail"]["error"]["code"] == "CHANNEL_NOT_INVOKABLE"


async def test_unwired_channel_not_invokable(client: AsyncClient, channel_sponsor) -> None:
    agent = await _create_agent(client, channel_sponsor)
    agent_id = agent["id"]
    await _commit(client, agent_id)
    await _publish(client, agent_id, 1)
    channel = (await _create_channel(client, agent_id, name="hold", type="embed")).json()

    resp, _ = await _invoke_channel(client, channel["id"])
    assert resp.status_code == 409


async def test_channel_not_found(client: AsyncClient) -> None:
    fake = str(uuid.uuid4())
    resp, _ = await _invoke_channel(client, fake)
    assert resp.status_code == 404


async def test_channel_activation_and_reenabling_require_a_current_sponsor(client, channel_sponsor):
    agent = await _create_agent(client, channel_sponsor)
    await _commit(client, agent["id"])
    await _publish(client, agent["id"], 1)
    opened = await _create_channel(client, agent["id"])
    assert opened.status_code == 201
    endpoint = f"/api/channels/{opened.json()['id']}"
    await client.put(f"/api/agents/{agent['id']}", json={"persona": "Candidate"})
    await _commit(client, agent["id"])

    async with _db_factory.begin() as db:
        sponsor = await db.get(UserModel, channel_sponsor)
        sponsor.active = False

    promotion = await client.post(f"/api/agents/{agent['id']}/publish/2", json={"force": True})
    assert promotion.status_code == 409
    assert promotion.json()["detail"]["error"]["code"] == "CHANNEL_AUTHORITY_BLOCKED"
    assert (await client.put(endpoint, json={"status": "disabled"})).status_code == 200

    rejected = await _create_channel(client, agent["id"], name="denied")
    assert rejected.status_code == 400
    assert "sponsor_inactive" in rejected.json()["detail"]["error"]["message"]
    disabled = await client.put(endpoint, json={"status": "active"})
    assert disabled.status_code == 400
    assert (await client.get(endpoint)).json()["status"] == "disabled"


@pytest.mark.parametrize(
    "binding,stream,override",
    [({}, False, ""), ({"bind_mode": "pinned", "pinned_version": 1}, True, "?version=1")],
)
async def test_active_channel_rechecks_sponsor_before_model(
    client, channel_sponsor, monkeypatch, binding, stream, override
):
    agent = await _create_agent(client, channel_sponsor)
    await _commit(client, agent["id"])
    await _publish(client, agent["id"], 1)
    opened = await _create_channel(client, agent["id"], **binding)
    assert opened.status_code == 201
    endpoint = f"/v1/channels/{opened.json()['id']}/chat/completions{override}"
    model = AsyncMock(
        return_value=LLMResponse(
            content='{"answer":"ok"}',
            model="gpt-4o",
            finish_reason="stop",
            usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        )
    )
    monkeypatch.setattr("hecate.channel.api.v1.chat.llm_service.chat", model)
    body = {
        "messages": [{"role": "user", "content": "Hello"}],
        "stream": stream,
        "output_schema": {"type": "object", "properties": {"answer": {"type": "string"}}},
    }
    allowed = await client.post(endpoint, json=body)
    assert allowed.status_code == 200, allowed.text
    assert model.await_count == 1
    model.reset_mock()

    async with _db_factory.begin() as db:
        sponsor = await db.get(UserModel, channel_sponsor)
        sponsor.active = False

    denied = await client.post(endpoint, json=body)
    assert (denied.status_code, model.await_count) == (403, 0)
    assert str(channel_sponsor) not in denied.text


@pytest.mark.parametrize("raw", [False, True])
async def test_direct_production_chat_refuses_invalid_sponsor(client, channel_sponsor, monkeypatch, raw):
    agent = await _create_agent(client, channel_sponsor)
    await _commit(client, agent["id"])
    await _publish(client, agent["id"], 1)
    model = AsyncMock()
    monkeypatch.setattr("hecate.channel.api.v1.chat.llm_service.chat", model)
    async with _db_factory.begin() as db:
        member = await db.get(
            WorkspaceMemberModel,
            (await db.scalar(select(WorkspaceMemberModel.id).where(WorkspaceMemberModel.user_id == channel_sponsor))),
        )
        member.role = WorkspaceRole.VIEWER
    payload = {"messages": [{"role": "user", "content": "Hello"}]}
    if raw:
        endpoint = "/v1/chat/completions"
        payload.update({"agent_id": agent["id"], "model": "ignored"})
    else:
        endpoint = f"/v1/agents/{agent['id']}/chat/completions"
    denied = await client.post(endpoint, json=payload)
    assert (denied.status_code, model.await_count) == (403, 0)


async def test_published_channel_rechecks_when_session_lock_is_released(client, channel_sponsor, monkeypatch):
    import asyncio

    from hecate.studio.session_lock import session_lock_manager

    agent = await _create_agent(client, channel_sponsor)
    await _commit(client, agent["id"])
    await _publish(client, agent["id"], 1)
    opened = await _create_channel(client, agent["id"])
    endpoint = f"/v1/channels/{opened.json()['id']}/chat/completions"
    model = AsyncMock()
    monkeypatch.setattr("hecate.channel.api.v1.chat.llm_service.chat", model)
    session_id = str(uuid.uuid4())
    payload = {"messages": [{"role": "user", "content": "Hello"}], "session_id": session_id}

    async def wait_for_queue():
        while session_lock_manager.get_queue_position(session_id) != 2:
            await asyncio.sleep(0.01)

    async with asyncio.TaskGroup() as group, session_lock_manager.acquire(session_id):
        request = group.create_task(client.post(endpoint, json=payload))
        await asyncio.wait_for(wait_for_queue(), timeout=5)
        async with _db_factory.begin() as db:
            sponsor = await db.get(UserModel, channel_sponsor)
            sponsor.active = False
    assert (request.result().status_code, model.await_count) == (403, 0)


async def test_channel_stream_stops_releasing_content_after_revocation(client, channel_sponsor, monkeypatch):
    agent = await _create_agent(client, channel_sponsor)
    await _commit(client, agent["id"])
    await _publish(client, agent["id"], 1)
    opened = await _create_channel(client, agent["id"])
    endpoint = f"/v1/channels/{opened.json()['id']}/chat/completions"
    model_calls = []

    async def provider(**kwargs):
        model_calls.append(kwargs)
        yield {"content": "allowed-before-revocation"}
        async with _db_factory.begin() as db:
            sponsor = await db.get(UserModel, channel_sponsor)
            sponsor.active = False
        yield {"content": "protected-after-revocation"}

    monkeypatch.setattr("hecate.channel.api.v1.chat.llm_service.chat_stream", provider)
    response = await client.post(endpoint, json={"messages": [{"role": "user", "content": "Hello"}], "stream": True})
    assert response.status_code == 200 and len(model_calls) == 1
    assert "allowed-before-revocation" in response.text
    assert "protected-after-revocation" not in response.text
    assert "authority_unavailable" in response.text


@pytest.mark.parametrize("stream", [False, True])
async def test_provider_retry_rechecks_live_authority(client, channel_sponsor, monkeypatch, stream):
    from types import SimpleNamespace

    agent = await _create_agent(client, channel_sponsor)
    await _commit(client, agent["id"])
    await _publish(client, agent["id"], 1)
    opened = await _create_channel(client, agent["id"])
    endpoint = f"/v1/channels/{opened.json()['id']}/chat/completions"
    attempts = []

    async def provider(**kwargs):
        attempts.append(kwargs)
        async with _db_factory.begin() as db:
            sponsor = await db.get(UserModel, channel_sponsor)
            sponsor.active = False
        raise ConnectionError("retryable provider failure")

    monkeypatch.setattr("hecate_llm.service._get_litellm", lambda: SimpleNamespace(acompletion=provider))
    monkeypatch.setattr(
        "hecate.channel.api.v1.chat._get_provider_config",
        AsyncMock(return_value={"num_retries": 2}),
    )
    denied = await client.post(endpoint, json={"messages": [{"role": "user", "content": "Hello"}], "stream": stream})
    assert denied.status_code == (200 if stream else 409)
    assert "authority_unavailable" in denied.text
    assert len(attempts) == 1
    assert attempts[0]["num_retries"] == attempts[0]["max_retries"] == 0


@pytest.mark.parametrize(
    "condition",
    ["member_removed", "principal_suspended", "principal_revoked", "nhi_expired", "scim_expired", "unavailable"],
)
async def test_published_channel_fails_closed_for_restricted_facts(client, channel_sponsor, monkeypatch, condition):
    agent = await _create_agent(client, channel_sponsor)
    await _commit(client, agent["id"])
    await _publish(client, agent["id"], 1)
    opened = await _create_channel(client, agent["id"])
    endpoint = f"/v1/channels/{opened.json()['id']}/chat/completions"
    model = AsyncMock()
    monkeypatch.setattr("hecate.channel.api.v1.chat.llm_service.chat", model)
    async with _db_factory.begin() as db:
        principal = await db.scalar(
            select(AgentPrincipalModel).where(AgentPrincipalModel.agent_id == uuid.UUID(agent["id"]))
        )
        if condition == "member_removed":
            member = await db.scalar(
                select(WorkspaceMemberModel).where(WorkspaceMemberModel.user_id == channel_sponsor)
            )
            member.deleted = True
        elif condition == "principal_suspended":
            principal.lifecycle = PrincipalLifecycle.SUSPENDED
        elif condition == "principal_revoked":
            principal.lifecycle = PrincipalLifecycle.REVOKED
        elif condition == "nhi_expired":
            principal.identity_provider = "https://test.example"
            principal.idp_subject = "nhi-test"
            principal.idp_valid_until = datetime.now(UTC) - timedelta(seconds=1)
        elif condition == "scim_expired":
            sponsor = await db.get(UserModel, channel_sponsor)
            sponsor.scim_organization_id = principal.organization_id
            sponsor.scim_valid_until = datetime.now(UTC) - timedelta(seconds=1)
        else:
            monkeypatch.setattr(
                "hecate.core.composition.principal_identity.read_principal_authority",
                AsyncMock(side_effect=OperationalError("select", {}, RuntimeError("injected read failure"))),
            )
    denied = await client.post(endpoint, json={"messages": [{"role": "user", "content": "Hello"}]})
    assert (denied.status_code, model.await_count) == (403, 0)
