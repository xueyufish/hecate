"""GenAI contracts exercised through the SDK and a loopback OTLP receiver."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import aclosing, contextmanager
from dataclasses import asdict, replace
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from threading import Thread
from time import sleep
from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI
from hecate_llm import service
from opentelemetry import trace
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.sdk.trace.sampling import ALWAYS_OFF

from hecate.core.config import settings
from hecate.ops import otel_setup
from hecate.ops.evaluation.observation import EvaluationObservationV1, emit_evaluation_observation
from hecate.ops.span_adapter import create_otel_span, end_otel_span
from hecate.ops.telemetry import genai, lifecycle
from hecate.ops.telemetry.evaluation import EvaluationEventEmitter
from hecate.ops.telemetry.redaction import SafeSpanProcessor

MARKER = "synthetic-private-content-H41"


def evaluation_observation() -> EvaluationObservationV1:
    """Build the fixed cross-team contract example."""
    return EvaluationObservationV1(
        schema_version=1,
        event_id=UUID("6eb150d0-d3fd-4da1-a4e0-41b356543c9f"),
        occurred_at=datetime(2026, 1, 1, tzinfo=UTC),
        evaluation_name="deterministic_pass_rate",
        score_value=0.95,
        score_label="pass",
        evaluation_source="builtin",
    )


@pytest.fixture
def sdk() -> Iterator[tuple[InMemorySpanExporter, InMemoryMetricReader, InMemoryLogRecordExporter, LoggerProvider]]:
    """Use the real SDK and its in-memory exports without replacing global SDK providers."""
    spans = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SafeSpanProcessor(SimpleSpanProcessor(spans)))
    reader = InMemoryMetricReader()
    meters = MeterProvider(metric_readers=[reader])
    logs = InMemoryLogRecordExporter()
    events = LoggerProvider()
    events.add_log_record_processor(SimpleLogRecordProcessor(logs))
    signals = genai.make_signals(provider.get_tracer(genai.SCOPE), meters.get_meter(genai.SCOPE))
    scope = lifecycle.TelemetryScope(lifecycle.TelemetryResources(provider, (), signals, lambda _: None, None))
    service.install_inference_observer(genai.start_inference)
    try:
        with lifecycle.bind(scope):
            yield spans, reader, logs, events
    finally:
        service.install_inference_observer(None)
        provider.shutdown()
        meters.shutdown()
        events.shutdown()


def _metrics(reader):
    snapshot = reader.get_metrics_data()
    assert snapshot is not None
    return {
        metric.name: metric
        for resource in snapshot.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
    }


async def test_parallel_trace_parents_and_runtime_completion(sdk) -> None:
    spans, reader, _, _ = sdk

    async def run(tool):
        root = genai.Operation("invoke_agent")
        assert root.span is not None
        with root.activate():
            parent = create_otel_span("invoke_agent")
            assert parent is not None
            child = create_otel_span("execute_tool", parent_id=parent.span_id, attributes={genai.TOOL_NAME: tool})
            assert child is not None
            await asyncio.sleep(0)
            end_otel_span(child.span_id, output_data={"secret": MARKER})
            end_otel_span(child.span_id, output_data={"error": MARKER})
            end_otel_span(parent.span_id)
        root.finish()
        return root.span.get_span_context().trace_id

    trace_ids = await asyncio.gather(run("execute_code"), run(MARKER))
    assert len(set(trace_ids)) == 2
    results = spans.get_finished_spans()
    tool_spans = [span for span in results if span.attributes.get(genai.OPERATION) == "execute_tool"]
    assert len(tool_spans) == 2
    assert {span.name for span in tool_spans} == {"execute_tool", "execute_tool execute_code"}
    for child in tool_spans:
        parent = next(span for span in results if span.context.span_id == child.parent.span_id)
        assert parent.context.trace_id == child.context.trace_id
        assert parent.attributes[genai.OPERATION] == "invoke_agent"
    metric = _metrics(reader)["gen_ai.execute_tool.duration"]
    assert metric.unit == "s"
    assert sum(point.count for point in metric.data.data_points) == 2
    assert MARKER not in str(results)


async def test_streaming_terminal_usage_and_cancellation(sdk, monkeypatch) -> None:
    spans, reader, _, _ = sdk
    calls = []

    async def completion(**kwargs):
        calls.append(kwargs)

        async def chunks():
            choice = SimpleNamespace(delta=SimpleNamespace(content=MARKER, tool_calls=None), finish_reason="stop")
            yield SimpleNamespace(choices=[choice], model="gpt-4o", usage=None)
            usage = SimpleNamespace(
                prompt_tokens=10,
                completion_tokens=3,
                total_tokens=13,
                prompt_tokens_details=SimpleNamespace(cached_tokens=4),
            )
            yield SimpleNamespace(choices=[], model="gpt-4o", usage=usage)

        return chunks()

    monkeypatch.setattr(service, "_get_litellm", lambda: SimpleNamespace(acompletion=completion))
    model = service.LLMService()
    messages = [{"role": "user", "content": MARKER}]
    chunks = [item async for item in model.chat_stream(messages, "gpt-4o")]
    assert chunks[-1]["usage"]["cache_read_tokens"] == 4
    async with aclosing(model.chat_stream(messages, "gpt-4o")) as stream:
        assert (await anext(stream))["content"] == MARKER
    assert len(calls) == 2

    success, cancelled = spans.get_finished_spans()
    assert success.kind == trace.SpanKind.CLIENT
    assert success.attributes[genai.CACHE_READ] == 4
    assert success.attributes[genai.INPUT_TOKENS] == 10
    assert success.attributes[genai.OUTPUT_TOKENS] == 3
    assert success.attributes[genai.FINISH_REASONS] == ("stop",)
    assert cancelled.attributes[genai.ERROR_TYPE] == "cancelled"
    assert genai.INPUT_TOKENS not in cancelled.attributes
    metrics = _metrics(reader)
    assert "gen_ai.client.token.usage" not in metrics
    for direction, amount in (("input", 10), ("output", 3)):
        metric = metrics[f"gen_ai.client.inference.operation.{direction}_tokens"]
        assert metric.unit == "{token}"
        assert sorted(point.sum for point in metric.data.data_points) == [0, amount]


async def test_retry_preserves_actual_provider_attempts(sdk, monkeypatch) -> None:
    spans, reader, _, _ = sdk
    calls = 0

    async def completion(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise TimeoutError(MARKER)
        choice = SimpleNamespace(message=SimpleNamespace(content=MARKER, tool_calls=[]), finish_reason="stop")
        usage = SimpleNamespace(prompt_tokens=-1, completion_tokens=True, total_tokens=0)
        return SimpleNamespace(choices=[choice], usage=usage, model="gpt-4o")

    async def admit():
        pass

    monkeypatch.setattr(service, "_get_litellm", lambda: SimpleNamespace(acompletion=completion))
    output = await service.LLMService().chat([], "gpt-4o", num_retries=1, before_dispatch=admit)
    assert output.content == MARKER
    assert calls == 2
    first, last = spans.get_finished_spans()
    assert first.attributes[genai.ERROR_TYPE] == "timeout"
    assert not first.events
    assert genai.INPUT_TOKENS not in last.attributes and genai.OUTPUT_TOKENS not in last.attributes
    assert sum(point.count for point in _metrics(reader)["gen_ai.client.inference.duration"].data.data_points) == 2


def test_evaluation_contract_and_emission_gating(sdk) -> None:
    _, _, logs, events = sdk
    emit = EvaluationEventEmitter(events)
    fixture = evaluation_observation()
    for fields in (
        {"schema_version": True},
        {"schema_version": 2},
        {"event_id": UUID(int=0)},
        {"score_value": float("nan")},
        {"score_value": float("inf")},
        {"score_value": -0.01},
        {"score_value": True},
        {"score_label": MARKER},
        {"evaluation_name": MARKER},
        {"evaluation_source": MARKER},
        {"occurred_at": fixture.occurred_at.replace(tzinfo=None)},
    ):
        emit(SimpleNamespace(**(asdict(fixture) | fields)))
    emit(fixture)
    emit(fixture)
    emit(replace(fixture, event_id=UUID(int=1), score_label=None))
    first, second = [item.log_record for item in logs.get_finished_logs()]
    assert first.event_name == "gen_ai.evaluation.result"
    assert first.timestamp == 1767225600000000000
    assert first.body is None
    assert dict(first.attributes) == {
        "gen_ai.evaluation.name": "deterministic_pass_rate",
        "gen_ai.evaluation.score.value": 0.95,
        "gen_ai.evaluation.score.label": "pass",
    }
    assert dict(second.attributes) == {
        "gen_ai.evaluation.name": "deterministic_pass_rate",
        "gen_ai.evaluation.score.value": 0.95,
    }


def test_refused_sampling_can_keep_metrics(sdk) -> None:
    _, reader, _, _ = sdk
    provider = TracerProvider(sampler=ALWAYS_OFF)
    try:
        operation = genai.Operation("execute_tool", span_tracer=provider.get_tracer("test"))
        assert not operation.span.is_recording()
        operation.finish()
        assert _metrics(reader)["gen_ai.execute_tool.duration"].data.data_points[0].count == 1
    finally:
        provider.shutdown()


@contextmanager
def otlp_receiver(
    *, status: int = 200, delay: float = 0, response_body: bytes = b""
) -> Iterator[tuple[str, list[tuple[str, bytes, str]]]]:
    """Collect the actual OTLP protobuf requests over loopback."""
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            received.append((self.path, body, self.headers["Content-Type"]))
            if delay:
                sleep(delay)
            try:
                self.send_response(status)
                self.send_header("Content-Length", str(len(response_body)))
                self.end_headers()
                if response_body:
                    self.wfile.write(response_body)
            except (ConnectionResetError, BrokenPipeError):
                # The deliberately delayed fault can outlive the exporter's timeout.
                pass

        def log_message(self, fmt, *args) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, name="otel-test-receiver")
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1/traces", received
        finally:
            server.shutdown()
            thread.join(timeout=2)


@pytest.fixture
def receiver() -> Iterator[tuple[str, list[tuple[str, bytes, str]]]]:
    with otlp_receiver() as collected:
        yield collected


async def test_actual_otlp_signals_and_fastapi_redaction(receiver, monkeypatch) -> None:
    endpoint, received = receiver
    monkeypatch.setattr(settings, "TRACING_ENABLED", True)
    monkeypatch.setattr(settings, "TRACE_DB_EXPORT_ENABLED", False)
    monkeypatch.setattr(settings, "OTEL_EXPORTER_OTLP_ENDPOINT", endpoint)
    monkeypatch.setenv("OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST", "authorization,cookie")
    app = FastAPI()

    @app.get("/files/{file_name}")
    async def route(file_name: str) -> dict[str, bool]:
        operation = genai.Operation("invoke_agent")
        with operation.activate():
            if operation.span is not None:
                operation.span.record_exception(RuntimeError(MARKER))
                operation.span.set_attribute(f"custom.{MARKER}", MARKER)
        operation.finish()
        return {"success": True}

    assert otel_setup.configure_tracing(app) is not None
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(f"/files/{MARKER}?query={MARKER}", headers={"Authorization": MARKER})
        assert response.json() == {"success": True}
        emit_evaluation_observation(evaluation_observation())
        for provider in app.state.telemetry_providers:
            assert await asyncio.to_thread(provider.force_flush)
    finally:
        await otel_setup.shutdown_tracing(app)

    requests = {path: body for path, body, _ in received}
    assert set(requests) == {"/v1/traces", "/v1/metrics", "/v1/logs"}
    for _, content, content_type in received:
        assert content_type == "application/x-protobuf"
        assert MARKER.encode() not in content
        assert b"6eb150d0" not in content
    trace_request = ExportTraceServiceRequest.FromString(requests["/v1/traces"])
    spans = [span for scope in trace_request.resource_spans[0].scope_spans for span in scope.spans]
    agent = next(span for span in spans if span.name == "invoke_agent")
    server = next(span for span in spans if span.kind == 2)
    assert agent.parent_span_id == server.span_id
    assert not agent.events
    metrics = ExportMetricsServiceRequest.FromString(requests["/v1/metrics"])
    assert metrics.resource_metrics[0].scope_metrics[0].metrics[0].name == "gen_ai.invoke_agent.duration"
    logs = ExportLogsServiceRequest.FromString(requests["/v1/logs"])
    assert logs.resource_logs[0].scope_logs[0].log_records[0].event_name == "gen_ai.evaluation.result"


async def test_local_deepagents_run_parents_its_model_call(sdk, monkeypatch) -> None:
    """A submitted platform run propagates its Agent span to the model dispatch."""
    from hecate.core.composition.deepagents import create_deepagents_backend
    from hecate.execution.backend import RunState
    from tests.test_execution.test_deepagents_backend import _make_request, _wait_for_terminal

    spans, reader, _, _ = sdk

    async def completion(**kwargs):
        choice = SimpleNamespace(message=SimpleNamespace(content="done", tool_calls=[]), finish_reason="stop")
        return SimpleNamespace(choices=[choice], usage=None, model="gpt-4o")

    monkeypatch.setattr(service, "_get_litellm", lambda: SimpleNamespace(acompletion=completion))

    async def managed_stream(messages, config):
        response = await service.LLMService().chat(messages, "gpt-4o")
        yield {"content": response.content, "tool_calls": None, "finish_reason": "stop"}

    backend = create_deepagents_backend()
    receipt = backend.submit(_make_request(managed_stream=managed_stream))
    assert await _wait_for_terminal(backend, receipt.run_ref) == RunState.SUCCEEDED
    model, agent = spans.get_finished_spans()
    assert agent.name == "invoke_agent" and agent.kind == trace.SpanKind.INTERNAL
    assert model.kind == trace.SpanKind.CLIENT and model.parent.span_id == agent.context.span_id
    assert _metrics(reader)["gen_ai.invoke_agent.duration"].data.data_points[0].count == 1


def test_client_agent_operation_keeps_client_kind_and_metric(sdk) -> None:
    spans, reader, _, _ = sdk
    genai.Operation("invoke_agent", client=True).finish()
    assert spans.get_finished_spans()[0].kind == trace.SpanKind.CLIENT
    metrics = _metrics(reader)
    assert "gen_ai.client.invoke_agent.duration" in metrics
    assert "gen_ai.invoke_agent.duration" not in metrics


def test_console_export_and_enqueue_failure_are_content_free() -> None:
    from opentelemetry.sdk.trace.export import ConsoleSpanExporter, SpanProcessor

    class StubUnavailableProcessor(SpanProcessor):
        def on_end(self, span):
            raise RuntimeError(MARKER)

    provider = TracerProvider()
    provider.add_span_processor(SafeSpanProcessor(StubUnavailableProcessor()))
    output = StringIO()
    provider.add_span_processor(SafeSpanProcessor(SimpleSpanProcessor(ConsoleSpanExporter(out=output))))
    try:
        with provider.get_tracer("test").start_as_current_span(MARKER, attributes={"prompt": MARKER}) as span:
            span.record_exception(RuntimeError(MARKER))
        data = output.getvalue()
        assert MARKER not in data
        assert '"name": "span"' in data
    finally:
        provider.shutdown()


@pytest.mark.parametrize(
    ("name", "client", "metric_name"),
    [
        ("invoke_agent", False, "gen_ai.invoke_agent.duration"),
        ("invoke_agent", True, "gen_ai.client.invoke_agent.duration"),
        ("chat", True, "gen_ai.client.inference.duration"),
        ("execute_tool", False, "gen_ai.execute_tool.duration"),
    ],
)
@pytest.mark.parametrize(
    ("error", "classification"),
    [(None, None), (ValueError, "_OTHER"), (TimeoutError, "timeout"), (asyncio.CancelledError, "cancelled")],
    ids=["success", "exception", "timeout", "cancelled"],
)
def test_genai_terminal_signals_are_seconds_and_complete_once(
    sdk, monkeypatch, name, client, metric_name, error, classification
):
    spans, reader, _, _ = sdk
    clock = iter((10.0, 10.125))
    monkeypatch.setattr(genai, "monotonic", lambda: next(clock))
    operation = genai.Operation(name, client=client, model="gpt-4o", tool="execute_code")
    if error is None:
        with operation.activate():
            pass
        operation.finish()
    else:
        with pytest.raises(error), operation.activate():
            raise error(MARKER)
    operation.finish(error="connection_error")
    (recorded,) = spans.get_finished_spans()
    assert recorded.kind == (trace.SpanKind.CLIENT if client else trace.SpanKind.INTERNAL)
    assert recorded.attributes.get(genai.ERROR_TYPE) == classification
    assert recorded.status.status_code == (trace.StatusCode.ERROR if error else trace.StatusCode.UNSET)
    assert recorded.status.description is None and not recorded.events
    duration = _metrics(reader)[metric_name]
    assert duration.unit == "s"
    (point,) = duration.data.data_points
    assert point.count == 1 and point.sum == 0.125
    assert point.attributes.get(genai.ERROR_TYPE) == classification
