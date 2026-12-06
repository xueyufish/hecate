"""Opt-in PostgreSQL integration checks for managed lease review repairs.

HECATE_REVIEW_POSTGRES_URL must point at an explicitly provisioned test
database. Each test owns and removes only its randomly named schema.
"""

from __future__ import annotations

import asyncio
import os
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from hecate.execution.governance_events import PlatformEventService
from hecate.models.platform_event import PlatformEventModel
from tests.test_execution.test_event_position_fencing import WS, _envelope

POSTGRES_URL = os.environ.get("HECATE_REVIEW_POSTGRES_URL")
pytestmark = pytest.mark.skipif(not POSTGRES_URL, reason="requires isolated HECATE_REVIEW_POSTGRES_URL")


@pytest.fixture
async def pg_review():
    admin = create_async_engine(POSTGRES_URL)
    schema = "hecate_review_" + uuid.uuid4().hex
    async with admin.begin() as conn:
        await conn.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(POSTGRES_URL, connect_args={"server_settings": {"search_path": schema}})
    try:
        yield engine
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(sa.text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()


async def test_pg_concurrent_allocation_retries_in_original_transaction(pg_review, monkeypatch):
    """Two concurrent allocators fence on the per-run sequence and land on
    distinct positions (the position uniqueness the baseline enforces).
    """

    async with pg_review.begin() as conn:
        await conn.run_sync(PlatformEventModel.__table__.create)
    sessions = async_sessionmaker(pg_review, expire_on_commit=False)
    ready = asyncio.Event()
    allocators = []
    original = PlatformEventService.next_sequence

    async def synchronized(service, *args):
        position = await original(service, *args)
        if service not in allocators:
            allocators.append(service)
            if len(allocators) == 2:
                ready.set()
            await ready.wait()
        return position

    monkeypatch.setattr(PlatformEventService, "next_sequence", synchronized)

    async def append(event_id):
        async with sessions() as db:
            result = await PlatformEventService(db).append_resequenced(_envelope(event_id), workspace_id=WS)
            await db.commit()
            return result

    async with asyncio.timeout(30):
        first, second = await asyncio.gather(append("one"), append("two"))
    assert {first.source_sequence, second.source_sequence} == {0, 1}
    async with sessions() as db:
        assert set((await db.execute(sa.select(PlatformEventModel.event_id))).scalars()) == {"one", "two"}
