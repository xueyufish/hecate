"""PostgreSQL publication tests using a migrated, disposable database."""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from hecate.core.auth_context import AuthContext
from hecate.models.agent import AgentModel
from hecate.models.agent_version import AgentPublicationModel
from hecate.models.audit import AuditLogModel
from hecate.models.evaluation import (
    EvaluationDatasetModel,
    EvaluationItemModel,
    EvaluationRunModel,
    EvaluationScoreModel,
    EvaluationTaskModel,
)
from hecate.models.organization import OrganizationModel
from hecate.models.user import UserModel
from hecate.models.workspace import WorkspaceModel
from hecate.models.workspace_member import WorkspaceRole
from hecate.ops.evaluation.dataset_version_service import EvaluationDatasetVersionService
from hecate.ops.evaluation.evidence import load_scoped_evidence
from hecate.ops.evaluation.result_reader import seal_builtin_result, tool_configuration_digest
from hecate.ops.evaluation.snapshot import build_snapshot
from hecate.studio.agents import versioning
from hecate.studio.agents.versioning import AgentPublishEvaluationGateBlockedError, AgentVersionService
from hecate.studio.api.agent_versions import AgentPublishRequest, publish_agent_version
from tests.test_services.test_evaluation.evidence_fixtures import enroll_evidence_actor


@pytest.fixture
async def pg_session():
    """Use the explicit disposable PostgreSQL URL for transaction integration tests."""
    database_url = os.environ.get("EVALUATION_EVIDENCE_TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("EVALUATION_EVIDENCE_TEST_DATABASE_URL requires a migrated disposable PostgreSQL database")
    url = make_url(database_url)
    assert url.get_backend_name() == "postgresql"
    timeouts = {"lock_timeout": "12s", "statement_timeout": "15s"}
    connect_args = (
        {"server_settings": timeouts}
        if url.get_driver_name() == "asyncpg"
        else {"options": " ".join(f"-c {key}={value}" for key, value in timeouts.items())}
    )
    engine = create_async_engine(url, connect_args=connect_args)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


async def _seed_versions(
    session_factory, *, named_candidate=False, gate=None, scim_executors=False, candidate_score=1.0
):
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
        for version, value in enumerate((0.9, candidate_score), start=1):
            agent.persona = f"version {version}"
            await service.commit_version(agent.id)
            resolved = await service.resolve(agent.id, version)
            dataset = EvaluationDatasetModel(workspace_id=workspace.id, name=f"Eval {version}")
            db.add(dataset)
            await db.flush()
            item = EvaluationItemModel(workspace_id=workspace.id, dataset_id=dataset.id, query=f"sample {version}")
            db.add(item)
            await db.flush()
            if named_candidate and version == 2:
                named = await EvaluationDatasetVersionService(db).create_version(
                    dataset.id, "Frozen", None, workspace.id, None
                )
                snapshot = {"items": named.items, "hash": named.content_hash, "dataset_version_id": str(named.id)}
            else:
                named = None
                entries, digest = build_snapshot([item])
                snapshot = {"items": entries, "hash": digest}

            actor_id = await enroll_evidence_actor(db, workspace.id, uuid4())
            if scim_executors:
                actor = await db.get(UserModel, actor_id)
                actor.scim_organization_id = org.id
                actor.scim_valid_until = datetime.now(UTC) + timedelta(days=1)
            task = EvaluationTaskModel(
                workspace_id=workspace.id,
                name=f"Evaluation {version}",
                task_type="offline",
                config={"dataset_id": str(dataset.id), "answer_source": "agent"},
            )
            db.add(task)
            await db.flush()
            run = EvaluationRunModel(
                workspace_id=workspace.id,
                dataset_id=dataset.id,
                dataset_version_id=named.id if named else None,
                dataset_snapshot=snapshot,
                evidence_actor_id=actor_id,
                task_id=task.id,
                agent_id=agent.id,
                agent_version=version,
                status="completed",
                started_at=datetime.now(UTC),
                completed_at=datetime.now(UTC),
                agent_config_hash=versioning.canonical_hash(resolved.config),
                agent_snapshot={
                    "config": resolved.config,
                    "ref_manifest": resolved.ref_manifest,
                    "pinned_refs": [],
                    "workflow_version": None,
                },
                evaluator_configs=["exact_match"],
                evaluation_scope={
                    "schema_version": 1,
                    "item_ids": [str(item.id)],
                    "exempted_item_ids": [],
                    "required_metrics": ["exact_match"],
                    "dataset_snapshot_hash": snapshot["hash"],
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
            await db.flush()
            await seal_builtin_result(
                db, run, await load_scoped_evidence(db, run), await tool_configuration_digest(db, run)
            )
            assert run.result_envelope is not None
        agent.published_version = 1
        agent.evaluation_gate = gate or {"mode": "require", "block_on_regression": True}
        await db.commit()
        return agent.id


async def test_concurrent_publication_rechecks_the_committed_baseline(pg_session):
    agent_id = await _seed_versions(pg_session)
    async with pg_session() as first, pg_session() as second, pg_session() as observer:
        first_pid, second_pid = [await _backend_pid(db) for db in (first, second)]
        await AgentVersionService(first).publish_version(agent_id, 2)

        async def publish_older():
            with pytest.raises(AgentPublishEvaluationGateBlockedError) as failure:
                await AgentVersionService(second).publish_version(agent_id, 1)
            signal = _signal_detail(failure.value.report, "block_on_regression")
            assert signal["regressions"][0]["baseline"] == 1.0

        async with asyncio.TaskGroup() as tasks:
            competing = tasks.create_task(publish_older())
            assert await _wait_for_block(observer, waiting=second_pid, blocker=first_pid, task=competing)
            await first.commit()
            await asyncio.wait_for(competing, timeout=6)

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


async def test_live_snapshot_insert_waits_for_publication_transaction(pg_session):
    agent_id = await _seed_versions(pg_session)
    async with pg_session() as publisher, pg_session() as writer, pg_session() as observer:
        run = await _run_for(writer, agent_id)
        item = await writer.scalar(select(EvaluationItemModel).where(EvaluationItemModel.dataset_id == run.dataset_id))
        publisher_pid, writer_pid = [await _backend_pid(db) for db in (publisher, writer)]
        await AgentVersionService(publisher).publish_version(agent_id, 2)
        async with asyncio.TaskGroup() as tasks:
            insertion = tasks.create_task(_change_sample(writer, item, "insert"))
            assert await _wait_for_block(observer, waiting=writer_pid, blocker=publisher_pid, task=insertion)
            await publisher.commit()
            await asyncio.wait_for(insertion, timeout=6)

    async with pg_session() as reader:
        with pytest.raises(AgentPublishEvaluationGateBlockedError) as failure:
            await AgentVersionService(reader).publish_version(agent_id, 2, force=True)
        assert "evaluation_dataset_snapshot_stale" in str(failure.value.report)


async def _run_for(db, agent_id, version=2):
    return await db.scalar(
        select(EvaluationRunModel).where(
            EvaluationRunModel.agent_id == agent_id, EvaluationRunModel.agent_version == version
        )
    )


async def _publication_state(db, agent_id):
    pointer = await db.scalar(select(AgentModel.published_version).where(AgentModel.id == agent_id))
    receipts = await db.scalar(
        select(func.count()).select_from(AgentPublicationModel).where(AgentPublicationModel.agent_id == agent_id)
    )
    waivers = await db.scalar(
        select(func.count())
        .select_from(AuditLogModel)
        .where(AuditLogModel.resource_id == agent_id, AuditLogModel.action == "AGENT_EVALUATION_GATE_BYPASS")
    )
    return pointer, receipts, waivers


async def _backend_pid(db):
    return await db.scalar(text("SELECT pg_backend_pid()"))


async def _wait_for_block(observer, *, waiting, blocker, task):
    async with asyncio.timeout(6):
        while not task.done():
            if await observer.scalar(
                text("SELECT :blocker = ANY(pg_blocking_pids(:waiting))"),
                {"waiting": waiting, "blocker": blocker},
            ):
                return True
            await asyncio.sleep(0.01)
    task.result()
    return False


async def _publish_committing(db, agent_id, operator):
    workspace_id, org_id = (
        await db.execute(
            select(AgentModel.workspace_id, WorkspaceModel.org_id)
            .join(WorkspaceModel, AgentModel.workspace_id == WorkspaceModel.id)
            .where(AgentModel.id == agent_id)
        )
    ).one()
    context = AuthContext(operator, org_id, workspace_id, WorkspaceRole.EDITOR, "jwt", None)
    try:
        await publish_agent_version(agent_id, 2, db, context, AgentPublishRequest(force=True))
    except HTTPException as exc:
        await db.rollback()
        assert exc.status_code == 409
        assert exc.detail["error"]["code"] == "EVALUATION_GATE_BLOCKED"
        return exc.detail["error"]["details"]["evaluation_report"]
    return None


def _signal_detail(report, name):
    return next(signal["detail"] for signal in report["signals"] if signal["name"] == name)


@pytest.mark.parametrize("expiring_version", [2, 1], ids=["candidate", "baseline"])
async def test_scim_expiry_while_publication_waits_on_dataset(pg_session, expiring_version):
    agent_id = await _seed_versions(pg_session, scim_executors=True)
    async with pg_session() as writer:
        expiring = await _run_for(writer, agent_id, expiring_version)
        other = await _run_for(writer, agent_id, 3 - expiring_version)
        assert expiring.evidence_actor_id != other.evidence_actor_id
        actor = await writer.get(UserModel, expiring.evidence_actor_id)
        dataset_id, operator = expiring.dataset_id, other.evidence_actor_id
        deadline = datetime.now(UTC) + timedelta(seconds=3)
        actor.scim_valid_until = deadline
        await writer.commit()

    async with pg_session() as blocker, pg_session() as publisher, pg_session() as observer:
        blocker_pid = await _backend_pid(blocker)
        publisher_pid = await _backend_pid(publisher)
        await blocker.scalar(
            select(EvaluationDatasetModel.id).where(EvaluationDatasetModel.id == dataset_id).with_for_update()
        )
        async with asyncio.TaskGroup() as tasks:
            publication = tasks.create_task(_publish_committing(publisher, agent_id, operator))
            assert await _wait_for_block(observer, waiting=publisher_pid, blocker=blocker_pid, task=publication)
            remaining = (deadline - datetime.now(UTC)).total_seconds()
            assert remaining > 0
            async with asyncio.timeout(5):
                while datetime.now(UTC) < deadline:
                    await asyncio.sleep(0.02)
            await blocker.commit()
            report = await asyncio.wait_for(publication, timeout=6)

    assert report is not None, "Publication committed after the evaluation executor expired"
    if expiring_version == 2:
        assert _signal_detail(report, "version_binding")["reason"] == "evaluation_executor_unavailable"
    else:
        assert _signal_detail(report, "version_binding")["reason"] is None
        assert _signal_detail(report, "block_on_regression")["baseline_evidence_reason"] == (
            "evaluation_executor_unavailable"
        )
    assert report["bypassed_by_force"] is False
    async with pg_session() as observer:
        assert await _publication_state(observer, agent_id) == (1, 0, 0)


@pytest.mark.parametrize("expiry", ["executor", "envelope"])
async def test_publication_expiring_at_final_flush_rolls_back_the_receipt(pg_session, monkeypatch, expiry):
    agent_id = await _seed_versions(
        pg_session,
        gate={"mode": "require", "min_pass_rate": 1.0},
        scim_executors=expiry == "executor",
        candidate_score=0.0,
    )
    captured = datetime.now(UTC)
    async with pg_session() as publisher:
        run = await _run_for(publisher, agent_id)
        operator = (await _run_for(publisher, agent_id, 1)).evidence_actor_id
        if expiry == "executor":
            executor = await publisher.get(UserModel, run.evidence_actor_id)
            deadline = executor.scim_valid_until
            reason = "evaluation_executor_unavailable"
        else:
            deadline = datetime.fromisoformat(run.result_envelope["valid_until"])
            reason = "evaluation_evidence_expired"

        class PublicationClock:
            current = captured

            @classmethod
            def now(cls, tz):
                return cls.current

        monkeypatch.setattr(versioning, "datetime", PublicationClock)
        flush = publisher.flush

        async def flush_then_advance(*args, **kwargs):
            writing_receipt = any(isinstance(row, AgentPublicationModel) for row in publisher.new)
            await flush(*args, **kwargs)
            if writing_receipt:
                assert await _publication_state(publisher, agent_id) == (2, 1, 1)
                PublicationClock.current = deadline

        monkeypatch.setattr(publisher, "flush", flush_then_advance)
        report = await _publish_committing(publisher, agent_id, operator)

    assert report is not None, "Publication committed after the final flush crossed the expiry"
    assert _signal_detail(report, "version_binding")["reason"] == reason
    assert report["bypassed_by_force"] is False
    async with pg_session() as observer:
        assert await _publication_state(observer, agent_id) == (1, 0, 0)


async def _change_sample(db, item, change):
    if change == "insert":
        db.add(EvaluationItemModel(dataset_id=item.dataset_id, workspace_id=item.workspace_id, query="Added sample"))
    elif change == "update":
        item.query = "Changed sample"
    else:
        await db.delete(item)
    await db.commit()


@pytest.mark.parametrize("change", ["insert", "update", "delete"])
async def test_named_drift_serializes_with_sample_writes(pg_session, change):
    agent_id = await _seed_versions(pg_session, named_candidate=True, gate={"mode": "require", "block_on_drift": True})
    async with (
        pg_session() as blocker,
        pg_session() as publisher,
        pg_session() as writer,
        pg_session() as observer,
    ):
        run = await _run_for(blocker, agent_id)
        operator = (await _run_for(blocker, agent_id, 1)).evidence_actor_id
        item = await writer.scalar(select(EvaluationItemModel).where(EvaluationItemModel.dataset_id == run.dataset_id))
        publisher_pid, blocker_pid, writer_pid = [await _backend_pid(db) for db in (publisher, blocker, writer)]
        await blocker.scalar(
            select(EvaluationScoreModel.id).where(EvaluationScoreModel.run_id == run.id).with_for_update()
        )

        async with asyncio.TaskGroup() as tasks:
            publication = tasks.create_task(_publish_committing(publisher, agent_id, operator))
            assert await _wait_for_block(observer, waiting=publisher_pid, blocker=blocker_pid, task=publication)
            mutation = tasks.create_task(_change_sample(writer, item, change))
            waited = await _wait_for_block(observer, waiting=writer_pid, blocker=publisher_pid, task=mutation)
            await blocker.commit()
            report = await asyncio.wait_for(publication, timeout=6)
            await asyncio.wait_for(mutation, timeout=6)

    async with pg_session() as observer:
        if waited:
            assert report is None
            expected_state = (2, 1, 0)
        else:
            assert report is not None, "Publication accepted stale data after a sample write committed first"
            expected_state = (1, 0, 0)
        assert await _publication_state(observer, agent_id) == expected_state
        retry = await _publish_committing(observer, agent_id, operator)
        assert retry is not None and retry["bypassed_by_force"] is False
        drift = _signal_detail(retry, "block_on_drift")
        if change == "delete":
            assert drift["reason"] == "evaluation_dataset_item_unavailable"
        else:
            assert drift["current_hash"] != drift["snapshot_hash"]
    async with pg_session() as observer:
        assert await _publication_state(observer, agent_id) == expected_state


@pytest.mark.parametrize("check_drift", [True, False], ids=["drift", "frozen-only"])
async def test_named_drift_lock_scope_and_release(pg_session, check_drift):
    agent_id = await _seed_versions(
        pg_session,
        named_candidate=True,
        gate={"mode": "require", "require_dataset_version": True, "block_on_drift": check_drift},
    )
    other_agent = await _seed_versions(pg_session)
    async with pg_session() as publisher, pg_session() as writer, pg_session() as observer:
        scope = await _run_for(writer, other_agent)
        item = await writer.scalar(
            select(EvaluationItemModel).where(EvaluationItemModel.dataset_id == scope.dataset_id)
        )
        writer_pid = await _backend_pid(writer)
        async with asyncio.TaskGroup() as tasks:
            with pytest.raises(RuntimeError, match="Abort publication transaction"):
                async with publisher.begin():
                    assert scope.workspace_id != (await _run_for(publisher, agent_id)).workspace_id
                    publisher_pid = await _backend_pid(publisher)
                    await AgentVersionService(publisher).publish_version(agent_id, 2)
                    mutation = tasks.create_task(_change_sample(writer, item, "insert"))
                    assert (
                        await _wait_for_block(observer, waiting=writer_pid, blocker=publisher_pid, task=mutation)
                        is check_drift
                    )
                    raise RuntimeError("Abort publication transaction")
            await asyncio.wait_for(mutation, timeout=6)

    async with pg_session() as observer:
        assert await _publication_state(observer, agent_id) == (1, 0, 0)


async def test_frozen_named_dataset_ignores_unrelated_append(pg_session):
    agent_id = await _seed_versions(
        pg_session, named_candidate=True, gate={"mode": "require", "require_dataset_version": True}
    )
    async with pg_session() as writer:
        run = await _run_for(writer, agent_id)
        item = await writer.scalar(select(EvaluationItemModel).where(EvaluationItemModel.dataset_id == run.dataset_id))
        await _change_sample(writer, item, "insert")
    async with pg_session() as publisher:
        await AgentVersionService(publisher).publish_version(agent_id, 2)
        await publisher.commit()
    async with pg_session() as observer:
        assert await _publication_state(observer, agent_id) == (2, 1, 0)
