"""API tests for named dataset versions (7.3b).

Covers the version endpoints (create/list/get/delete/checkout/diff).
The workflow publish-gate endpoints retired with the graph workflow
surface (M1-T2) and their tests retired with them.
"""

from __future__ import annotations

import uuid

import pytest
from httpx import AsyncClient


async def _create_dataset(client: AsyncClient) -> dict:
    resp = await client.post(
        "/api/evaluation/datasets",
        json={"name": f"ds-{uuid.uuid4()}"},
    )
    assert resp.status_code == 201
    return resp.json()


async def _seed_items(client: AsyncClient, dataset_id: str, *, count: int = 3) -> None:
    items = [{"query": f"q{i}", "expected_answer": f"a{i}"} for i in range(count)]
    resp = await client.post(f"/api/evaluation/datasets/{dataset_id}/items", json=items)
    assert resp.status_code in (200, 201)


class TestDatasetVersionEndpoints:
    @pytest.mark.asyncio
    async def test_create_then_get_then_list(self, client: AsyncClient) -> None:
        ds = await _create_dataset(client)
        await _seed_items(client, ds["id"], count=2)

        create = await client.post(f"/api/evaluation/datasets/{ds['id']}/versions", json={"name": "v1"})
        assert create.status_code == 201, create.text
        body = create.json()
        assert body["name"] == "v1"
        assert body["dataset_id"] == ds["id"]
        assert len(body["items"]) == 2
        assert len(body["content_hash"]) == 64

        get = await client.get(f"/api/evaluation/datasets/{ds['id']}/versions/{body['id']}")
        assert get.status_code == 200
        assert get.json()["id"] == body["id"]

        listing = await client.get(f"/api/evaluation/datasets/{ds['id']}/versions")
        assert listing.status_code == 200
        listing_body = listing.json()
        assert listing_body["total"] == 1
        # List endpoint strips items to keep responses compact.
        assert "items" not in listing_body["items"][0]

    @pytest.mark.asyncio
    async def test_duplicate_name_409(self, client: AsyncClient) -> None:
        ds = await _create_dataset(client)
        await _seed_items(client, ds["id"], count=1)
        first = await client.post(f"/api/evaluation/datasets/{ds['id']}/versions", json={"name": "v1"})
        assert first.status_code == 201
        second = await client.post(f"/api/evaluation/datasets/{ds['id']}/versions", json={"name": "v1"})
        assert second.status_code == 409
        assert second.json()["detail"]["error"]["code"] == "NAME_CONFLICT"

    @pytest.mark.asyncio
    async def test_unknown_dataset_404(self, client: AsyncClient) -> None:
        resp = await client.post(f"/api/evaluation/datasets/{uuid.uuid4()}/versions", json={"name": "v1"})
        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_soft_deleted_version_404_and_name_reserved(self, client: AsyncClient) -> None:
        ds = await _create_dataset(client)
        await _seed_items(client, ds["id"], count=1)
        v = await client.post(f"/api/evaluation/datasets/{ds['id']}/versions", json={"name": "v1"})
        assert v.status_code == 201
        version_id = v.json()["id"]

        delete = await client.delete(f"/api/evaluation/datasets/{ds['id']}/versions/{version_id}")
        assert delete.status_code == 204

        get = await client.get(f"/api/evaluation/datasets/{ds['id']}/versions/{version_id}")
        assert get.status_code == 404

        retry = await client.post(f"/api/evaluation/datasets/{ds['id']}/versions", json={"name": "v1"})
        assert retry.status_code == 409

    @pytest.mark.asyncio
    async def test_checkout_replaces_live_items(self, client: AsyncClient) -> None:
        ds = await _create_dataset(client)
        await _seed_items(client, ds["id"], count=2)
        version = (await client.post(f"/api/evaluation/datasets/{ds['id']}/versions", json={"name": "v1"})).json()

        # Mutate live then checkout — original 2 should return.
        listing = (await client.get(f"/api/evaluation/datasets/{ds['id']}/items")).json()
        target_id = listing["items"][0]["id"]
        await client.delete(f"/api/evaluation/datasets/{ds['id']}/items/{target_id}")

        checkout = await client.post(f"/api/evaluation/datasets/{ds['id']}/versions/{version['id']}/checkout")
        assert checkout.status_code == 200
        body = checkout.json()
        assert body["live_items_after"] == 2

        after = (await client.get(f"/api/evaluation/datasets/{ds['id']}/items")).json()
        assert {item["query"] for item in after["items"]} == {"q0", "q1"}

    @pytest.mark.asyncio
    async def test_diff_against_live(self, client: AsyncClient) -> None:
        ds = await _create_dataset(client)
        await _seed_items(client, ds["id"], count=2)
        version = (await client.post(f"/api/evaluation/datasets/{ds['id']}/versions", json={"name": "v1"})).json()

        diff = await client.get(f"/api/evaluation/datasets/{ds['id']}/versions/{version['id']}/diff?against=live")
        assert diff.status_code == 200
        body = diff.json()
        assert body["base"]["name"] == "v1"
        assert body["target"]["kind"] == "live"

    @pytest.mark.asyncio
    async def test_diff_against_invalid_against_422(self, client: AsyncClient) -> None:
        ds = await _create_dataset(client)
        await _seed_items(client, ds["id"], count=1)
        version = (await client.post(f"/api/evaluation/datasets/{ds['id']}/versions", json={"name": "v1"})).json()
        resp = await client.get(f"/api/evaluation/datasets/{ds['id']}/versions/{version['id']}/diff?against=garbage")
        assert resp.status_code == 422
