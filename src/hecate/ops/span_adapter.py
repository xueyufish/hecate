"""Content-free tracing behind the runtime's existing SpanContext contract."""

from __future__ import annotations

import logging
from threading import Lock
from typing import Any

from hecate_runtime.ports import SpanContext

from hecate.ops.telemetry import genai, lifecycle
from hecate.ops.telemetry.lifecycle import TelemetryScope

logger = logging.getLogger(__name__)

_SPAN_REGISTRY_MAX = 1024
_registry_lock = Lock()
_active_spans: dict[str, tuple[TelemetryScope, genai.Operation]] = {}


def reset_span_registry(scope: TelemetryScope) -> None:
    """Close operations registered by the departing generation."""
    with _registry_lock:
        operations = [_active_spans.pop(span_id)[1] for span_id in scope.span_ids]
        scope.span_ids.clear()
    for operation in operations:
        operation.finish(error="cancelled")


def create_otel_span(
    name: str,
    parent_id: str | None = None,
    attributes: dict[str, Any] | None = None,
) -> SpanContext | None:
    """Start a reviewed operation and preserve an explicit registered parent."""
    scope = lifecycle.current()
    if scope is None:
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
            resources = scope.resources
            if scope.closed or resources is None or resources.signals.tracer is None:
                return None
            if len(scope.span_ids) >= _SPAN_REGISTRY_MAX:
                logger.debug("Runtime span registry full")
                return None
            parent = _active_spans.get(parent_id) if parent_id else None
            if parent is not None and parent[0] is not scope:
                return None
            parent_context = trace.set_span_in_context(parent[1].span) if parent is not None else None
            entry = genai.Operation(
                operation,
                tool=supplied.get(genai.TOOL_NAME) or suffix,
                model=supplied.get(genai.REQUEST_MODEL),
                client=operation == "chat",
                parent=parent_context,
                signals=resources.signals,
            )
            if entry.span is None:
                return None
            ctx = entry.span.get_span_context()
            span_id = format(ctx.span_id, "016x")
            if ctx.is_valid and span_id not in _active_spans:
                _active_spans[span_id] = scope, entry
                scope.span_ids.add(span_id)
                return SpanContext(span_id=span_id, trace_id=format(ctx.trace_id, "032x"), parent_id=parent_id)
        entry.finish()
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
        registered = _active_spans.pop(span_id, None)
        if registered is None:
            return
        scope, entry = registered
        scope.span_ids.remove(span_id)
    data = output_data or {}
    classification = data.get(genai.ERROR_TYPE)
    if not isinstance(classification, str) or classification not in genai.ERRORS:
        classification = "_OTHER" if "error" in data else None
    entry.finish(error=classification, usage=usage)
