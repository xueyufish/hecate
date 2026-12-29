"""Quota scope, period and rollback checks against the repository unit fixture."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.models.quota import QuotaUsageModel
from hecate.ops import quota
from hecate.ops.quota import QuotaService


async def test_rolled_back_definition_is_never_used(db_session: AsyncSession) -> None:
    """Discard a rolled-back definition after reading it earlier in the transaction."""
    workspace = uuid4()
    service = QuotaService(db_session, workspace)
    await service.create_quota(
        name="Rolled back",
        resource_type="cost",
        scope="workspace",
        scope_id=workspace,
        limit_value=1,
        window_type="monthly",
    )
    assert len(await service.get_active_quotas()) == 1
    await db_session.rollback()
    assert await QuotaService(db_session, workspace).get_active_quotas() == []
    assert await service.check_quota("cost", "workspace", workspace, "monthly") == (True, float("inf"), None)


@pytest.mark.parametrize("window", ["daily", "monthly", "rolling_minute"])
async def test_period_boundaries_use_separate_usage_rows(db_session: AsyncSession, monkeypatch, window: str) -> None:
    """Record both sides of a boundary and keep the previous row available."""
    start = datetime(2026, 11, 30, 23, 59, 59, tzinfo=UTC)
    instant = start

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant

    monkeypatch.setattr(quota, "datetime", _Clock)
    workspace = uuid4()
    agent = uuid4()
    service = QuotaService(db_session, workspace)
    definition = await service.create_quota(
        name="Agent token scope",
        resource_type="tokens",
        scope="agent",
        scope_id=agent,
        limit_value=100,
        window_type=window,
    )
    await service.record_usage("tokens", "agent", agent, window, 20)
    await service.record_usage("tokens", "agent", agent, window, 5)
    assert (await service.check_quota("tokens", "agent", agent, window))[:2] == (True, 75)
    assert await service.check_quota("tokens", "agent", uuid4(), window) == (True, float("inf"), None)

    instant += timedelta(seconds=1)
    await service.record_usage("tokens", "agent", agent, window, 10)
    await db_session.commit()
    usage = await db_session.scalars(
        select(QuotaUsageModel.used_value)
        .where(QuotaUsageModel.quota_id == definition.id)
        .order_by(QuotaUsageModel.period_start)
    )
    assert list(usage) == [25, 10]
