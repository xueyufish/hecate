"""Run quota transaction probes in separate PostgreSQL application processes."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from contextlib import asynccontextmanager
from time import perf_counter

from hecate_governance.usage import UsageRecord, UsageStatus
from sqlalchemy import delete, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from hecate.models.alert import AlertEventModel
from hecate.models.quota import QuotaModel, QuotaReservationModel, QuotaUsageModel
from hecate.ops.budget_reservations import QuotaBudgetLedger
from hecate.ops.quota import QuotaService

DATABASE_ENV = "HECATE_M3_T5B1_POSTGRES_URL"
BACKEND_PID = text("SELECT pg_backend_pid()")
BLOCKERS = text("SELECT pg_blocking_pids(:pid)")


def database_url() -> str:
    """Require an explicitly supplied, local PostgreSQL test target."""
    url = make_url(os.environ[DATABASE_ENV])
    if url.get_backend_name() != "postgresql" or url.host not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("Use a dedicated loopback PostgreSQL database")
    if not url.database or url.database in {"postgres", "template0", "template1"}:
        raise ValueError("Use a dedicated test database name")
    return url.set(drivername="postgresql+asyncpg").render_as_string(hide_password=False)


def engine_for_probe(*, pool_size: int = 4, pool_timeout: float = 2.0, application_name: str = "heca48-probe"):
    """Create a bounded, local-only test pool with database-side timeouts."""
    return create_async_engine(
        database_url(),
        pool_size=pool_size,
        max_overflow=0,
        pool_timeout=pool_timeout,
        connect_args={
            "server_settings": {"lock_timeout": "8s", "statement_timeout": "15s", "application_name": application_name}
        },
    )


async def add_quota(db: AsyncSession, workspace: uuid.UUID, limit: float, window: str = "monthly") -> uuid.UUID:
    """Create a synthetic cost quota using the same service as the HTTP API."""
    quota = await QuotaService(db, workspace).create_quota(
        name="Concurrency sample",
        resource_type="cost",
        scope="workspace",
        scope_id=workspace,
        window_type=window,
        limit_value=limit,
        soft_limit=1.5,
    )
    return quota.id


async def record_usage(db: AsyncSession, workspace: uuid.UUID, window: str = "monthly") -> None:
    """Commit one unit through the compatibility quota service in the caller's transaction."""
    await QuotaService(db, workspace).record_usage("cost", "workspace", workspace, window, 1)


async def usage_values(db: AsyncSession, quota_id: uuid.UUID) -> list[float]:
    """Read current or historical usage values from the caller's independent session."""
    result = await db.scalars(select(QuotaUsageModel.used_value).where(QuotaUsageModel.quota_id == quota_id))
    return list(result)


@asynccontextmanager
async def isolated_workspaces(sessions: async_sessionmaker[AsyncSession], count: int):
    """Clean up rows belonging to the generated workspace IDs on exit."""
    workspaces = [uuid.uuid4() for _ in range(count)]
    try:
        yield workspaces
    finally:
        async with sessions.begin() as db:
            await db.execute(delete(AlertEventModel).where(AlertEventModel.workspace_id.in_(workspaces)))
            await db.execute(delete(QuotaReservationModel).where(QuotaReservationModel.scope_id.in_(workspaces)))
            await db.execute(delete(QuotaUsageModel).where(QuotaUsageModel.workspace_id.in_(workspaces)))
            await db.execute(delete(QuotaModel).where(QuotaModel.workspace_id.in_(workspaces)))


@asynccontextmanager
async def worker(workspace: uuid.UUID, operation: str, key: str = "", window: str = "monthly"):
    """Launch a separate process and collect its result without logging its environment."""
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "scripts.m3_t5b1.probe",
        str(workspace),
        operation,
        key,
        window,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        assert proc.stdout is not None
        ready = await asyncio.wait_for(proc.stdout.readline(), 30)
        if not ready:
            raise RuntimeError("Worker failed before opening a connection")
        pid = int(ready)
        yield pid, proc.stdout
        if await asyncio.wait_for(proc.wait(), 20):
            raise RuntimeError("Worker failed while running its transaction")
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


async def wait_for_blocker_or_commit(db, pid: int, blocker: int, result: asyncio.Task[bytes]) -> bool:
    """Observe a PostgreSQL wait edge or an early worker result."""
    async with asyncio.timeout(6):
        while not result.done():
            if blocker in await db.scalar(BLOCKERS, {"pid": pid}):
                return True
            await asyncio.sleep(0.01)
    return False


async def overlap(
    sessions, workspace: uuid.UUID, *, preseed: bool, operation: str, rollback: bool = False, window: str = "monthly"
):
    """Order two transactions and verify their result from a third connection."""
    async with sessions.begin() as db:
        quota_id = await add_quota(db, workspace, 100, window)
        if preseed:
            await record_usage(db, workspace, window)
        operation_key = str(quota_id)
        if operation == "settle":
            await QuotaBudgetLedger(db, workspace_id=workspace, window_type=window).reserve(operation_key, 1)
    async with sessions() as first:
        first_pid = await first.scalar(BACKEND_PID)
        assert first_pid is not None
        await record_usage(first, workspace, window)
        async with worker(workspace, operation, operation_key, window=window) as (other_pid, stream):
            result = asyncio.create_task(stream.readline())
            try:
                async with sessions() as observer:
                    blocked = await wait_for_blocker_or_commit(observer, other_pid, first_pid, result)
                if rollback:
                    await first.rollback()
                else:
                    await first.commit()
                line = await asyncio.wait_for(result, 20)
                if not line:
                    raise RuntimeError("Worker failed before committing")
                worker_result = json.loads(line)
            finally:
                if not result.done():
                    result.cancel()
                    await asyncio.gather(result, return_exceptions=True)
    async with sessions() as observer:
        values = await usage_values(observer, quota_id)
        alerts = await observer.scalars(select(AlertEventModel.id).where(AlertEventModel.rule_id == quota_id))
        return {"blocked": blocked, "usage": values, "alerts": len(list(alerts)), "worker": worker_result}


async def worker_main(workspace: uuid.UUID, operation: str, key: str, window: str) -> None:
    """Execute a known synthetic transaction and report its committed outcome."""
    engine = engine_for_probe(pool_size=1)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions.begin() as db:
            print(await db.scalar(BACKEND_PID), flush=True)
            start = perf_counter()
            ledger = QuotaBudgetLedger(db, workspace_id=workspace, window_type=window)
            if operation == "record":
                await record_usage(db, workspace, window)
                outcome = "recorded"
            elif operation == "reset":
                reset = await QuotaService(db, workspace).reset_quota(uuid.UUID(key))
                outcome = "reset" if reset else "missing"
            elif operation == "remaining":
                outcome = await ledger.remaining()
            elif operation == "reserve":
                outcome = (await ledger.reserve(key, 1)).status.value
            elif operation == "release":
                outcome = (await ledger.release(key)).value
            elif operation == "settle":
                outcome = (await ledger.settle(UsageRecord(key, 1, UsageStatus.ACTUAL))).status.value
            else:
                raise ValueError("Unknown operation")
        print(json.dumps({"outcome": outcome, "seconds": perf_counter() - start}), flush=True)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(worker_main(uuid.UUID(sys.argv[1]), *sys.argv[2:]))
