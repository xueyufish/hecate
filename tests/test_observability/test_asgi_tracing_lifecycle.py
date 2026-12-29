"""Exercise tracing through the production ASGI entry and its startup messages."""

from __future__ import annotations

import asyncio
import json
import signal
import sys
from contextlib import AsyncExitStack, aclosing, asynccontextmanager
from dataclasses import replace
from functools import partial
from importlib.util import find_spec, module_from_spec, spec_from_file_location
from io import StringIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from asgi_lifespan import LifespanManager
from hecate_llm import service as llm
from opentelemetry import trace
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
from hecate.ops.span_adapter import create_otel_span, end_otel_span
from hecate.ops.telemetry import genai, lifecycle
from tests.conftest import test_session_factory as trace_sessions
from tests.test_observability.test_genai_contract import MARKER, evaluation_observation, otlp_receiver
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


def _add_probe(module, *, score=None, tokens=13):
    @module.app.get("/trace-probe/{path}")
    async def invoke(path: str, fail: bool = False) -> dict[str, bool]:
        assert module.ACTIVE_REQUESTS > 0
        agent = genai.Operation("invoke_agent")
        with agent.activate():
            await asyncio.sleep(0)
            model = genai.start_inference("openai/gpt-4o")
            if model is not None:
                model.capture_inference(
                    SimpleNamespace(usage={"prompt_tokens": tokens, "completion_tokens": 5}, text=MARKER)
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
        if score is not None:
            emit_evaluation_observation(replace(evaluation_observation(), event_id=uuid4(), score_value=score))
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


def _otlp_observations(received):
    metrics = {}
    scores = []
    for path, body, _ in received:
        assert MARKER.encode() not in body
        if path == "/v1/metrics":
            for resource in ExportMetricsServiceRequest.FromString(body).resource_metrics:
                for scope in resource.scope_metrics:
                    for metric in scope.metrics:
                        points = metric.histogram.data_points
                        summary = (sum(point.count for point in points), sum(point.sum for point in points))
                        metrics[metric.name] = max(summary, metrics.get(metric.name, (0, 0)))
        elif path == "/v1/logs":
            for resource in ExportLogsServiceRequest.FromString(body).resource_logs:
                for scope in resource.scope_logs:
                    for event in scope.log_records:
                        assert event.event_name == "gen_ai.evaluation.result"
                        assert not event.body.ListFields()
                        attrs = {attribute.key: attribute.value for attribute in event.attributes}
                        assert set(attrs) - {"gen_ai.evaluation.score.label"} == {
                            "gen_ai.evaluation.name",
                            "gen_ai.evaluation.score.value",
                        }
                        assert attrs["gen_ai.evaluation.name"].string_value == "deterministic_pass_rate"
                        scores.append(attrs["gen_ai.evaluation.score.value"].double_value)
    return metrics, scores


async def _flush(app):
    for provider in app.state.telemetry_providers:
        assert await asyncio.to_thread(provider.force_flush)


@pytest.mark.parametrize("departing", ["shutdown", "startup-failure"])
async def test_earlier_app_still_exports_after_later_app_leaves(receiver, entry, monkeypatch, departing):
    endpoint_x, received_x = receiver
    monkeypatch.setattr(settings, "TRACING_ENABLED", True)
    monkeypatch.setattr(settings, "TRACE_DB_EXPORT_ENABLED", False)
    x, y = entry(), entry()
    _add_probe(x, score=0.25)
    _add_probe(y, score=0.75, tokens=31)

    with otlp_receiver() as (endpoint_y, received_y):
        monkeypatch.setattr(settings, "OTEL_EXPORTER_OTLP_ENDPOINT", endpoint_x)
        async with _serve(x.app) as client_x:
            original_provider = x.app.state.tracing_provider
            assert original_provider is not None
            monkeypatch.setattr(settings, "OTEL_EXPORTER_OTLP_ENDPOINT", endpoint_y)
            if departing == "startup-failure":
                hook = wiring.start_audit_batch_writer
                hook.side_effect = RuntimeError("synthetic lifecycle failure")
                try:
                    with pytest.raises(RuntimeError, match="synthetic lifecycle failure"):
                        async with _serve(y.app):
                            pytest.fail("Y unexpectedly completed startup")
                finally:
                    hook.side_effect = None
            else:
                async with _serve(y.app) as client_y:
                    assert (await _request(client_y)).status_code == 200

            assert (await _request(client_x)).status_code == 200
            await _flush(x.app)
            spans = _spans(received_x)
            metrics, scores = _otlp_observations(received_x)
            observed = (
                sum(span.kind == Span.SPAN_KIND_SERVER for span in spans),
                sum(span.name == "invoke_agent" for span in spans),
                metrics.get("gen_ai.client.inference.operation.input_tokens", (0, 0)),
                scores,
            )
            assert observed == (1, 1, (1, 13), [0.25])
            _assert_trace_chains(spans, requests=1, probes=1)
            assert otel_setup.configure_tracing(x.app) is original_provider

        metrics_y, scores_y = _otlp_observations(received_y)
        if departing == "shutdown":
            _assert_trace_chains(_spans(received_y), requests=1, probes=1)
            assert metrics_y["gen_ai.client.inference.operation.input_tokens"] == (1, 31)
            assert scores_y == [0.75]
        else:
            assert not received_y


async def test_two_rounds_of_concurrent_production_requests(receiver, entry, monkeypatch):
    endpoint_x, received_x = receiver
    monkeypatch.setattr(settings, "TRACING_ENABLED", True)
    monkeypatch.setattr(settings, "TRACE_DB_EXPORT_ENABLED", False)
    x, y = entry(), entry()
    _add_probe(x, score=0.25)
    _add_probe(y, score=0.75, tokens=31)

    with otlp_receiver() as (endpoint_y, received_y):
        for _ in range(2):
            received_x.clear()
            received_y.clear()
            monkeypatch.setattr(settings, "OTEL_EXPORTER_OTLP_ENDPOINT", endpoint_x)
            async with _serve(x.app) as client_x:
                monkeypatch.setattr(settings, "OTEL_EXPORTER_OTLP_ENDPOINT", endpoint_y)
                async with _serve(y.app) as client_y:
                    responses = await asyncio.gather(
                        *(_request(client, fail=index == 11) for index in range(12) for client in (client_x, client_y))
                    )
                    assert [response.status_code for response in responses] == [200] * 22 + [500, 500]
                    assert (await client_x.get("/health/startup")).status_code == 200
                    assert (await client_y.get("/health/startup")).status_code == 200
                    assert x.ACTIVE_REQUESTS == y.ACTIVE_REQUESTS == 0
                    await asyncio.gather(_flush(x.app), _flush(y.app))
            for received, input_tokens, score in ((received_x, 13, 0.25), (received_y, 31, 0.75)):
                _assert_trace_chains(_spans(received), requests=13, probes=12)
                metrics, scores = _otlp_observations(received)
                assert metrics["gen_ai.client.inference.operation.input_tokens"] == (12, input_tokens * 12)
                assert metrics["gen_ai.client.inference.operation.output_tokens"] == (12, 60)
                for metric in (
                    "gen_ai.invoke_agent.duration",
                    "gen_ai.client.inference.duration",
                    "gen_ai.execute_tool.duration",
                ):
                    assert metrics[metric][0] == 12
                assert scores == [score] * 12
            assert {span.trace_id for span in _spans(received_x)}.isdisjoint(
                span.trace_id for span in _spans(received_y)
            )
            assert lifecycle.current() is None


@pytest.mark.parametrize("departure", ["oldest", "middle"])
async def test_teardown_keeps_survivor_work_and_drops_ended_task(receiver, monkeypatch, entry, departure):
    endpoint_x, received_x = receiver
    monkeypatch.setattr(settings, "TRACING_ENABLED", True)
    monkeypatch.setattr(settings, "TRACE_DB_EXPORT_ENABLED", False)
    known = evaluation_observation()
    new = replace(known, event_id=uuid4(), score_value=0.6)
    x, y, z = entry(), entry(), entry()
    survivor, departing = (y, x) if departure == "oldest" else (x, y)
    held = asyncio.Event()
    released = asyncio.Event()
    run_ended_task = asyncio.Event()
    ended_tasks = []
    model_attempts = []

    async def completion(**kwargs):
        model_attempts.append(kwargs)

        async def stream():
            choice = SimpleNamespace(delta=SimpleNamespace(content=MARKER, tool_calls=None), finish_reason="stop")
            yield SimpleNamespace(choices=[choice], model="gpt-4o", usage=None)
            usage = SimpleNamespace(prompt_tokens=7, completion_tokens=3, total_tokens=10)
            yield SimpleNamespace(choices=[], model="gpt-4o", usage=usage)

        return stream()

    monkeypatch.setattr(llm, "_get_litellm", lambda: SimpleNamespace(acompletion=completion))

    @survivor.app.get("/hold")
    async def hold():
        tool = create_otel_span("tool:execute_code")
        assert tool is not None
        emit_evaluation_observation(known)
        async with aclosing(llm.LLMService().chat_stream([], "gpt-4o")) as stream:
            assert (await anext(stream))["content"] == MARKER
            held.set()
            await released.wait()
            [terminal] = [chunk async for chunk in stream]
            assert terminal["usage"]["prompt_tokens"] == 7
        end_otel_span(tool.span_id)
        end_otel_span(tool.span_id)
        emit_evaluation_observation(known)
        emit_evaluation_observation(new)
        return {"ok": True}

    async def started(app):
        if app is departing.app:

            async def late():
                await run_ended_task.wait()
                assert genai.start_inference("openai/gpt-4o") is None
                emit_evaluation_observation(replace(known, event_id=uuid4(), score_value=0.9))

            ended_tasks.append(asyncio.create_task(late()))

    wiring.start_schedule_runtime.side_effect = started
    _add_probe(survivor, score=0.2, tokens=31)
    with otlp_receiver() as (endpoint_y, received_y), otlp_receiver() as (endpoint_z, received_z):
        async with AsyncExitStack() as all_apps, AsyncExitStack() as ending, AsyncExitStack() as last:
            startup = (x, y, z) if departure == "middle" else (x, y)
            for module in startup:
                endpoint = {x.app: endpoint_x, y.app: endpoint_y, z.app: endpoint_z}[module.app]
                monkeypatch.setattr(settings, "OTEL_EXPORTER_OTLP_ENDPOINT", endpoint)
                stack = all_apps
                if module is departing:
                    stack = ending
                elif module is z:
                    stack = last
                client = await stack.enter_async_context(_serve(module.app))
                if module is departing:
                    all_apps.push_async_callback(_cancel_request, ended_tasks[-1])
                if module is survivor:
                    survivor_client = client
                    if departure == "middle":
                        pending = asyncio.create_task(client.get("/hold"))
                        all_apps.push_async_callback(_cancel_request, pending)
                        await asyncio.wait_for(held.wait(), 3)
            if departure == "oldest":
                pending = asyncio.create_task(survivor_client.get("/hold"))
                all_apps.push_async_callback(_cancel_request, pending)
                await asyncio.wait_for(held.wait(), 3)
            assert genai.start_inference("openai/gpt-4o") is None
            emit_evaluation_observation(replace(known, event_id=uuid4(), score_value=0.8))
            old_scope = departing.app.state.telemetry_scope
            await ending.aclose()
            await otel_setup.shutdown_tracing(departing.app, expected_scope=old_scope)
            run_ended_task.set()
            await asyncio.gather(*ended_tasks)
            released.set()
            assert (await pending).status_code == 200
            if departure == "middle":
                # Close the last app to start after the middle one is already gone.
                await last.aclose()
                assert z.app.state.tracing_provider is None
            assert (await _request(survivor_client)).status_code == 200
            await _flush(survivor.app)
        survived, dropped = (received_y, received_x) if departure == "oldest" else (received_x, received_y)
        metrics, scores = _otlp_observations(survived)
        assert scores == [0.95, 0.6, 0.2]
        assert metrics["gen_ai.execute_tool.duration"][0] == 2
        assert metrics["gen_ai.client.inference.operation.input_tokens"] == (2, 38)
        assert len(model_attempts) == 1
        spans = _spans(survived)
        tools = [span for span in spans if span.name == "execute_tool execute_code"]
        assert len(tools) == 2
        assert all(not any(attr.key == "error.type" for attr in span.attributes) for span in tools)
        assert sum(span.kind == Span.SPAN_KIND_SERVER for span in spans) == 2
        assert not dropped and not received_z
    assert lifecycle.current() is None


async def _cancel_request(task):
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("mode", ["disabled", "missing-dependency", "partial-sdk"])
@pytest.mark.parametrize("first", ["enabled", "degraded"])
async def test_degraded_peer_cannot_borrow_active_telemetry(receiver, entry, monkeypatch, mode, first):
    endpoint_x, received_x = receiver
    monkeypatch.setattr(settings, "TRACING_ENABLED", True)
    monkeypatch.setattr(settings, "TRACE_DB_EXPORT_ENABLED", False)
    x = entry()
    _add_probe(x, score=0.25)
    with otlp_receiver() as (endpoint_y, received_y):

        def unavailable():
            raise RuntimeError("synthetic exporter setup failure")

        async with AsyncExitStack() as apps:
            for state in (first, "degraded" if first == "enabled" else "enabled"):
                if state == "enabled":
                    monkeypatch.setattr(settings, "OTEL_EXPORTER_OTLP_ENDPOINT", endpoint_x)
                    client_x = await apps.enter_async_context(_serve(x.app))
                else:
                    with monkeypatch.context() as scoped:
                        scoped.setattr(settings, "OTEL_EXPORTER_OTLP_ENDPOINT", endpoint_y)
                        if mode == "disabled":
                            scoped.setattr(settings, "TRACING_ENABLED", False)
                        if mode == "missing-dependency":
                            scoped.setitem(sys.modules, "opentelemetry.instrumentation.fastapi", None)
                        if mode == "partial-sdk":
                            scoped.setattr(otel_setup, "build_span_exporter", unavailable)
                        y = entry()
                        _add_probe(y, score=0.75, tokens=31)
                        client_y = await apps.enter_async_context(_serve(y.app))
                    assert y.app.state.tracing_provider is None
            assert (await _request(client_y)).status_code == 200
            assert (await _request(client_x)).status_code == 200
            emit_evaluation_observation(replace(evaluation_observation(), event_id=uuid4()))
            await _flush(x.app)
            assert not received_y
        if mode == "partial-sdk":
            monkeypatch.setattr(settings, "OTEL_EXPORTER_OTLP_ENDPOINT", endpoint_y)
            async with _serve(y.app) as client_y:
                assert (await _request(client_y)).status_code == 200
            _assert_trace_chains(_spans(received_y), requests=1, probes=1)
            assert _otlp_observations(received_y)[1] == [0.75]
        _assert_trace_chains(_spans(received_x), requests=1, probes=1)
        assert _otlp_observations(received_x)[1] == [0.25]


@pytest.mark.parametrize(
    ("status", "delay"),
    [(400, 0), (503, 0), (200, 0.5)],
    ids=["http-400", "retryable-503", "read-timeout"],
)
async def test_real_export_failures_do_not_escape_asgi(receiver, monkeypatch, entry, caplog, status, delay):
    endpoint_x, received_x = receiver
    monkeypatch.setattr(settings, "TRACING_ENABLED", True)
    monkeypatch.setattr(settings, "TRACE_DB_EXPORT_ENABLED", False)
    y = entry()
    _add_probe(y, score=0.75, tokens=31)
    async with asyncio.timeout(8):
        with otlp_receiver(status=status, delay=delay, response_body=MARKER.encode()) as (endpoint_y, received_y):
            monkeypatch.setattr(settings, "OTEL_EXPORTER_OTLP_ENDPOINT", endpoint_y)
            monkeypatch.setattr(otel_setup, "_TIMEOUT", 0.25 if delay else 1.5)
            async with _serve(y.app) as client_y:
                assert (await _request(client_y)).status_code == 200
                await _flush(y.app)
            assert y.app.state.tracing_provider is None
            assert {path for path, _, _ in received_y} == {"/v1/traces", "/v1/metrics", "/v1/logs"}
            metrics, scores = _otlp_observations(received_y)
            assert metrics["gen_ai.client.inference.operation.input_tokens"] == (1, 31)
            assert scores and set(scores) == {0.75}
        x = entry()
        _add_probe(x, score=0.25)
        monkeypatch.setattr(settings, "OTEL_EXPORTER_OTLP_ENDPOINT", endpoint_x)
        async with _serve(x.app) as client_x:
            assert (await _request(client_x)).status_code == 200
    _assert_trace_chains(_spans(received_x), requests=1, probes=1)
    assert _otlp_observations(received_x)[1] == [0.25]
    assert "OpenTelemetry exporter reported a diagnostic" in caplog.text
    assert MARKER not in caplog.text


async def test_committed_background_evaluation_uses_its_app(
    receiver, entry, monkeypatch, db_session, default_workspace
):
    from hecate.ops.evaluation.observation import deterministic_pass_rate_observation
    from hecate.ops.evaluation.result_envelope import EvaluationResultEnvelopeV1
    from tests.test_services.test_evaluation.test_result_envelope import _execute

    endpoint_x, received_x = receiver
    monkeypatch.setattr(settings, "TRACING_ENABLED", True)
    monkeypatch.setattr(settings, "TRACE_DB_EXPORT_ENABLED", False)
    x, y = entry(), entry()
    _add_probe(y, score=0.75, tokens=31)
    go = asyncio.Event()
    tasks = []

    async def run_evaluation():
        await go.wait()
        _, run = await _execute(db_session, default_workspace, monkeypatch)
        assert run.status == "completed"
        envelope = EvaluationResultEnvelopeV1.model_validate_json(json.dumps(run.result_envelope))
        emit_evaluation_observation(deterministic_pass_rate_observation(run.id, envelope.completed_at, 1.0))

    async def start_worker(app):
        if app is x.app:
            tasks.append(asyncio.create_task(run_evaluation()))

    wiring.start_online_evaluation_worker.side_effect = start_worker
    with otlp_receiver() as (endpoint_y, received_y):
        monkeypatch.setattr(settings, "OTEL_EXPORTER_OTLP_ENDPOINT", endpoint_x)
        async with _serve(x.app):
            (task,) = tasks
            try:
                monkeypatch.setattr(settings, "OTEL_EXPORTER_OTLP_ENDPOINT", endpoint_y)
                async with _serve(y.app) as client_y:
                    go.set()
                    assert (await _request(client_y)).status_code == 200
                    await asyncio.wait_for(task, 8)
                    await _flush(x.app)
                    await _flush(y.app)
                    assert _otlp_observations(received_x)[1] == [1.0]
                    assert _otlp_observations(received_y)[1] == [0.75]
            finally:
                await _cancel_request(task)


@pytest.mark.parametrize("sink", ["otlp", "console"])
async def test_classified_content_cannot_enter_observation_sinks(receiver, entry, monkeypatch, db_session, sink):
    endpoint, received = receiver
    monkeypatch.setattr(settings, "TRACING_ENABLED", True)
    monkeypatch.setattr(settings, "TRACE_DB_EXPORT_ENABLED", True)
    monkeypatch.setattr(settings, "OTEL_EXPORTER_OTLP_ENDPOINT", endpoint if sink == "otlp" else "")
    monkeypatch.setattr(database, "async_session_factory", trace_sessions)
    monkeypatch.setenv("OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST", "authorization,x-tenant")
    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "hecate.synthetic=classified-resource")
    fixture = {
        "sample": "classified-evaluation-sample",
        "answer": "classified-reference-answer",
        "tenant": "classified-tenant-identity",
        "subject": "classified-actor-identity",
        "authorization": "classified-synthetic-token",
        "exception": "classified-exception-details",
        "path": "classified-dynamic-path",
        "prompt": "classified-prompt-content",
        "response": "classified-response-content",
        "arguments": {"classified-payload-key": ["classified-tool-arguments"]},
        "result": ["classified-protected-result", "classified-withheld-result", "classified-unknown-outcome"],
        "ref": "offload://classified-result-reference",
        "connection": "postgresql://localhost/classified-connection",
    }
    output = StringIO()
    for exporter, name in (
        (trace_export, "ConsoleSpanExporter"),
        (metric_export, "ConsoleMetricExporter"),
        (log_export, "ConsoleLogRecordExporter"),
    ):
        monkeypatch.setattr(exporter, name, partial(getattr(exporter, name), out=output))
    module = entry()

    @module.app.get("/classified/{protected_path}")
    async def classified(protected_path: str):
        owner = module.app.state.tracing_provider
        tracer = owner.get_tracer("classified-scope")
        agent = genai.Operation("invoke_agent", span_tracer=tracer)
        with agent.activate():
            with tracer.start_as_current_span(
                "classified-span-name",
                links=[trace.Link(agent.span.get_span_context(), {"private_link": fixture["subject"]})],
            ) as detailed:
                for key, value in fixture.items():
                    detailed.set_attribute(key, value if isinstance(value, str) else json.dumps(value))
                detailed.add_event("classified-event-name", {"body": fixture["answer"]})
                detailed.record_exception(RuntimeError(fixture["exception"]))
                detailed.set_status(trace.Status(trace.StatusCode.ERROR, fixture["exception"]))
            for outcome in fixture["result"]:
                operation = create_otel_span("tool:execute_code")
                assert operation is not None
                end_otel_span(operation.span_id, {"result": outcome, "offload_reference": fixture["ref"]})
        agent.finish()
        emit_evaluation_observation(evaluation_observation())
        return {"ok": True}

    async with _serve(module.app) as client:
        result = await client.get(
            "/classified/" + fixture["path"],
            headers={"Authorization": fixture["authorization"], "X-Tenant": fixture["tenant"]},
        )
        assert result.status_code == 200
    if sink == "otlp":
        assert received
        for path, body, _ in received:
            parser = {
                "/v1/traces": ExportTraceServiceRequest,
                "/v1/metrics": ExportMetricsServiceRequest,
                "/v1/logs": ExportLogsServiceRequest,
            }[path]
            assert "classified-" not in str(parser.FromString(body))
            assert b"classified-" not in body
        spans = _spans(received)
        assert sum(span.name == "execute_tool execute_code" for span in spans) == 3
        assert any(span.name == "GET" and span.kind == Span.SPAN_KIND_SERVER for span in spans)
        assert all(not span.events and not span.links and not span.status.message for span in spans)
        metrics, scores = _otlp_observations(received)
        assert metrics["gen_ai.execute_tool.duration"][0] == 3 and scores == [0.95]
    else:
        rendered = output.getvalue()
        assert "classified-" not in rendered
        for allowed in (
            "SpanKind.SERVER",
            "execute_tool execute_code",
            "gen_ai.execute_tool.duration",
            "gen_ai.evaluation.result",
        ):
            assert allowed in rendered
    rows = (await db_session.scalars(select(TraceModel))).all()
    assert all("classified-" not in str((row.name, row.metadata_)) for row in rows)
    assert sum(row.name == "execute_tool execute_code" for row in rows) == 3
    assert all("otel.span_id" in row.metadata_ for row in rows)


async def test_stale_scope_cleanup_and_cancel_cannot_change_restarted_app(receiver, entry, monkeypatch):
    endpoint, received = receiver
    monkeypatch.setattr(settings, "TRACING_ENABLED", True)
    monkeypatch.setattr(settings, "TRACE_DB_EXPORT_ENABLED", False)
    monkeypatch.setattr(settings, "OTEL_EXPORTER_OTLP_ENDPOINT", endpoint)
    module = entry()
    _add_probe(module, score=0.25)
    async with _serve(module.app):
        stale = module.app.state.telemetry_scope
        original = module.app.state.tracing_provider

    async with _serve(module.app) as client:
        provider = module.app.state.tracing_provider
        assert provider is not original
        await otel_setup.shutdown_tracing(module.app, expected_scope=stale)
        assert module.app.state.tracing_provider is provider
        entered = asyncio.Event()
        restored = asyncio.Event()

        async def cancel_in_scope():
            try:
                with lifecycle.bind(stale):
                    assert genai.tracer() is None
                    entered.set()
                    await asyncio.Event().wait()
            finally:
                assert genai.tracer() is provider.get_tracer(genai.SCOPE, genai.VERSION)
                restored.set()

        task = asyncio.create_task(cancel_in_scope())
        try:
            await asyncio.wait_for(entered.wait(), 3)
        finally:
            await _cancel_request(task)
        assert restored.is_set() and task.cancelled()
        assert (await _request(client)).status_code == 200
    _assert_trace_chains(_spans(received), requests=1, probes=1)
    assert _otlp_observations(received)[1] == [0.25]
