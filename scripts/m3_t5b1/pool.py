"""Exercise a bounded PostgreSQL connection pool and fail-closed budget admission."""

from __future__ import annotations

import asyncio
from time import perf_counter

from hecate_governance.usage import BudgetGate, ReservationStatus
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import async_sessionmaker

from hecate.ops.budget_reservations import QuotaBudgetLedger
from scripts.m3_t5b1.probe import add_quota, engine_for_probe, isolated_workspaces, record_usage, usage_values


async def pool_recovery(rounds: int) -> dict:
    """Saturate a one-connection pool, then verify cancellation, rollback and reuse."""
    engine = engine_for_probe(pool_size=1, pool_timeout=0.15)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    checked_out = checkouts = checkins = peak = 0

    @event.listens_for(engine.sync_engine, "checkout")
    def _checkout(*_args):
        nonlocal checked_out, checkouts, peak
        checked_out += 1
        checkouts += 1
        peak = max(peak, checked_out)

    @event.listens_for(engine.sync_engine, "checkin")
    def _checkin(*_args):
        nonlocal checked_out, checkins
        checked_out -= 1
        checkins += 1

    async def reserve(workspace, invocation: str, units: int = 1, *, gate: bool = False):
        async with sessions.begin() as db:
            ledger = QuotaBudgetLedger(db, workspace_id=workspace)
            if gate:
                return await BudgetGate(ledger).ensure_budget(invocation, units)
            return await ledger.reserve(invocation, units)

    results = []
    try:
        async with isolated_workspaces(sessions, 1) as (workspace,):
            async with sessions.begin() as db:
                quota_id = await add_quota(db, workspace, 100)
            assert (await reserve(workspace, "pool-warmup")).status is ReservationStatus.RESERVED
            for index in range(rounds):
                suffix = f"{workspace.hex}-{index}"
                entered = asyncio.Event()

                async def hold(entered: asyncio.Event):
                    async with sessions.begin() as holder:
                        await record_usage(holder, workspace)
                        entered.set()
                        await asyncio.Future()

                task = asyncio.create_task(hold(entered))
                try:
                    await asyncio.wait_for(entered.wait(), 10)
                    start = perf_counter()
                    try:
                        await reserve(workspace, f"pool-timeout-{suffix}")
                    except PoolTimeout:
                        wait = perf_counter() - start
                    else:
                        raise AssertionError("A full pool unexpectedly accepted another transaction")
                    assert 0.1 <= wait < 3 and checked_out == 1
                    denied = await reserve(workspace, f"pool-gate-{suffix}", gate=True)
                    assert denied.status is ReservationStatus.INSUFFICIENT
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                assert checked_out == 0

                class _RequestedRollbackError(Exception):
                    pass

                try:
                    async with sessions.begin() as db:
                        await record_usage(db, workspace)
                        raise _RequestedRollbackError
                except _RequestedRollbackError:
                    pass
                assert checked_out == 0

                start = perf_counter()
                recovered = await reserve(workspace, f"pool-recovered-{suffix}")
                recovery_seconds = perf_counter() - start
                assert recovered.status is ReservationStatus.RESERVED
                insufficient = await reserve(workspace, f"pool-insufficient-{suffix}", units=101)
                assert insufficient.status is ReservationStatus.INSUFFICIENT
                async with sessions() as db:
                    assert all(value == 0 for value in await usage_values(db, quota_id))
                    for key in ("timeout", "gate", "insufficient"):
                        state = await QuotaBudgetLedger(db, workspace_id=workspace).reservation_state(
                            f"pool-{key}-{suffix}"
                        )
                        assert state is None
                assert checked_out == 0
                results.append({"pool_wait_seconds": wait, "recovery_seconds": recovery_seconds, "budget_denial": True})

            # A different pool can connect but still hit a PostgreSQL lock deadline.
            contender_engine = engine_for_probe(pool_size=1)
            contenders = async_sessionmaker(contender_engine, expire_on_commit=False)
            try:
                async with sessions.begin() as holder:
                    await record_usage(holder, workspace)
                    async with contenders() as contender:
                        await contender.execute(text("SET LOCAL lock_timeout = '100ms'"))
                        start = perf_counter()
                        try:
                            await record_usage(contender, workspace)
                        except DBAPIError as error:
                            sqlstate = getattr(error.orig, "sqlstate", None)
                            assert sqlstate == "55P03"
                            lock_wait = perf_counter() - start
                            await contender.rollback()
                        else:
                            raise AssertionError("Expected PostgreSQL lock timeout")
                    await holder.rollback()
            finally:
                await contender_engine.dispose()
        assert checkouts == checkins and checked_out == 0 and peak == 1
        return {
            "rounds": results,
            "pool_size": 1,
            "peak_connections": peak,
            "checkouts": checkouts,
            "checkins": checkins,
            "connection_timeouts": len(results),
            "lock_timeout_seconds": lock_wait,
            "lock_timeout_sqlstate": sqlstate,
        }
    finally:
        await engine.dispose()
