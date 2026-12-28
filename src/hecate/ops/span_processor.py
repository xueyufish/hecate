"""OpenTelemetry SpanProcessor that bridges OTel spans to TraceModel.

Implements :class:`HecateTraceSpanProcessor` which intercepts span lifecycle
events (``on_start``, ``on_end``) and persists them to the ``traces`` table via
an async queue + background consumer pattern. This bridges the synchronous OTel
SDK with Hecate's async SQLAlchemy session.

"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from opentelemetry import context
from opentelemetry.sdk.trace import ReadableSpan, SpanProcessor

from hecate.core.config import settings
from hecate.models.trace import TraceModel
from hecate.ops.metrics_storage import MetricsStore
from hecate.ops.telemetry import genai
from hecate.ops.telemetry.redaction import safe_attributes, safe_span_name

logger = logging.getLogger(__name__)


def _infer_span_type(span_name: str, operation: Any = None) -> str:
    """Infer TraceModel.type from the OTel span name prefix.

    Args:
        span_name: The OTel span name (e.g., "tool:get_weather", "llm:node_1").

    Returns:
        One of "tool", "generation", "trace", or "span".
    """
    if operation == "execute_tool" or span_name.startswith("tool:"):
        return "tool"
    if operation == "chat" or span_name.startswith(("llm:", "llm_stream:")):
        return "generation"
    if operation == "invoke_agent" or span_name.startswith("session:"):
        return "trace"
    return "span"


def _otel_hex_to_uuid(hex_str: str) -> uuid.UUID:
    """Convert an OTel hex string (32-char or 16-char) to UUID.

    For 32-char hex (trace_id), returns a direct UUID.
    For 16-char hex (span_id), pads to 32-char with leading zeros.

    Args:
        hex_str: Hex string from OTel span context.

    Returns:
        UUID representation.
    """
    padded = hex_str.rjust(32, "0")
    return uuid.UUID(padded)


def _build_metadata(span: ReadableSpan) -> dict[str, Any]:
    """Keep only safe attributes and internal trace correlation IDs."""
    ctx = span.get_span_context()
    metadata: dict[str, Any] = dict(safe_attributes(span.attributes))
    if ctx is not None:
        metadata["otel.trace_id"] = format(ctx.trace_id, "032x")
        metadata["otel.span_id"] = format(ctx.span_id, "016x")
    return metadata


def _build_usage(span: ReadableSpan) -> dict[str, int] | None:
    """Read standardized usage, with numeric compatibility for older producers."""
    attributes = span.attributes or {}
    usage = {}
    for key, standard in (
        ("input_tokens", genai.INPUT_TOKENS),
        ("output_tokens", genai.OUTPUT_TOKENS),
        ("cache_read_input_tokens", genai.CACHE_READ),
        ("cache_write_input_tokens", genai.CACHE_WRITE),
    ):
        amount = attributes.get(standard, attributes.get(f"usage.{key}"))
        if genai.token_count(amount):
            usage[key] = amount
    return usage or None


def _build_metric_entries(
    span: ReadableSpan,
    span_type: str,
    status: str,
    usage: dict[str, int] | None,
) -> list[dict[str, Any]]:
    """Build metric records for a completed span.

    Per-type counters, duration histograms, error counters, and token totals
    (token counters stay at zero until workers pass ``usage=`` to
    ``end_span``).

    Args:
        span: The completed OTel ReadableSpan.
        span_type: Inferred span type ("tool", "generation", "trace", "span").
        status: "error" or "completed".
        usage: Token usage extracted from ``usage.*`` attributes, if any.

    Returns:
        List of ``{"kind", "name", "value", "tags"}`` entries.
    """
    entries: list[dict[str, Any]] = [
        {"kind": "counter", "name": f"span.{span_type}.count", "value": 1},
    ]
    if span.start_time and span.end_time:
        duration_ms = (span.end_time - span.start_time) / 1e6
        entries.append({"kind": "histogram", "name": f"span.{span_type}.duration_ms", "value": duration_ms})
    if status == "error":
        entries.append({"kind": "counter", "name": "span.error.count", "value": 1, "tags": {"type": span_type}})
    if usage:
        if "input_tokens" in usage:
            entries.append({"kind": "counter", "name": "tokens.input", "value": usage["input_tokens"]})
        if "output_tokens" in usage:
            entries.append({"kind": "counter", "name": "tokens.output", "value": usage["output_tokens"]})
    return entries


class HecateTraceSpanProcessor(SpanProcessor):
    """Bridges OTel spans to TraceModel via an async queue.

    On span start, enqueues a TraceModel record with start_time, name, type,
    and metadata. On span end, enqueues an update with end_time, status,
    and reviewed usage. A background consumer task batches writes to the
    database.

    The queue is bounded (``TRACE_DB_QUEUE_MAX_SIZE``). When full, new spans
    are silently dropped with a warning log to prevent unbounded memory growth.
    """

    def __init__(
        self,
        db_session_factory: Any = None,
        metrics_store: MetricsStore | None = None,
    ) -> None:
        """Initialize the processor.

        Args:
            db_session_factory: An async callable that returns an AsyncSession.
                Defaults to ``async_session_factory`` from core.database.
            metrics_store: Optional MetricsStore fed from span completions
                (counters, duration histograms, error and token totals). When
                provided, the monitoring dashboards receive live data.
        """
        self._db_session_factory = db_session_factory
        self._metrics_store = metrics_store
        self._queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(
            maxsize=settings.TRACE_DB_QUEUE_MAX_SIZE,
        )
        self._consumer_task: asyncio.Task[None] | None = None
        self._closed = False
        self._inflight = False

    def _ensure_consumer(self) -> None:
        """Start the background consumer if not already running."""
        if self._consumer_task is None or self._consumer_task.done():
            try:
                loop = asyncio.get_running_loop()
                self._consumer_task = loop.create_task(self._consumer_loop())
            except RuntimeError:
                logger.debug("No running event loop, consumer will start later")

    async def _consumer_loop(self) -> None:
        """Background task that drains the queue and writes to DB."""
        while True:
            item = await self._queue.get()
            if item is None:
                return
            batch = [item]
            stop = False
            for _ in range(50):
                try:
                    item = self._queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if item is None:
                    stop = True
                    break
                batch.append(item)
            self._inflight = True
            try:
                await self._flush_batch(batch)
            except Exception:
                logger.debug("Trace batch persistence failed")
            finally:
                self._inflight = False
            if stop:
                return

    async def _flush_batch(self, batch: list[dict[str, Any]]) -> None:
        """Write a batch of span records to TraceModel and MetricsStore.

        Args:
            batch: List of dicts with operation, trace_id, data fields.
        """
        if not batch:
            return

        metrics_items = [item for item in batch if item["op"] == "metrics"]
        db_items = [item for item in batch if item["op"] != "metrics"]

        if metrics_items and self._metrics_store is not None:
            for item in metrics_items:
                for entry in item["data"]:
                    try:
                        tags = entry.get("tags")
                        if entry["kind"] == "counter":
                            self._metrics_store.record_counter(entry["name"], entry["value"], tags=tags)
                        elif entry["kind"] == "histogram":
                            self._metrics_store.record_histogram(entry["name"], entry["value"], tags=tags)
                    except Exception:
                        logger.debug("Failed to record metric %s", entry.get("name"))

        if not db_items:
            return

        if self._db_session_factory is None:
            from hecate.core.database import async_session_factory

            factory = async_session_factory
        else:
            factory = self._db_session_factory

        async with factory() as db:
            for item in db_items:
                try:
                    op = item["op"]
                    if op == "insert":
                        record = TraceModel(**item["data"])
                        db.add(record)
                    elif op == "update":
                        from sqlalchemy import select

                        result = await db.execute(
                            select(TraceModel).where(
                                TraceModel.id == item["record_id"],
                            )
                        )
                        record = result.scalar_one_or_none()
                        if record:
                            for key, value in item["data"].items():
                                setattr(record, key, value)
                except Exception:
                    logger.debug("Failed to process trace record")
            await db.commit()

    def on_start(
        self,
        span: ReadableSpan,
        parent_context: context.Context | None = None,
    ) -> None:
        """Called when a span starts. Enqueues a TraceModel insert.

        Args:
            span: The span that started.
            parent_context: The parent OTel context (unused).
        """
        try:
            self._enqueue_start(span)
        except Exception:
            logger.debug("Trace persistence start enqueue failed")

    def _enqueue_start(self, span: ReadableSpan) -> None:
        if self._closed:
            return
        self._ensure_consumer()
        ctx = span.get_span_context()
        if ctx is None:
            return
        attributes = safe_attributes(span.attributes)
        span_type = _infer_span_type(span.name, attributes.get(genai.OPERATION))
        span_name = safe_span_name(span.name, attributes)
        trace_id = format(ctx.trace_id, "032x")

        # Extract parent span_id from OTel context
        parent_span_id: str | None = None
        if span.parent:
            parent_span_id = format(span.parent.span_id, "016x")

        metadata = _build_metadata(span)

        data = {
            "trace_id": _otel_hex_to_uuid(trace_id),
            "parent_id": _otel_hex_to_uuid(parent_span_id) if parent_span_id else None,
            "type": span_type,
            "name": span_name[:255],
            "metadata_": metadata,
            "level": "DEFAULT",
            "status": "started",
            "start_time": datetime.now(UTC),
        }

        # Extract session_id and agent_id from attributes if present
        if span.attributes:
            if sid := span.attributes.get("session.id"):
                with contextlib.suppress(ValueError, AttributeError):
                    data["session_id"] = uuid.UUID(str(sid)) if not isinstance(sid, uuid.UUID) else sid
            if aid := span.attributes.get("agent.id"):
                with contextlib.suppress(ValueError, AttributeError):
                    data["agent_id"] = uuid.UUID(str(aid)) if not isinstance(aid, uuid.UUID) else aid

        record_id = uuid.UUID(int=ctx.span_id)
        data["id"] = record_id

        try:
            self._queue.put_nowait({"op": "insert", "record_id": record_id, "data": data})
        except asyncio.QueueFull:
            logger.warning("Trace queue full, dropping span '%s'", span_name)

    def on_end(self, span: ReadableSpan) -> None:
        """Called when a span ends. Enqueues a TraceModel update and metrics.

        Args:
            span: The span that ended.
        """
        try:
            self._enqueue_end(span)
        except Exception:
            logger.debug("Trace persistence end enqueue failed")

    def _enqueue_end(self, span: ReadableSpan) -> None:
        if self._closed:
            return
        usage = _build_usage(span)

        # Determine status from OTel status code
        status_code = span.status.status_code if span.status else None
        status = "error" if status_code and status_code.name == "ERROR" else "completed"

        # Metrics are recorded even when the DB insert was dropped (queue
        # full at on_start) — they are cheap and the dashboards depend on
        # completeness more than on exact DB parity.
        if self._metrics_store is not None:
            span_type = _infer_span_type(span.name, (span.attributes or {}).get(genai.OPERATION))
            metric_entries = _build_metric_entries(span, span_type, status, usage)
            try:
                self._queue.put_nowait({"op": "metrics", "data": metric_entries})
            except asyncio.QueueFull:
                logger.warning("Trace queue full, dropping metrics")

        ctx = span.get_span_context()
        if ctx is None:
            return

        update_data: dict[str, Any] = {
            "status": status,
            "end_time": datetime.now(UTC),
            "metadata_": _build_metadata(span),
        }
        if usage:
            update_data["usage"] = usage

        try:
            self._queue.put_nowait({"op": "update", "record_id": uuid.UUID(int=ctx.span_id), "data": update_data})
        except asyncio.QueueFull:
            logger.warning("Trace queue full, dropping span update")

    async def aclose(self) -> None:
        """Drain queued records on their own loop with a bounded shutdown."""
        self._closed = True
        task = self._consumer_task
        if task is None or task.done():
            return
        try:
            async with asyncio.timeout(2):
                await self._queue.put(None)
                await task
        except TimeoutError:
            logger.debug("Trace persistence shutdown timed out")

    def force_flush(self, timeout_millis: int = 30_000) -> bool:
        """Report whether the asynchronous persistence queue has drained."""
        return self._queue.empty() and not self._inflight
