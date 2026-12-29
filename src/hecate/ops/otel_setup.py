"""Assemble independent, bounded OpenTelemetry trace, metric and event pipelines."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit, urlunsplit

from hecate.core.config import settings
from hecate.ops.telemetry import genai, lifecycle
from hecate.ops.telemetry.lifecycle import TelemetryResources, TelemetryScope

if TYPE_CHECKING:
    from fastapi import FastAPI
    from opentelemetry.sdk.trace import TracerProvider

    from hecate.ops.evaluation.observation import EvaluationObservationV1
    from hecate.ops.span_processor import HecateTraceSpanProcessor

logger = logging.getLogger(__name__)
_TIMEOUT = 2
_routing_provider: Any = None


def parse_otlp_headers(raw: str) -> dict[str, str]:
    """Parse a comma-separated OTel headers setting."""
    headers: dict[str, str] = {}
    for part in raw.split(","):
        key, sep, value = part.partition("=")
        if sep and key.strip():
            headers[key.strip()] = value.strip()
    return headers


def _otlp_url(signal: str) -> str:
    endpoint = urlsplit(settings.OTEL_EXPORTER_OTLP_ENDPOINT)
    if endpoint.scheme not in ("http", "https") or not endpoint.hostname or endpoint.username or endpoint.password:
        raise ValueError("Invalid OTLP endpoint")
    if signal == "traces":
        return settings.OTEL_EXPORTER_OTLP_ENDPOINT
    prefix = endpoint.path.removesuffix("/v1/traces").rstrip("/")
    return urlunsplit((endpoint.scheme, endpoint.netloc, f"{prefix}/v1/{signal}", endpoint.query, ""))


def build_span_exporter() -> Any:
    """Build the configured trace exporter with a bounded network timeout."""
    if not settings.OTEL_EXPORTER_OTLP_ENDPOINT:
        from opentelemetry.sdk.trace.export import ConsoleSpanExporter

        return ConsoleSpanExporter()
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

    return OTLPSpanExporter(
        endpoint=_otlp_url("traces"), headers=parse_otlp_headers(settings.OTEL_EXPORTER_OTLP_HEADERS), timeout=_TIMEOUT
    )


def _make_routing_provider(resolve: Callable[[], TracerProvider | None]) -> Any:
    from opentelemetry import trace

    class RoutingProvider(trace.TracerProvider):
        def get_tracer(
            self,
            instrumenting_module_name: str,
            instrumenting_library_version: str | None = None,
            schema_url: str | None = None,
            attributes: Any = None,
        ) -> trace.Tracer:
            # FastAPI and OTel's global proxy both cache tracers. Resolve the
            # SDK provider when a span starts so these tracers survive restart.
            class RoutingTracer(trace.Tracer):
                def _target(self) -> trace.Tracer:
                    if (target := resolve()) is not None:
                        return target.get_tracer(
                            instrumenting_module_name, instrumenting_library_version, schema_url, attributes
                        )
                    return trace.NoOpTracer()

                def start_span(self, *args: Any, **kwargs: Any) -> trace.Span:
                    return self._target().start_span(*args, **kwargs)

                def start_as_current_span(self, *args: Any, **kwargs: Any) -> Any:
                    return self._target().start_as_current_span(*args, **kwargs)

            return RoutingTracer()

    return RoutingProvider()


def _active_provider() -> TracerProvider | None:
    scope = lifecycle.current()
    resources = scope.resources if scope is not None else None
    return resources.provider if resources is not None else None


def _route_evaluation(event: EvaluationObservationV1) -> None:
    scope = lifecycle.current()
    resources = scope.resources if scope is not None else None
    if resources is not None:
        resources.observe_evaluation(event)


def _install_routing_tracer() -> None:
    from opentelemetry import trace

    global _routing_provider
    if _routing_provider is None and isinstance(trace.get_tracer_provider(), trace.ProxyTracerProvider):
        _routing_provider = _make_routing_provider(_active_provider)
        trace.set_tracer_provider(_routing_provider)


def register_http_tracing(app: FastAPI) -> bool:
    """Register dormant HTTP instrumentation before the app builds its ASGI stack."""
    if not settings.TRACING_ENABLED:
        return False
    if getattr(app.state, "http_tracing_registered", False):
        return True
    try:
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
        from opentelemetry.metrics import NoOpMeterProvider

        FastAPIInstrumentor.instrument_app(
            app,
            tracer_provider=_make_routing_provider(lambda: getattr(app.state, "tracing_provider", None)),
            meter_provider=NoOpMeterProvider(),
        )
    except Exception:
        logger.warning("FastAPI telemetry instrumentation unavailable")
        return False

    app.state.http_tracing_registered = True
    return True


def _shutdown_provider(provider: Any) -> None:
    try:
        provider.shutdown()
    except Exception:
        logger.debug("OpenTelemetry resource shutdown failed")


@contextmanager
def tracing_context(app: FastAPI) -> Iterator[None]:
    """Resolve request telemetry against the app's current generation."""
    with lifecycle.bind(getattr(app.state, "telemetry_scope", None)):
        yield


@contextmanager
def tracing_lifespan(app: FastAPI) -> Iterator[TelemetryScope]:
    """Bind ownership before any startup services can create tasks."""
    with lifecycle.lifecycle_lock:
        scope = getattr(app.state, "telemetry_scope", None)
        if scope is None:
            scope = TelemetryScope()
            app.state.telemetry_scope = scope
            app.state.tracing_provider = None
            app.state.telemetry_providers = ()
            app.state.trace_db_processor = None
            lifecycle.register(scope)
    with lifecycle.bind(scope):
        yield scope


def configure_tracing(app: FastAPI) -> TracerProvider | None:
    """Enable telemetry once per app, degrading safely on configuration failures."""
    if not settings.TRACING_ENABLED:
        return None
    with lifecycle.lifecycle_lock:
        scope: TelemetryScope | None = getattr(app.state, "telemetry_scope", None)
        if scope is not None and scope.resources is not None:
            return scope.resources.provider
        if not register_http_tracing(app):
            return None
        resources = _build_resources()
        if resources is None:
            return None
        if scope is None:
            scope = TelemetryScope()
            app.state.telemetry_scope = scope
            lifecycle.register(scope)
        scope.resources = resources
        app.state.tracing_provider = resources.provider
        app.state.telemetry_providers = resources.providers
        app.state.trace_db_processor = resources.db_processor
        return resources.provider


def _set_observers(enabled: bool) -> None:
    from hecate_llm.service import install_inference_observer

    from hecate.ops.evaluation.observation import install_evaluation_observer

    install_inference_observer(genai.start_inference if enabled else None)
    install_evaluation_observer(_route_evaluation if enabled else None)


def _build_resources() -> TelemetryResources | None:
    providers: list[Any] = []
    pending: Any = None
    processor: HecateTraceSpanProcessor | None = None
    try:
        from opentelemetry.sdk._logs import LoggerProvider
        from opentelemetry.sdk._logs.export import BatchLogRecordProcessor, ConsoleLogRecordExporter
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import ConsoleMetricExporter, PeriodicExportingMetricReader
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        from hecate.ops.telemetry.evaluation import EvaluationEventEmitter
        from hecate.ops.telemetry.redaction import RESOURCE, SafeExporterDiagnostics, SafeSpanProcessor

        diagnostics = SafeExporterDiagnostics()
        for module in (
            "opentelemetry.exporter.otlp.proto.http.trace_exporter",
            "opentelemetry.exporter.otlp.proto.http.metric_exporter",
            "opentelemetry.exporter.otlp.proto.http._log_exporter",
            "opentelemetry.sdk._shared_internal",
            "opentelemetry.sdk.metrics._internal.export",
        ):
            exporter_log = logging.getLogger(module)
            if not any(isinstance(item, SafeExporterDiagnostics) for item in exporter_log.filters):
                exporter_log.addFilter(diagnostics)

        provider = TracerProvider(resource=RESOURCE, shutdown_on_exit=False)
        providers.append(provider)
        pending = build_span_exporter()
        pending = BatchSpanProcessor(pending, max_queue_size=2048, max_export_batch_size=256)
        provider.add_span_processor(SafeSpanProcessor(pending))
        pending = None

        endpoint = settings.OTEL_EXPORTER_OTLP_ENDPOINT
        if endpoint:
            from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
            from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter

            headers = parse_otlp_headers(settings.OTEL_EXPORTER_OTLP_HEADERS)
            pending = OTLPMetricExporter(endpoint=_otlp_url("metrics"), headers=headers, timeout=_TIMEOUT)
        else:
            pending = ConsoleMetricExporter()

        pending = PeriodicExportingMetricReader(pending, export_interval_millis=60_000)
        meter_provider = MeterProvider(resource=RESOURCE, metric_readers=[pending], shutdown_on_exit=False)
        providers.append(meter_provider)
        pending = None

        event_provider = LoggerProvider(resource=RESOURCE, shutdown_on_exit=False)
        providers.append(event_provider)
        if endpoint:
            pending = OTLPLogExporter(endpoint=_otlp_url("logs"), headers=headers, timeout=_TIMEOUT)
        else:
            pending = ConsoleLogRecordExporter()
        pending = BatchLogRecordProcessor(pending, max_queue_size=1024, max_export_batch_size=128)
        event_provider.add_log_record_processor(pending)
        pending = None

        signals = genai.make_signals(
            provider.get_tracer(genai.SCOPE, genai.VERSION), meter_provider.get_meter(genai.SCOPE)
        )
        evaluation_emitter = EvaluationEventEmitter(event_provider)
        if settings.TRACE_DB_EXPORT_ENABLED:
            from hecate.ops.monitoring import get_metrics_store
            from hecate.ops.span_processor import HecateTraceSpanProcessor

            processor = HecateTraceSpanProcessor(metrics_store=get_metrics_store())
            provider.add_span_processor(processor)

        _install_routing_tracer()
        if not lifecycle.has_observers():
            _set_observers(True)
        return TelemetryResources(provider, tuple(providers), signals, evaluation_emitter, processor)
    except Exception:
        if pending is not None:
            _shutdown_provider(pending)
        for initialized in reversed(providers):
            _shutdown_provider(initialized)
        logger.warning("OpenTelemetry setup unavailable")
        return None


async def shutdown_tracing(app: FastAPI, *, expected_scope: TelemetryScope | None = None) -> None:
    """Detach the app generation before draining its independent resources."""
    with lifecycle.lifecycle_lock:
        scope: TelemetryScope | None = getattr(app.state, "telemetry_scope", None)
        if scope is None or (expected_scope is not None and scope is not expected_scope):
            return
        resources = scope.resources
        lifecycle.unregister(scope)
        scope.resources = None
        app.state.telemetry_scope = None
        app.state.telemetry_providers = ()
        app.state.tracing_provider = None
        app.state.trace_db_processor = None
        if resources is None:
            return
        if not lifecycle.has_observers():
            _set_observers(False)

    from hecate.ops.span_adapter import reset_span_registry

    reset_span_registry(scope)
    processor = resources.db_processor
    providers = resources.providers
    # Keep the middleware registered and dormant for the next lifespan.
    # Drain the DB bridge while its event loop is still running, then stop
    # the independent SDK exporters using their bounded shutdown calls.
    try:
        if processor is not None:
            try:
                await processor.aclose()
            finally:
                # The drain can time out before its stop marker enters a
                # full queue, leaving the consumer waiting for more work.
                task = processor._consumer_task
                if task is not None and not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
    except Exception:
        logger.debug("OpenTelemetry database processor shutdown failed")
    finally:
        await asyncio.gather(*(asyncio.to_thread(_shutdown_provider, provider) for provider in reversed(providers)))
