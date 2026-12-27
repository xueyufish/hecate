"""PostgreSQL publication tests using a migrated, disposable database."""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from hecate.models.agent import AgentModel
from hecate.models.agent_version import AgentPublicationModel
from hecate.models.evaluation import (
    EvaluationDatasetModel,
    EvaluationItemModel,
    EvaluationRunModel,
    EvaluationScoreModel,
)
from hecate.models.organization import OrganizationModel
from hecate.models.workspace import WorkspaceModel
from hecate.studio.agents import versioning
from hecate.studio.agents.versioning import AgentPublishEvaluationGateBlockedError, AgentVersionService
from tests.test_services.test_evaluation.evidence_fixtures import seal_fixture_run


@pytest.fixture
async def pg_session():
    """Use the explicit disposable PostgreSQL URL for transaction integration tests."""
    database_url = os.environ.get("EVALUATION_EVIDENCE_TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("EVALUATION_EVIDENCE_TEST_DATABASE_URL requires a migrated disposable PostgreSQL database")
    url = make_url(database_url)
    assert url.get_backend_name() == "postgresql"
    engine = create_async_engine(url)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


async def _seed_versions(session_factory):
    async with session_factory() as db:
        suffix = uuid4().hex[:12]
        org = OrganizationModel(name="Evidence test", slug=f"evidence-{suffix}", owner_id=uuid4())
        db.add(org)
        await db.flush()
        workspace = WorkspaceModel(name="Evidence test", slug=f"evidence-{suffix}", org_id=org.id)
        db.add(workspace)
        await db.flush()
        agent = AgentModel(workspace_id=workspace.id, name="Concurrent release", model_config_db={"model": "test"})
        db.add(agent)
        await db.flush()
        service = AgentVersionService(db)
        for version, value in enumerate((0.9, 1.0), start=1):
            agent.persona = f"version {version}"
            await service.commit_version(agent.id)
            resolved = await service.resolve(agent.id, version)
            dataset = EvaluationDatasetModel(workspace_id=workspace.id, name=f"Eval {version}")
            db.add(dataset)
            await db.flush()
            item = EvaluationItemModel(workspace_id=workspace.id, dataset_id=dataset.id, query=f"sample {version}")
            db.add(item)
            await db.flush()
            run = EvaluationRunModel(
                workspace_id=workspace.id,
                dataset_id=dataset.id,
                agent_id=agent.id,
                agent_version=version,
                status="completed",
                started_at=datetime.now(UTC),
                completed_at=datetime.now(UTC),
                agent_config_hash=versioning.canonical_hash(resolved.config),
                agent_snapshot={"config": resolved.config, "ref_manifest": resolved.ref_manifest},
                evaluator_configs=["exact_match"],
                evaluation_scope={
                    "schema_version": 1,
                    "item_ids": [str(item.id)],
                    "exempted_item_ids": [],
                    "required_metrics": ["exact_match"],
                    "dataset_snapshot_hash": None,
                },
                summary={"threshold": 0.8},
            )
            db.add(run)
            await db.flush()
            db.add(
                EvaluationScoreModel(
                    workspace_id=workspace.id,
                    run_id=run.id,
                    item_id=item.id,
                    metric_name="exact_match",
                    source="deterministic",
                    value=value,
                )
            )
            await seal_fixture_run(db, run)
            assert run.result_envelope is not None
        agent.published_version = 1
        agent.evaluation_gate = {"mode": "require", "block_on_regression": True}
        await db.commit()
        return agent.id


async def test_concurrent_publication_rechecks_the_committed_baseline(pg_session):
    agent_id = await _seed_versions(pg_session)
    entered = asyncio.Event()

    async def publish_older():
        async with pg_session() as session:
            entered.set()
            with pytest.raises(AgentPublishEvaluationGateBlockedError) as failure:
                await AgentVersionService(session).publish_version(agent_id, 1)
            report = failure.value.report
            signal = next(signal for signal in report["signals"] if signal["name"] == "block_on_regression")
            assert signal["detail"]["regressions"][0]["baseline"] == 1.0
            await session.rollback()

    async with pg_session() as first:
        await AgentVersionService(first).publish_version(agent_id, 2)
        competing = asyncio.create_task(publish_older())
        try:
            await entered.wait()
            done, _ = await asyncio.wait({competing}, timeout=0.15)
            assert not done
            await first.commit()
            await asyncio.wait_for(competing, timeout=5)
        finally:
            if not competing.done():
                competing.cancel()
                await asyncio.gather(competing, return_exceptions=True)

    async with pg_session() as read:
        assert (await read.get(AgentModel, agent_id)).published_version == 2
        assert (
            await read.scalar(
                select(func.count())
                .select_from(AgentPublicationModel)
                .where(AgentPublicationModel.agent_id == agent_id)
            )
            == 1
        )


async def test_publication_expiring_at_final_flush_rolls_back_the_receipt(pg_session, monkeypatch):
    agent_id = await _seed_versions(pg_session)
    captured = datetime.now(UTC)

    class PublicationClock:
        ticks = 0

        @classmethod
        def now(cls, tz):
            cls.ticks += 1
            return captured if cls.ticks == 1 else captured + timedelta(days=8)

    monkeypatch.setattr(versioning, "datetime", PublicationClock)
    async with pg_session() as session:
        with pytest.raises(AgentPublishEvaluationGateBlockedError) as failure:
            await AgentVersionService(session).publish_version(agent_id, 2, force=True)
        assert "evaluation_evidence_expired" in str(failure.value.report)

    async with pg_session() as read:
        assert (await read.get(AgentModel, agent_id)).published_version == 1
        assert (
            await read.scalar(
                select(func.count())
                .select_from(AgentPublicationModel)
                .where(AgentPublicationModel.agent_id == agent_id)
            )
            == 0
        )


async def test_live_snapshot_insert_waits_for_publication_transaction(pg_session):
    agent_id = await _seed_versions(pg_session)
    async with pg_session() as reader:
        run = await reader.scalar(
            select(EvaluationRunModel).where(
                EvaluationRunModel.agent_id == agent_id, EvaluationRunModel.agent_version == 2
            )
        )
        dataset_id, workspace_id = run.dataset_id, run.workspace_id

    async def add_sample():
        async with pg_session() as writer:
            writer.add(EvaluationItemModel(dataset_id=dataset_id, workspace_id=workspace_id, query="new sample"))
            await writer.commit()

    async with pg_session() as publisher:
        await AgentVersionService(publisher).publish_version(agent_id, 2)
        insertion = asyncio.create_task(add_sample())
        try:
            done, _ = await asyncio.wait({insertion}, timeout=0.15)
            assert not done
            await publisher.commit()
            await asyncio.wait_for(insertion, timeout=5)
        finally:
            if not insertion.done():
                insertion.cancel()
                await asyncio.gather(insertion, return_exceptions=True)

    async with pg_session() as reader:
        with pytest.raises(AgentPublishEvaluationGateBlockedError) as failure:
            await AgentVersionService(reader).publish_version(agent_id, 2, force=True)
        assert "evaluation_dataset_snapshot_stale" in str(failure.value.report)
