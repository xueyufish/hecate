"""Tool decision service — batch writer and query for ToolDecisionEvent.

Implements ``DecisionSink`` from the engine layer, buffering events in an
async queue and flushing to ``ToolDecisionModel`` in batches. Provides
query API for the REST endpoint.

Two write paths serve two guarantees (M2-T3):

- ``emit`` stays non-blocking and best effort: per-layer audit events from
  the policy pipeline ride the batch queue, and a full queue drops with a
  warning (the layer events are explanatory, never authoritative).
- ``persist_required`` is the reliable write-ahead path for the platform
  boundary's authoritative decision evidence: one committed row per
  judgment, raising on failure so the boundary refuses to dispatch an
  action whose evidence could not be persisted.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from hecate_runtime.decision_sink import DecisionSink
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from hecate.core.config import settings
from hecate.core.database import async_session_factory
from hecate.models.tool_decision import (
    ToolDecisionModel,
    ToolDecisionQuerySchema,
    ToolDecisionReadSchema,
)

logger = logging.getLogger(__name__)

_EVIDENCE_COLUMNS = (
    "decision_layer",
    "violation",
    "policy_decision",
    "rule_id",
    "rule_ids",
    "policy_digest",
    "scope_basis",
    "input_attributes",
    "task_ref",
    "run_ref",
    "action_ref",
    "evidence_schema_version",
    "evidence_origin",
)


def _emit_siem(event: dict[str, Any]) -> None:
    """Export one decision event to the SIEM pipeline (best effort)."""
    from hecate.ops.siem.collector import emit_to_siem
    from hecate.ops.siem.event import from_tool_decision

    siem_event = from_tool_decision(
        agent_id=event.get("agent_id"),
        workspace_id=event.get("workspace_id"),
        tool_name=event.get("tool_name", ""),
        decision=event.get("decision", ""),
        reason=event.get("reason", ""),
        session_id=event.get("session_id"),
        on_behalf_of_user=event.get("on_behalf_of_user"),
        arguments_hash=event.get("arguments_hash", ""),
        policy_version=event.get("policy_version", ""),
    )
    emit_to_siem(siem_event)


def _row_from_event(event: dict[str, Any]) -> ToolDecisionModel:
    """The ORM row of one decision event, evidence columns included."""
    values: dict[str, Any] = {
        "agent_id": event.get("agent_id", ""),
        "workspace_id": event.get("workspace_id", ""),
        "session_id": event.get("session_id"),
        "tool_name": event.get("tool_name", ""),
        "arguments_hash": event.get("arguments_hash", ""),
        "decision": event.get("decision", ""),
        "reason": event.get("reason", ""),
        "policy_version": event.get("policy_version", ""),
        "on_behalf_of_user": event.get("on_behalf_of_user"),
        "layer_results": event.get("layer_results", []),
    }
    for column in _EVIDENCE_COLUMNS:
        value = event.get(column)
        if value is not None:
            values[column] = value
    return ToolDecisionModel(**values)


class SqlDecisionEvidenceWriter:
    """Reliable write-ahead store over ``tool_decisions``.

    Each ``persist_required`` commits one row on its own session before the
    caller dispatches; any failure propagates so the boundary can refuse the
    action. ``ToolDecisionService`` exposes the same contract for callers
    that already hold the singleton service.
    """

    def __init__(self, session_factory: async_sessionmaker | None = None) -> None:
        self._factory = session_factory or async_session_factory

    async def persist_required(self, event: dict[str, Any]) -> None:
        """Commit one evidence row; raise when it could not be persisted."""
        row = _row_from_event(event)
        async with self._factory() as session:
            session.add(row)
            await session.commit()
        _emit_siem(event)


class ToolDecisionService(DecisionSink):
    """Service for writing and querying structured tool policy decision events.

    Implements ``DecisionSink`` for engine-layer emission (via ``emit()``)
    and provides query methods for the REST API.

    Args:
        batch_size: Max events per flush cycle.
        flush_interval: Seconds between flush cycles.
        retention_days: Events older than this are auto-deleted.
    """

    def __init__(
        self,
        batch_size: int | None = None,
        flush_interval: float | None = None,
        retention_days: int | None = None,
        session_factory: async_sessionmaker | None = None,
    ) -> None:
        self._batch_size = batch_size or settings.AGENT_ENV_DECISION_BATCH_SIZE
        self._flush_interval = flush_interval or settings.AGENT_ENV_DECISION_FLUSH_INTERVAL
        self._retention_days = retention_days or settings.AGENT_ENV_DECISION_RETENTION_DAYS
        self._queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(
            maxsize=settings.AUDIT_QUEUE_MAX_SIZE,
        )
        self._drain_task: asyncio.Task[None] | None = None
        self._cleanup_task: asyncio.Task[None] | None = None
        self._session_factory = session_factory or async_session_factory
        self._writer = SqlDecisionEvidenceWriter(self._session_factory)

    # ------------------------------------------------------------------
    # DecisionSink implementation (called from engine, must be non-blocking)
    # ------------------------------------------------------------------

    def emit(self, event: dict[str, Any]) -> None:
        """Buffer a tool decision event for async batch write.

        Non-blocking: uses ``put_nowait``. If queue is full, logs a warning
        and drops the event (fail-open to avoid blocking tool execution).
        Authoritative boundary evidence never rides this path — it is written
        through :meth:`persist_required` before the action dispatches.
        Also emits to SIEM collector if enabled.
        """
        try:
            self._queue.put_nowait(event)
        except asyncio.QueueFull:
            logger.warning(
                "Tool decision queue full (%d events), dropping event for tool '%s'",
                self._queue.maxsize,
                event.get("tool_name", "?"),
            )
        _emit_siem(event)

    async def persist_required(self, event: dict[str, Any]) -> None:
        """Reliably persist one authoritative decision evidence record."""
        await self._writer.persist_required(event)

    # ------------------------------------------------------------------
    # Background tasks
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Start the background drain and cleanup tasks."""
        if self._drain_task is None or self._drain_task.done():
            self._drain_task = asyncio.create_task(self._drain_loop())
        if self._cleanup_task is None or self._cleanup_task.done():
            self._cleanup_task = asyncio.create_task(self._cleanup_loop())
        logger.info(
            "ToolDecisionService started (batch_size=%d, flush=%.1fs, retention=%dd)",
            self._batch_size,
            self._flush_interval,
            self._retention_days,
        )

    async def stop(self) -> None:
        """Flush remaining events and stop background tasks."""
        for task in (self._drain_task, self._cleanup_task):
            if task and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        await self._flush_batch()
        logger.info("ToolDecisionService stopped")

    async def _drain_loop(self) -> None:
        """Background loop that drains the queue in batches."""
        while True:
            try:
                await asyncio.sleep(self._flush_interval)
                await self._flush_batch()
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Tool decision drain loop error")
                await asyncio.sleep(1.0)

    async def _flush_batch(self) -> None:
        """Flush queued events to the database."""
        if self._queue.empty():
            return

        batch: list[dict[str, Any]] = []
        while not self._queue.empty() and len(batch) < self._batch_size:
            try:
                batch.append(self._queue.get_nowait())
            except asyncio.QueueEmpty:
                break

        if not batch:
            return

        try:
            async with async_session_factory() as session:
                for event in batch:
                    session.add(_row_from_event(event))
                await session.commit()
                logger.debug("Flushed %d tool decision events", len(batch))
        except Exception:
            logger.exception("Failed to flush %d tool decision events", len(batch))

    async def _cleanup_loop(self) -> None:
        """Daily cleanup of expired audit events."""
        while True:
            try:
                await asyncio.sleep(86400)  # 24 hours
                cutoff = datetime.now(UTC) - timedelta(days=self._retention_days)
                async with async_session_factory() as session:
                    stmt = delete(ToolDecisionModel).where(
                        ToolDecisionModel.timestamp < cutoff,
                    )
                    result = await session.execute(stmt)
                    await session.commit()
                    deleted = result.rowcount
                    if deleted:
                        logger.info("Cleaned up %d expired tool decision events", deleted)
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Tool decision cleanup error")
                await asyncio.sleep(3600)

    # ------------------------------------------------------------------
    # Query API (for REST endpoints)
    # ------------------------------------------------------------------

    async def query(
        self,
        params: ToolDecisionQuerySchema,
        session: AsyncSession | None = None,
    ) -> tuple[list[ToolDecisionReadSchema], int]:
        """Query tool decision events with filtering.

        Args:
            params: Query filter parameters.
            session: Optional session for testing. If None, creates one
                from the global session factory.

        Returns:
            Tuple of (event list, total count).
        """
        if session is not None:
            return await self._query_with_session(session, params)
        async with self._session_factory() as sess:
            return await self._query_with_session(sess, params)

    async def _query_with_session(
        self,
        session: AsyncSession,
        params: ToolDecisionQuerySchema,
    ) -> tuple[list[ToolDecisionReadSchema], int]:
        stmt = select(ToolDecisionModel)

        if params.agent_id:
            stmt = stmt.where(ToolDecisionModel.agent_id == params.agent_id)
        if params.workspace_id:
            stmt = stmt.where(ToolDecisionModel.workspace_id == params.workspace_id)
        if params.session_id:
            stmt = stmt.where(ToolDecisionModel.session_id == params.session_id)
        if params.decision:
            stmt = stmt.where(ToolDecisionModel.decision == params.decision)
        if params.tool_name:
            stmt = stmt.where(ToolDecisionModel.tool_name == params.tool_name)
        if params.task_ref:
            stmt = stmt.where(ToolDecisionModel.task_ref == params.task_ref)
        if params.run_ref:
            stmt = stmt.where(ToolDecisionModel.run_ref == params.run_ref)
        if params.action_ref:
            stmt = stmt.where(ToolDecisionModel.action_ref == params.action_ref)
        if params.decision_layer:
            stmt = stmt.where(ToolDecisionModel.decision_layer == params.decision_layer)
        if params.start:
            stmt = stmt.where(ToolDecisionModel.timestamp >= params.start)
        if params.end:
            stmt = stmt.where(ToolDecisionModel.timestamp <= params.end)

        # Exclude soft-deleted
        stmt = stmt.where(ToolDecisionModel.deleted == False)  # noqa: E712

        count_stmt = select(func.count()).select_from(stmt.subquery())
        total = (await session.execute(count_stmt)).scalar_one()

        stmt = stmt.order_by(ToolDecisionModel.timestamp.desc()).limit(params.limit).offset(params.offset)
        result = await session.execute(stmt)
        rows = result.scalars().all()
        events = [ToolDecisionReadSchema.model_validate(row) for row in rows]

        return events, total

    async def reverify(
        self,
        action_ref: str,
        profile: Any,
        *,
        retained_arguments: dict[str, Any] | None = None,
        retained_tool_metadata: dict[str, Any] | None = None,
        runtime_rules: tuple[Any, ...] | None = None,
        session: AsyncSession | None = None,
    ) -> Any:
        """Judge the business decision, excluding failed claims and receipt releases.

        Offline by construction: only the stored record and the caller's
        retained original facts are read — never the live principal, policy
        or freeze state. ``runtime_rules`` must be the rule set recorded as
        in force (``()`` when none was); a mismatch is insufficient input.
        """
        from hecate.tools.policy.decision_evidence import (
            CLAIM_ATTEMPT_ORIGIN,
            EVIDENCE_ORIGIN,
            RECEIPT_ORIGIN,
            DecisionEvidence,
            reverify_historical,
        )

        stmt = (
            select(ToolDecisionModel)
            .where(
                ToolDecisionModel.action_ref == action_ref,
                ToolDecisionModel.deleted.is_(False),
                ToolDecisionModel.evidence_origin.not_in((RECEIPT_ORIGIN, CLAIM_ATTEMPT_ORIGIN)),
            )
            # A later preflight or refusal before claim acquisition cannot
            # supersede the owner's judgment. Keep them for actions with no owner.
            .order_by((ToolDecisionModel.evidence_origin == EVIDENCE_ORIGIN).desc(), ToolDecisionModel.timestamp.desc())
            .limit(1)
        )
        async with contextlib.nullcontext(session) if session is not None else self._session_factory() as db:
            row = await db.scalar(stmt)
            if row is None:
                raise KeyError(f"no retained decision evidence for action {action_ref!r}")
            evidence = DecisionEvidence.from_event(ToolDecisionReadSchema.model_validate(row).model_dump(mode="json"))
        return await reverify_historical(
            evidence,
            profile,
            retained_arguments=retained_arguments,
            retained_tool_metadata=retained_tool_metadata,
            runtime_rules=runtime_rules,
        )
