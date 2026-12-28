"""Exercise the merged evaluation pipeline through the deployed OTel observer."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi import FastAPI
from opentelemetry.sdk._logs import export
from sqlalchemy import select

from hecate.core.config import settings
from hecate.models.audit import AuditLogModel
from hecate.models.user import UserModel
from hecate.ops import otel_setup
from hecate.ops.evaluation.engine import EvaluationEngine
from hecate.ops.evaluation.format_evaluators import ExactMatchEvaluator
from hecate.ops.evaluation.observation import EvaluationObservationV1, emit_evaluation_observation
from hecate.ops.evaluation.result_envelope import EvaluationResultEnvelopeV1
from hecate.ops.telemetry.evaluation import EvaluationEventEmitter
from tests.test_services.test_evaluation.test_result_envelope import _execute


@pytest.fixture
async def installed_exporter(monkeypatch):
    """Install the app's real callback and batch processor with a local exporter."""
    monkeypatch.setattr(settings, "TRACING_ENABLED", True)
    monkeypatch.setattr(settings, "TRACE_DB_EXPORT_ENABLED", False)
    monkeypatch.setattr(settings, "OTEL_EXPORTER_OTLP_ENDPOINT", "")
    exporter = export.InMemoryLogRecordExporter()
    monkeypatch.setattr(export, "ConsoleLogRecordExporter", lambda: exporter)
    app = FastAPI()
    assert otel_setup.configure_tracing(app) is not None

    async def records():
        if app.state.telemetry_providers:
            assert await asyncio.to_thread(app.state.telemetry_providers[-1].force_flush)
        return [entry.log_record for entry in exporter.get_finished_logs()]

    try:
        yield app, records
    finally:
        await otel_setup.shutdown_tracing(app)


async def test_committed_evaluation_exports_once_and_publication_reuses_evidence(
    client, db_session, default_workspace, monkeypatch, installed_exporter
):
    _, records = installed_exporter
    agent, run = await _execute(db_session, default_workspace, monkeypatch)
    assert run.status == "completed"
    envelope = EvaluationResultEnvelopeV1.model_validate_json(json.dumps(run.result_envelope))
    assert envelope.result_id == run.id
    [record] = await records()
    assert record.event_name == "gen_ai.evaluation.result"
    assert record.body is None
    assert record.trace_id in (None, 0) and record.span_id in (None, 0)
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    assert record.timestamp == (envelope.completed_at - epoch) // timedelta(microseconds=1) * 1_000
    assert dict(record.attributes) == {
        "gen_ai.evaluation.name": "deterministic_pass_rate",
        "gen_ai.evaluation.score.value": 1.0,
    }

    agent.evaluation_gate = {"mode": "require", "require_run": True, "min_pass_rate": 0.8}
    await db_session.commit()
    response = await client.post(f"/api/agents/{agent.id}/publish/1")
    assert response.status_code == 200, response.text
    assert response.json()["evaluation_report"]["candidate_evidence"]["result_id"] == str(run.id)
    for _ in range(2):
        receipts = await client.get(f"/api/agents/{agent.id}/publications")
        assert receipts.json()["total"] == 1
    assert len(await records()) == 1


async def test_rollback_emits_nothing_and_observation_alone_does_not_authorize_publish(
    client, db_session, default_workspace, monkeypatch, installed_exporter
):
    _, records = installed_exporter
    agent, run = await _execute(db_session, default_workspace, monkeypatch, fail=True)
    assert run.status == "failed"
    assert run.result_envelope is None
    assert await records() == []

    emit_evaluation_observation(
        EvaluationObservationV1(1, uuid4(), datetime.now(UTC), "deterministic_pass_rate", 1.0, "pass", "builtin")
    )
    [record] = await records()
    assert record.attributes["gen_ai.evaluation.score.value"] == 1.0
    agent.evaluation_gate = {"mode": "require", "require_run": True}
    await db_session.commit()
    for force in (False, True):
        response = await client.post(f"/api/agents/{agent.id}/publish/1", json={"force": force})
        assert response.status_code == 409
        assert response.json()["detail"]["error"]["code"] == "EVALUATION_GATE_BLOCKED"
    receipts = await client.get(f"/api/agents/{agent.id}/publications")
    assert receipts.json()["total"] == 0


async def test_unsealed_evaluation_emits_no_success(
    client, db_session, default_workspace, monkeypatch, installed_exporter
):
    _, records = installed_exporter
    engine_run = EvaluationEngine.run

    async def revoke_before_sealing(self, *args, **kwargs):
        result = await engine_run(self, *args, **kwargs)
        run = kwargs["run"]
        actor = await self.db.get(UserModel, run.evidence_actor_id)
        assert actor is not None
        actor.active = False
        await self.db.flush()
        return result

    monkeypatch.setattr(EvaluationEngine, "run", revoke_before_sealing)
    agent, run = await _execute(db_session, default_workspace, monkeypatch)
    assert run.status == "completed"
    assert run.result_envelope is None
    agent.evaluation_gate = {"mode": "require", "require_run": True}
    await db_session.commit()
    result = await client.post(f"/api/agents/{agent.id}/publish/1")
    assert result.status_code == 409
    logs = await records()
    assert not logs, [(event.event_name, dict(event.attributes)) for event in logs]


@pytest.mark.parametrize("observer_mode", ["enabled", "disabled", "raises"])
async def test_observer_modes_preserve_evaluation_gate_and_waiver_audit(
    client, db_session, default_workspace, monkeypatch, installed_exporter, observer_mode
):
    app, records = installed_exporter
    calls = 0
    if observer_mode == "disabled":
        await otel_setup.shutdown_tracing(app)
        monkeypatch.setattr(settings, "TRACING_ENABLED", False)
        assert otel_setup.configure_tracing(app) is None
    elif observer_mode == "raises":

        def unavailable(self, event):
            nonlocal calls
            calls += 1
            raise RuntimeError("observer is unavailable")

        monkeypatch.setattr(EvaluationEventEmitter, "__call__", unavailable)

    evaluate = ExactMatchEvaluator.evaluate

    async def wrong_answer(self, input):
        return await evaluate(self, replace(input, generated_answer="incorrect"))

    monkeypatch.setattr(ExactMatchEvaluator, "evaluate", wrong_answer)
    agent, run = await _execute(db_session, default_workspace, monkeypatch)
    assert run.status == "completed"
    assert run.result_envelope is not None
    if observer_mode == "enabled":
        [record] = await records()
        assert record.attributes["gen_ai.evaluation.score.value"] == 0.0
    else:
        assert await records() == []
    assert calls == int(observer_mode == "raises")

    agent.evaluation_gate = {"mode": "require", "min_pass_rate": 0.8}
    await db_session.commit()
    url = f"/api/agents/{agent.id}"
    assert (await client.post(f"{url}/publish/1")).status_code == 409
    forced = await client.post(f"{url}/publish/1", json={"force": True})
    assert forced.status_code == 200, forced.text
    assert forced.json()["evaluation_report"]["deterministic_pass_rate"] == 0.0
    receipts = (await client.get(f"{url}/publications")).json()
    assert receipts["total"] == 1
    [receipt] = receipts["items"]
    assert receipt["outcome"] == "force_bypassed"
    assert receipt["candidate_run_id"] == str(run.id)
    [audit] = (
        (
            await db_session.execute(
                select(AuditLogModel.__table__).where(
                    AuditLogModel.resource_id == agent.id,
                    AuditLogModel.action == "AGENT_EVALUATION_GATE_BYPASS",
                )
            )
        )
        .mappings()
        .all()
    )
    assert str(audit["user_id"]) == receipt["operator_user_id"]
    assert audit["metadata"]["evaluation_report"] == receipt["gate_report"]
    assert len(await records()) == int(observer_mode == "enabled")
