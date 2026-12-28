"""Allowlisted span snapshots shared by trace export and persistence."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, SpanProcessor
from opentelemetry.sdk.util.instrumentation import InstrumentationScope
from opentelemetry.util.types import AttributeValue

from hecate.ops.telemetry import genai

logger = logging.getLogger(__name__)

_METHODS = frozenset({"GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS", "CONNECT", "TRACE"})
_TECHNICAL_SPANS = frozenset({"event_store.append", "event_store.append_batch", "gateway.tool_call"})
_ENUM_ATTRIBUTES = {
    genai.OPERATION: genai.OPERATIONS,
    genai.PROVIDER: frozenset(genai.PROVIDERS.values()),
    genai.REQUEST_MODEL: genai.MODEL_NAMES,
    genai.RESPONSE_MODEL: genai.MODEL_NAMES,
    genai.TOOL_NAME: genai.TOOL_NAMES,
    genai.ERROR_TYPE: genai.ERRORS,
    "http.request.method": _METHODS,
    "http.method": _METHODS,
}
_STATUS_ATTRIBUTES = ("http.response.status_code", "http.status_code")
_TOKEN_ATTRIBUTES = (genai.INPUT_TOKENS, genai.OUTPUT_TOKENS, genai.CACHE_READ, genai.CACHE_WRITE)
RESOURCE = Resource({"service.name": "hecate"})


def safe_attributes(attributes: Mapping[str, Any] | None) -> dict[str, AttributeValue]:
    """Keep only type-checked, reviewed telemetry dimensions."""
    values = attributes or {}
    result: dict[str, AttributeValue] = {}
    for key, allowed in _ENUM_ATTRIBUTES.items():
        value = values.get(key)
        if isinstance(value, str) and value in allowed:
            result[key] = value
    for key in _STATUS_ATTRIBUTES:
        status = values.get(key)
        if type(status) is int and 100 <= status <= 599:
            result[key] = status
    for key in _TOKEN_ATTRIBUTES:
        value = values.get(key)
        if genai.token_count(value):
            result[key] = value
    reasons = values.get(genai.FINISH_REASONS)
    if (
        isinstance(reasons, (list, tuple))
        and len(reasons) == 1
        and isinstance(reasons[0], str)
        and reasons[0] in genai.REASONS
    ):
        result[genai.FINISH_REASONS] = (reasons[0],)
    return result


def safe_span_name(name: str, attributes: Mapping[str, AttributeValue]) -> str:
    """Build a span name from reviewed operation or HTTP metadata."""
    if operation := attributes.get(genai.OPERATION):
        suffix = attributes.get(genai.REQUEST_MODEL) if operation == "chat" else attributes.get(genai.TOOL_NAME)
        return f"{operation} {suffix}" if suffix else str(operation)
    if method := attributes.get("http.request.method") or attributes.get("http.method"):
        return str(method)
    return name if name in _TECHNICAL_SPANS else "span"


def _safe_context(context: trace.SpanContext | None) -> trace.SpanContext | None:
    if context is None:
        return None
    return trace.SpanContext(context.trace_id, context.span_id, context.is_remote, context.trace_flags)


class SafeSpanProcessor(SpanProcessor):
    """Deliver only safe snapshots to the shared batch exporter."""

    def __init__(self, downstream: SpanProcessor) -> None:
        self._downstream = downstream

    def on_end(self, span: ReadableSpan) -> None:
        """Strip descriptions, events, links, trace state and arbitrary attributes."""
        try:
            attributes = safe_attributes(span.attributes)
            self._downstream.on_end(
                ReadableSpan(
                    name=safe_span_name(span.name, attributes),
                    context=_safe_context(span.get_span_context()),
                    parent=_safe_context(span.parent),
                    resource=RESOURCE,
                    attributes=attributes,
                    kind=span.kind,
                    status=trace.Status(span.status.status_code),
                    start_time=span.start_time,
                    end_time=span.end_time,
                    instrumentation_scope=InstrumentationScope(genai.SCOPE, genai.VERSION),
                )
            )
        except Exception:
            logger.debug("Trace export enqueue failed")

    def shutdown(self) -> None:
        """Shut down the bounded export processor."""
        self._downstream.shutdown()

    def force_flush(self, timeout_millis: int = 30_000) -> bool:
        """Flush buffered sanitized snapshots."""
        return self._downstream.force_flush(timeout_millis)


class SafeExporterDiagnostics(logging.Filter):
    """Keep SDK exporter diagnostics free of response bodies and exception text."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Replace exporter messages with a fixed diagnostic."""
        record.msg = "OpenTelemetry exporter reported a diagnostic"
        record.args = ()
        record.exc_info = None
        record.exc_text = None
        record.stack_info = None
        return True
