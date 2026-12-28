"""Content-free tracing behind the runtime's existing SpanContext contract."""

from __future__ import annotations

import logging
from contextlib import suppress
from threading import Lock
from typing import Any

from hecate_runtime.ports import SpanContext

from hecate.ops.telemetry import genai

logger = logging.getLogger(__name__)

_SPAN_REGISTRY_MAX = 1024
_registry_lock = Lock()
_active_spans: dict[str, genai.Operation] = {}


def reset_span_registry() -> None:
    """Close operations still registered by the departing provider."""
    with _registry_lock:
        operations = tuple(_active_spans.values())
        _active_spans.clear()
    for operation in operations:
        operation.finish(error="cancelled")


def create_otel_span(
    name: str,
    parent_id: str | None = None,
    attributes: dict[str, Any] | None = None,
) -> SpanContext | None:
    """Start a reviewed operation and preserve an explicit registered parent."""
    tracer = genai.tracer()
    if tracer is None:
        return None
    try:
        from opentelemetry import trace

        supplied = attributes or {}
        operation, _, suffix = name.partition(":")
        operation = {"tool": "execute_tool", "llm": "chat", "llm_stream": "chat", "session": "invoke_agent"}.get(
            operation, operation
        )
        if operation not in genai.OPERATIONS:
            return None
        with _registry_lock:
            parent = _active_spans.get(parent_id) if parent_id else None
        parent_context = trace.set_span_in_context(parent.span) if parent is not None else None
        entry = genai.Operation(
            operation,
            tool=supplied.get(genai.TOOL_NAME) or suffix,
            model=supplied.get(genai.REQUEST_MODEL),
            client=operation == "chat",
            parent=parent_context,
            span_tracer=tracer,
        )
        if entry.span is None:
            return None
        ctx = entry.span.get_span_context()
        if not ctx.is_valid:
            entry.finish()
            return None
        span_id = format(ctx.span_id, "016x")
        with _registry_lock:
            if len(_active_spans) < _SPAN_REGISTRY_MAX:
                _active_spans[span_id] = entry
                return SpanContext(span_id=span_id, trace_id=format(ctx.trace_id, "032x"), parent_id=parent_id)
        with suppress(Exception):
            entry.span.end()
        logger.debug("Runtime span registry full")
    except Exception:
        logger.debug("Runtime span start failed")
    return None


def end_otel_span(
    span_id: str,
    output_data: dict[str, Any] | None = None,
    usage: dict[str, int] | None = None,
) -> None:
    """End the exact operation without passing result or exception text to telemetry."""
    with _registry_lock:
        entry = _active_spans.pop(span_id, None)
    if entry is None:
        return
    data = output_data or {}
    classification = data.get(genai.ERROR_TYPE)
    if not isinstance(classification, str) or classification not in genai.ERRORS:
        classification = "_OTHER" if "error" in data else None
    entry.finish(error=classification, usage=usage)
