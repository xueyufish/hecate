"""Verify S02 artifact reuse and revocation against the production quota ledger."""

from __future__ import annotations

import json

import pytest
from sqlalchemy import func, select

from hecate.contracts.execution.durable import TaskLifecycleState
from hecate.core.config import settings
from hecate.execution.task_control import task_ref_of
from hecate.models.quota import QuotaReservationModel, QuotaUsageModel
from hecate.ops.budget_reservations import MODEL_TOKEN_UNIT_SCALE
from tests.test_execution.conftest import HARNESS_WS as WS
from tests.test_execution.test_agent_child_run import _worker_of
from tests.test_execution.test_m2_t5_r1_artifact_transport import (
    READ,
    SELECTED,
    _assert_projection,
    _reader,
    _revoke_read_scope,
)
from tests.test_execution.test_m2_t5_r1_artifact_transport import artifact_sample as artifact_sample
from tests.test_execution.test_unified_entry_cross_surface import StubReportProvider
from tests.test_execution.test_unified_entry_cross_surface import report_entry as report_entry


async def test_artifact_delivery_charges_only_actual_model_calls(harness, report_entry, artifact_sample, monkeypatch):
    """Meter the producer and actual consumers once, including replay and revoked requests."""
    reference, _ = artifact_sample
    monkeypatch.setattr(settings, "QUOTA_ENABLED", True)
    calls: list[list[dict]] = []
    respond = StubReportProvider._response

    def provider_response(messages, tools):
        calls.append(messages)
        if any(message.get("content") == READ for message in messages):
            _assert_projection(messages, reference)
            return SELECTED, None, None
        return respond(messages, tools)

    monkeypatch.setattr(StubReportProvider, "_response", staticmethod(provider_response))

    async def verify_meter() -> None:
        async with harness["session_factory"]() as db:
            used = await db.scalar(
                select(func.sum(QuotaUsageModel.used_value)).where(QuotaUsageModel.workspace_id == WS)
            )
            settled = list(
                await db.scalars(
                    select(QuotaReservationModel).where(
                        QuotaReservationModel.scope_id == WS,
                        QuotaReservationModel.invocation_key.like("model-%"),
                    )
                )
            )
        unit = 5 * MODEL_TOKEN_UNIT_SCALE
        assert used == pytest.approx(len(calls) * unit)
        assert len(settled) == len(calls)
        assert all(row.settled_usage_id is not None and row.settled_units == pytest.approx(unit) for row in settled)

    producer_id = harness["agent_id"]
    produced = await report_entry.client.post(
        f"/v1/agents/{producer_id}/chat/completions",
        json={"messages": [{"role": "user", "content": "Produce the stock report"}]},
    )
    assert produced.status_code == 200 and len(report_entry.calls) == 1
    assert len(calls) == 2
    await verify_meter()

    reader = await _reader(harness, "metered artifact reader")
    inputs = {"messages": [{"role": "user", "content": READ}], "input_artifact_refs": [reference]}
    body = {"agent_id": str(reader), "goal": READ, "idempotency_key": "heca48-metered-artifact", "input": inputs}
    request = await report_entry.client.post("/api/tasks", json=body)
    assert request.status_code == 201, request.text
    replay = await report_entry.client.post("/api/tasks", json=body)
    assert replay.status_code == 200 and replay.json()["task_id"] == request.json()["task_id"]
    assert len(calls) == 2
    await verify_meter()

    task = task_ref_of(request.json()["task_id"])
    assert await _worker_of(harness).dispatch_once(task)
    assert harness["store"].get_task_state(task).lifecycle_state is TaskLifecycleState.SUCCEEDED
    assert len(calls) == 3
    await verify_meter()

    chat = await report_entry.client.post(f"/v1/agents/{reader}/chat/completions", json=inputs)
    assert chat.status_code == 200 and SELECTED in json.dumps(chat.json())
    assert len(calls) == 4
    await verify_meter()

    await _revoke_read_scope(harness, reader)
    denied = await report_entry.client.post(f"/v1/agents/{reader}/chat/completions", json=inputs)
    assert denied.status_code == 409 and len(calls) == 4
    await verify_meter()
