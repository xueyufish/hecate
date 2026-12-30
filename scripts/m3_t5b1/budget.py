"""Verify the last reservation and duplicate settlement across application processes."""

from __future__ import annotations

import asyncio
import json

from hecate_governance.usage import ReleaseStatus, ReservationStatus, SettleStatus, UsageRecord, UsageStatus
from sqlalchemy.ext.asyncio import async_sessionmaker

from hecate.ops.budget_reservations import QuotaBudgetLedger
from scripts.m3_t5b1.probe import (
    BACKEND_PID,
    add_quota,
    engine_for_probe,
    isolated_workspaces,
    usage_values,
    wait_for_blocker_or_commit,
    worker,
)


async def _contested_transaction(sessions, workspace, operation, key, first):
    async with worker(workspace, operation, key) as (pid, stream):
        result = asyncio.create_task(stream.readline())
        try:
            first_pid = await first.scalar(BACKEND_PID)
            async with sessions() as observer:
                blocked = await wait_for_blocker_or_commit(observer, pid, first_pid, result)
            assert blocked
            await first.commit()
            line = await asyncio.wait_for(result, 20)
            if not line:
                raise RuntimeError("The budget worker failed before reporting its outcome")
            return json.loads(line)
        finally:
            if not result.done():
                result.cancel()
                await asyncio.gather(result, return_exceptions=True)


async def budget_rounds(rounds: int) -> list[dict]:
    """Check cross-process reservation, release and settlement for synthetic tenants."""
    engine = engine_for_probe()
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    results = []
    try:
        for _ in range(rounds):
            async with isolated_workspaces(sessions, 2) as (workspace, neighbor):
                winning_key = f"{workspace.hex}:first"
                async with sessions.begin() as db:
                    quota_id = await add_quota(db, workspace, 1)
                    neighbor_quota = await add_quota(db, neighbor, 1)
                async with sessions() as first:
                    ledger = QuotaBudgetLedger(first, workspace_id=workspace)
                    assert (await ledger.reserve(winning_key, 1)).status is ReservationStatus.RESERVED
                    async with sessions.begin() as db:
                        other = QuotaBudgetLedger(db, workspace_id=neighbor)
                        assert (await other.reserve(f"{neighbor.hex}:neighbor", 1)).status is ReservationStatus.RESERVED
                        assert await other.release(f"{neighbor.hex}:neighbor") is ReleaseStatus.RELEASED
                    second = await _contested_transaction(
                        sessions, workspace, "reserve", f"{workspace.hex}:second", first
                    )
                    assert second["outcome"] == ReservationStatus.INSUFFICIENT.value
                async with sessions.begin() as db:
                    ledger = QuotaBudgetLedger(db, workspace_id=workspace, session_factory=sessions)
                    assert await ledger.hold_for_reconciliation(winning_key)
                    assert await ledger.release(winning_key) is ReleaseStatus.HELD_FOR_RECONCILIATION
                async with sessions() as first:
                    ledger = QuotaBudgetLedger(first, workspace_id=workspace)
                    assert (
                        await ledger.settle(UsageRecord(winning_key, 1, UsageStatus.ACTUAL))
                    ).status is SettleStatus.SETTLED
                    replay = await _contested_transaction(sessions, workspace, "settle", winning_key, first)
                    assert replay["outcome"] == SettleStatus.IDEMPOTENT_CONFIRMED.value
                async with sessions() as db:
                    values = await usage_values(db, quota_id)
                    isolated = await usage_values(db, neighbor_quota)
                    state = await QuotaBudgetLedger(db, workspace_id=workspace).reservation_state(winning_key)
                    assert values == [1] and isolated == [0]
                    assert state is not None and state["settled"] and not state["unknown_hold"]
                results.append(
                    {
                        "reserve_waiter": second,
                        "settle_waiter": replay,
                        "observed_usage": values[0],
                        "neighbor_usage": isolated[0],
                    }
                )
        return results
    finally:
        await engine.dispose()
