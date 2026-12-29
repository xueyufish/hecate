"""Production evaluation-to-publication evidence and observation regressions."""

from __future__ import annotations

import copy
import json
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import event, select
from sqlalchemy.exc import SQLAlchemyError

from hecate.models.agent import AgentModel
from hecate.models.agent_version import AgentVersionModel
from hecate.models.evaluation import (
    EvaluationDatasetModel,
    EvaluationItemModel,
    EvaluationRunModel,
    EvaluationScoreModel,
    EvaluationTaskModel,
)
from hecate.models.tool import ToolModel
from hecate.models.user import UserModel
from hecate.models.workspace_member import WorkspaceMemberModel, WorkspaceRole
from hecate.ops.evaluation.engine import EvaluationEngine
from hecate.ops.evaluation.format_evaluators import ExactMatchEvaluator
from hecate.ops.evaluation.observation import (
    EvaluationObservationV1,
    emit_evaluation_observation,
    install_evaluation_observer,
)
from hecate.ops.evaluation.result_envelope import EvaluationResultEnvelopeV1
from hecate.ops.evaluation.result_reader import seal_builtin_result
from hecate.ops.evaluation.tasks.runner import OfflineTaskRunner
from hecate.ops.evaluation.tasks.service import EvaluationTaskService
from hecate.studio.agents.versioning import AgentVersionService
from tests.test_services.test_evaluation.evidence_fixtures import enroll_evidence_actor


@pytest.fixture
def observed():
    """Capture the single observation stream and release it after the test."""
    events: list[EvaluationObservationV1] = []
    install_evaluation_observer(events.append)
    try:
        yield events
    finally:
        install_evaluation_observer(None)


async def _execute(db, workspace, monkeypatch, *, fail: bool = False, with_tool: bool = False, versioned: bool = True):
    actor = await enroll_evidence_actor(db, workspace.id)
    agent = AgentModel(name="Evidence target", workspace_id=workspace.id, model_config_db={"model": "configured"})
    dataset = EvaluationDatasetModel(name="Evaluation", workspace_id=workspace.id)
    db.add_all([agent, dataset])
    if with_tool:
        agent.tools = ["lookup"]
        db.add(
            ToolModel(
                workspace_id=workspace.id, name="lookup", source="custom", description="Frozen tool", parameters={}
            )
        )
    await db.flush()
    db.add(
        EvaluationItemModel(dataset_id=dataset.id, workspace_id=workspace.id, query="private", expected_answer="yes")
    )
    version = (await AgentVersionService(db).commit_version(agent.id))["version"] if versioned else None
    task = EvaluationTaskModel(
        name="Smoke",
        workspace_id=workspace.id,
        task_type="offline",
        status="active",
        evaluator_configs=["exact_match"],
        config={
            "dataset_id": str(dataset.id),
            "agent_id": str(agent.id),
            "agent_version": version,
            "answer_source": "agent",
            "threshold": 0.5,
        },
    )
    db.add(task)
    await db.flush()
    monkeypatch.setattr("hecate.ops.evaluation.tasks.service.get_evaluator_class", lambda _: ExactMatchEvaluator)
    run = await EvaluationTaskService(db).trigger_run(task.id, workspace.id, evidence_actor_id=actor)
    await db.commit()
    run_id, task_id, agent_id = run.id, task.id, agent.id

    @asynccontextmanager
    async def session_factory():
        yield db

    async def generate(*args, **kwargs):
        return "yes"

    async def fail_finalization(*args, **kwargs):
        raise RuntimeError("force rollback before evidence commit")

    monkeypatch.setattr("hecate.core.database.async_session_factory", session_factory)
    monkeypatch.setattr("hecate.ops.evaluation.tasks.runner.get_evaluator_class", lambda _: ExactMatchEvaluator)
    monkeypatch.setattr(EvaluationEngine, "_generate_answer_via_agent", generate)
    if fail:
        monkeypatch.setattr(OfflineTaskRunner, "_append_dataset_drift", fail_finalization)
    runner = OfflineTaskRunner(db)
    await runner._execute(run_id, task_id)
    await runner._execute(run_id, task_id)
    return await db.get(AgentModel, agent_id), await db.get(EvaluationRunModel, run_id)


def test_fixed_observation_contract_and_runtime_validation():
    event = EvaluationObservationV1(
        1,
        UUID("6eb150d0-d3fd-4da1-a4e0-41b356543c9f"),
        datetime(2026, 1, 1, tzinfo=UTC),
        "deterministic_pass_rate",
        0.95,
        "pass",
        "builtin",
    )
    assert set(asdict(event)) == {
        "schema_version",
        "event_id",
        "occurred_at",
        "evaluation_name",
        "score_value",
        "score_label",
        "evaluation_source",
    }
    for field, value in (
        ("schema_version", True),
        ("score_value", True),
        ("score_value", float("nan")),
        ("score_value", 1.5),
        ("score_label", "private"),
        ("occurred_at", datetime(2026, 1, 1)),
        ("evaluation_source", "client"),
    ):
        with pytest.raises(ValueError):
            EvaluationObservationV1(**(asdict(event) | {field: value}))


async def test_committed_result_emits_once_and_gate_reuses_it(
    client, db_session, default_workspace, monkeypatch, observed
):
    agent, run = await _execute(db_session, default_workspace, monkeypatch)
    assert run.status == "completed"
    envelope = EvaluationResultEnvelopeV1.model_validate_json(json.dumps(run.result_envelope))
    assert envelope.dataset_id == run.dataset_id
    assert envelope.executor_identity.actor_user_id == run.evidence_actor_id
    assert envelope.valid_until - envelope.completed_at == timedelta(days=7)
    assert len(observed) == 1
    assert observed[0].event_id != run.id
    assert observed[0].occurred_at == envelope.completed_at
    assert observed[0].score_value == 1.0
    assert observed[0].score_label is None
    assert "private" not in repr(observed[0])

    agent.evaluation_gate = {"mode": "require", "min_pass_rate": 0.8}
    await db_session.flush()
    for _ in range(2):
        response = await client.post(f"/api/agents/{agent.id}/publish/1")
        assert response.status_code == 200
        assert response.json()["evaluation_report"]["deterministic_pass_rate"] == 1.0
    assert len(observed) == 1


async def test_unsealed_evaluation_does_not_emit(client, db_session, default_workspace, monkeypatch, observed):
    engine_run = EvaluationEngine.run

    async def revoke_before_sealing(self, *args, **kwargs):
        result = await engine_run(self, *args, **kwargs)
        actor = await self.db.get(UserModel, kwargs["run"].evidence_actor_id)
        assert actor is not None
        actor.active = False
        await self.db.flush()
        return result

    monkeypatch.setattr(EvaluationEngine, "run", revoke_before_sealing)
    agent, run = await _execute(db_session, default_workspace, monkeypatch)

    assert run.status == "completed"
    assert run.result_envelope is None
    scores = await db_session.scalars(select(EvaluationScoreModel.value).where(EvaluationScoreModel.run_id == run.id))
    assert scores.all() == [1.0]
    agent.evaluation_gate = {"mode": "require", "require_run": True}
    await db_session.commit()
    response = await client.post(f"/api/agents/{agent.id}/publish/1")
    assert response.status_code == 409
    assert observed == []


async def test_final_commit_failure_discards_sealed_observation(db_session, default_workspace, monkeypatch, observed):
    failed_commits = []

    def fail_commit(session):
        failed_commits.append(session)
        raise SQLAlchemyError("forced failure of the completed run commit")

    async def seal_then_fail_commit(db, run, evidence, tool_digest):
        await seal_builtin_result(db, run, evidence, tool_digest)
        assert run.result_envelope is not None
        await db.flush()
        event.listen(db.sync_session, "before_commit", fail_commit, once=True)

    monkeypatch.setattr("hecate.ops.evaluation.tasks.runner.seal_builtin_result", seal_then_fail_commit)
    _, run = await _execute(db_session, default_workspace, monkeypatch)

    assert failed_commits == [db_session.sync_session]
    assert run.status == "failed"
    assert run.result_envelope is None
    scores = await db_session.scalars(select(EvaluationScoreModel.value).where(EvaluationScoreModel.run_id == run.id))
    assert scores.all() == []
    assert observed == []


async def test_unversioned_evaluation_still_emits(db_session, default_workspace, monkeypatch, observed):
    _, run = await _execute(db_session, default_workspace, monkeypatch, versioned=False)

    assert run.status == "completed"
    assert run.agent_version is None
    assert run.result_envelope is None
    assert len(observed) == 1
    assert observed[0].score_value == 1.0


async def test_rollback_and_observation_alone_cannot_certify_publication(
    client, db_session, default_workspace, monkeypatch, observed
):
    agent, run = await _execute(db_session, default_workspace, monkeypatch, fail=True)
    assert run.status == "failed"
    assert run.result_envelope is None
    assert observed == []
    emit_evaluation_observation(
        EvaluationObservationV1(1, uuid4(), datetime.now(UTC), "deterministic_pass_rate", 1.0, "pass", "builtin")
    )
    agent.evaluation_gate = {"mode": "require", "require_run": True}
    await db_session.flush()
    for body in ({"force": True}, {"force": "true"}):
        response = await client.post(f"/api/agents/{agent.id}/publish/1", json=body)
        assert response.status_code == (409 if body["force"] is True else 422)


async def test_observer_exception_does_not_change_result(client, db_session, default_workspace, monkeypatch, observed):
    def observer(event):
        observed.append(event)
        raise RuntimeError("observer unavailable")

    install_evaluation_observer(observer)
    agent, run = await _execute(db_session, default_workspace, monkeypatch)
    assert run.result_envelope is not None
    assert len(observed) == 1
    agent.evaluation_gate = {"mode": "require", "require_run": True}
    await db_session.flush()
    assert (await client.post(f"/api/agents/{agent.id}/publish/1")).status_code == 200


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("schema_version", True),
        ("schema_version", 2),
        ("asset_version", True),
        ("threshold", float("inf")),
        ("producer", "client"),
        ("started_at", "2026-01-01T00:00:00"),
        ("completed_at", "1970-01-01T00:00:00Z"),
        ("valid_until", "1970-01-01T00:00:00Z"),
        ("metrics", []),
        ("evidence_refs", []),
    ],
)
async def test_envelope_rejects_invalid_contract(db_session, default_workspace, monkeypatch, field, value):
    _, run = await _execute(db_session, default_workspace, monkeypatch)
    payload = run.result_envelope | {field: value}
    with pytest.raises(ValidationError):
        EvaluationResultEnvelopeV1.model_validate_json(json.dumps(payload))


@pytest.mark.parametrize(
    "change", ["expired", "organization", "source", "identity", "dataset", "model", "tool", "score", "legacy"]
)
async def test_invalid_evidence_blocks_force_without_receipt(
    client, db_session, default_workspace, monkeypatch, change
):
    agent, run = await _execute(db_session, default_workspace, monkeypatch, with_tool=change == "tool")
    payload = copy.deepcopy(run.result_envelope)
    if change == "expired":
        past = datetime.now(UTC) - timedelta(days=10)
        payload.update(
            started_at=past.isoformat(),
            completed_at=past.isoformat(),
            valid_until=(past + timedelta(days=7)).isoformat(),
        )
    elif change == "organization":
        payload["organization_id"] = str(uuid4())
    elif change == "source":
        payload["producer"] = "external"
    elif change == "identity":
        actor = await db_session.get(UserModel, run.evidence_actor_id)
        actor.active = False
    elif change == "dataset":
        item = await db_session.scalar(
            select(EvaluationItemModel).where(EvaluationItemModel.dataset_id == run.dataset_id)
        )
        item.query = "changed"
    elif change == "model":
        target = await db_session.scalar(select(AgentVersionModel).where(AgentVersionModel.agent_id == agent.id))
        target.config_snapshot = {**target.config_snapshot, "model_config": {"model": "changed"}}
    elif change == "tool":
        tool = await db_session.scalar(select(ToolModel).where(ToolModel.workspace_id == run.workspace_id))
        tool.description = "changed after completion"
    elif change == "score":
        payload["metrics"][0]["value"] = 0.0
    else:
        payload = None
    run.result_envelope = payload
    agent.evaluation_gate = {"mode": "require", "require_run": True}
    await db_session.flush()
    response = await client.post(f"/api/agents/{agent.id}/publish/1", json={"force": True})
    assert response.status_code == 409, response.text
    assert (await client.get(f"/api/agents/{agent.id}/publications")).json()["total"] == 0


async def test_unavailable_reader_requires_evidence_and_warn_records_reason(
    client, db_session, default_workspace, monkeypatch
):
    agent, _ = await _execute(db_session, default_workspace, monkeypatch)

    async def unavailable(*args, **kwargs):
        raise SQLAlchemyError("evaluation read failed")

    monkeypatch.setattr("hecate.ops.evaluation.result_reader.load_scoped_evidence", unavailable)
    for mode, status in (("require", 409), ("warn", 200), (None, 200)):
        agent.evaluation_gate = {"mode": mode, "require_run": True} if mode else None
        await db_session.flush()
        response = await client.post(f"/api/agents/{agent.id}/publish/1", json={"force": True})
        assert response.status_code == status
        if mode is not None:
            payload = response.json()
            report = (
                payload["evaluation_report"]
                if mode == "warn"
                else payload["detail"]["error"]["details"]["evaluation_report"]
            )
            assert "evaluation_evidence_unavailable" in str(report)
        else:
            assert "evaluation_report" not in response.json()


@pytest.mark.parametrize(
    ("case", "status"),
    [
        ("before", 200),
        ("at", 409),
        ("after", 409),
        ("missing", 409),
        ("disabled", 409),
        ("restricted", 409),
        ("revoked", 409),
        ("foreign_directory", 409),
        ("local", 200),
    ],
)
async def test_publication_checks_scim_deadline_at_api_boundary(
    client, db_session, default_workspace, monkeypatch, observed, case, status
):
    agent, run = await _execute(db_session, default_workspace, monkeypatch)
    agent_id = agent.id
    actor = await db_session.get(UserModel, run.evidence_actor_id)
    deadline = datetime.now(UTC) + timedelta(minutes=1)
    now = deadline + timedelta(microseconds={"before": -1, "at": 0, "after": 1}.get(case, -1))

    class PublicationClock:
        @staticmethod
        def now(tz):
            return now

    monkeypatch.setattr("hecate.ops.evaluation.result_reader.datetime", PublicationClock)
    monkeypatch.setattr("hecate.studio.agents.versioning.datetime", PublicationClock)
    if case != "local":
        actor.scim_organization_id = uuid4() if case == "foreign_directory" else default_workspace.org_id
        actor.scim_valid_until = None if case == "missing" else deadline
    if case == "disabled":
        actor.scim_disabled_at = now
    elif case == "restricted":
        actor.scim_last_restriction_at = now
    elif case == "revoked":
        member = await db_session.scalar(
            select(WorkspaceMemberModel).where(
                WorkspaceMemberModel.user_id == actor.id, WorkspaceMemberModel.workspace_id == default_workspace.id
            )
        )
        member.role = WorkspaceRole.VIEWER
    agent.evaluation_gate = {"mode": "require", "require_run": True}
    await db_session.commit()

    for expected_receipts in range(1, 3):
        response = await client.post(f"/api/agents/{agent_id}/publish/1", json={"force": True})
        assert response.status_code == status
        if status == 409:
            error = response.json()["detail"]["error"]
            assert error["code"] == "EVALUATION_GATE_BLOCKED"
            report = error["details"]["evaluation_report"]
            binding = next(signal for signal in report["signals"] if signal["name"] == "version_binding")
            assert binding["detail"]["reason"] == "evaluation_executor_unavailable"
            assert report["bypassed_by_force"] is False
            assert (await client.get(f"/api/agents/{agent_id}/publications")).json()["total"] == 0
        else:
            assert (await client.get(f"/api/agents/{agent_id}/publications")).json()["total"] == expected_receipts
        assert len(observed) == 1
