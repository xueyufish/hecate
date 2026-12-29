"""Measure PostgreSQL evaluation publication locks using the production publisher."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from time import perf_counter
from uuid import uuid4

from hecate_governance.usage import ReservationStatus, UsageRecord, UsageStatus
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from hecate.core.database import Base
from hecate.models.evaluation import EvaluationDatasetModel, EvaluationItemModel, EvaluationScoreModel
from hecate.ops.budget_reservations import QuotaBudgetLedger
from hecate.studio.agents.versioning import AgentPublishEvaluationGateBlockedError, AgentVersionService
from scripts.m3_t5b1.probe import BACKEND_PID, add_quota, database_url, usage_values
from tests.test_services.test_evaluation.test_publish_evidence_postgres import (
    _change_sample,
    _publication_state,
    _run_for,
    _seed_versions,
    _wait_for_block,
)


@asynccontextmanager
async def _publication_sessions():
    schema = f"heca48_{uuid4().hex}"
    url = database_url()
    admin = create_async_engine(url)
    engine = create_async_engine(
        url,
        pool_size=8,
        max_overflow=0,
        pool_timeout=2,
        connect_args={"server_settings": {"search_path": schema, "lock_timeout": "8s", "statement_timeout": "12s"}},
    )
    created = False
    try:
        async with admin.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        created = True
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()
        try:
            if created:
                async with admin.begin() as conn:
                    await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        finally:
            await admin.dispose()


async def _seed_writer_items(sessions, publisher_id, other_id):
    async with sessions.begin() as db:
        items = []
        for agent in (publisher_id, other_id):
            run = await _run_for(db, agent)
            dataset = EvaluationDatasetModel(workspace_id=run.workspace_id, name="Independent sample writes")
            db.add(dataset)
            await db.flush()
            for label in ("insert", "update"):
                item = EvaluationItemModel(workspace_id=run.workspace_id, dataset_id=dataset.id, query=label)
                db.add(item)
                await db.flush()
                items.append(item.id)
        quota_id = await add_quota(db, run.workspace_id, 100)
        return items, run.workspace_id, quota_id


async def _write_sample(sessions, item_id, change, ready):
    async with sessions() as db:
        initial = perf_counter()
        pid = await db.scalar(BACKEND_PID)
        acquired = perf_counter()
        item = await db.get(EvaluationItemModel, item_id)
        ready.set_result(pid)
        await _change_sample(db, item, change)
        return {"latency_seconds": perf_counter() - initial, "connection_seconds": acquired - initial}


async def _run_budget(sessions, workspace, case):
    async with sessions.begin() as db:
        started = perf_counter()
        await db.connection()
        acquired = perf_counter()
        ledger = QuotaBudgetLedger(db, workspace_id=workspace)
        key = f"{workspace.hex}:{case}"
        assert (await ledger.reserve(key, 2)).status is ReservationStatus.RESERVED
        await ledger.settle(UsageRecord(key, 1, UsageStatus.ACTUAL))
    return {"latency_seconds": perf_counter() - started, "connection_seconds": acquired - started}


async def _publication_case(sessions, case: str) -> dict:
    named = case in {"L3", "L4", "L5", "L6"}
    exclusive_evidence_wait = case in {"L5", "L6"}
    rejects = case == "L6"
    expects_writer_wait = case in {"L2", "L3", "L5", "L6"}
    gate = {
        "mode": "require",
        "require_dataset_version": named,
        "block_on_drift": named and case != "L4",
        "block_on_regression": rejects,
    }
    agent = await _seed_versions(sessions, named_candidate=named, gate=gate, candidate_score=0.0 if rejects else 1.0)
    foreign_agent = await _seed_versions(sessions)
    item_ids, foreign_workspace, quota_id = await _seed_writer_items(sessions, agent, foreign_agent)
    async with sessions() as publisher, sessions() as blocker, sessions() as observer, asyncio.TaskGroup() as tasks:
        publisher_pid = await publisher.scalar(BACKEND_PID)
        publication_started = None
        publication_ready = None
        wait_on_score = False
        if case != "L1":
            if exclusive_evidence_wait:
                blocker_pid = await blocker.scalar(BACKEND_PID)
                run = await _run_for(blocker, agent)
                await blocker.scalar(
                    select(EvaluationScoreModel.id).where(EvaluationScoreModel.run_id == run.id).with_for_update()
                )
            publication_started = perf_counter()
            publication = tasks.create_task(_publish(publisher, agent, rejects))
            if exclusive_evidence_wait:
                wait_on_score = await _wait_for_block(
                    observer,
                    waiting=publisher_pid,
                    blocker=blocker_pid,
                    task=publication,
                )
                assert wait_on_score
            else:
                await publication
                publication_ready = perf_counter()

        writers = []
        for index, item_id in enumerate(item_ids):
            label = f"{'same' if index < 2 else 'other'}_tenant_{'insert' if index % 2 == 0 else 'update'}"
            ready = asyncio.get_running_loop().create_future()
            task = tasks.create_task(_write_sample(sessions, item_id, label.split("_")[-1], ready))
            writers.append((label, ready, task))
        blocked_at = {}
        for label, ready, task in writers:
            writer_pid = await asyncio.wait_for(ready, 6)
            blocked = await _wait_for_block(observer, waiting=writer_pid, blocker=publisher_pid, task=task)
            assert blocked is expects_writer_wait
            if blocked:
                blocked_at[label] = perf_counter()

        budget = await _run_budget(sessions, foreign_workspace, case)
        if exclusive_evidence_wait:
            await blocker.commit()
            await publication
            publication_ready = perf_counter()

        release_started = perf_counter()
        if rejects:
            await publisher.rollback()
        elif case != "L1":
            await publisher.commit()
        finished = perf_counter()
        writes = {}
        for label, _, task in writers:
            writes[label] = {
                **await task,
                "blocked_on_publisher": label in blocked_at,
                "observed_wait_lower_bound_seconds": release_started - blocked_at[label] if label in blocked_at else 0,
            }
        recovery = perf_counter() - finished

    async with sessions() as observer:
        pointer, receipts, waivers = await _publication_state(observer, agent)
        assert (pointer, receipts, waivers) == ((1, 0, 0) if rejects or case == "L1" else (2, 1, 0))
        assert await usage_values(observer, quota_id) == [1]
    return {
        "publication_seconds": publication_ready - publication_started
        if publication_ready and publication_started
        else None,
        "release_seconds": finished - release_started if publication_ready else None,
        "publication_waited_on_score": wait_on_score,
        "publication_outcome": "validation_rollback" if rejects else "baseline" if case == "L1" else "committed",
        "writers": writes,
        "unblock_recovery_seconds": recovery,
        "budget": budget,
        "published_version": pointer,
        "receipts": receipts,
    }


async def _publish(publisher, agent, rejects: bool) -> None:
    try:
        await AgentVersionService(publisher).publish_version(agent, 2)
    except AgentPublishEvaluationGateBlockedError:
        if not rejects:
            raise
    else:
        assert not rejects, "The invalid candidate unexpectedly passed the publisher's checks"


async def publication_contention() -> dict:
    """Report L1–L6 using fresh synthetic datasets and independent transactions."""
    async with _publication_sessions() as sessions:
        return {case: await _publication_case(sessions, case) for case in ("L1", "L2", "L3", "L4", "L5", "L6")}
