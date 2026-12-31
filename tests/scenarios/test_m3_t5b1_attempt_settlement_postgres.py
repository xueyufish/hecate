"""Deterministic PostgreSQL races for reservations that were released and reopened (M3-T5b-1-R2).

Every race orders two transactions by observing a ``pg_blocking_pids`` wait
edge and then committing the first one; the second runs in a separate process
and reports its committed outcome. Rounds repeat with fresh tenants, and each
round reads the persisted attempts, usage and balance back from an independent
session. The module is also that process's entry point
(``python -m tests.scenarios.test_m3_t5b1_attempt_settlement_postgres``).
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
from sqlalchemy import select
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


def _ledger(db: AsyncSession, workspace: uuid.UUID) -> QuotaBudgetLedger:
    return QuotaBudgetLedger(db, workspace_id=workspace)


def _bound(
    key: str, units: int, reservation_id: str | None = None, status: UsageStatus = UsageStatus.ACTUAL
) -> UsageRecord:
    return UsageRecord(key, units, status, reservation_id=reservation_id)


async def _attempts(sessions: async_sessionmaker[AsyncSession], workspace: uuid.UUID, key: str) -> dict[str, dict]:
    async with sessions() as db:
        return {state["reservation_id"]: state for state in await _ledger(db, workspace).attempt_states(key)}


async def _remaining(sessions: async_sessionmaker[AsyncSession], workspace: uuid.UUID) -> float:
    async with sessions() as db:
        return await _ledger(db, workspace).remaining()


async def _reopen(
    sessions: async_sessionmaker[AsyncSession], workspace: uuid.UUID, key: str, *, first: int = 80, second: int = 50
) -> tuple[str, str]:
    """Reserve, release and reserve again through committed transactions; return both attempt identities."""
    async with sessions.begin() as db:
        reserved = await _ledger(db, workspace).reserve(key, first)
        assert reserved.status is ReservationStatus.RESERVED and reserved.reservation_id
    async with sessions.begin() as db:
        assert await _ledger(db, workspace).release(key) is ReleaseStatus.RELEASED
    async with sessions.begin() as db:
        reopened = await _ledger(db, workspace).reserve(key, second)
        assert reopened.status is ReservationStatus.RESERVED and reopened.reservation_id
    assert reserved.reservation_id != reopened.reservation_id
    return reserved.reservation_id, reopened.reservation_id


@asynccontextmanager
async def attempt_worker(workspace: uuid.UUID, operation: str, key: str, units: int = 0, reservation_id: str = ""):
    """Launch this module in a separate process and collect its committed outcome."""
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "tests.scenarios.test_m3_t5b1_attempt_settlement_postgres",
        str(workspace),
        operation,
        key,
        str(units),
        reservation_id,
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


async def _report(stream: asyncio.StreamReader) -> dict:
    line = await asyncio.wait_for(stream.readline(), 20)
    if not line:
        raise RuntimeError("The attempt worker failed before reporting its outcome")
    return json.loads(line)


async def _contended(
    sessions,
    workspace: uuid.UUID,
    operation: str,
    key: str,
    first: AsyncSession,
    *,
    units: int = 0,
    reservation_id: str = "",
) -> dict:
    """Run ``operation`` in another process once ``first`` commits its scope lock."""
    async with attempt_worker(workspace, operation, key, units, reservation_id) as (pid, stream):
        result = asyncio.create_task(_report(stream))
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


async def _assert_split_settlement(
    sessions, workspace: uuid.UUID, key: str, quota_id: uuid.UUID, first: str, second: str
) -> None:
    """Both attempts settled on their own rows: 80 and 20 charged once, nothing held, nothing released twice."""
    attempts = await _attempts(sessions, workspace, key)
    assert attempts[first]["released"] and attempts[first]["settled"] and attempts[first]["usage_status"] == "actual"
    assert not attempts[second]["released"] and attempts[second]["settled"]
    async with sessions() as db:
        rows = {
            str(row.id): row
            for row in await db.scalars(
                select(QuotaReservationModel).where(QuotaReservationModel.invocation_key == key)
            )
        }
        assert rows[first].settled_units == pytest.approx(80) and rows[second].settled_units == pytest.approx(20)
        assert await usage_values(db, quota_id) == [100]
        assert all(not (row.released and row.unknown_hold) for row in rows.values())
    assert await _remaining(sessions, workspace) == 0.0


@pytest.mark.parametrize("settle_first", [True, False], ids=["old-settlement-first", "reopen-first"])
async def test_late_old_settlement_races_the_reopen(settle_first: bool) -> None:
    """RC2-29: the superseded attempt's bound figure and the reopen serialize in either order.

    A reopen that commits first gets its own row and the late figure lands on
    the old one. A late figure that commits first has charged the logical
    call, so the retry is refused as a conflict — the key is settled, never
    reserved twice for one call — and nothing is written onto a second row.
    """
    engine = engine_for_probe()
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        for _ in range(ROUNDS):
            async with isolated_workspaces(sessions, 1) as (workspace,):
                key = uuid.uuid4().hex
                async with sessions.begin() as db:
                    quota_id = await add_quota(db, workspace, 100)
                async with sessions.begin() as db:
                    reserved = await _ledger(db, workspace).reserve(key, 80)
                async with sessions.begin() as db:
                    assert await _ledger(db, workspace).release(key) is ReleaseStatus.RELEASED
                first_id = reserved.reservation_id
                assert first_id
                async with sessions() as first:
                    ledger = _ledger(first, workspace)
                    if settle_first:
                        # The old attempt's late figure is still uncommitted when the retry reserves.
                        assert (await ledger.settle(_bound(key, 80, first_id))).status is SettleStatus.SETTLED
                        report = await _contended(sessions, workspace, "reserve", key, first, units=50)
                        assert report["outcome"] == ReservationStatus.CONFLICT.value
                if settle_first:
                    attempts = await _attempts(sessions, workspace, key)
                    assert list(attempts) == [first_id]
                    assert attempts[first_id]["released"] and attempts[first_id]["settled"]
                    async with sessions() as db:
                        assert await usage_values(db, quota_id) == [80]
                    assert await _remaining(sessions, workspace) == pytest.approx(20.0)
                    continue
                async with sessions() as first:
                    ledger = _ledger(first, workspace)
                    reopened = await ledger.reserve(key, 50)
                    assert reopened.status is ReservationStatus.RESERVED and reopened.reservation_id
                    second_id = reopened.reservation_id
                    report = await _contended(
                        sessions, workspace, "settle-bound", key, first, units=80, reservation_id=first_id
                    )
                    assert report["outcome"] == SettleStatus.SETTLED.value
                assert second_id != first_id
                attempts = await _attempts(sessions, workspace, key)
                assert attempts[first_id]["released"] and attempts[first_id]["settled"]
                assert not attempts[second_id]["released"] and not attempts[second_id]["settled"]
                async with sessions() as db:
                    assert await usage_values(db, quota_id) == [80]
                # 100 - 80 charged - 50 still held floors at zero.
                assert await _remaining(sessions, workspace) == 0.0
    finally:
        await engine.dispose()


@pytest.mark.parametrize("old_first", [True, False], ids=["old-first", "new-first"])
async def test_old_and_new_settlements_race(old_first: bool) -> None:
    """RC2-30: both attempts' bound figures land on their own rows in either commit order.

    An unbound report is refused whatever the order and never lands.
    """
    engine = engine_for_probe()
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        for round_index in range(ROUNDS):
            async with isolated_workspaces(sessions, 1) as (workspace,):
                key = uuid.uuid4().hex
                async with sessions.begin() as db:
                    quota_id = await add_quota(db, workspace, 100)
                first_id, second_id = await _reopen(sessions, workspace, key)
                async with sessions() as first:
                    ledger = _ledger(first, workspace)
                    if old_first:
                        assert (await ledger.settle(_bound(key, 80, first_id))).status is SettleStatus.SETTLED
                        if round_index % 2:
                            # The pre-fix report shape races too: it is refused whatever the order.
                            refused = await _contended(sessions, workspace, "settle-unbound", key, first, units=20)
                            assert refused["outcome"] == SettleStatus.CONFLICT.value
                            async with sessions.begin() as db:
                                assert (
                                    await _ledger(db, workspace).settle(_bound(key, 20, second_id))
                                ).status is SettleStatus.SETTLED
                        else:
                            report = await _contended(
                                sessions, workspace, "settle-bound", key, first, units=20, reservation_id=second_id
                            )
                            assert report["outcome"] == SettleStatus.SETTLED.value
                    else:
                        assert (await ledger.settle(_bound(key, 20, second_id))).status is SettleStatus.SETTLED
                        report = await _contended(
                            sessions, workspace, "settle-bound", key, first, units=80, reservation_id=first_id
                        )
                        assert report["outcome"] == SettleStatus.SETTLED.value
                await _assert_split_settlement(sessions, workspace, key, quota_id, first_id, second_id)
    finally:
        await engine.dispose()


@pytest.mark.parametrize("replay_first", [True, False], ids=["replay-first", "revision-first"])
async def test_old_replay_races_the_new_revision(replay_first: bool) -> None:
    """RC2-31: a replayed old receipt confirms idempotently while the new attempt is corrected, in either order."""
    engine = engine_for_probe()
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        for _ in range(ROUNDS):
            async with isolated_workspaces(sessions, 1) as (workspace,):
                key = uuid.uuid4().hex
                async with sessions.begin() as db:
                    quota_id = await add_quota(db, workspace, 100)
                first_id, second_id = await _reopen(sessions, workspace, key)
                async with sessions.begin() as db:
                    ledger = _ledger(db, workspace)
                    assert (await ledger.settle(_bound(key, 80, first_id))).status is SettleStatus.SETTLED
                    assert (await ledger.settle(_bound(key, 20, second_id))).status is SettleStatus.SETTLED
                async with sessions() as first:
                    ledger = _ledger(first, workspace)
                    if replay_first:
                        assert (
                            await ledger.settle(_bound(key, 80, first_id))
                        ).status is SettleStatus.IDEMPOTENT_CONFIRMED
                        report = await _contended(
                            sessions, workspace, "settle-bound", key, first, units=25, reservation_id=second_id
                        )
                        assert report["outcome"] == SettleStatus.REVISED.value
                    else:
                        assert (await ledger.settle(_bound(key, 25, second_id))).status is SettleStatus.REVISED
                        report = await _contended(
                            sessions, workspace, "settle-bound", key, first, units=80, reservation_id=first_id
                        )
                        assert report["outcome"] == SettleStatus.IDEMPOTENT_CONFIRMED.value
                async with sessions() as db:
                    rows = {
                        str(row.id): row
                        for row in await db.scalars(
                            select(QuotaReservationModel).where(QuotaReservationModel.invocation_key == key)
                        )
                    }
                    assert rows[first_id].settled_units == pytest.approx(80)
                    assert rows[second_id].settled_units == pytest.approx(25)
                    assert await usage_values(db, quota_id) == [105]
                assert await _remaining(sessions, workspace) == 0.0
    finally:
        await engine.dispose()


@pytest.mark.parametrize("unknown", [False, True], ids=["release-and-settle", "release-and-unknown"])
async def test_recovery_lock_orders_release_and_the_old_attempt(unknown: bool) -> None:
    """RC2-32: a recovery lock serializes a release of the reopened hold and the old attempt's bound report."""
    engine = engine_for_probe()
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        for _ in range(ROUNDS):
            async with isolated_workspaces(sessions, 1) as (workspace,):
                key = uuid.uuid4().hex
                async with sessions.begin() as db:
                    quota_id = await add_quota(db, workspace, 100)
                first_id, second_id = await _reopen(sessions, workspace, key)
                operation = "settle-unknown-bound" if unknown else "settle-bound"
                async with AsyncExitStack() as processes, sessions() as db, asyncio.TaskGroup() as tasks:
                    ledger = _ledger(db, workspace)
                    async with ledger.locked_scope() as recovery:
                        first_pid = await db.scalar(BACKEND_PID)
                        attempts = {state["reservation_id"]: state for state in await recovery.attempt_states(key)}
                        assert attempts[first_id]["released"] and not attempts[second_id]["released"]
                        contenders = []
                        for name, units, binding in (("release", 0, ""), (operation, 80, first_id)):
                            pid, stream = await processes.enter_async_context(
                                attempt_worker(workspace, name, key, units, binding)
                            )
                            contenders.append((name, tasks.create_task(_report(stream)), pid))
                        async with sessions() as observer:
                            for _, result, pid in contenders:
                                assert await wait_for_blocker_or_commit(observer, pid, first_pid, result)
                    reports = {name: await asyncio.wait_for(result, 20) for name, result, _ in contenders}
                assert reports["release"]["outcome"] == ReleaseStatus.RELEASED.value
                attempts = await _attempts(sessions, workspace, key)
                if unknown:
                    # Either order is sound: the hold returns only when the release already committed.
                    assert reports[operation]["outcome"] in {SettleStatus.SETTLED.value, SettleStatus.CONFLICT.value}
                    if reports[operation]["outcome"] == SettleStatus.SETTLED.value:
                        assert not attempts[first_id]["released"] and attempts[first_id]["unknown_hold"]
                        assert await _remaining(sessions, workspace) == pytest.approx(20.0)
                    else:
                        assert attempts[first_id]["released"] and not attempts[first_id]["unknown_hold"]
                        assert await _remaining(sessions, workspace) == pytest.approx(100.0)
                    async with sessions() as db:
                        assert await usage_values(db, quota_id) == [0]
                else:
                    assert reports[operation]["outcome"] == SettleStatus.SETTLED.value
                    assert attempts[first_id]["released"] and attempts[first_id]["settled"]
                    assert attempts[second_id]["released"] and not attempts[second_id]["settled"]
                    async with sessions() as db:
                        assert await usage_values(db, quota_id) == [80]
                    assert await _remaining(sessions, workspace) == pytest.approx(20.0)
                async with sessions() as db:
                    rows = list(
                        await db.scalars(
                            select(QuotaReservationModel).where(QuotaReservationModel.scope_id == workspace)
                        )
                    )
                    assert all(not (row.released and row.unknown_hold) for row in rows)
    finally:
        await engine.dispose()


async def test_rolled_back_bound_settlement_leaves_both_attempts() -> None:
    """RC2-33: only a committed bound settlement changes the superseded attempt."""
    engine = engine_for_probe()
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with isolated_workspaces(sessions, 1) as (workspace,):
            key = uuid.uuid4().hex
            async with sessions.begin() as db:
                quota_id = await add_quota(db, workspace, 100)
            first_id, second_id = await _reopen(sessions, workspace, key)
            async with sessions() as db:
                assert (await _ledger(db, workspace).settle(_bound(key, 80, first_id))).status is SettleStatus.SETTLED
                await db.rollback()
            attempts = await _attempts(sessions, workspace, key)
            assert attempts[first_id]["released"] and not attempts[first_id]["settled"]
            assert await _remaining(sessions, workspace) == pytest.approx(50.0)
            async with sessions() as db:
                assert await usage_values(db, quota_id) == [0]

            async with sessions() as db:
                assert (await _ledger(db, workspace).settle(_bound(key, 80, first_id))).status is SettleStatus.SETTLED
                await db.commit()
            attempts = await _attempts(sessions, workspace, key)
            assert attempts[first_id]["settled"] and not attempts[second_id]["settled"]
            assert await _remaining(sessions, workspace) == 0.0
    finally:
        await engine.dispose()


async def test_takeover_worker_identifies_the_attempt_after_a_crash() -> None:
    """RC2-34: the attempt identity is persisted, so a successor process settles the hold a crashed worker left."""
    engine = engine_for_probe()
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        for _ in range(ROUNDS):
            async with isolated_workspaces(sessions, 1) as (workspace,):
                key = uuid.uuid4().hex
                async with sessions.begin() as db:
                    quota_id = await add_quota(db, workspace, 100)
                # The first worker commits its hold and dies before submitting anything.
                async with attempt_worker(workspace, "reserve", key, 80) as (_pid, stream):
                    crashed = await _report(stream)
                assert crashed["outcome"] == ReservationStatus.RESERVED.value
                first_id = crashed["reservation_id"]
                attempts = await _attempts(sessions, workspace, key)
                assert not attempts[first_id]["released"] and not attempts[first_id]["settled"]
                async with sessions.begin() as db:
                    assert await _ledger(db, workspace).release(key) is ReleaseStatus.RELEASED
                # The successor reserves again in its own process and settles through the returned identity.
                async with attempt_worker(workspace, "reserve", key, 50) as (_pid, stream):
                    successor = await _report(stream)
                second_id = successor["reservation_id"]
                async with attempt_worker(workspace, "settle-bound", key, 80, first_id) as (_pid, stream):
                    assert (await _report(stream))["outcome"] == SettleStatus.SETTLED.value
                async with attempt_worker(workspace, "settle-bound", key, 20, second_id) as (_pid, stream):
                    assert (await _report(stream))["outcome"] == SettleStatus.SETTLED.value
                await _assert_split_settlement(sessions, workspace, key, quota_id, first_id, second_id)
    finally:
        await engine.dispose()


async def test_replayed_old_receipt_never_charges_twice() -> None:
    """RC2-36: two workers replaying the old attempt's bound receipt charge it once and leave the new one alone."""
    engine = engine_for_probe()
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        for _ in range(ROUNDS):
            async with isolated_workspaces(sessions, 1) as (workspace,):
                key = uuid.uuid4().hex
                async with sessions.begin() as db:
                    quota_id = await add_quota(db, workspace, 100)
                first_id, second_id = await _reopen(sessions, workspace, key)
                async with AsyncExitStack() as processes, asyncio.TaskGroup() as tasks:
                    streams = [
                        await processes.enter_async_context(
                            attempt_worker(workspace, "settle-bound", key, 80, first_id)
                        )
                        for _ in range(2)
                    ]
                    results = [tasks.create_task(_report(stream)) for _, stream in streams]
                    outcomes = sorted([(await result)["outcome"] for result in results])
                assert outcomes == sorted([SettleStatus.SETTLED.value, SettleStatus.IDEMPOTENT_CONFIRMED.value])
                async with sessions() as db:
                    assert await usage_values(db, quota_id) == [80]
                async with attempt_worker(workspace, "settle-unbound", key, 80) as (_pid, stream):
                    assert (await _report(stream))["outcome"] == SettleStatus.CONFLICT.value
                async with attempt_worker(workspace, "settle-bound", key, 20, second_id) as (_pid, stream):
                    assert (await _report(stream))["outcome"] == SettleStatus.SETTLED.value
                await _assert_split_settlement(sessions, workspace, key, quota_id, first_id, second_id)
    finally:
        await engine.dispose()


async def test_same_key_across_tenants_keeps_attempts_apart_under_contention() -> None:
    """RC2-25: two tenants reopen one key concurrently; a binding never crosses the tenant boundary."""
    engine = engine_for_probe()
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        for _ in range(ROUNDS):
            async with isolated_workspaces(sessions, 2) as (left, right):
                key = uuid.uuid4().hex
                async with sessions.begin() as db:
                    quotas = [await add_quota(db, left, 100), await add_quota(db, right, 100)]
                identities = {}
                for tenant in (left, right):
                    async with attempt_worker(tenant, "reserve", key, 80) as (_pid, stream):
                        report = await _report(stream)
                    identities[tenant] = [report["reservation_id"]]
                    async with sessions.begin() as db:
                        assert await _ledger(db, tenant).release(key) is ReleaseStatus.RELEASED
                    async with attempt_worker(tenant, "reserve", key, 50) as (_pid, stream):
                        identities[tenant].append((await _report(stream))["reservation_id"])
                assert set(identities[left]).isdisjoint(identities[right])
                async with attempt_worker(right, "settle-bound", key, 20, identities[left][1]) as (_pid, stream):
                    assert (await _report(stream))["outcome"] == SettleStatus.CONFLICT.value
                async with attempt_worker(left, "settle-bound", key, 20, identities[left][1]) as (_pid, stream):
                    assert (await _report(stream))["outcome"] == SettleStatus.SETTLED.value
                async with attempt_worker(right, "settle-bound", key, 80, identities[right][0]) as (_pid, stream):
                    assert (await _report(stream))["outcome"] == SettleStatus.SETTLED.value
                assert await _remaining(sessions, left) == pytest.approx(80.0)
                assert await _remaining(sessions, right) == 0.0
                async with sessions() as db:
                    assert await usage_values(db, quotas[0]) == [20]
                    assert await usage_values(db, quotas[1]) == [80]
                    rows = list(
                        await db.scalars(
                            select(QuotaReservationModel).where(QuotaReservationModel.invocation_key == key)
                        )
                    )
                    assert {row.scope_id for row in rows} == {left, right}
                    assert all(not (row.released and row.unknown_hold) for row in rows)
    finally:
        await engine.dispose()


async def worker_main(workspace: uuid.UUID, operation: str, key: str, units: int, reservation_id: str) -> None:
    """Commit one attempt transaction and report its outcome (and identity, for a reservation)."""
    engine = engine_for_probe(pool_size=1)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    binding = reservation_id or None
    try:
        async with sessions.begin() as db:
            print(await db.scalar(BACKEND_PID), flush=True)
            ledger = _ledger(db, workspace)
            if operation == "reserve":
                outcome = await ledger.reserve(key, units)
                report = {"outcome": outcome.status.value, "reservation_id": outcome.reservation_id}
            elif operation == "release":
                report = {"outcome": (await ledger.release(key)).value}
            elif operation == "settle-bound":
                settled = await ledger.settle(_bound(key, units, binding))
                report = {"outcome": settled.status.value}
            elif operation == "settle-unbound":
                report = {"outcome": (await ledger.settle(_bound(key, units))).status.value}
            elif operation == "settle-unknown-bound":
                report = {"outcome": (await ledger.settle(_bound(key, 0, binding, UsageStatus.UNKNOWN))).status.value}
            else:
                raise ValueError("Unknown operation")
        print(json.dumps(report), flush=True)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(worker_main(uuid.UUID(sys.argv[1]), sys.argv[2], sys.argv[3], int(sys.argv[4]), sys.argv[5]))
