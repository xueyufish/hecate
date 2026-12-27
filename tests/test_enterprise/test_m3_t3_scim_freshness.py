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
    await db_session.refresh(user)
    first = user.scim_disabled_at.replace(tzinfo=UTC)
    # Wait for no wall-clock interval: use explicit microsecond-spaced UTC values.
    latest = first + timedelta(microseconds=2)

    class RestrictionClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return latest

    with monkeypatch.context() as clock:
        clock.setattr("hecate_enterprise.scim.users.datetime", RestrictionClock)
        response = await client.put(path, headers=headers, json={"userName": user.email, "active": False})
        assert response.status_code == 200 and not response.json()["active"]
    await db_session.refresh(user)
    assert user.scim_disabled_at.replace(tzinfo=UTC) == first
    assert user.scim_last_restriction_at.replace(tzinfo=UTC) == latest
    assert user.scim_valid_until is None
    source_status = 200
    for timestamp in (active_from, first + timedelta(microseconds=1), latest):
        proof["effective_at"] = timestamp.isoformat()
        assert (await client.post(endpoint, headers=headers)).json() == {"decision": "precedes_restriction"}
    ignored = await client.put(path, headers=headers, json={"userName": user.email, "active": True})
    assert ignored.status_code == 200 and not ignored.json()["active"]
    proof.update(active=False, effective_at=(first + timedelta(microseconds=1)).isoformat())
    assert (await client.post(endpoint, headers=headers)).json() == {"decision": "accepted"}
    await db_session.refresh(user)
    assert user.scim_disabled_at.replace(tzinfo=UTC) == first
    assert user.scim_last_restriction_at.replace(tzinfo=UTC) == latest
    assert user.scim_valid_until is None
    proof.update(active=True, version=4, effective_at=active_from.isoformat())
    assert (await client.post(endpoint, headers=headers)).json() == {"decision": "older_source_time"}
    proof.update(effective_at=latest.isoformat(), valid_until=latest.isoformat())
    assert (await client.post(endpoint, headers=headers)).json() == {"decision": "invalid_source_time"}
    next_observation = datetime.now(UTC)
    # The configured source maximum age can expire an otherwise well-formed proof.
    with monkeypatch.context() as freshness:
        freshness.setattr(settings, "SCIM_EVIDENCE_MAX_AGE_SECONDS", 0)
        proof.update(effective_at=next_observation.isoformat(), valid_until=source_limit.isoformat())
        assert (await client.post(endpoint, headers=headers)).json() == {"decision": "expired_proof"}
    assert (await client.post(endpoint, headers=headers)).json() == {"decision": "accepted"}
    await db_session.refresh(user)
    assert user.active and user.scim_disabled_at is None and user.scim_source_version == 4
    assert (await client.delete(path, headers=headers)).status_code == 204
    assert (await client.post(endpoint, headers=headers)).status_code == 404

    audit = (
        await db_session.scalars(
            select(AuditLogModel).where(
                AuditLogModel.resource_id == user.id, AuditLogModel.action == "SCIM_DIRECTORY_CONFIRMATION"
            )
        )
    ).all()
    assert [row.metadata_["version"] for row in audit if row.metadata_["decision"] == "accepted"] == [2, 3, 4]
    payloads = repr([row.metadata_ for row in audit])
    assert "outbound-test-token" not in payloads and "directory-subject" not in payloads
