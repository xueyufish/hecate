"""PostgreSQL-backed EventStore — durable append-only event log.

Provides :class:`PostgresEventStore` implementing the engine-layer ``EventStore``
ABC via SQLAlchemy ORM writes to the ``events`` table (defined in
:mod:`hecate.studio.event_state.models`).

PostgreSQL is the **durable source of truth** for execution events. Every
successful ``append`` MUST result in a durably committed row; any SQLAlchemy
exception during append or read is propagated to the caller.

Key design:

- Uses the project's existing ``async_session_factory`` from
  ``hecate.core.database`` so the store inherits the same connection pool,
  async driver, and PG dialect handling as the rest of the codebase.
- ``append`` serializes version allocation with a per-session transaction
  advisory lock before reading ``MAX(version)``. Its two-integer key space
  is disjoint from the outer recovery claim's bigint key space.
- ``(session_id, version)`` is the final defense against version collisions;
  conflicts are checked before commit and retried as a whole transaction.
- ``org_id`` / ``user_id`` are operational columns populated via an optional
  ``tenant_context_provider`` closure; they enable GDPR deletes and
  per-tenant retention queries but are NOT part of the ABC contract.

Recovery lock and version-allocation lock have separate lifecycles so a
claim can append durable events through another pooled connection.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncGenerator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Any

from hecate_governance.secrets import redact_plaintext_secrets
from hecate_runtime.eventstore import Event, EventStore, EventVersionConflictError
from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from hecate.studio.event_state.models import EventModel

logger = logging.getLogger(__name__)

TenantContextProvider = Callable[[], tuple[uuid.UUID, uuid.UUID] | None]


def _session_lock_int(session_id: uuid.UUID | str) -> int:
    """Advisory-lock integer for one session identity.

    Execution contexts carry the session key as its canonical string
    form (the same identity the append/resolve queries accept); the
    advisory locks only need that identity's integer.
    """
    if not isinstance(session_id, uuid.UUID):
        session_id = uuid.UUID(str(session_id))
    return session_id.int


@contextmanager
def _null_span() -> Iterator[None]:
    yield None


def _get_tracer() -> Any:
    try:
        from opentelemetry import trace
    except ImportError:  # pragma: no cover — opentelemetry is a hard dependency
        return None
    return trace.get_tracer(__name__)


class PostgresEventStore(EventStore):
    """``EventStore`` implementation backed by the ``events`` PG table.

    Uses transaction advisory locks to serialize per-session appends and
    propagates SQLAlchemy exceptions so callers can decide retry behavior.
    ``acquire_event_lock`` is a transaction-scoped ``pg_advisory_xact_lock``
    per session: row locking inside ``append`` serializes single appends
    but not check-then-act sequences across several appends.
    """

    def __init__(
        self,
        async_session_factory: async_sessionmaker,
        tenant_context_provider: TenantContextProvider | None = None,
        max_append_retries: int = 1,
    ) -> None:
        self._async_session_factory = async_session_factory
        self._tenant_context_provider = tenant_context_provider
        self._max_append_retries = max_append_retries

    @asynccontextmanager
    async def acquire_event_lock(
        self,
        session_id: uuid.UUID,
        *,
        timeout_ms: int = 30000,
    ) -> AsyncGenerator[None, None]:
        """Transaction-scoped advisory key lock for read-modify-write spans.

        The per-session version-allocation lock inside ``append``
        serializes single appends, but not check-then-act sequences (e.g.
        the tool recovery claim: resolve state, then append TOOL_CALL).
        The transaction releases the lock on every exit path, before the
        physical connection returns to the pool. A local lock timeout
        bounds acquisition without changing the pooled connection's settings.
        """
        if timeout_ms <= 0:
            raise ValueError("timeout_ms must be positive")
        lock_key = _session_lock_int(session_id) & ((1 << 63) - 1)
        async with self._async_session_factory() as session, session.begin():
            await session.execute(
                text("SELECT set_config('lock_timeout', :timeout, true)"),
                {"timeout": f"{timeout_ms}ms"},
            )
            await session.execute(
                text("SELECT pg_advisory_xact_lock(:lock_key)"),
                {"lock_key": lock_key},
            )
            yield

    async def append(self, event: Event) -> uuid.UUID:
        """Persist ``event`` with a per-session monotonic ``version`` assigned server-side.

        Concurrency contract: a transaction advisory lock serializes version
        allocation, including the first append to an empty session. The
        ``INSERT ... ON CONFLICT DO NOTHING`` is the last-line defense; if it
        still hits a conflict (extremely rare race), the whole append is
        retried up to ``max_append_retries`` times, then raises
        :class:`EventVersionConflictError`.

        Returns:
            The UUID of the persisted event (same as ``event.id``).
        """
        org_id: uuid.UUID | None = None
        user_id: uuid.UUID | None = None
        if self._tenant_context_provider is not None:
            tenant = self._tenant_context_provider()
            if tenant is not None:
                org_id, user_id = tenant

        payload_dict: dict[str, Any] = dict(event.payload) if event.payload else {}
        # M1-T5a: the durable event log persists zero plaintext credentials —
        # detected plaintext is stored as secret_ref references.
        payload_dict, _findings = redact_plaintext_secrets(payload_dict)

        tracer = _get_tracer()
        cm = tracer.start_as_current_span("event_store.append") if tracer is not None else _null_span()
        with cm as span:
            last_exc: Exception | None = None
            for _attempt in range(self._max_append_retries + 1):
                try:
                    event_id = await self._append_one(event, org_id, user_id, payload_dict)
                    if span is not None:
                        span.set_attributes(
                            {
                                "event.session_id": str(event.session_id),
                                "event.event_type": str(event.event_type),
                                "event.backend": "postgres",
                            }
                        )
                    logger.info(
                        "event_store_append",
                        extra={
                            "event.session_id": str(event.session_id),
                            "event.event_type": str(event.event_type),
                            "event.backend": "postgres",
                        },
                    )
                    return event_id
                except EventVersionConflictError as exc:
                    last_exc = exc
                    continue
            if last_exc is None:  # pragma: no cover — loop runs at least once
                raise RuntimeError("unreachable: last_exc must be set after loop")
            if span is not None:
                span.record_exception(last_exc)
            raise last_exc

    async def _append_one(
        self,
        event: Event,
        org_id: uuid.UUID | None,
        user_id: uuid.UUID | None,
        payload_dict: dict[str, Any],
    ) -> uuid.UUID:
        async with self._async_session_factory() as session:
            await self._acquire_append_lock(session, event.session_id)
            lock_stmt = select(func.max(EventModel.version)).where(EventModel.session_id == event.session_id)
            result = await session.execute(lock_stmt)
            current_max = result.scalar_one()
            next_version = (current_max or 0) + 1

            insert_stmt = (
                pg_insert(EventModel)
                .values(
                    session_id=event.session_id,
                    version=next_version,
                    id=event.id,
                    superstep=event.superstep,
                    event_type=str(event.event_type),
                    node_id=event.node_id,
                    trace_id=event.trace_id,
                    payload=payload_dict,
                    org_id=org_id,
                    user_id=user_id,
                )
                .on_conflict_do_nothing(index_elements=["session_id", "version"])
            )
            insert_result = await session.execute(insert_stmt)
            if insert_result.rowcount == 0:
                raise EventVersionConflictError(event.session_id, next_version)
            await session.commit()
            return event.id

    @staticmethod
    async def _acquire_append_lock(session: AsyncSession, session_id: uuid.UUID) -> None:
        """Serialize version allocation independently from outer claim locks."""
        # PostgreSQL's two-integer key space is disjoint from its bigint
        # claim keys; append uses another connection inside a claim section.
        await session.execute(
            text("SELECT pg_advisory_xact_lock(:namespace, :session_key)"),
            {"namespace": 0x48454341, "session_key": _session_lock_int(session_id) & ((1 << 31) - 1)},
        )

    async def append_batch(self, events: list[Event]) -> list[uuid.UUID]:
        """Persist a list of events in a single transaction with batch-internal order preserved.

        Acquires version-allocation locks in key order, assigns per-session
        versions in input order, and inserts all rows in one INSERT statement
        (PG-specific multi-row VALUES). Any version collision raises
        :class:`EventVersionConflictError` after the configured retries.

        Args:
            events: Ordered list of events to persist.

        Returns:
            UUIDs of the persisted events in input order.
        """
        if not events:
            return []
        org_id: uuid.UUID | None = None
        user_id: uuid.UUID | None = None
        if self._tenant_context_provider is not None:
            tenant = self._tenant_context_provider()
            if tenant is not None:
                org_id, user_id = tenant

        rows: list[dict[str, Any]] = []
        for event in events:
            rows.append(
                {
                    "session_id": event.session_id,
                    "id": event.id,
                    "superstep": event.superstep,
                    "event_type": str(event.event_type),
                    "node_id": event.node_id,
                    "trace_id": event.trace_id,
                    # M1-T5a: zero-plaintext-credential guard on batch writes.
                    "payload": redact_plaintext_secrets(dict(event.payload) if event.payload else {})[0],
                    "org_id": org_id,
                    "user_id": user_id,
                }
            )

        tracer = _get_tracer()
        cm = tracer.start_as_current_span("event_store.append_batch") if tracer is not None else _null_span()
        with cm as span:
            last_exc: Exception | None = None
            for _attempt in range(self._max_append_retries + 1):
                try:
                    async with self._async_session_factory() as session:
                        versions: dict[uuid.UUID, int] = {}
                        session_ids = sorted(
                            {event.session_id for event in events},
                            key=lambda sid: _session_lock_int(sid) & ((1 << 31) - 1),
                        )
                        for session_id in session_ids:
                            await self._acquire_append_lock(session, session_id)
                        for session_id in session_ids:
                            result = await session.execute(
                                select(func.max(EventModel.version)).where(EventModel.session_id == session_id)
                            )
                            versions[session_id] = result.scalar_one() or 0
                        for row in rows:
                            versions[row["session_id"]] += 1
                            row["version"] = versions[row["session_id"]]

                        insert_stmt = (
                            pg_insert(EventModel)
                            .values(rows)
                            .on_conflict_do_nothing(index_elements=["session_id", "version"])
                        )
                        insert_result = await session.execute(insert_stmt)
                        if insert_result.rowcount != len(rows):
                            raise EventVersionConflictError(events[0].session_id, rows[0]["version"])
                        await session.commit()

                        if span is not None:
                            span.set_attributes(
                                {
                                    "event.session_id": str(events[0].session_id),
                                    "event.batch_size": len(rows),
                                    "event.backend": "postgres",
                                }
                            )
                        return [row["id"] for row in rows]
                except EventVersionConflictError as exc:
                    last_exc = exc
                    continue
            if last_exc is None:
                raise RuntimeError("unreachable: last_exc must be set after loop")
            if span is not None:
                span.record_exception(last_exc)
            raise last_exc

    async def get_events(
        self,
        session_id: uuid.UUID,
        from_version: int = 0,
    ) -> list[Event]:
        async with self._async_session_factory() as session:
            stmt = (
                select(EventModel)
                .where(
                    EventModel.session_id == session_id,
                    EventModel.version >= from_version,
                )
                .order_by(EventModel.version.asc())
            )
            result = await session.execute(stmt)
            rows = result.scalars().all()
        return [_row_to_event(row) for row in rows]

    async def replay(
        self,
        session_id: uuid.UUID,
        from_version: int = 0,
    ) -> AsyncGenerator[Event, None]:
        events = await self.get_events(session_id, from_version)
        for event in events:
            yield event

    async def get_version(self, session_id: uuid.UUID) -> int:
        async with self._async_session_factory() as session:
            stmt = select(func.max(EventModel.version)).where(EventModel.session_id == session_id)
            result = await session.execute(stmt)
            current_max = result.scalar_one()
        return current_max or 0


def _row_to_event(row: EventModel) -> Event:
    """Reconstruct an engine-layer ``Event`` from an ORM row.

    ``event_type`` is stored as a string and re-converted to ``EventType``;
    unknown string values fall back to ``EventType.CUSTOM`` so future event
    types do not break reads of historical rows.
    """
    from hecate_runtime.eventstore import EventType

    try:
        event_type = EventType(row.event_type)
    except ValueError:
        event_type = EventType.CUSTOM

    return Event(
        session_id=row.session_id,
        superstep=row.superstep,
        event_type=event_type,
        node_id=row.node_id,
        id=row.id,
        payload=dict(row.payload) if row.payload else {},
        trace_id=row.trace_id,
        version=row.version,
    )
