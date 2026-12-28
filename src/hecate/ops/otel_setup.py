"""Assemble independent, bounded OpenTelemetry trace, metric and event pipelines."""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit, urlunsplit

from hecate.core.config import settings
from hecate.ops.telemetry import genai

if TYPE_CHECKING:
    from fastapi import FastAPI
    from opentelemetry.sdk.trace import TracerProvider

logger = logging.getLogger(__name__)
_TIMEOUT = 2
_current_provider: TracerProvider | None = None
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


def _install_routing_tracer() -> None:
    from opentelemetry import trace

    class RoutingProvider(trace.TracerProvider):
        def get_tracer(
            self,
            instrumenting_module_name: str,
            instrumenting_library_version: str | None = None,
            schema_url: str | None = None,
            attributes: Any = None,
        ) -> trace.Tracer:
            target = _current_provider
            if target is None:
                return trace.NoOpTracer()
            return target.get_tracer(instrumenting_module_name, instrumenting_library_version, schema_url, attributes)

    global _routing_provider
    if _routing_provider is None and isinstance(trace.get_tracer_provider(), trace.ProxyTracerProvider):
        _routing_provider = RoutingProvider()
        trace.set_tracer_provider(_routing_provider)


def configure_tracing(app: FastAPI) -> TracerProvider | None:
    """Enable telemetry once per app, degrading safely on configuration failures."""
    if not settings.TRACING_ENABLED:
        return None
    if existing := getattr(app.state, "tracing_provider", None):
        return existing

    providers: list[Any] = []
    try:
        from hecate_llm.service import install_inference_observer
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
        from opentelemetry.metrics import NoOpMeterProvider
        from opentelemetry.sdk._logs import LoggerProvider
        from opentelemetry.sdk._logs.export import BatchLogRecordProcessor, ConsoleLogRecordExporter
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import ConsoleMetricExporter, PeriodicExportingMetricReader
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        from hecate.ops.evaluation.observation import install_evaluation_observer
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
        provider.add_span_processor(
            SafeSpanProcessor(
                BatchSpanProcessor(
                    build_span_exporter(),
                    max_queue_size=2048,
                    max_export_batch_size=256,
                )
            )
        )
        if settings.OTEL_EXPORTER_OTLP_ENDPOINT:
            from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
            from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter

            headers = parse_otlp_headers(settings.OTEL_EXPORTER_OTLP_HEADERS)
            metric_exporter = OTLPMetricExporter(endpoint=_otlp_url("metrics"), headers=headers, timeout=_TIMEOUT)
            event_exporter = OTLPLogExporter(endpoint=_otlp_url("logs"), headers=headers, timeout=_TIMEOUT)
        else:
            metric_exporter = ConsoleMetricExporter()
            event_exporter = ConsoleLogRecordExporter()
        meter_provider = MeterProvider(
            resource=RESOURCE,
            metric_readers=[PeriodicExportingMetricReader(metric_exporter, export_interval_millis=60_000)],
            shutdown_on_exit=False,
        )
        providers.append(meter_provider)
        event_provider = LoggerProvider(resource=RESOURCE, shutdown_on_exit=False)
        providers.append(event_provider)
        event_provider.add_log_record_processor(
            BatchLogRecordProcessor(
                event_exporter,
                max_queue_size=1024,
                max_export_batch_size=128,
            )
        )
        evaluation_emitter = EvaluationEventEmitter(event_provider)
        processor = None
        if settings.TRACE_DB_EXPORT_ENABLED:
            from hecate.ops.monitoring import get_metrics_store
            from hecate.ops.span_processor import HecateTraceSpanProcessor

            processor = HecateTraceSpanProcessor(metrics_store=get_metrics_store())
            provider.add_span_processor(processor)

        FastAPIInstrumentor.instrument_app(app, tracer_provider=provider, meter_provider=NoOpMeterProvider())
        _install_routing_tracer()
        genai.bind_signals(provider.get_tracer(genai.SCOPE, genai.VERSION), meter_provider.get_meter(genai.SCOPE))
        global _current_provider
        install_inference_observer(genai.start_inference)
        _current_provider = provider
        app.state.tracing_provider = provider
        app.state.telemetry_providers = providers
        app.state.trace_db_processor = processor
        install_evaluation_observer(evaluation_emitter)
    except Exception:
        for initialized in reversed(providers):
            with suppress(Exception):
                initialized.shutdown()
        logger.warning("OpenTelemetry setup unavailable")
        return None
    return provider


async def shutdown_tracing(app: FastAPI) -> None:
    """Detach the active app and release all of its telemetry resources."""
    providers = getattr(app.state, "telemetry_providers", ())
    if not providers:
        return
    global _current_provider
    if _current_provider is app.state.tracing_provider:
        from hecate_llm.service import install_inference_observer

        from hecate.ops.evaluation.observation import install_evaluation_observer
        from hecate.ops.span_adapter import reset_span_registry

        install_evaluation_observer(None)

        _current_provider = None
        install_inference_observer(None)
        genai.bind_signals()
        reset_span_registry()
    app.state.telemetry_providers = ()
    app.state.tracing_provider = None
    try:
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

        FastAPIInstrumentor.uninstrument_app(app)
    except Exception:
        logger.debug("FastAPI telemetry cleanup failed")
    if processor := getattr(app.state, "trace_db_processor", None):
        await processor.aclose()
        app.state.trace_db_processor = None
    for provider in reversed(providers):
        try:
            await asyncio.to_thread(provider.shutdown)
        except Exception:
            logger.debug("OpenTelemetry provider shutdown failed")
