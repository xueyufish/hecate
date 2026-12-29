"""Exercise tracing through the production ASGI entry and its startup messages."""

from __future__ import annotations

import asyncio
import signal
import sys
from contextlib import asynccontextmanager
from functools import partial
from importlib.util import find_spec, module_from_spec, spec_from_file_location
from io import StringIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from asgi_lifespan import LifespanManager
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.proto.trace.v1.trace_pb2 import Span
from opentelemetry.sdk._logs import export as log_export
from opentelemetry.sdk.metrics import export as metric_export
from opentelemetry.sdk.trace import export as trace_export
from sqlalchemy import select

from hecate.core import database
from hecate.core.composition import wiring
from hecate.core.config import settings
from hecate.models.trace import TraceModel
from hecate.ops import otel_setup
from hecate.ops.evaluation.observation import emit_evaluation_observation
from hecate.ops.telemetry import genai
from tests.conftest import test_session_factory as trace_sessions
from tests.test_observability.test_genai_contract import MARKER, evaluation_observation
from tests.test_observability.test_genai_contract import receiver as receiver


def _load_entry():
    """Create a fresh instance of the public entry without reloading other tests' app."""
    original = find_spec("hecate.main")
    assert original is not None and original.origin is not None
    spec = spec_from_file_location("hecate._tracing_test_entry", original.origin)
    assert spec is not None and spec.loader is not None
    entry = module_from_spec(spec)
    spec.loader.exec_module(entry)
    return entry


@pytest.fixture
def entry(monkeypatch):
    """Run production composition with unrelated external services suspended."""
    from hecate_memory.memory import lifecycle, recall_indexer

    from hecate.core.composition import consolidation, reflection

    for name in (
        "seed_builtin_tools",
        "discover_plugins",
        "replay_agent_plugin_mcp",
        "start_meta_agents",
        "register_im_channels",
        "start_audit_batch_writer",
        "prewarm_sandbox_pool",
        "start_siem_export",
        "start_online_evaluation_worker",
        "start_durable_worker",
        "start_schedule_runtime",
        "stop_durable_worker",
        "stop_schedule_runtime",
    ):
        monkeypatch.setattr(wiring, name, AsyncMock())
    for name in (
        "register_secret_providers",
        "attach_state_stores",
        "attach_dlp_scanner",
        "start_budget_scheduler",
        "start_monitoring",
        "start_tool_decision_pipeline",
        "start_security_findings",
        "start_recall_indexer",
    ):
        monkeypatch.setattr(wiring, name, Mock())
    for module, name in (
        (consolidation, "consolidation"),
        (reflection, "reflection"),
        (lifecycle, "lifecycle_sweeper"),
    ):
        monkeypatch.setattr(module, f"start_{name}", Mock())
        monkeypatch.setattr(module, f"stop_{name}", AsyncMock())
    monkeypatch.setattr(recall_indexer, "stop_recall_indexer", AsyncMock())
    monkeypatch.setattr(settings, "MCP_SERVER_ENABLED", False)
    monkeypatch.setattr(settings, "A2A_SERVER_ENABLED", False)

    def load():
        with monkeypatch.context() as scoped:
            scoped.setattr(signal, "signal", Mock())
            return _load_entry()

    return load


def _spans(received):
    return [
        span
        for path, body, _ in received
        if path == "/v1/traces"
        for resource in ExportTraceServiceRequest.FromString(body).resource_spans
        for scope in resource.scope_spans
        for span in scope.spans
    ]


@asynccontextmanager
async def _serve(app):
    async with LifespanManager(app) as manager:
        transport = httpx.ASGITransport(app=manager.app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client


def _add_probe(module):
    @module.app.get("/trace-probe/{path}")
    async def invoke(path: str, fail: bool = False) -> dict[str, bool]:
        assert module.ACTIVE_REQUESTS > 0
        agent = genai.Operation("invoke_agent")
        with agent.activate():
            await asyncio.sleep(0)
            model = genai.start_inference("openai/gpt-4o")
            if model is not None:
                model.capture_inference(
                    SimpleNamespace(usage={"prompt_tokens": 13, "completion_tokens": 5}, text=MARKER)
                )
                model.span.set_attribute("gen_ai.input.messages", MARKER)
                model.complete_inference(None)
            tool = genai.Operation("execute_tool", tool="execute_code")
            if tool.span is not None:
                tool.span.set_attribute("gen_ai.tool.call.arguments", MARKER)
                tool.span.set_attribute("gen_ai.tool.call.result", MARKER)
            tool.finish()
            if agent.span is not None:
                agent.span.record_exception(RuntimeError(MARKER))
        agent.finish()
        if fail:
            raise RuntimeError(MARKER)
        return {"ok": True}


async def _request(client, *, fail=False):
    return await client.get(
        f"/trace-probe/{MARKER}?query={MARKER}&fail={str(fail).lower()}",
        headers={"Authorization": MARKER, "X-Agent-ID": MARKER, "X-Session-ID": MARKER, "X-User-ID": MARKER},
    )


def _assert_trace_chains(spans, *, requests: int, probes: int) -> None:
    servers = {span.span_id: span for span in spans if span.kind == Span.SPAN_KIND_SERVER}
    agents = {span.span_id: span for span in spans if span.name == "invoke_agent"}
    assert sum(span.kind == Span.SPAN_KIND_SERVER for span in spans) == len(servers) == requests
    assert sum(span.name == "invoke_agent" for span in spans) == len(agents) == probes
    assert len({server.trace_id for server in servers.values()}) == requests
    assert len({agent.parent_span_id for agent in agents.values()}) == probes
    for agent in agents.values():
        assert servers[agent.parent_span_id].trace_id == agent.trace_id
        assert not agent.events
    for name in ("chat gpt-4o", "execute_tool execute_code"):
        children = [span for span in spans if span.name == name]
        assert len(children) == probes
        assert {span.parent_span_id for span in children} == agents.keys()
        assert all(span.trace_id == agents[span.parent_span_id].trace_id for span in children)


async def test_production_asgi_start_exports_http_parent(receiver, entry, monkeypatch) -> None:
    endpoint, received = receiver
    monkeypatch.setattr(settings, "TRACING_ENABLED", True)
    monkeypatch.setattr(settings, "TRACE_DB_EXPORT_ENABLED", False)
    monkeypatch.setattr(settings, "OTEL_EXPORTER_OTLP_ENDPOINT", endpoint)
    monkeypatch.setenv("OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST", "authorization,x-agent-id")
    module = entry()
    _add_probe(module)
    app = module.app

    async with _serve(app) as client:
        provider = app.state.tracing_provider
        assert provider is not None and app.state.trace_db_processor is None
        assert otel_setup.configure_tracing(app) is provider
        assert (await _request(client)).json() == {"ok": True}
        assert await asyncio.to_thread(provider.force_flush)
        _assert_trace_chains(_spans(received), requests=1, probes=1)
        responses = await asyncio.gather(_request(client), _request(client), _request(client, fail=True))
        assert [response.status_code for response in responses] == [200, 200, 500]
        assert responses[2].json()["error"]["code"] == "INTERNAL_ERROR"
        assert (await client.get("/health/startup")).status_code == 200
        assert module.ACTIVE_REQUESTS == 0
        emit_evaluation_observation(evaluation_observation())
        for signal_provider in app.state.telemetry_providers:
            assert await asyncio.to_thread(signal_provider.force_flush)
    assert not module._APP_STARTUP_COMPLETE

    spans = _spans(received)
    _assert_trace_chains(spans, requests=5, probes=4)
    assert {(path, content_type) for path, _, content_type in received} == {
        ("/v1/traces", "application/x-protobuf"),
        ("/v1/metrics", "application/x-protobuf"),
        ("/v1/logs", "application/x-protobuf"),
    }
    http_attributes = [
        {attribute.key: attribute.value for attribute in span.attributes}
        for span in spans
        if span.kind == Span.SPAN_KIND_SERVER
    ]
    assert all(
        (attrs.get("http.request.method") or attrs["http.method"]).string_value == "GET" for attrs in http_attributes
    )
    assert sorted(
        (attrs.get("http.response.status_code") or attrs["http.status_code"]).int_value for attrs in http_attributes
    ) == [200, 200, 200, 200, 500]

    counts = {}
    logs = []
    for path, body, _ in received:
        assert MARKER.encode() not in body
        assert b"6eb150d0" not in body
        if path == "/v1/metrics":
            for resource in ExportMetricsServiceRequest.FromString(body).resource_metrics:
                for scope in resource.scope_metrics:
                    for metric in scope.metrics:
                        points = metric.histogram.data_points
                        measurement = (sum(point.count for point in points), sum(point.sum for point in points))
                        counts[metric.name] = max(counts.get(metric.name, (0, 0)), measurement)
        elif path == "/v1/logs":
            logs.extend(
                record
                for resource in ExportLogsServiceRequest.FromString(body).resource_logs
                for scope in resource.scope_logs
                for record in scope.log_records
            )
    assert counts["gen_ai.invoke_agent.duration"][0] == 4
    assert counts["gen_ai.client.inference.duration"][0] == 4
    assert counts["gen_ai.execute_tool.duration"][0] == 4
    assert counts["gen_ai.client.inference.operation.input_tokens"] == (4, 52)
    assert counts["gen_ai.client.inference.operation.output_tokens"] == (4, 20)
    (event,) = logs
    assert event.event_name == "gen_ai.evaluation.result"
    assert not event.body.ListFields()
    observation = {attr.key: attr.value for attr in event.attributes}
    assert set(observation) == {
        "gen_ai.evaluation.name",
        "gen_ai.evaluation.score.value",
        "gen_ai.evaluation.score.label",
    }
    assert observation["gen_ai.evaluation.name"].string_value == "deterministic_pass_rate"
    assert observation["gen_ai.evaluation.score.value"].double_value == 0.95
    assert observation["gen_ai.evaluation.score.label"].string_value == "pass"


async def test_console_and_trace_db_are_safe_after_restarts(entry, monkeypatch, db_session) -> None:
    monkeypatch.setattr(settings, "TRACING_ENABLED", True)
    monkeypatch.setattr(settings, "TRACE_DB_EXPORT_ENABLED", True)
    monkeypatch.setattr(settings, "OTEL_EXPORTER_OTLP_ENDPOINT", "")
    monkeypatch.setattr(database, "async_session_factory", trace_sessions)
    output = StringIO()
    for exporter_module, name in (
        (trace_export, "ConsoleSpanExporter"),
        (metric_export, "ConsoleMetricExporter"),
        (log_export, "ConsoleLogRecordExporter"),
    ):
        monkeypatch.setattr(exporter_module, name, partial(getattr(exporter_module, name), out=output))
    first, second = entry(), entry()
    _add_probe(first)
    _add_probe(second)

    initial_provider = None
    for module in (first, first, second):
        app = module.app
        async with _serve(app) as client:
            provider = app.state.tracing_provider
            assert provider is not None and provider is not initial_provider
            initial_provider = provider
            processor = app.state.trace_db_processor
            assert (await _request(client)).json() == {"ok": True}
            assert processor._consumer_task is not None
            emit_evaluation_observation(evaluation_observation())
        assert processor._consumer_task.done()
        assert app.state.tracing_provider is None
        assert app.state.trace_db_processor is None
        assert not app.state.telemetry_providers
        assert genai.tracer() is None

    console = output.getvalue()
    assert MARKER not in console
    assert console.count('"kind": "SpanKind.SERVER"') == 3
    assert console.count('"name": "invoke_agent"') == 3
    assert console.count('"event_name": "gen_ai.evaluation.result"') == 3
    rows = (await db_session.scalars(select(TraceModel))).all()
    agents = [row for row in rows if row.name == "invoke_agent"]
    assert len(agents) == 3
    by_id = {row.id: row for row in rows}
    for agent in agents:
        server = by_id[agent.parent_id]
        assert server.name == "GET" and server.trace_id == agent.trace_id
    assert all(MARKER not in str((row.name, row.metadata_)) for row in rows)


@pytest.mark.parametrize("failure", ["disabled", "missing-dependency"])
async def test_asgi_works_without_tracing(entry, monkeypatch, receiver, failure) -> None:
    endpoint, received = receiver
    monkeypatch.setattr(settings, "TRACING_ENABLED", failure != "disabled")
    monkeypatch.setattr(settings, "OTEL_EXPORTER_OTLP_ENDPOINT", endpoint)
    if failure == "missing-dependency":
        monkeypatch.setitem(sys.modules, "opentelemetry.instrumentation.fastapi", None)
    module = entry()
    _add_probe(module)
    async with _serve(module.app) as client:
        assert module.app.state.tracing_provider is None
        assert (await _request(client)).json() == {"ok": True}
    assert not received


@pytest.mark.parametrize("phase", ["startup", "shutdown"])
async def test_failed_asgi_lifespan_releases_tracing(entry, monkeypatch, receiver, phase) -> None:
    endpoint, received = receiver
    monkeypatch.setattr(settings, "TRACING_ENABLED", True)
    monkeypatch.setattr(settings, "TRACE_DB_EXPORT_ENABLED", False)
    monkeypatch.setattr(settings, "OTEL_EXPORTER_OTLP_ENDPOINT", endpoint)
    module = entry()
    _add_probe(module)
    hook = wiring.start_audit_batch_writer if phase == "startup" else wiring.stop_schedule_runtime
    hook.side_effect = RuntimeError("synthetic lifecycle failure")
    with pytest.raises(RuntimeError, match="synthetic lifecycle failure"):
        async with _serve(module.app) as client:
            assert (await _request(client)).json() == {"ok": True}
    assert module.app.state.tracing_provider is None
    assert not module.app.state.telemetry_providers
    assert genai.tracer() is None

    received.clear()
    hook.side_effect = None
    async with _serve(module.app) as client:
        assert (await _request(client)).json() == {"ok": True}
    _assert_trace_chains(_spans(received), requests=1, probes=1)


async def test_mcp_combined_lifespan_preserves_http_tracing(entry, monkeypatch, receiver) -> None:
    endpoint, received = receiver
    monkeypatch.setattr(settings, "MCP_SERVER_ENABLED", True)
    monkeypatch.setattr(settings, "TRACING_ENABLED", True)
    monkeypatch.setattr(settings, "TRACE_DB_EXPORT_ENABLED", False)
    monkeypatch.setattr(settings, "OTEL_EXPORTER_OTLP_ENDPOINT", endpoint)
    module = entry()
    _add_probe(module)
    async with _serve(module.app) as client:
        assert (await _request(client)).json() == {"ok": True}
        assert module._APP_STARTUP_COMPLETE
    assert not module._APP_STARTUP_COMPLETE
    _assert_trace_chains(_spans(received), requests=1, probes=1)
