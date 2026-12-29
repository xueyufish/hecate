"""Tests for otel_setup — exporter selection and tracing bootstrap (PR3a)."""

from __future__ import annotations

import asyncio
import sys
from unittest.mock import MagicMock

import pytest

from hecate.core.config import settings
from hecate.ops import otel_setup


class TestParseOtlpHeaders:
    def test_basic_pairs(self) -> None:
        assert otel_setup.parse_otlp_headers("authorization=Bearer tok, x-key=1") == {
            "authorization": "Bearer tok",
            "x-key": "1",
        }

    def test_malformed_segments_skipped(self) -> None:
        assert otel_setup.parse_otlp_headers("a=1, junk, =2, b=3") == {"a": "1", "b": "3"}

    def test_empty_string(self) -> None:
        assert otel_setup.parse_otlp_headers("") == {}


class TestBuildSpanExporter:
    def test_console_when_unconfigured(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from opentelemetry.sdk.trace.export import ConsoleSpanExporter

        monkeypatch.setattr(settings, "OTEL_EXPORTER_OTLP_ENDPOINT", "")
        assert isinstance(otel_setup.build_span_exporter(), ConsoleSpanExporter)

    def test_otlp_when_configured(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        monkeypatch.setattr(settings, "OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4318/v1/traces")
        monkeypatch.setattr(settings, "OTEL_EXPORTER_OTLP_HEADERS", "authorization=Bearer tok")
        exporter = otel_setup.build_span_exporter()
        assert isinstance(exporter, OTLPSpanExporter)


class TestConfigureTracing:
    def test_disabled_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "TRACING_ENABLED", False)
        assert otel_setup.configure_tracing(MagicMock()) is None

    def test_missing_otel_packages_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A sys.modules None entry makes the OTel import raise ImportError."""
        from fastapi import FastAPI

        monkeypatch.setattr(settings, "TRACING_ENABLED", True)
        monkeypatch.setitem(sys.modules, "opentelemetry.sdk.trace", None)
        assert otel_setup.configure_tracing(FastAPI()) is None

    async def test_happy_path_returns_provider(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from fastapi import FastAPI
        from opentelemetry.sdk.trace import TracerProvider

        monkeypatch.setattr(settings, "TRACING_ENABLED", True)
        monkeypatch.setattr(settings, "TRACE_DB_EXPORT_ENABLED", False)
        # Keep the process-global provider untouched by this test.
        import opentelemetry.trace as otel_trace

        monkeypatch.setattr(otel_trace, "set_tracer_provider", lambda p: None)

        app = FastAPI()
        provider = otel_setup.configure_tracing(app)
        assert isinstance(provider, TracerProvider)
        assert otel_setup.configure_tracing(app) is provider
        await otel_setup.shutdown_tracing(app)
        assert otel_setup.configure_tracing(app) is not provider
        await otel_setup.shutdown_tracing(app)

    async def test_routes_package_global_tracer(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """get_tracer() callers must be routed to the assembled provider.

        Regression guard: without set_tracer_provider, engine spans go to the
        global proxy no-op tracer and never reach any processor — only
        FastAPI HTTP spans (explicitly bound by instrument_app) were exported.
        """
        from fastapi import FastAPI

        monkeypatch.setattr(settings, "TRACING_ENABLED", True)
        monkeypatch.setattr(settings, "TRACE_DB_EXPORT_ENABLED", False)
        import opentelemetry.trace as otel_trace

        captured: dict[str, otel_trace.TracerProvider] = {}
        monkeypatch.setattr(otel_setup, "_routing_provider", None)
        monkeypatch.setattr(otel_trace, "get_tracer_provider", otel_trace.ProxyTracerProvider)
        monkeypatch.setattr(
            otel_trace,
            "set_tracer_provider",
            lambda p: captured.setdefault("provider", p),
        )

        app = FastAPI()
        otel_setup._install_routing_tracer()
        tracer = captured["provider"].get_tracer("test")
        with tracer.start_as_current_span("before-startup") as span:
            assert not span.is_recording()
        provider = otel_setup.configure_tracing(app)
        assert provider is not None
        with tracer.start_as_current_span("after-startup") as span:
            assert span.is_recording()
        assert otel_setup.configure_tracing(app) is provider
        await otel_setup.shutdown_tracing(app)
        with tracer.start_as_current_span("after-shutdown") as span:
            assert not span.is_recording()
        assert otel_setup.configure_tracing(app) is not provider
        with tracer.start_as_current_span("after-restart") as span:
            assert span.is_recording()
        await otel_setup.shutdown_tracing(app)

    async def test_releases_partial_sdk_setup(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from fastapi import FastAPI
        from opentelemetry.sdk._logs import export as log_export
        from opentelemetry.sdk.metrics import export as metric_export
        from opentelemetry.sdk.trace import export as trace_export

        monkeypatch.setattr(settings, "TRACING_ENABLED", True)
        monkeypatch.setattr(settings, "TRACE_DB_EXPORT_ENABLED", False)
        monkeypatch.setattr(settings, "OTEL_EXPORTER_OTLP_ENDPOINT", "")
        trace_shutdown = MagicMock()
        metric_shutdown = MagicMock()

        def unavailable():
            raise RuntimeError("synthetic exporter setup failure")

        with monkeypatch.context() as scoped:
            scoped.setattr(trace_export.ConsoleSpanExporter, "shutdown", trace_shutdown)
            scoped.setattr(metric_export.ConsoleMetricExporter, "shutdown", metric_shutdown)
            scoped.setattr(log_export, "ConsoleLogRecordExporter", unavailable)
            app = FastAPI()
            assert otel_setup.configure_tracing(app) is None
            await otel_setup.shutdown_tracing(app)
        trace_shutdown.assert_called_once()
        metric_shutdown.assert_called_once()
        assert otel_setup.configure_tracing(app) is not None
        await otel_setup.shutdown_tracing(app)

    async def test_older_app_shutdown_keeps_current_observers(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from fastapi import FastAPI

        from hecate.ops.telemetry import genai

        monkeypatch.setattr(settings, "TRACING_ENABLED", True)
        monkeypatch.setattr(settings, "TRACE_DB_EXPORT_ENABLED", False)
        monkeypatch.setattr(settings, "OTEL_EXPORTER_OTLP_ENDPOINT", "")
        older = FastAPI()
        current = FastAPI()
        try:
            assert otel_setup.configure_tracing(older) is not None
            provider = otel_setup.configure_tracing(current)
            assert provider is not None
            await otel_setup.shutdown_tracing(older)
            assert genai.tracer() is provider.get_tracer(genai.SCOPE, genai.VERSION)
            assert current.state.tracing_provider is provider
        finally:
            await otel_setup.shutdown_tracing(older)
            await otel_setup.shutdown_tracing(current)

    async def test_stops_db_consumer_when_full_queue_cannot_drain(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from fastapi import FastAPI

        from hecate.ops.span_processor import HecateTraceSpanProcessor

        monkeypatch.setattr(settings, "TRACING_ENABLED", True)
        monkeypatch.setattr(settings, "TRACE_DB_EXPORT_ENABLED", True)
        monkeypatch.setattr(settings, "TRACE_DB_QUEUE_MAX_SIZE", 1)
        monkeypatch.setattr(settings, "OTEL_EXPORTER_OTLP_ENDPOINT", "")
        started = asyncio.Event()
        unavailable = asyncio.Event()

        async def wait_for_database(self, batch) -> None:
            started.set()
            await unavailable.wait()

        monkeypatch.setattr(HecateTraceSpanProcessor, "_flush_batch", wait_for_database)
        app = FastAPI()
        provider = otel_setup.configure_tracing(app)
        assert provider is not None
        processor = app.state.trace_db_processor
        tracer = provider.get_tracer("test")
        try:
            tracer.start_span("first").end()
            await asyncio.wait_for(started.wait(), timeout=2)
            tracer.start_span("queued").end()
            assert processor._queue.full()
            consumer = processor._consumer_task
            assert consumer is not None
            await asyncio.wait_for(otel_setup.shutdown_tracing(app), timeout=5)
            assert consumer.cancelled()
        finally:
            unavailable.set()
            await otel_setup.shutdown_tracing(app)
            if (consumer := processor._consumer_task) is not None and not consumer.done():
                consumer.cancel()
                await asyncio.gather(consumer, return_exceptions=True)
