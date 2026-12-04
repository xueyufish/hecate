"""Outbox → platform read-model projection (step6 worker change).

The durable event log is the authoritative, transactionally-committed
governance record. The platform read model (``platform_events``) stays the
API/SSE query surface — this module is the single writer that feeds it from
the outbox, replacing the old practice of task-control emitting governance
events directly on the request chain (which broke the "critical state and
event in one transaction" rule whenever the two stores disagreed).

Projection rules:

- only platform-known event families are projected (mapping below); the
  action-ledger internals stay authoritative in the durable log and surface
  through the host's action-reconciliation API instead;
- the envelope's ``event_id`` deduplicates (the read model has a global
  unique index), so relay retries and replays never double-project;
- the workspace attribution is resolved from the durable task row's
  ``workspace_id`` (set by the platform at submit time);
- the stored sequence is re-allocated so one run's read stream stays
  monotonic across the governance and run-stream families.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import replace
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from hecate.contracts.execution.events import EventEnvelope
from hecate.execution.governance_events import (
    COMMAND_RECORDED,
    COMMAND_TRANSITIONED,
    RUN_TERMINAL,
    TASK_CONTINUATION,
    TASK_STATE_CHANGED,
    TASK_SUBMITTED,
    PlatformEventService,
)

logger = logging.getLogger(__name__)

# Durable outbox event_type → platform read-model payload schema ref.
DURABLE_EVENT_SCHEMA_MAP = {
    "task_submitted": TASK_SUBMITTED,
    "task_state": TASK_STATE_CHANGED,
    "command_recorded": COMMAND_RECORDED,
    "command_state": COMMAND_TRANSITIONED,
    "run_terminal": RUN_TERMINAL,
    "task_continuation": TASK_CONTINUATION,
}


class PlatformOutboxProjector:
    """Async project callback handed to the durable worker's ``OutboxRelay``."""

    def __init__(
        self,
        store: Any,
        session_factory: async_sessionmaker,
    ) -> None:
        self._store = store
        self._session_factory = session_factory

    async def __call__(self, envelope_dict: dict[str, Any]) -> None:
        payload = envelope_dict.get("payload") or {}
        event_type = payload.get("event_type")
        schema_ref = DURABLE_EVENT_SCHEMA_MAP.get(str(event_type))
        if schema_ref is None:
            return  # not a platform read-model family; authoritative in the log
        envelope = EventEnvelope.from_dict(envelope_dict)
        terminal_task = event_type == "task_state" and payload.get("state") in {"cancelled", "failed", "succeeded"}
        workspace_id = await self._resolve_workspace(envelope.task_ref, retry_errors=terminal_task)
        async with self._session_factory() as db:
            events = PlatformEventService(db)
            if await events.find_by_event_id(envelope.event_id) is None:
                stored = replace(envelope, payload_schema_ref=schema_ref, received_at=stored_now())
                try:
                    await events.append_resequenced(stored, workspace_id=workspace_id)
                    if event_type == "run_terminal" and workspace_id is not None:
                        from hecate.execution.delivery_acceptance_view import delivery_projection
                        from hecate.execution.task_run_registry import TaskRunRegistry

                        registry = TaskRunRegistry(db)
                        run_id = uuid.UUID(envelope.run_ref.id)
                        recorded = await registry.get_run(run_id, workspace_id)
                        projection = {
                            "state": payload["status"],
                            "error": payload.get("error"),
                            "error_category": payload.get("error_category"),
                            **delivery_projection(payload, recorded.projection or {}),
                        }
                        # Convergence, not a second write (M1-T3 / B review
                        # P1): the dispatcher's _finish already lands these
                        # facts in its own session at terminal time; the
                        # relay writes only when the stored projection
                        # diverges — the dispatcher-interrupted recovery
                        # window. Identical facts stay read-only.
                        if projection != (recorded.projection or {}):
                            await registry.update_projection(
                                run_id,
                                workspace_id,
                                projection=projection,
                            )
                    await db.commit()
                except IntegrityError:
                    await db.rollback()
                    if await events.find_by_event_id(envelope.event_id) is None:
                        raise
            # Projection dedup must not acknowledge an undelivered callback:
            # a crash may occur after committing the read model but before
            # waking the parent. The outbox retries both using persisted facts.
            if event_type == "task_state" and workspace_id is not None:
                state = payload.get("state")
                if state in {"cancelled", "reconciliation_required"}:
                    from hecate.execution.task_dispatcher import PlatformTaskDispatcher

                    await db.commit()
                    service = PlatformTaskDispatcher(self._store, self._session_factory)._task_control(db)
                    if state == "reconciliation_required":
                        await service.converge_workflow_step_reconciliation(
                            workspace_id=workspace_id, child_ref=envelope.task_ref
                        )
                    else:
                        current = await asyncio.to_thread(self._store.get_task_state, envelope.task_ref)
                        await service._cancel_pending_workflow_child(
                            envelope.task_ref, current, workspace_id, retry_errors=True
                        )
                if state in {"cancelled", "failed", "succeeded"}:
                    # A workflow parent that reached a terminal state can no
                    # longer start its reserved steps: the reclaim sweep
                    # closes and releases the holds no child will consume.
                    # The sweep self-filters non-workflow parents, is
                    # idempotent per step, and a raise leaves the event
                    # unacknowledged so the outbox retries it durably.
                    # Platform tasks mint UUID ids; seam-level rows with
                    # foreign id shapes never carry a workflow, so they are
                    # skipped without disturbing the projection.
                    from hecate.execution.task_dispatcher import PlatformTaskDispatcher

                    try:
                        parent_task_id = uuid.UUID(str(envelope.task_ref.id))
                    except ValueError:
                        parent_task_id = None
                    if parent_task_id is not None:
                        await db.commit()
                        service = PlatformTaskDispatcher(self._store, self._session_factory)._task_control(db)
                        await service.reclaim_workflow_step_reservations(
                            workspace_id=workspace_id, parent_task_id=parent_task_id
                        )
            if event_type == "run_terminal":
                await db.commit()
                task_input = await asyncio.to_thread(self._store.get_task_input, envelope.task_ref) or {}
                from hecate.execution.task_dispatcher import PlatformTaskDispatcher

                if isinstance(task_input.get("workflow_parent"), dict):
                    dispatcher = PlatformTaskDispatcher(self._store, self._session_factory)
                    context = dispatcher._context_of(envelope.task_ref, task_input)
                    await dispatcher._issue_child_callback(db, context, payload, retry_errors=True)
                elif isinstance(task_input.get("agent_child_parent"), dict):
                    dispatcher = PlatformTaskDispatcher(self._store, self._session_factory)
                    context = dispatcher._context_of(envelope.task_ref, task_input)
                    await dispatcher._issue_agent_child_callback(db, context, payload, retry_errors=True)

    async def _resolve_workspace(self, task_ref: Any, *, retry_errors: bool = False) -> uuid.UUID | None:
        """Task attribution: the row column, then the persisted input payload."""

        try:
            record = await asyncio.to_thread(self._store.get_task_state, task_ref)
        except Exception:  # noqa: BLE001 - terminal cleanup must be retried after a read outage
            if retry_errors:
                raise
            return None
        if record is None:
            return None
        candidates = [(record.extra or {}).get("workspace_id")]
        try:
            payload = await asyncio.to_thread(self._store.get_task_input, task_ref) or {}
            candidates.append(payload.get("workspace_id"))
        except Exception:  # noqa: BLE001 - terminal cleanup needs an attributable event
            if retry_errors:
                raise
        for raw in candidates:
            if raw:
                try:
                    return uuid.UUID(str(raw))
                except ValueError:
                    continue
        return None


def stored_now() -> str:
    from datetime import UTC, datetime

    return datetime.now(UTC).isoformat()
