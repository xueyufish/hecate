"""Bounded multiprocess quota and noisy-neighbor load with committed-data reconciliation."""

from __future__ import annotations

import asyncio
import json
import math
import random
import sys
from dataclasses import asdict, dataclass
from time import perf_counter
from uuid import UUID

from hecate_governance.usage import ReservationStatus, UsageRecord, UsageStatus
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import async_sessionmaker

from hecate.models.quota import QuotaReservationModel, QuotaUsageModel
from hecate.ops.budget_reservations import QuotaBudgetLedger
from scripts.m3_t5b1.probe import add_quota, engine_for_probe, isolated_workspaces, record_usage, usage_values


@dataclass(frozen=True)
class Load:
    """Bounded workload settings reused across comparison phases."""

    processes: int = 2
    concurrency: int = 2
    seconds: float = 2
    warmup: float = 0.2
    tenants: int = 2
    quota_units: int = 50
    window: str = "monthly"
    seed: int = 48
    prefix: str = "heca48"


def percentiles(values: list[float]) -> dict[str, float | None]:
    """Return nearest-rank latency percentiles in milliseconds."""
    ordered = sorted(values)
    return {
        f"p{percent}": round(1000 * ordered[math.ceil(len(ordered) * percent / 100) - 1], 3) if ordered else None
        for percent in (50, 95, 99)
    }


async def _load_child(spec: dict) -> dict:
    config = Load(**spec["config"])
    engine = engine_for_probe(pool_size=config.concurrency, application_name=spec["application"])
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def lane(index: int, tenant: int, deadline: float) -> list[dict]:
        randomizer = random.Random(config.seed + 101 * spec["index"] + index)  # noqa: S311 - reproducible load
        workspace = UUID(spec["workspaces"][tenant])
        samples = []
        for sequence in range(500):
            start = perf_counter()
            if start >= deadline:
                break
            units = reservations = 0
            connection_wait = None
            outcome = "success"
            try:
                async with sessions.begin() as db:
                    await db.connection()
                    connection_wait = perf_counter() - start
                    ledger = QuotaBudgetLedger(db, workspace_id=workspace, window_type=config.window)
                    if spec["mode"] == "quota-contention":
                        await record_usage(db, workspace, config.window)
                        units = 1
                    elif spec["mode"] == "noisy-neighbor" and sequence % 5 == 0:
                        await ledger.remaining()
                    else:
                        key = f"{config.prefix}:{workspace.hex}:{spec['index']}:{index}:{sequence}"
                        admission = await ledger.reserve(key, 2)
                        if admission.status is ReservationStatus.RESERVED:
                            units = randomizer.randint(1, 2)
                            await ledger.settle(UsageRecord(key, units, UsageStatus.ACTUAL))
                            reservations = 1
                        else:
                            outcome = (
                                "quota_rejection"
                                if admission.status is ReservationStatus.INSUFFICIENT
                                else "unexpected"
                            )
            except PoolTimeout:
                outcome = "pool_timeout"
                connection_wait = perf_counter() - start
            except DBAPIError as error:
                outcome = {"40P01": "deadlock", "55P03": "lock_timeout", "57014": "statement_timeout"}.get(
                    getattr(error.orig, "sqlstate", None), "database_error"
                )
            except Exception:
                outcome = "unexpected"
            samples.append(
                {
                    "tenant": tenant,
                    "outcome": outcome,
                    "units": units if outcome == "success" else 0,
                    "reservations": reservations if outcome == "success" else 0,
                    "seconds": perf_counter() - start,
                    "connection_seconds": connection_wait,
                }
            )
        return samples

    try:
        # Warm connections without charging the timed workload.
        deadline = perf_counter() + config.warmup
        async with engine.connect() as conn:
            while perf_counter() < deadline:
                await conn.execute(text("SELECT 1"))
                await asyncio.sleep(0.02)
        print("ready", flush=True)
        if await asyncio.to_thread(sys.stdin.readline) != "start\n":
            raise RuntimeError("The coordinating process did not release the start barrier")
        start = perf_counter()
        lanes = await asyncio.gather(
            *(lane(index, tenant, start + config.seconds) for index, tenant in enumerate(spec["lanes"]))
        )
        return {
            "seconds": perf_counter() - start,
            "samples": [sample for lane_samples in lanes for sample in lane_samples],
        }
    finally:
        await engine.dispose()


def _lane_assignments(config: Load, mode: str, phase: str) -> list[list[int]]:
    if mode == "quota-contention":
        return [[0] * config.concurrency for _ in range(config.processes)]
    if mode == "budget-contention":
        return [[process % config.tenants] * config.concurrency for process in range(config.processes)]
    if mode == "smoke":
        return [[0]]
    if phase != "competition":
        return [[0]]
    if config.concurrency == 1:
        return [[0], *[[1 + process % (config.tenants - 1)] for process in range(config.processes - 1)]]
    return [
        [0, *[1 + (lane + process) % (config.tenants - 1) for lane in range(config.concurrency - 1)]]
        if process == 0
        else [1 + (lane + process) % (config.tenants - 1) for lane in range(config.concurrency)]
        for process in range(config.processes)
    ]


async def _collect_load(config: Load, spec: dict, lanes: list[list[int]], observer) -> tuple[list[dict], float, dict]:
    workers = []
    tasks = []
    peak_connections = wait_samples = 0
    try:
        for index, assignment in enumerate(lanes):
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "scripts.m3_t5b1.stress",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            workers.append(proc)
            proc.stdin.write(
                (json.dumps({**spec, "config": asdict(config), "index": index, "lanes": assignment}) + "\n").encode()
            )
            await proc.stdin.drain()
        ready = await asyncio.wait_for(asyncio.gather(*(proc.stdout.readline() for proc in workers)), 30)
        if any(line.strip() != b"ready" for line in ready):
            raise RuntimeError("A load process failed during startup")
        start = perf_counter()
        for proc in workers:
            proc.stdin.write(b"start\n")
            await proc.stdin.drain()
            proc.stdin.close()
        tasks = [asyncio.create_task(proc.stdout.read()) for proc in workers]
        async with asyncio.timeout(config.seconds + 20):
            while not all(task.done() for task in tasks):
                # pg_stat_activity caches a transaction snapshot unless explicitly cleared.
                await observer.execute(text("SELECT pg_stat_clear_snapshot()"))
                count, waiting = (
                    await observer.execute(
                        text(
                            "SELECT count(*), count(*) FILTER (WHERE wait_event_type = 'Lock') "
                            "FROM pg_stat_activity WHERE application_name = :name"
                        ),
                        {"name": spec["application"]},
                    )
                ).one()
                peak_connections = max(peak_connections, count)
                wait_samples += waiting
                await asyncio.sleep(0.02)
            results = [json.loads(task.result()) for task in tasks if task.result()]
            codes = await asyncio.gather(*(proc.wait() for proc in workers))
            if any(codes) or len(results) != len(workers):
                raise RuntimeError("A load process failed before reporting")
        return (
            [sample for result in results for sample in result["samples"]],
            perf_counter() - start,
            {
                "peak_database_connections": peak_connections,
                "database_lock_wait_samples": wait_samples,
                "database_lock_sample_interval_seconds": 0.02,
            },
        )
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for proc in workers:
            if proc.returncode is None:
                proc.kill()
        await asyncio.gather(*(proc.wait() for proc in workers))


def _aggregate(samples: list[dict], seconds: float) -> dict:
    success = sum(row["outcome"] == "success" for row in samples)
    rejected = sum(row["outcome"] == "quota_rejection" for row in samples)
    timeouts = sum(row["outcome"].endswith("_timeout") for row in samples)
    errors = [row["outcome"] for row in samples if row["outcome"] not in {"success", "quota_rejection"}]
    return {
        "requests": len(samples),
        "successes": success,
        "quota_rejections": rejected,
        "timeouts": timeouts,
        "unexpected_errors": len(errors) - timeouts,
        "deadlocks": errors.count("deadlock"),
        "first_failure": next(iter(errors), None),
        "throughput_per_second": len(samples) / seconds,
        "latency_ms": percentiles([row["seconds"] for row in samples]),
        "connection_wait_ms": percentiles(
            [row["connection_seconds"] for row in samples if row["connection_seconds"] is not None]
        ),
    }


async def run_load(config: Load, mode: str) -> dict:
    """Compare workloads in the same database, checking each tenant's committed facts."""
    sessions_engine = engine_for_probe()
    sessions = async_sessionmaker(sessions_engine, expire_on_commit=False)
    phases = ("baseline", "competition", "recovery") if mode == "noisy-neighbor" else ("run",)
    reports = {}
    try:
        for phase in phases:
            async with isolated_workspaces(sessions, config.tenants) as workspaces:
                async with sessions.begin() as db:
                    quotas = [
                        await add_quota(
                            db, workspace, config.quota_units if index else config.quota_units * 100, config.window
                        )
                        for index, workspace in enumerate(workspaces)
                    ]
                lanes = _lane_assignments(config, mode, phase)
                async with sessions() as observer:
                    samples, seconds, observed = await _collect_load(
                        config,
                        {
                            "workspaces": [str(key) for key in workspaces],
                            "mode": mode,
                            "application": f"{config.prefix}-{workspaces[0].hex[:12]}",
                        },
                        lanes,
                        observer,
                    )
                tenants = {}
                async with sessions() as db:
                    for index, (workspace, quota_id) in enumerate(zip(workspaces, quotas, strict=True)):
                        rows = [row for row in samples if row["tenant"] == index]
                        expected = sum(row["units"] for row in rows)
                        observed_usage = await usage_values(db, quota_id)
                        period_counts = await db.scalars(
                            select(func.count())
                            .select_from(QuotaUsageModel)
                            .where(QuotaUsageModel.quota_id == quota_id)
                            .group_by(QuotaUsageModel.period_end)
                        )
                        max_period_rows = max(period_counts, default=0)
                        stored_count, open_count, unknown_count = (
                            await db.execute(
                                select(
                                    func.count(),
                                    func.count().filter(QuotaReservationModel.settled.is_(False)),
                                    func.count().filter(QuotaReservationModel.unknown_hold.is_(True)),
                                ).where(QuotaReservationModel.scope_id == workspace)
                            )
                        ).one()
                        report = _aggregate(rows, seconds)
                        tenants[f"tenant_{index}"] = {
                            **report,
                            "expected_usage": expected,
                            "observed_usage": sum(observed_usage),
                            "usage_rows": len(observed_usage),
                            "max_rows_per_period": max_period_rows,
                            "open_reservations": open_count,
                            "unknown_holds": unknown_count,
                            "settled_row_difference": stored_count - sum(row["reservations"] for row in rows),
                        }
                reports[phase] = {
                    "processes": len(lanes),
                    "maximum_concurrency": sum(map(len, lanes)),
                    "seconds": seconds,
                    **observed,
                    **_aggregate(samples, seconds),
                    "tenants": tenants,
                }
        return reports
    finally:
        await sessions_engine.dispose()


if __name__ == "__main__":
    spec = json.loads(sys.stdin.readline())
    print(json.dumps(asyncio.run(_load_child(spec))), flush=True)
