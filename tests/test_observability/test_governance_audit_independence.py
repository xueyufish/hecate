"""Real PostgreSQL approval, decision evidence and action facts under telemetry loss."""

from __future__ import annotations

import asyncio
import json
import os
import socket
from contextlib import AsyncExitStack, aclosing, asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from hecate_durable.worker import DurableWorker
from hecate_llm import service as llm
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import select, text

from hecate.contracts.execution.durable import ActionIntent, ToolSideEffectClass
from hecate.core.composition import runtime_port_adapter as runtime
from hecate.core.config import settings
from hecate.enterprise.governance_ledgers import SqlActionClaimLedger, SqlApprovalLedger
from hecate.execution.task_control import TaskControlService
from hecate.models.tool_decision import ToolDecisionModel
from hecate.ops import otel_setup
from hecate.ops.evaluation.observation import emit_evaluation_observation
from hecate.ops.siem import collector as siem
from hecate.ops.siem.event import EventSeverity
from hecate.ops.siem.exporter import SIEMExporter
from hecate.ops.siem.ocsf import OCSFFormatter
from hecate.ops.span_processor import HecateTraceSpanProcessor
from hecate.ops.telemetry import genai
from hecate.ops.telemetry.redaction import SafeSpanProcessor
from tests.test_execution import conftest as execution_fixtures
from tests.test_execution._m3_t2_approval_process import ARGUMENTS, TOOL, run_approval, save_approval
from tests.test_execution.conftest import (
    HARNESS_OWNER,
    HARNESS_WS,
)
from tests.test_observability.test_genai_contract import MARKER, evaluation_observation, otlp_receiver

pg_harness = execution_fixtures.harness

pytestmark = pytest.mark.skipif(
    not os.environ.get("HECATE_STEP6_POSTGRES_URL"), reason="requires isolated HECATE_STEP6_POSTGRES_URL"
)


class _CaptureSiem(SIEMExporter):
    name = "heca45-local-siem"

    def __init__(self, fails):
        self.fails = fails
        self.attempts = []
        self.received = []

    async def export(self, events):
        self.attempts.extend(event.metadata["ocsf"] for event in events)
        if self.fails:
            raise RuntimeError("synthetic SIEM delivery fault")
        self.received.extend(event.metadata["ocsf"] for event in events)


@asynccontextmanager
async def _telemetry_fault(mode, monkeypatch):
    app = FastAPI()
    monkeypatch.setattr(settings, "TRACE_DB_EXPORT_ENABLED", mode == "queue-full")
    monkeypatch.setattr(settings, "TRACING_ENABLED", mode != "disabled")
    monkeypatch.setenv("OTEL_TRACES_SAMPLER", "always_off" if mode == "sampled_out" else "always_on")
    monkeypatch.setattr(otel_setup, "_TIMEOUT", 0.25)
    queue_started = asyncio.Event()
    queue_release = asyncio.Event()

    async def stall_consumer(self, batch):
        queue_started.set()
        await queue_release.wait()

    async with AsyncExitStack() as stack:
        if mode == "unavailable":
            unreachable = stack.enter_context(socket.socket())
            unreachable.bind(("127.0.0.1", 0))
            endpoint = f"http://127.0.0.1:{unreachable.getsockname()[1]}/v1/traces"
            received = []
        else:
            endpoint, received = stack.enter_context(
                otlp_receiver(status=400 if mode == "http-error" else 200, delay=0.5 if mode == "timeout" else 0)
            )
        monkeypatch.setattr(settings, "OTEL_EXPORTER_OTLP_ENDPOINT", endpoint)
        if mode == "queue-full":
            monkeypatch.setattr(settings, "TRACE_DB_QUEUE_MAX_SIZE", 1)
            monkeypatch.setattr(HecateTraceSpanProcessor, "_flush_batch", stall_consumer)

        provider = otel_setup.configure_tracing(app)
        stack.push_async_callback(otel_setup.shutdown_tracing, app)
        if mode == "queue-full":
            tracer = provider.get_tracer("queue-probe")
            tracer.start_span("queue probe").end()
            await asyncio.wait_for(queue_started.wait(), 3)
            tracer.start_span("queue overflow").end()
            assert app.state.trace_db_processor._queue.full()
        operation = genai.Operation("invoke_agent")
        if mode == "disabled":
            assert operation.span is None
        elif mode == "sampled_out":
            assert not operation.span.is_recording()
        else:
            assert provider is not None and operation.span.is_recording()
        try:
            with operation.activate():
                yield provider
            emit_evaluation_observation(evaluation_observation())
            operation.finish()
            for pipeline in getattr(app.state, "telemetry_providers", ()):
                await asyncio.to_thread(pipeline.force_flush)
        finally:
            queue_release.set()

        paths = {path for path, _, _ in received}
        if mode in ("disabled", "unavailable"):
            assert not paths
        elif mode == "sampled_out":
            assert paths == {"/v1/metrics", "/v1/logs"}
        else:
            assert paths == {"/v1/traces", "/v1/metrics", "/v1/logs"}


async def _claim_without_outcome(store, submission):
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
        receipt, token = await asyncio.to_thread(store.claim_ex, action_key, holder=lease.holder, lease=lease)
        assert receipt.claimed and token is not None

    worker = DurableWorker(store, dispatch, leases=store.leases)
    assert await worker.dispatch_once(submission.task_ref)
    return action_key


@pytest.mark.parametrize(
    "mode", ["normal", "disabled", "sampled_out", "unavailable", "http-error", "timeout", "queue-full"]
)
@pytest.mark.parametrize("audit", ["normal", "siem-failure", "required-write-failure"])
async def test_governance_facts_survive_telemetry_loss(pg_harness, mode, audit, monkeypatch, capsys, caplog) -> None:
    assert pg_harness["pg"]
    sessions = pg_harness["session_factory"]
    store = pg_harness["store"]
    monkeypatch.setattr("hecate.execution.task_control._spawn_background", lambda coroutine: coroutine.close())
    sink = _CaptureSiem(audit == "siem-failure")
    collector = siem.SecurityEventCollector(min_severity=EventSeverity.INFO)
    collector.register_exporter(OCSFFormatter(sink))
    monkeypatch.setattr(siem, "_collector", collector)
    evidence_fails = audit == "required-write-failure"

    async with _telemetry_fault(mode, monkeypatch):
        async with sessions.begin() as db:
            if evidence_fails:
                # Reject the real write in this test's disposable PostgreSQL schema.
                await db.execute(
                    text(
                        "ALTER TABLE tool_decisions ADD CONSTRAINT reject_synthetic_decision "
                        "CHECK (tool_name <> 'inventory.write')"
                    )
                )
        async with sessions() as db:
            service = TaskControlService(db, store=store, recorder=store, backend="postgres", ledger_source="core")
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
        result = json.loads(capsys.readouterr().out)
        assert result["business_calls"] == (0 if evidence_fails else 1)
        assert result["violation"] == ("evidence_unwritable" if evidence_fails else None)
        action_key = await _claim_without_outcome(store, submission)

    await collector.stop()
    approvals = SqlApprovalLedger(None, session_factory=sessions)
    approval = await approvals.get(ref)
    assert approval is not None and approval.consumed_by_invocation_id is not None
    claim = await SqlActionClaimLedger(None, session_factory=sessions).resolve(approval.consumed_by_invocation_id)
    if evidence_fails:
        assert claim is None or not claim.succeeded
    else:
        assert claim is not None and claim.completed and claim.succeeded
    unconfirmed = await asyncio.to_thread(store.recovery, action_key)
    assert unconfirmed.pending_reconciliation and unconfirmed.last_outcome is None
    async with sessions() as db:
        evidence = (await db.scalars(select(ToolDecisionModel).where(ToolDecisionModel.task_ref == task_id))).all()
    if evidence_fails:
        assert not evidence and not sink.attempts
        assert "decision evidence write failed; refusing dispatch" in caplog.text
    else:
        (row,) = evidence
        assert row.tool_name == TOOL and row.evidence_schema_version > 0 and row.decision == "allow"
        (attempt,) = sink.attempts
        assert attempt["class_uid"] == 2201 and attempt["decision_id"] == 1
        assert attempt["resources"] == [{"type": "tool", "name": TOOL}]
        assert ARGUMENTS["sku"] not in json.dumps(attempt) and ref not in json.dumps(attempt)
        if audit == "siem-failure":
            assert not sink.received
            assert "failed to export 1 events" in caplog.text
        else:
            assert sink.received == sink.attempts
    if mode == "queue-full":
        assert "Trace queue full" in caplog.text
    if mode in ("unavailable", "http-error", "timeout"):
        assert "OpenTelemetry exporter reported a diagnostic" in caplog.text


@pytest.mark.parametrize("mode", ["normal", "http-error"])
@pytest.mark.parametrize(("outcome", "attempt_count"), [("retry-success", 2), ("cancelled", 1), ("exhausted", 4)])
async def test_export_fault_does_not_repeat_model_tool_approval_or_billing(
    pg_harness, mode, outcome, attempt_count, monkeypatch, capsys
):
    sessions = pg_harness["session_factory"]
    store = pg_harness["store"]
    monkeypatch.setattr("hecate.execution.task_control._spawn_background", lambda coroutine: coroutine.close())
    dispatches = []
    admissions = AsyncMock()
    quota = SimpleNamespace(record_usage=AsyncMock())
    monkeypatch.setattr(runtime, "_quota_service_factory", lambda *_: quota)

    class CheckedModel(llm.LLMService):
        def chat_stream(self, *args, **kwargs):
            return super().chat_stream(*args, before_dispatch=admissions, **kwargs)

    async def completion(**kwargs):
        dispatches.append(kwargs)
        if outcome == "exhausted" or (outcome == "retry-success" and len(dispatches) == 1):
            raise TimeoutError(MARKER)

        async def chunks():
            choice = SimpleNamespace(delta=SimpleNamespace(content=MARKER, tool_calls=None), finish_reason="stop")
            yield SimpleNamespace(choices=[choice], model="gpt-4o", usage=None)
            usage = SimpleNamespace(prompt_tokens=7, completion_tokens=3, total_tokens=10)
            yield SimpleNamespace(choices=[], model="gpt-4o", usage=usage)

        return chunks()

    monkeypatch.setattr(llm, "_get_litellm", lambda: SimpleNamespace(acompletion=completion))
    success = outcome == "retry-success"
    async with sessions() as db:
        control = TaskControlService(db, store=store, recorder=store, backend="postgres", ledger_source="core")
        submission = await control.submit(
            workspace_id=HARNESS_WS,
            agent_id=pg_harness["agent_id"],
            user_id=HARNESS_OWNER,
            goal="synthetic model and tool accounting",
            input={"messages": [{"role": "user", "content": MARKER}]},
        )
    task_id = submission.task_ref.id
    ref = "telemetry-crossed-dispatch"
    await save_approval(sessions, task_id, ref)

    sdk_spans = InMemorySpanExporter()
    async with _telemetry_fault(mode, monkeypatch) as provider:
        provider.add_span_processor(SafeSpanProcessor(SimpleSpanProcessor(sdk_spans)))
        async with sessions() as db:
            port = runtime._ProductionRuntimePort(db, CheckedModel(), workspace_id=HARNESS_WS)
            stream = port.llm_invoke([{"role": "user", "content": MARKER}], {"model": "gpt-4o", "num_retries": 1})
            if success:
                assert [content async for content in stream] == [MARKER]
                payload = await asyncio.to_thread(store.get_task_input, submission.task_ref)
                assert payload is not None
                await run_approval(sessions, ref, task_id, payload)
                assert json.loads(capsys.readouterr().out)["business_calls"] == 1
            elif outcome == "cancelled":
                async with aclosing(stream):
                    assert await anext(stream) == MARKER
            else:
                with pytest.raises(TimeoutError):
                    await anext(stream)

    approval = await SqlApprovalLedger(None, session_factory=sessions).get(ref)
    assert approval is not None
    assert (approval.consumed_by_invocation_id is not None) == success
    async with sessions() as db:
        decisions = (await db.scalars(select(ToolDecisionModel).where(ToolDecisionModel.task_ref == task_id))).all()
        assert len(decisions) == int(success)
    assert len(dispatches) == admissions.await_count == attempt_count
    if success:
        quota.record_usage.assert_awaited_once_with(
            resource_type="cost",
            scope="workspace",
            scope_id=HARNESS_WS,
            window_type="monthly",
            amount=pytest.approx(10 * runtime._COST_PER_TOKEN),
        )
    else:
        quota.record_usage.assert_not_awaited()

    spans = [span for span in sdk_spans.get_finished_spans() if span.name == "chat gpt-4o"]
    assert len(spans) == attempt_count
    errors = [span.attributes.get(genai.ERROR_TYPE) for span in spans]
    assert (
        errors
        == {"retry-success": ["timeout", None], "cancelled": ["cancelled"], "exhausted": ["timeout"] * 4}[outcome]
    )
    assert sum(span.attributes.get(genai.INPUT_TOKENS, 0) for span in spans) == (7 if success else 0)
    assert sum(span.attributes.get(genai.OUTPUT_TOKENS, 0) for span in spans) == (3 if success else 0)
