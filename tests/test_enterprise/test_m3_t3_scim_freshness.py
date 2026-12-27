"""Verify that only a fresh scoped directory response can renew SCIM evidence."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
from pydantic import SecretStr
from sqlalchemy import select

from hecate.core.config import settings
from hecate.models.audit import AuditLogModel
from hecate.models.user import UserModel


async def test_live_directory_confirmation_is_scoped_ordered_and_audited(
    client, db_session, default_workspace, monkeypatch
):
    org = default_workspace.org_id
    await db_session.commit()
    monkeypatch.setattr(settings, "SCIM_ENABLED", True)
    monkeypatch.setattr(settings, "SCIM_ORGANIZATION_ID", org)
    monkeypatch.setattr(settings, "SCIM_BEARER_TOKEN", "scim-test-token")
    monkeypatch.setattr(settings, "SCIM_DIRECTORY_CONFIRMATION_TOKEN", SecretStr("outbound-test-token"))
    monkeypatch.setattr(settings, "SCIM_DIRECTORY_CONFIRMATION_URL", "https://directory.example/current")
    headers = {"Authorization": "Bearer scim-test-token"}
    created = await client.post(
        "/scim/v2/Users", headers=headers, json={"userName": "confirm@example.com", "externalId": "directory-subject"}
    )
    assert created.status_code == 201, created.text
    user = await db_session.get(UserModel, UUID(created.json()["id"]))
    user.scim_valid_until = datetime.now(UTC) - timedelta(minutes=1)
    await db_session.commit()

    endpoint = f"/scim/v2/Users/{user.id}/authority-confirmation"
    active_from = datetime.now(UTC) - timedelta(seconds=2)
    source_limit = active_from + timedelta(seconds=90)
    proof = {
        "organization_id": str(org),
        "subject": "directory-subject",
        "version": 2,
        "active": True,
        "effective_at": active_from.isoformat(),
        "valid_until": source_limit.isoformat(),
    }
    source_status = 200
    source_calls = []

    def directory(request):
        source_calls.append(request)
        assert request.url == httpx.URL("https://directory.example/current")
        assert request.headers["authorization"] == "Bearer outbound-test-token"
        assert json.loads(request.content) == {"organization_id": str(org), "subject": "directory-subject"}
        return httpx.Response(source_status, json=proof)

    http_client = httpx.AsyncClient

    def configured_client(**kwargs):
        assert not kwargs["follow_redirects"] and not kwargs["trust_env"]
        return http_client(transport=httpx.MockTransport(directory), **kwargs)

    monkeypatch.setattr("hecate_enterprise.scim.authority.httpx.AsyncClient", configured_client)
    assert (await client.post(endpoint)).status_code == 401
    assert not source_calls
    assert (await client.post(endpoint, headers=headers)).json() == {"decision": "accepted"}
    await db_session.refresh(user)
    assert user.scim_source_version == 2 and user.scim_valid_until.replace(tzinfo=UTC) == source_limit

    proof["valid_until"] = (source_limit + timedelta(seconds=60)).isoformat()
    assert (await client.post(endpoint, headers=headers)).json() == {"decision": "replayed_or_older"}
    proof["version"] = 1
    assert (await client.post(endpoint, headers=headers)).json() == {"decision": "replayed_or_older"}
    proof.update(version=3, organization_id=str(uuid4()))
    assert (await client.post(endpoint, headers=headers)).status_code == 503
    proof.update(organization_id=str(org), effective_at=(datetime.now(UTC) + timedelta(seconds=30)).isoformat())
    assert (await client.post(endpoint, headers=headers)).json() == {"decision": "invalid_source_time"}
    source_status = 503
    assert (await client.post(endpoint, headers=headers)).status_code == 503
    await db_session.refresh(user)
    assert user.scim_source_version == 2 and user.scim_valid_until is None

    path = endpoint.removesuffix("/authority-confirmation")
    disabled = await client.patch(
        path, headers=headers, json={"Operations": [{"op": "replace", "path": "active", "value": False}]}
    )
    assert disabled.status_code == 200 and not disabled.json()["active"]
    source_status = 200
    proof["effective_at"] = active_from.isoformat()
    assert (await client.post(endpoint, headers=headers)).json() == {"decision": "precedes_restriction"}
    proof["effective_at"] = datetime.now(UTC).isoformat()
    assert (await client.post(endpoint, headers=headers)).json() == {"decision": "accepted"}
    await db_session.refresh(user)
    assert user.active and user.scim_disabled_at is None and user.scim_source_version == 3
    assert (await client.delete(path, headers=headers)).status_code == 204
    assert (await client.post(endpoint, headers=headers)).status_code == 404

    audit = (
        await db_session.scalars(
            select(AuditLogModel).where(
                AuditLogModel.resource_id == user.id, AuditLogModel.action == "SCIM_DIRECTORY_CONFIRMATION"
            )
        )
    ).all()
    assert [row.metadata_["version"] for row in audit if row.metadata_["decision"] == "accepted"] == [2, 3]
    payloads = repr([row.metadata_ for row in audit])
    assert "outbound-test-token" not in payloads and "directory-subject" not in payloads
