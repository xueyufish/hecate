"""Deterministic PostgreSQL races for usage reported after a release (M3-T5b-1-R1).

Each race orders two transactions by observing a ``pg_blocking_pids`` wait edge
and then committing the first one; the second runs in a separate process and
reports its committed outcome. The module is also that process's entry point
(``python -m tests.scenarios.test_m3_t5b1_late_settlement_postgres``).
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from contextlib import AsyncExitStack, asynccontextmanager

import pytest
from hecate_governance.usage import ReleaseStatus, ReservationStatus, SettleStatus, UsageRecord, UsageStatus
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from hecate.models.quota import QuotaReservationModel
from hecate.ops.budget_reservations import QuotaBudgetLedger
from scripts.m3_t5b1.probe import (
    BACKEND_PID,
    DATABASE_ENV,
    add_quota,
    engine_for_probe,
    isolated_workspaces,
    usage_values,
    wait_for_blocker_or_commit,
)

pytestmark = pytest.mark.skipif(not os.environ.get(DATABASE_ENV), reason=f"requires a disposable {DATABASE_ENV}")

ROUNDS = 10


def _unknown(key: str) -> UsageRecord:
    return UsageRecord(key, 0, UsageStatus.UNKNOWN, "outcome not established")


def _actual(key: str, units: int) -> UsageRecord:
    return UsageRecord(key, units, UsageStatus.ACTUAL)


def _ledger(db: AsyncSession, workspace: uuid.UUID) -> QuotaBudgetLedger:
    return QuotaBudgetLedger(db, workspace_id=workspace)


async def _state(sessions: async_sessionmaker[AsyncSession], workspace: uuid.UUID, key: str) -> dict:
    async with sessions() as db:
        return await _ledger(db, workspace).reservation_state(key)


async def _remaining(sessions: async_sessionmaker[AsyncSession], workspace: uuid.UUID) -> float:
    async with sessions() as db:
        return await _ledger(db, workspace).remaining()


async def _reserve_and_release(sessions: async_sessionmaker[AsyncSession], workspace: uuid.UUID, key: str) -> None:
    async with sessions.begin() as db:
        assert (await _ledger(db, workspace).reserve(key, 80)).status is ReservationStatus.RESERVED
    async with sessions.begin() as db:
        assert await _ledger(db, workspace).release(key) is ReleaseStatus.RELEASED


async def _assert_hold_restored(sessions, workspace: uuid.UUID, key: str, *, remaining: float) -> dict:
    """Read the restored hold from an independent session and prove it binds."""
    state = await _state(sessions, workspace, key)
    assert (state["released"], state["settled"], state["unknown_hold"], state["usage_status"]) == (
        False,
        False,
        True,
        "unknown",
    )
    assert await _remaining(sessions, workspace) == pytest.approx(remaining)
    async with sessions() as db:
        rows = list(await db.scalars(select(QuotaReservationModel).where(QuotaReservationModel.scope_id == workspace)))
        assert all(not (row.released and row.unknown_hold) for row in rows)
    return state


@asynccontextmanager
async def late_worker(workspace: uuid.UUID, operation: str, key: str, units: int = 0):
    """Launch this module in a separate process and collect its committed outcome."""
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "tests.scenarios.test_m3_t5b1_late_settlement_postgres",
        str(workspace),
        operation,
        key,
        str(units),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        assert proc.stdout is not None
        ready = await asyncio.wait_for(proc.stdout.readline(), 30)
        if not ready:
            raise RuntimeError("Worker failed before opening a connection")
        yield int(ready), proc.stdout
        if await asyncio.wait_for(proc.wait(), 20):
            raise RuntimeError("Worker failed while running its transaction")
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


async def _outcome(stream: asyncio.StreamReader) -> str:
    line = await asyncio.wait_for(stream.readline(), 20)
    if not line:
        raise RuntimeError("The late-settlement worker failed before reporting its outcome")
    return json.loads(line)["outcome"]


async def _contended(sessions, workspace: uuid.UUID, operation: str, key: str, first: AsyncSession, units: int = 0):
    """Run ``operation`` in another process once ``first`` commits its scope lock."""
    async with late_worker(workspace, operation, key, units) as (pid, stream):
        result = asyncio.create_task(_outcome(stream))
        try:
            first_pid = await first.scalar(BACKEND_PID)
            async with sessions() as observer:
                assert await wait_for_blocker_or_commit(observer, pid, first_pid, result)
            await first.commit()
            return await asyncio.wait_for(result, 20)
        finally:
            if not result.done():
                result.cancel()
                await asyncio.gather(result, return_exceptions=True)


async def test_late_unknown_across_committed_transactions() -> None:
    """RC02 / RC13: the original 100-limit reproduction on independent transactions."""
    engine = engine_for_probe()
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with isolated_workspaces(sessions, 1) as (workspace,):
            key = uuid.uuid4().hex
            async with sessions.begin() as db:
                quota_id = await add_quota(db, workspace, 100)
            await _reserve_and_release(sessions, workspace, key)
            assert await _remaining(sessions, workspace) == pytest.approx(100.0)

            async with sessions.begin() as db:
                assert (await _ledger(db, workspace).settle(_unknown(key))).status is SettleStatus.SETTLED

            await _assert_hold_restored(sessions, workspace, key, remaining=20.0)
            async with sessions() as db:
                spent = await _ledger(db, workspace).reserve("other", 100)
                assert spent.status is ReservationStatus.INSUFFICIENT and spent.remaining == pytest.approx(20.0)
                assert await _ledger(db, workspace).release(key) is ReleaseStatus.HELD_FOR_RECONCILIATION
            async with sessions.begin() as db:
                assert (await _ledger(db, workspace).settle(_actual(key, 30))).status is SettleStatus.SETTLED
            async with sessions() as db:
                assert await usage_values(db, quota_id) == [30]
                state = await _ledger(db, workspace).reservation_state(key)
                assert state["settled"] and not state["unknown_hold"] and state["usage_status"] == "actual"
            assert await _remaining(sessions, workspace) == pytest.approx(70.0)
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    ("released_before", "first_holds"),
    [(False, "unknown"), (False, "release"), (True, "unknown")],
    ids=["unknown-then-release", "release-then-unknown", "release-committed-unknown-then-release"],
)
async def test_release_and_unknown_commit_in_lock_order(released_before: bool, first_holds: str) -> None:
    """RC23 / RC24 / RC05: every commit order converges on one held reservation."""
    engine = engine_for_probe()
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        for _ in range(ROUNDS):
            async with isolated_workspaces(sessions, 1) as (workspace,):
                key = uuid.uuid4().hex
                async with sessions.begin() as db:
                    await add_quota(db, workspace, 100)
                async with sessions.begin() as db:
                    assert (await _ledger(db, workspace).reserve(key, 80)).status is ReservationStatus.RESERVED
                if released_before:
                    async with sessions.begin() as db:
                        assert await _ledger(db, workspace).release(key) is ReleaseStatus.RELEASED
                async with sessions() as first:
                    ledger = _ledger(first, workspace)
                    if first_holds == "release":
                        # The release is still uncommitted when the late report arrives.
                        assert await ledger.release(key) is ReleaseStatus.RELEASED
                        outcome = await _contended(sessions, workspace, "settle-unknown", key, first)
                        assert outcome == SettleStatus.SETTLED.value
                    else:
                        assert (await ledger.settle(_unknown(key))).status is SettleStatus.SETTLED
                        outcome = await _contended(sessions, workspace, "release", key, first)
                        assert outcome == ReleaseStatus.HELD_FOR_RECONCILIATION.value
                await _assert_hold_restored(sessions, workspace, key, remaining=20.0)
    finally:
        await engine.dispose()


@pytest.mark.parametrize("release_first", [True, False], ids=["release-first", "actual-first"])
async def test_release_races_actual_settlement(release_first: bool) -> None:
    """RC25 / RC07: a trusted figure after a release is charged once; a release after it changes nothing."""
    engine = engine_for_probe()
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        for _ in range(ROUNDS):
            async with isolated_workspaces(sessions, 1) as (workspace,):
                key = uuid.uuid4().hex
                async with sessions.begin() as db:
                    quota_id = await add_quota(db, workspace, 100)
                async with sessions.begin() as db:
                    assert (await _ledger(db, workspace).reserve(key, 80)).status is ReservationStatus.RESERVED
                async with sessions() as first:
                    ledger = _ledger(first, workspace)
                    if release_first:
                        assert await ledger.release(key) is ReleaseStatus.RELEASED
                        assert await _contended(sessions, workspace, "settle-actual", key, first, 30) == (
                            SettleStatus.SETTLED.value
                        )
                    else:
                        assert (await ledger.settle(_actual(key, 30))).status is SettleStatus.SETTLED
                        assert await _contended(sessions, workspace, "release", key, first) == (
                            ReleaseStatus.NO_RESERVATION.value
                        )
                async with sessions() as db:
                    assert await usage_values(db, quota_id) == [30]
                    state = await _ledger(db, workspace).reservation_state(key)
                    assert state["settled"] and not state["unknown_hold"] and state["usage_status"] == "actual"
                    assert state["released"] is release_first
                    rows = list(
                        await db.scalars(
                            select(QuotaReservationModel).where(QuotaReservationModel.scope_id == workspace)
                        )
                    )
                    assert all(not (row.released and row.unknown_hold) for row in rows)
                assert await _remaining(sessions, workspace) == pytest.approx(70.0)
    finally:
        await engine.dispose()


async def test_recovery_orders_late_unknown_and_release() -> None:
    """RC26: a recovery lock serializes a late unknown report and a release on a released row."""
    engine = engine_for_probe()
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with isolated_workspaces(sessions, 1) as (workspace,):
            key = uuid.uuid4().hex
            async with sessions.begin() as db:
                await add_quota(db, workspace, 100)
            await _reserve_and_release(sessions, workspace, key)
            async with AsyncExitStack() as processes, sessions() as db, asyncio.TaskGroup() as tasks:
                ledger = _ledger(db, workspace)
                async with ledger.locked_scope() as recovery:
                    first_pid = await db.scalar(BACKEND_PID)
                    state = await recovery.reservation_state(key)
                    assert state["released"] and not state["unknown_hold"]
                    contenders = []
                    for operation in ("release", "settle-unknown"):
                        pid, stream = await processes.enter_async_context(late_worker(workspace, operation, key))
                        contenders.append((operation, tasks.create_task(_outcome(stream)), pid))
                    async with sessions() as observer:
                        for _, result, pid in contenders:
                            assert await wait_for_blocker_or_commit(observer, pid, first_pid, result)
                outcomes = {operation: await asyncio.wait_for(result, 20) for operation, result, _ in contenders}
            assert outcomes["settle-unknown"] == SettleStatus.SETTLED.value
            # Both contenders run after the recovery lock in an unspecified order.
            assert outcomes["release"] in {
                ReleaseStatus.NO_RESERVATION.value,
                ReleaseStatus.HELD_FOR_RECONCILIATION.value,
            }
            await _assert_hold_restored(sessions, workspace, key, remaining=20.0)
    finally:
        await engine.dispose()


@pytest.mark.parametrize("status", ["actual", "unknown"], ids=["duplicate-actual", "duplicate-unknown"])
async def test_duplicate_workers_settle_the_same_late_record(status: str) -> None:
    """RC27 / RC09 / RC11: two workers committing one late record neither double-charge nor double-hold."""
    engine = engine_for_probe()
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with isolated_workspaces(sessions, 1) as (workspace,):
            key = uuid.uuid4().hex
            async with sessions.begin() as db:
                quota_id = await add_quota(db, workspace, 100)
            await _reserve_and_release(sessions, workspace, key)
            async with sessions() as first:
                ledger = _ledger(first, workspace)
                if status == "actual":
                    assert (await ledger.settle(_actual(key, 30))).status is SettleStatus.SETTLED
                    outcome = await _contended(sessions, workspace, "settle-actual", key, first, 30)
                    assert outcome == SettleStatus.IDEMPOTENT_CONFIRMED.value
                else:
                    assert (await ledger.settle(_unknown(key))).status is SettleStatus.SETTLED
                    outcome = await _contended(sessions, workspace, "settle-unknown", key, first)
                    assert outcome == SettleStatus.SETTLED.value
            async with sessions() as db:
                rows = list(
                    await db.scalars(
                        select(QuotaReservationModel).where(
                            QuotaReservationModel.scope_id == workspace, QuotaReservationModel.invocation_key == key
                        )
                    )
                )
                assert len(rows) == 1
            if status == "actual":
                async with sessions() as db:
                    assert await usage_values(db, quota_id) == [30]
                assert await _remaining(sessions, workspace) == pytest.approx(70.0)
            else:
                async with sessions() as db:
                    assert await usage_values(db, quota_id) == [0]
                await _assert_hold_restored(sessions, workspace, key, remaining=20.0)
    finally:
        await engine.dispose()


async def test_rolled_back_late_settlement_leaves_the_release() -> None:
    """RC28: only a committed late settlement changes the released row."""
    engine = engine_for_probe()
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with isolated_workspaces(sessions, 1) as (workspace,):
            key = uuid.uuid4().hex
            async with sessions.begin() as db:
                quota_id = await add_quota(db, workspace, 100)
            await _reserve_and_release(sessions, workspace, key)
            async with sessions() as db:
                assert (await _ledger(db, workspace).settle(_unknown(key))).status is SettleStatus.SETTLED
                await db.rollback()
            state = await _state(sessions, workspace, key)
            assert state["released"] and not state["unknown_hold"] and state["usage_status"] is None
            assert await _remaining(sessions, workspace) == pytest.approx(100.0)

            async with sessions() as db:
                assert (await _ledger(db, workspace).settle(_unknown(key))).status is SettleStatus.SETTLED
                await db.commit()
            await _assert_hold_restored(sessions, workspace, key, remaining=20.0)
            async with sessions() as db:
                assert await usage_values(db, quota_id) == [0]
    finally:
        await engine.dispose()


async def test_lock_timeout_keeps_state_and_retry_restores_the_hold() -> None:
    """RC29: a lock timeout surfaces as 55P03 without touching the row; the retry succeeds."""
    engine = engine_for_probe()
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with isolated_workspaces(sessions, 1) as (workspace,):
            key = uuid.uuid4().hex
            async with sessions.begin() as db:
                await add_quota(db, workspace, 100)
            await _reserve_and_release(sessions, workspace, key)
            async with (
                sessions() as holder,
                _ledger(holder, workspace).locked_scope(),
                sessions() as contender,
            ):
                await contender.execute(text("SET LOCAL lock_timeout = '100ms'"))
                with pytest.raises(DBAPIError) as refused:
                    await _ledger(contender, workspace).settle(_unknown(key))
                assert getattr(refused.value.orig, "sqlstate", None) == "55P03"
            state = await _state(sessions, workspace, key)
            assert state["released"] and not state["unknown_hold"]
            assert await _remaining(sessions, workspace) == pytest.approx(100.0)

            async with sessions() as db:
                assert (await _ledger(db, workspace).settle(_unknown(key))).status is SettleStatus.SETTLED
                await db.commit()
            await _assert_hold_restored(sessions, workspace, key, remaining=20.0)
    finally:
        await engine.dispose()


async def test_same_key_across_tenants_stays_isolated_under_contention() -> None:
    """RC30 / RC31: two tenants reserve, release, settle and receive late evidence on one key."""
    engine = engine_for_probe()
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        for _ in range(ROUNDS):
            async with isolated_workspaces(sessions, 2) as (left, right):
                key = uuid.uuid4().hex
                async with sessions.begin() as db:
                    quotas = [await add_quota(db, left, 100), await add_quota(db, right, 100)]
                async with AsyncExitStack() as processes, asyncio.TaskGroup() as tasks:
                    streams = [
                        await processes.enter_async_context(late_worker(tenant, "reserve", key, 80))
                        for tenant in (left, right)
                    ]
                    results = [tasks.create_task(_outcome(stream)) for _, stream in streams]
                    reserved = [await result for result in results]
                assert reserved == [ReservationStatus.RESERVED.value] * 2
                assert await _remaining(sessions, left) == pytest.approx(20.0)
                assert await _remaining(sessions, right) == pytest.approx(20.0)

                async with sessions.begin() as db:
                    assert (await _ledger(db, left).settle(_actual(key, 30))).status is SettleStatus.SETTLED
                async with sessions.begin() as db:
                    assert await _ledger(db, right).release(key) is ReleaseStatus.RELEASED
                assert await _remaining(sessions, left) == pytest.approx(70.0)
                assert await _remaining(sessions, right) == pytest.approx(100.0)

                async with sessions.begin() as db:
                    assert (await _ledger(db, right).settle(_unknown(key))).status is SettleStatus.SETTLED
                await _assert_hold_restored(sessions, right, key, remaining=20.0)
                left_state = await _state(sessions, left, key)
                assert left_state["settled"] and not left_state["unknown_hold"]
                assert await _remaining(sessions, left) == pytest.approx(70.0)
                async with sessions() as db:
                    assert await usage_values(db, quotas[0]) == [30]
                    assert await usage_values(db, quotas[1]) == [0]
                    rows = list(
                        await db.scalars(
                            select(QuotaReservationModel).where(QuotaReservationModel.invocation_key == key)
                        )
                    )
                    assert {row.scope_id for row in rows} == {left, right}
                    assert all(not (row.released and row.unknown_hold) for row in rows)
    finally:
        await engine.dispose()


async def worker_main(workspace: uuid.UUID, operation: str, key: str, units: int) -> None:
    """Commit one known late-settlement transaction and report its outcome."""
    engine = engine_for_probe(pool_size=1)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions.begin() as db:
            print(await db.scalar(BACKEND_PID), flush=True)
            ledger = _ledger(db, workspace)
            if operation == "reserve":
                outcome = (await ledger.reserve(key, units)).status.value
            elif operation == "release":
                outcome = (await ledger.release(key)).value
            elif operation == "settle-unknown":
                outcome = (await ledger.settle(_unknown(key))).status.value
            elif operation == "settle-actual":
                outcome = (await ledger.settle(_actual(key, units))).status.value
            else:
                raise ValueError("Unknown operation")
        print(json.dumps({"outcome": outcome}), flush=True)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(worker_main(uuid.UUID(sys.argv[1]), sys.argv[2], sys.argv[3], int(sys.argv[4])))
