"""Quota management and usage through the mounted HTTP router."""

from __future__ import annotations

from uuid import uuid4

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.models.workspace import WorkspaceModel
from hecate.ops.quota import QuotaService


async def test_current_usage_route(
    client: AsyncClient, db_session: AsyncSession, default_workspace: WorkspaceModel
) -> None:
    """Read typed usage, balance and UUID details through the same router."""
    workspace_id = default_workspace.id
    body = {
        "name": "Shared quota name",
        "resource_type": "cost",
        "scope": "workspace",
        "scope_id": str(workspace_id),
        "window_type": "monthly",
        "limit_value": 10,
    }
    created = await client.post("/api/quotas", json=body)
    assert created.status_code == 201, created.text
    quota_id = created.json()["id"]
    service = QuotaService(db_session, workspace_id)
    await service.record_usage("cost", "workspace", workspace_id, "monthly", 3)

    other_workspace = uuid4()
    other_service = QuotaService(db_session, other_workspace)
    foreign = await other_service.create_quota(**{**body, "scope_id": other_workspace})
    await db_session.commit()

    response = await client.get("/api/quotas/usage", params={"resource_type": "cost"})
    assert response.status_code == 200, response.text
    (usage,) = response.json()
    assert usage["quota_id"] == quota_id
    assert usage["used_value"] == 3
    assert usage["remaining"] == 7

    filtered = await client.get("/api/quotas/usage", params={"resource_type": "tokens"})
    assert filtered.status_code == 200, filtered.text
    assert filtered.json() == []
    listed = await client.get("/api/quotas", params={"resource_type": "cost", "scope": "workspace"})
    assert listed.status_code == 200, listed.text
    assert [row["id"] for row in listed.json()] == [quota_id]
    assert (await client.get(f"/api/quotas/{quota_id}")).json()["id"] == quota_id
    foreign_path = f"/api/quotas/{foreign.id}"
    assert (await client.get(foreign_path)).status_code == 404
    assert (await client.put(foreign_path, json={"limit_value": 99})).status_code == 404
    assert (await client.post(f"{foreign_path}/reset")).status_code == 404
    assert (await client.delete(foreign_path)).status_code == 404
    assert (await other_service.get_quota(foreign.id)).limit_value == 10

    updated = await client.put(f"/api/quotas/{quota_id}", json={"limit_value": 11})
    assert updated.status_code == 200 and updated.json()["limit_value"] == 11
    assert (await client.post(f"/api/quotas/{quota_id}/reset")).status_code == 200
    assert (await client.get("/api/quotas/usage")).json()[0]["used_value"] == 0
    assert (await client.delete(f"/api/quotas/{quota_id}")).status_code == 204
    assert (await client.get(f"/api/quotas/{quota_id}")).status_code == 404
    assert (await client.get("/api/quotas/usage")).json() == []
