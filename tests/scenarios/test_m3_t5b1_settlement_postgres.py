"""Deterministic PostgreSQL races for C42 settlement targets."""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from hecate_governance.usage import ReleaseStatus, ReservationStatus, SettleStatus, UsageRecord, UsageStatus
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from hecate.models.quota import QuotaUsageModel
from hecate.ops import quota as quota_module
from hecate.ops.budget_reservations import QuotaBudgetLedger
from hecate.ops.quota import QuotaService
from scripts.m3_t5b1.budget import _contested_transaction
from scripts.m3_t5b1.probe import (
    BACKEND_PID,
    DATABASE_ENV,
    add_quota,
    engine_for_probe,
    isolated_workspaces,
    wait_for_blocker_or_commit,
    worker,
)

pytestmark = pytest.mark.skipif(not os.environ.get(DATABASE_ENV), reason=f"requires a disposable {DATABASE_ENV}")


async def test_cross_period_revision_and_duplicate_serialize(monkeypatch: pytest.MonkeyPatch) -> None:
    """Correct only the original period and confirm the duplicate in an independent process."""

    class Clock(datetime):
        instant = datetime(2026, 11, 30, 23, 59, 59, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.instant

    monkeypatch.setattr(quota_module, "datetime", Clock)
    engine = engine_for_probe()
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with isolated_workspaces(sessions, 1) as (workspace,):
            key = uuid4().hex
            async with sessions.begin() as db:
                quota_id = await add_quota(db, workspace, 100)
                ledger = QuotaBudgetLedger(db, workspace_id=workspace)
                await ledger.reserve(key, 5)
                await ledger.settle(UsageRecord(key, 4, UsageStatus.ESTIMATED))
            Clock.instant = datetime(2026, 12, 1, tzinfo=UTC)
            async with sessions.begin() as db:
                await QuotaService(db, workspace).record_usage("cost", "workspace", workspace, "monthly", 7)

            async with sessions() as db:
                ledger = QuotaBudgetLedger(db, workspace_id=workspace)
                assert (await ledger.settle(UsageRecord(key, 2, UsageStatus.ACTUAL))).status is SettleStatus.REVISED
                await db.rollback()
            async with sessions() as db:
                ledger = QuotaBudgetLedger(db, workspace_id=workspace)
                assert (await ledger.usage_for(key)).units == 4
                assert (await ledger.settle(UsageRecord(key, 1, UsageStatus.ACTUAL))).status is SettleStatus.REVISED
                result = await _contested_transaction(sessions, workspace, "settle", key, db)
            assert result["outcome"] == SettleStatus.IDEMPOTENT_CONFIRMED.value
            async with sessions() as db:
                rows = list(
                    await db.scalars(
                        select(QuotaUsageModel.used_value)
                        .where(QuotaUsageModel.quota_id == quota_id)
                        .order_by(QuotaUsageModel.period_start)
                    )
                )
                assert rows == [1, 7]
    finally:
        await engine.dispose()


@pytest.mark.parametrize("reset_first", [True, False], ids=["reset-first", "revision-first"])
async def test_reset_and_revision_commit_in_workspace_lock_order(reset_first: bool) -> None:
    """Serialize both orderings against a second PostgreSQL application process."""
    engine = engine_for_probe()
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with isolated_workspaces(sessions, 1) as (workspace,):
            key = uuid4().hex
            async with sessions.begin() as db:
                quota_id = await add_quota(db, workspace, 100)
                ledger = QuotaBudgetLedger(db, workspace_id=workspace)
                await ledger.reserve(key, 5)
                await ledger.settle(UsageRecord(key, 4, UsageStatus.ESTIMATED))
            async with sessions() as db:
                if reset_first:
                    assert await QuotaService(db, workspace).reset_quota(quota_id)
                    outcome = await _contested_transaction(sessions, workspace, "settle", key, db)
                    assert outcome["outcome"] == SettleStatus.CONFLICT.value
                else:
                    ledger = QuotaBudgetLedger(db, workspace_id=workspace)
                    assert (await ledger.settle(UsageRecord(key, 2, UsageStatus.ACTUAL))).status is SettleStatus.REVISED
                    outcome = await _contested_transaction(sessions, workspace, "reset", str(quota_id), db)
                    assert outcome["outcome"] == "reset"
            async with sessions.begin() as db:
                await QuotaService(db, workspace).record_usage("cost", "workspace", workspace, "monthly", 7)
                ledger = QuotaBudgetLedger(db, workspace_id=workspace)
                assert (await ledger.settle(UsageRecord(key, 3, UsageStatus.ACTUAL))).status is SettleStatus.CONFLICT
                assert (await ledger.usage_for(key)).units == (4 if reset_first else 2)
            async with sessions() as db:
                assert list(
                    await db.scalars(select(QuotaUsageModel.used_value).where(QuotaUsageModel.quota_id == quota_id))
                ) == [7]
    finally:
        await engine.dispose()


async def test_unmetered_quota_retry_before_any_definition() -> None:
    """Serialize the same unlimited reservation across processes without double holds."""
    engine = engine_for_probe()
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with isolated_workspaces(sessions, 1) as (workspace,):
            key = uuid4().hex
            async with sessions() as db:
                ledger = QuotaBudgetLedger(db, workspace_id=workspace)
                outcome = await ledger.reserve(key, 1)
                assert outcome.remaining == float("inf")
                replay = await _contested_transaction(sessions, workspace, "reserve", key, db)
                assert replay["outcome"] == ReservationStatus.RESERVED.value
            async with sessions() as db:
                ledger = QuotaBudgetLedger(db, workspace_id=workspace)
                assert await ledger.remaining() == float("inf")
                assert (await ledger.reserve(key, 1)).remaining == float("inf")
    finally:
        await engine.dispose()


async def test_recovery_lock_orders_unknown_release_and_settlement() -> None:
    """Race a release and an actual settlement against recovery of an unknown hold."""
    engine = engine_for_probe()
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with isolated_workspaces(sessions, 1) as (workspace,):
            key = uuid4().hex
            async with sessions.begin() as db:
                quota_id = await add_quota(db, workspace, 100)
                ledger = QuotaBudgetLedger(db, workspace_id=workspace)
                await ledger.reserve(key, 5)
                await ledger.settle(UsageRecord(key, 0, UsageStatus.UNKNOWN))
            async with AsyncExitStack() as processes, sessions() as db, asyncio.TaskGroup() as tasks:
                ledger = QuotaBudgetLedger(db, workspace_id=workspace)
                async with ledger.locked_scope() as recovery:
                    first_pid = await db.scalar(BACKEND_PID)
                    assert (await recovery.reservation_state(key))["unknown_hold"]
                    contenders = []
                    for operation in ("release", "settle"):
                        pid, stream = await processes.enter_async_context(worker(workspace, operation, key))
                        contenders.append((pid, tasks.create_task(stream.readline())))
                    async with sessions() as observer:
                        for pid, result in contenders:
                            assert await wait_for_blocker_or_commit(observer, pid, first_pid, result)
                released, settled = [
                    json.loads(await asyncio.wait_for(result, 20))["outcome"] for _, result in contenders
                ]
            assert released in {ReleaseStatus.HELD_FOR_RECONCILIATION.value, ReleaseStatus.NO_RESERVATION.value}
            assert settled == SettleStatus.SETTLED.value
            async with sessions() as db:
                assert (
                    await db.scalar(select(QuotaUsageModel.used_value).where(QuotaUsageModel.quota_id == quota_id)) == 1
                )
                state = await QuotaBudgetLedger(db, workspace_id=workspace).reservation_state(key)
                assert state["settled"] and not state["unknown_hold"] and not state["released"]
    finally:
        await engine.dispose()
