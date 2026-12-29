"""Tests for span_adapter — shared OTel span adapter behind RuntimePort (PR3a)."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from hecate_runtime.ports import SpanContext

from hecate.ops import span_adapter
from hecate.ops.span_adapter import (
    create_otel_span,
    end_otel_span,
    reset_span_registry,
)
from hecate.ops.telemetry import genai, lifecycle


@pytest.fixture(autouse=True)
def _bound_scope() -> Iterator[None]:
    from opentelemetry.sdk.trace import TracerProvider

    provider = TracerProvider(shutdown_on_exit=False)
    signals = genai.make_signals(provider.get_tracer("test.span_adapter"))
    scope = lifecycle.TelemetryScope(lifecycle.TelemetryResources(provider, (), signals, lambda _: None, None))
    try:
        with lifecycle.bind(scope):
            yield
    finally:
        reset_span_registry(scope)
        provider.shutdown()


class TestCreateOtelSpan:
    def test_returns_span_context_with_hex_ids(self) -> None:
        ctx = create_otel_span("tool:get_weather", parent_id="abc")

        assert isinstance(ctx, SpanContext)
        assert len(ctx.span_id) == 16
        assert len(ctx.trace_id) == 32
        int(ctx.span_id, 16)  # valid hex
        int(ctx.trace_id, 16)
        assert ctx.parent_id == "abc"

    def test_registers_span_for_end_lookup(self) -> None:
        ctx = create_otel_span("llm:node_1")

        assert ctx is not None
        assert ctx.span_id in span_adapter._active_spans

    def test_returns_none_when_otel_unavailable(self) -> None:
        with lifecycle.bind(None):
            assert create_otel_span("tool:x") is None


class TestEndOtelSpan:
    def test_ends_registered_span_with_attributes(self) -> None:
        ctx = create_otel_span("llm:chat")
        assert ctx is not None
        span = span_adapter._active_spans[ctx.span_id][1].span

        end_otel_span(
            ctx.span_id,
            output_data={"result_length": 42},
            usage={"input_tokens": 100},
        )

        assert ctx.span_id not in span_adapter._active_spans
        assert span.end_time is not None  # SDK span recorded an end
        assert "output.result_length" not in span.attributes
        assert span.attributes["gen_ai.usage.input_tokens"] == 100

    def test_double_end_is_noop(self) -> None:
        ctx = create_otel_span("tool:x")
        assert ctx is not None
        end_otel_span(ctx.span_id)
        end_otel_span(ctx.span_id)  # must not raise

    def test_unknown_span_id_is_noop(self) -> None:
        end_otel_span("deadbeefdeadbeef")  # must not raise

    def test_registry_cap_evicts_no_end(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(span_adapter, "_SPAN_REGISTRY_MAX", 1)

        first = create_otel_span("tool:first")
        second = create_otel_span("tool:second")

        assert first is not None
        assert second is None
        assert first.span_id in span_adapter._active_spans


class TestPortDelegation:
    async def test_runtime_port_methods_delegate(self) -> None:
        """Both RuntimePort implementations share the adapter behavior."""
        from hecate.core.composition.agent_execution_port import AgentExecutionPort
        from hecate.core.composition.runtime_port_adapter import _ProductionRuntimePort

        for port in (
            _ProductionRuntimePort(db=None, llm_service=None),  # type: ignore[arg-type]
            AgentExecutionPort(db=None),  # type: ignore[arg-type]
        ):
            ctx = await port.create_span("tool:delegation_check")
            assert isinstance(ctx, SpanContext)
            assert ctx is not None
            assert await port.end_span(ctx.span_id, output_data={"ok": True}) is None
