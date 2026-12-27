"""Real PostgreSQL approval, decision evidence and action facts under telemetry loss."""

from __future__ import annotations

import asyncio
import json
import os
import socket

import pytest
from fastapi import FastAPI
from hecate_durable.worker import DurableWorker
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.sampling import ALWAYS_OFF
from sqlalchemy import select

from hecate.contracts.execution.durable import ActionIntent, ToolSideEffectClass
from hecate.core.config import settings
from hecate.enterprise.governance_ledgers import SqlActionClaimLedger, SqlApprovalLedger
from hecate.execution.task_control import TaskControlService
from hecate.models.tool_decision import ToolDecisionModel
from hecate.ops import otel_setup
from hecate.ops.telemetry import genai
from tests.test_execution import conftest as execution_fixtures
from tests.test_execution._m3_t2_approval_process import TOOL, run_approval, save_approval
from tests.test_execution.conftest import (
    HARNESS_OWNER,
    HARNESS_WS,
)

pg_harness = execution_fixtures.harness

pytestmark = pytest.mark.skipif(
    not os.environ.get("HECATE_STEP6_POSTGRES_URL"), reason="requires isolated HECATE_STEP6_POSTGRES_URL"
)


@pytest.mark.parametrize("mode", ["disabled", "sampled_out", "unavailable"])
async def test_governance_facts_survive_telemetry_loss(pg_harness, mode, monkeypatch, capsys) -> None:
    assert pg_harness["pg"]
    sessions = pg_harness["session_factory"]
    store = pg_harness["store"]
    app = FastAPI()
    sampling_provider = None
    monkeypatch.setattr("hecate.execution.task_control._spawn_background", lambda coroutine: coroutine.close())
    monkeypatch.setattr(settings, "TRACE_DB_EXPORT_ENABLED", False)
    monkeypatch.setattr(settings, "TRACING_ENABLED", mode == "unavailable")
    # Keep a loopback port bound without serving it. No exporter traffic can escape the test machine.
    with socket.socket() as unreachable:
        unreachable.bind(("127.0.0.1", 0))
        monkeypatch.setattr(
            settings, "OTEL_EXPORTER_OTLP_ENDPOINT", f"http://127.0.0.1:{unreachable.getsockname()[1]}/v1/traces"
        )
        provider = otel_setup.configure_tracing(app)
        if mode == "sampled_out":
            sampling_provider = TracerProvider(sampler=ALWAYS_OFF)
            genai.bind_signals(sampling_provider.get_tracer("telemetry-isolation"))
        operation = genai.Operation("invoke_agent")
        if mode == "disabled":
            assert operation.span is None
        elif mode == "sampled_out":
            assert not operation.span.is_recording()
        else:
            assert provider is not None and operation.span.is_recording()
        try:
            with operation.activate():
                async with sessions() as db:
                    service = TaskControlService(
                        db, store=store, recorder=store, backend="postgres", ledger_source="core"
                    )
                    submission = await service.submit(
                        workspace_id=HARNESS_WS,
                        agent_id=pg_harness["agent_id"],
                        user_id=HARNESS_OWNER,
                        goal="telemetry isolation",
                        input={"messages": [{"role": "user", "content": "test"}]},
                    )
                task_id = submission.task_ref.id
                ref = "telemetry-isolation-approval"
                await save_approval(sessions, task_id, ref)
                payload = await asyncio.to_thread(store.get_task_input, submission.task_ref)
                assert payload is not None
                await run_approval(sessions, ref, task_id, payload)
                assert json.loads(capsys.readouterr().out)["business_calls"] == 1

                action_key = "telemetry-isolation-unconfirmed"

                async def dispatch(task_ref, _record, lease):
                    run_ref = await asyncio.to_thread(store.run_for_task, task_ref)
                    await asyncio.to_thread(
                        store.record_intent_ex,
                        ActionIntent(action_key, TOOL, "a" * 64, ToolSideEffectClass.NON_IDEMPOTENT_WRITE),
                        task_ref=task_ref,
                        run_ref=run_ref,
                        execution_id=action_key,
                        lease=lease,
                    )
                    receipt, token = await asyncio.to_thread(
                        store.claim_ex, action_key, holder=lease.holder, lease=lease
                    )
                    assert receipt.claimed and token is not None

                worker = DurableWorker(store, dispatch, leases=store.leases)
                assert await worker.dispatch_once(submission.task_ref)
            operation.finish()
            if provider is not None:
                await asyncio.to_thread(provider.force_flush)
        finally:
            await otel_setup.shutdown_tracing(app)
            if sampling_provider is not None:
                genai.bind_signals()
                sampling_provider.shutdown()

    approvals = SqlApprovalLedger(None, session_factory=sessions)
    approval = await approvals.get(ref)
    assert approval is not None and approval.consumed_by_invocation_id is not None
    completed_claim = await SqlActionClaimLedger(None, session_factory=sessions).resolve(
        approval.consumed_by_invocation_id
    )
    assert completed_claim is not None and completed_claim.completed and completed_claim.succeeded
    unconfirmed = await asyncio.to_thread(store.recovery, action_key)
    assert unconfirmed.pending_reconciliation and unconfirmed.last_outcome is None
    async with sessions() as db:
        evidence = (await db.scalars(select(ToolDecisionModel).where(ToolDecisionModel.task_ref == task_id))).all()
        assert any(row.tool_name == TOOL and row.evidence_schema_version > 0 for row in evidence)
