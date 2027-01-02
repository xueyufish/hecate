"""Quota-backed budget ledger (step7, task 4.1).

Maps the governance ``BudgetLedger`` seam onto the platform quota storage:
reservations are rows in ``quota_reservations`` (one open reservation per
tenant and ``invocation_key`` via a partial unique index), settlements record
usage against the applicable quotas idempotently, and unknown outcomes hold
the reservation until reconciliation. The remaining budget is the quota limit
minus settled usage minus open (unreleased, unsettled) reservations.

A key names a logical call. A call that failed before it was sent releases
its hold and may be reserved again, so one key can own several reservation
attempts, each identified by its row ``id`` — the ``reservation_id`` every
``RESERVED`` outcome returns. Callers that retry a key carry that identity on
the evidence they settle, and a bound report only ever writes the attempt it
names (checked against the tenant, resource, scope, window and key). A report
without a binding is written only when exactly one attempt could own it.

Usage evidence can arrive after its reservation was released. A late unknown
outcome contradicts that release, so the hold is restored and counted again;
a late trusted figure is charged to the period the budget was held in. A
report that cannot be attributed to exactly one attempt — a key that was
released and later reopened, or several released attempts — is refused as a
conflict instead of being written onto the newer row; the caller keeps the
evidence for reconciliation.

The workspace/entry switch lives at the composition layer: callers build one
ledger per (workspace, entry) scope they choose to meter.
"""

from __future__ import annotations

import hashlib
import logging
import math
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

from hecate_governance.usage import (
    BudgetLedger,
    ReleaseStatus,
    ReservationOutcome,
    ReservationStatus,
    SettleOutcome,
    SettleStatus,
    UsageRecord,
    UsageStatus,
)
from sqlalchemy import or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from hecate.models.quota import QuotaModel, QuotaReservationModel, QuotaSettlementTarget, QuotaUsageModel
from hecate.ops import quota as quota_module
from hecate.ops.quota import _period_bounds, current_quota_usage, get_or_create_quota_usage, lock_quota_workspace

logger = logging.getLogger(__name__)

# The platform's model-metered token -> cost-unit conversion for quota
# storage: every model-call settlement and every pre-allocated hold that
# shares a workspace cost window converts through this one scale. Defining
# it once keeps reservation and settlement on the same contract.
MODEL_TOKEN_UNIT_SCALE = 0.00001


class QuotaBudgetLedger(BudgetLedger):
    """Budget authority over the platform quota storage for one scope."""

    def __init__(
        self,
        db: AsyncSession,
        *,
        workspace_id: uuid.UUID,
        resource_type: str = "cost",
        scope: str = "workspace",
        window_type: str = "monthly",
        session_factory: async_sessionmaker | None = None,
        unit_scale: float = 1.0,
    ) -> None:
        self._factory = session_factory
        self._unit_scale = unit_scale
        self._db = db
        self._workspace_id = workspace_id
        self._resource_type = resource_type
        self._scope = scope
        self._window_type = window_type

    def _transaction_ledger(self, db: AsyncSession) -> QuotaBudgetLedger:
        return QuotaBudgetLedger(
            db,
            workspace_id=self._workspace_id,
            resource_type=self._resource_type,
            scope=self._scope,
            window_type=self._window_type,
            unit_scale=self._unit_scale,
        )

    @asynccontextmanager
    async def locked_scope(self) -> AsyncIterator[QuotaBudgetLedger]:
        """Hold the quota scope across recovery reads and release."""
        if self._factory is not None:
            async with self._factory.begin() as db:
                ledger = self._transaction_ledger(db)
                await ledger._lock_scope()
                yield ledger
        else:
            try:
                await self._lock_scope()
                yield self
                await self._db.commit()
            except BaseException:
                await self._db.rollback()
                raise

    async def _lock_scope(self) -> None:
        await lock_quota_workspace(self._db, self._workspace_id)
        # Retain the ledger's scope lock for transactions from older workers.
        if self._db.get_bind().dialect.name == "postgresql":
            identity = f"quota:{self._resource_type}:{self._scope}:{self._workspace_id}:{self._window_type}"
            lock_id = int.from_bytes(hashlib.sha256(identity.encode()).digest()[:8], signed=True)
            await self._db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_id})
            # Existing callers can pin a quota row before dispatch. Observe that
            # lock after the advisory keys without rewriting the definition.
            await self._db.execute(
                select(QuotaModel.id)
                .where(
                    QuotaModel.workspace_id == self._workspace_id,
                    QuotaModel.resource_type == self._resource_type,
                    QuotaModel.scope == self._scope,
                    QuotaModel.scope_id == self._workspace_id,
                    QuotaModel.window_type == self._window_type,
                )
                .order_by(QuotaModel.id)
                .with_for_update()
            )

    async def _quota(self) -> QuotaModel | None:
        result = await self._db.execute(
            select(QuotaModel)
            .where(
                QuotaModel.resource_type == self._resource_type,
                QuotaModel.scope == self._scope,
                QuotaModel.scope_id == self._workspace_id,
                QuotaModel.workspace_id == self._workspace_id,
                QuotaModel.window_type == self._window_type,
                QuotaModel.enabled.is_(True),
                QuotaModel.deleted.is_(False),
            )
            .order_by(QuotaModel.created_at, QuotaModel.id)
            .limit(1)
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def _open_reservations_total(self) -> float:
        # Rows written before the hold invariant may still say both released
        # and held; an unknown outcome always keeps its budget until trusted
        # usage closes it, so they count like any other open reservation.
        result = await self._db.execute(
            select(QuotaReservationModel).where(
                QuotaReservationModel.resource_type == self._resource_type,
                QuotaReservationModel.scope == self._scope,
                QuotaReservationModel.scope_id == self._workspace_id,
                QuotaReservationModel.window_type == self._window_type,
                QuotaReservationModel.settled.is_(False),
                or_(QuotaReservationModel.released.is_(False), QuotaReservationModel.unknown_hold.is_(True)),
                QuotaReservationModel.deleted.is_(False),
            )
        )
        return sum(row.units for row in result.scalars())

    async def _attempts(self, invocation_key: str, *, any_window: bool = False) -> list[QuotaReservationModel]:
        """Return every live row for the key, newest first.

        Creation stamps carry whole seconds on SQLite and one value per
        PostgreSQL transaction, so ``id`` breaks ties; which attempt a report
        or a reader belongs to is decided by state, never by this order.
        """
        stmt = select(QuotaReservationModel).where(
            QuotaReservationModel.invocation_key == invocation_key,
            QuotaReservationModel.resource_type == self._resource_type,
            QuotaReservationModel.scope == self._scope,
            QuotaReservationModel.scope_id == self._workspace_id,
            QuotaReservationModel.deleted.is_(False),
        )
        if not any_window:
            stmt = stmt.where(QuotaReservationModel.window_type == self._window_type)
        return list(
            await self._db.scalars(
                stmt.execution_options(populate_existing=True).order_by(
                    QuotaReservationModel.created_at.desc(), QuotaReservationModel.id.desc()
                )
            )
        )

    @staticmethod
    def _by_state(
        rows: list[QuotaReservationModel],
    ) -> tuple[list[QuotaReservationModel], list[QuotaReservationModel], list[QuotaReservationModel]]:
        """Split attempts into ``(live, settled, released)`` and keep their order."""
        live: list[QuotaReservationModel] = []
        settled: list[QuotaReservationModel] = []
        released: list[QuotaReservationModel] = []
        for row in rows:
            if row.settled:
                settled.append(row)
            elif row.released:
                released.append(row)
            else:
                live.append(row)
        return live, settled, released

    async def _reservation(self, invocation_key: str, *, any_window: bool = False) -> QuotaReservationModel | None:
        """The attempt that owns the key for readers: live, else settled, else newest released."""
        live, settled, released = self._by_state(await self._attempts(invocation_key, any_window=any_window))
        if live:
            return live[0]
        if settled:
            return settled[0]
        return released[0] if released else None

    @staticmethod
    def _select(
        live: list[QuotaReservationModel], settled: list[QuotaReservationModel], released: list[QuotaReservationModel]
    ) -> tuple[QuotaReservationModel | None, bool]:
        """Choose the one attempt an unbound report describes from the key's rows.

        Returns ``(row, ambiguous)``. The live attempt — unreleased and
        unsettled — owns the key, but only while no earlier attempt exists:
        a released or settled sibling could equally have produced the report,
        and "the only open row" is not evidence of ownership. Otherwise the
        single settled attempt, or a single released attempt (the one a late
        report describes), is unambiguous. ``ambiguous`` marks a report that
        could belong to more than one attempt, and ``None`` means no attempt
        exists. Both must be refused rather than guessed: writing a released
        attempt's evidence onto a reopened key would either free or freeze
        the wrong budget, and revising a settled sibling would charge the
        wrong call.
        """
        if live:
            return live[0], bool(settled or released)
        if settled:
            return (settled[0], False) if len(settled) == 1 and not released else (None, True)
        if len(released) == 1:
            return released[0], False
        return None, bool(released)

    @staticmethod
    def _bound(
        rows: list[QuotaReservationModel], reservation_id: str
    ) -> tuple[QuotaReservationModel | None, list[QuotaReservationModel]]:
        """Resolve a bound report's attempt from the key's already-scoped rows.

        Returns ``(row, other_live)``: the attempt whose ``id`` is the
        binding, plus the live attempts other than it. ``_attempts`` has
        already restricted ``rows`` to this tenant, resource, scope, window
        and key, so a row found here belongs to the binding's scope; an
        identifier that is not a UUID or names none of the rows resolves to
        ``None`` and is never relaxed into a key lookup.
        """
        try:
            row_id = uuid.UUID(str(reservation_id))
        except ValueError:
            return None, []
        live, _settled, _released = QuotaBudgetLedger._by_state(rows)
        for row in rows:
            if row.id == row_id:
                return row, [other for other in live if other.id != row_id]
        return None, []

    async def attempt_states(self, invocation_id: str) -> list[dict[str, Any]]:
        """Read every attempt of a key without mutating anything.

        Each entry is the :meth:`reservation_state` view of one attempt plus
        its ``reservation_id`` — the identity a caller carries from the
        ``RESERVED`` outcome to the evidence it settles. The order is the
        ledger's reading order only: creation stamps tie within a second, so
        callers identify an attempt by its ``reservation_id`` and its state,
        never by position.
        """
        if self._factory is not None:
            async with self._factory.begin() as db:
                return await self._transaction_ledger(db).attempt_states(invocation_id)
        return [{**self._state_of(row), "reservation_id": str(row.id)} for row in await self._attempts(invocation_id)]

    def _remaining_window(self, quota: QuotaModel, used: float, open_holds: float) -> float:
        return max(0.0, quota.limit_value - used - open_holds)

    async def reserve(
        self, invocation_id: str, units: int, *, guard: Callable[[], Awaitable[None]] | None = None
    ) -> ReservationOutcome:
        if self._factory is not None:
            async with self._factory.begin() as db:
                return await self._transaction_ledger(db).reserve(invocation_id, units, guard=guard)
        await self._lock_scope()
        if guard is not None:
            await guard()
        if units < 0:
            raise ValueError("reservation units must be non-negative")
        units = units * self._unit_scale
        existing = await self._reservation(invocation_id, any_window=True)
        if existing is not None and existing.window_type != self._window_type:
            return ReservationOutcome(ReservationStatus.CONFLICT, 0.0)
        if existing is not None and not existing.released and not existing.settled:
            if existing.units == units:
                quota = await self._quota()
                if quota is None:
                    return ReservationOutcome(ReservationStatus.RESERVED, float("inf"), str(existing.id))
                usage = await get_or_create_quota_usage(self._db, quota)
                remaining = self._remaining_window(quota, usage.used_value, await self._open_reservations_total())
                return ReservationOutcome(ReservationStatus.RESERVED, remaining, str(existing.id))
            return ReservationOutcome(ReservationStatus.CONFLICT, 0.0)
        if existing is not None and existing.settled:
            return ReservationOutcome(ReservationStatus.CONFLICT, 0.0)
        quota = await self._quota()
        row = QuotaReservationModel(
            invocation_key=invocation_id,
            resource_type=self._resource_type,
            scope=self._scope,
            scope_id=self._workspace_id,
            window_type=self._window_type,
            units=float(units),
        )
        if quota is None:
            # No quota definition for this scope: unlimited headroom.
            self._db.add(row)
            await self._db.flush()
            return ReservationOutcome(ReservationStatus.RESERVED, float("inf"), str(row.id))
        usage = await get_or_create_quota_usage(self._db, quota)
        remaining = self._remaining_window(quota, usage.used_value, await self._open_reservations_total())
        if not _fits_in_window(units, remaining):
            return ReservationOutcome(ReservationStatus.INSUFFICIENT, remaining)
        self._db.add(row)
        await self._db.flush()
        return ReservationOutcome(ReservationStatus.RESERVED, max(0.0, remaining - units), str(row.id))

    async def _attempt(
        self, invocation_id: str, reservation_id: str | None
    ) -> tuple[QuotaReservationModel | None, bool, list[QuotaReservationModel]]:
        """Load the attempt an operation on ``invocation_id`` acts on.

        Returns ``(row, ambiguous, other_live)``. A bound operation names its
        attempt by ``reservation_id`` and is never ambiguous; ``other_live``
        are the live attempts besides it, which a restored hold must not
        join while the one-open-reservation rule stands. An unbound
        operation is placed by :meth:`_select`.
        """
        rows = await self._attempts(invocation_id)
        if reservation_id is not None:
            row, other_live = self._bound(rows, reservation_id)
            return row, False, other_live
        live, settled, released = self._by_state(rows)
        row, ambiguous = self._select(live, settled, released)
        return row, ambiguous, live[1:]

    async def release(self, invocation_id: str, *, reservation_id: str | None = None) -> ReleaseStatus:
        if self._factory is not None:
            async with self._factory.begin() as db:
                return await self._transaction_ledger(db).release(invocation_id, reservation_id=reservation_id)
        await self._lock_scope()
        reservation, _ambiguous, _other_live = await self._attempt(invocation_id, reservation_id)
        if reservation is None or reservation.settled:
            return ReleaseStatus.NO_RESERVATION
        if reservation.unknown_hold:
            # Clear a pre-invariant "released yet held" row; the hold stays.
            reservation.released = False
            await self._db.flush()
            return ReleaseStatus.HELD_FOR_RECONCILIATION
        if reservation.released:
            return ReleaseStatus.NO_RESERVATION
        reservation.released = True
        await self._db.flush()
        return ReleaseStatus.RELEASED

    async def hold_for_reconciliation(self, invocation_id: str, *, reservation_id: str | None = None) -> bool:
        if self._factory is not None:
            async with self._factory.begin() as db:
                return await self._transaction_ledger(db).hold_for_reconciliation(
                    invocation_id, reservation_id=reservation_id
                )
        await self._lock_scope()
        reservation, ambiguous, other_live = await self._attempt(invocation_id, reservation_id)
        if reservation is None or reservation.settled or ambiguous:
            return False
        if reservation.released and other_live:
            # The hold can only be restored while no newer attempt owns the key.
            return False
        # An unknown outcome for a released attempt restores its hold, the
        # same way a late unknown settlement does.
        reservation.released = False
        reservation.unknown_hold = True
        await self._db.flush()
        return True

    async def settle(self, record: UsageRecord) -> SettleOutcome:
        if self._factory is not None:
            async with self._factory.begin() as db:
                return await self._transaction_ledger(db).settle(record)
        await self._lock_scope()
        reservation, ambiguous, other_live = await self._attempt(record.invocation_id, record.reservation_id)
        if reservation is None:
            if record.reservation_id is not None:
                logger.warning(
                    "Quota settlement binding does not resolve in this scope: key=%s reservation=%s",
                    record.invocation_id,
                    record.reservation_id,
                )
            return SettleOutcome(SettleStatus.CONFLICT, None)
        if record.status is UsageStatus.UNKNOWN:
            if ambiguous or reservation.settled or (reservation.released and other_live):
                # An established charge never regresses to unknown, a report
                # that could describe a reopened key is not written, and a
                # released attempt's hold is not restored beside a newer one.
                return SettleOutcome(SettleStatus.CONFLICT, None)
            # The outcome is unknown: the full estimate stays on hold. When
            # the attempt had been released, that release is withdrawn.
            reservation.released = False
            reservation.unknown_hold = True
            reservation.usage_status = record.status.value
            reservation.detail = record.detail
            await self._db.flush()
            return SettleOutcome(SettleStatus.SETTLED, record)
        units = record.units * self._unit_scale
        if not math.isfinite(units) or units < 0:
            return SettleOutcome(SettleStatus.CONFLICT, None)
        if reservation.settled:
            if reservation.settled_units == units and reservation.usage_status == record.status.value:
                return SettleOutcome(SettleStatus.IDEMPOTENT_CONFIRMED, record)
            problem = await self._revise_usage(reservation, units)
            if problem is not None:
                logger.warning("Quota settlement revision requires reconciliation: %s", problem)
                return SettleOutcome(SettleStatus.CONFLICT, None)
            status = SettleStatus.REVISED
        else:
            if ambiguous:
                # Evidence that could belong to an earlier attempt is kept by
                # its caller for reconciliation rather than charged to this one.
                logger.warning(
                    "Quota settlement requires reconciliation: ambiguous attempt key=%s units=%s status=%s",
                    record.invocation_id,
                    record.units,
                    record.status.value,
                )
                return SettleOutcome(SettleStatus.CONFLICT, None)
            usage, problem = await self._first_settlement_usage(reservation)
            if problem is not None:
                logger.warning("Quota settlement requires reconciliation: %s", problem)
                return SettleOutcome(SettleStatus.CONFLICT, None)
            if usage is None:
                reservation.settlement_target = QuotaSettlementTarget.UNMETERED
            else:
                usage.used_value += units
                usage.last_updated = datetime.now(UTC)
                reservation.settled_usage_id = usage.id
                reservation.settlement_target = QuotaSettlementTarget.APPLIED
            status = SettleStatus.SETTLED

        reservation.settled = True
        reservation.settled_units = float(units)
        reservation.unknown_hold = False
        reservation.usage_status = record.status.value
        reservation.detail = record.detail
        await self._db.flush()
        return SettleOutcome(status, record)

    async def _first_settlement_usage(
        self, reservation: QuotaReservationModel
    ) -> tuple[QuotaUsageModel | None, str | None]:
        """Locate the usage row a first settlement charges.

        Returns ``(row, None)``, ``(None, None)`` for an unmetered scope, or
        ``(None, reason)`` when no trusted row exists. An open reservation
        charges the current window. A reservation that was released or
        reported unknown is settled by reconciliation: its usage belongs to
        the window the budget was held in, which may already have closed, and
        is charged to that window's row — never to the current one.
        """
        quota = await self._quota()
        if quota is None:
            return None, None
        if not (reservation.released or reservation.unknown_hold):
            return await get_or_create_quota_usage(self._db, quota), None
        # Read the active window through the clock that stamps new usage rows,
        # and only materialize it when this settlement actually charges it.
        now = quota_module.datetime.now(UTC)
        current = await current_quota_usage(self._db, quota, now)
        current_start = (
            _utc(current.period_start) if current is not None else _utc(_period_bounds(quota.window_type, now)[0])
        )
        period_start, period_end = (
            _utc(bound) for bound in _period_bounds(quota.window_type, _utc(reservation.created_at))
        )
        # A stamp inside the current window, or ahead of it because the
        # database clock runs past the application's, still is this window.
        if not period_start < current_start:
            return (current if current is not None else await get_or_create_quota_usage(self._db, quota)), None
        original = await self._db.scalar(
            select(QuotaUsageModel)
            .where(
                QuotaUsageModel.quota_id == quota.id,
                QuotaUsageModel.workspace_id == self._workspace_id,
                QuotaUsageModel.period_start == period_start,
                QuotaUsageModel.period_end == period_end,
                QuotaUsageModel.deleted.is_(False),
            )
            .with_for_update(of=QuotaUsageModel)
            .execution_options(populate_existing=True)
        )
        if original is None:
            return None, "original_period_missing"
        return original, None

    async def _revise_usage(self, reservation: QuotaReservationModel, units: float) -> str | None:
        previous = reservation.settled_units
        if previous is None or not math.isfinite(previous) or previous < 0:
            return "invalid_prior_units"
        if reservation.settlement_target == QuotaSettlementTarget.UNMETERED:
            return None if reservation.settled_usage_id is None else "inconsistent_unmetered_target"
        if reservation.settlement_target == QuotaSettlementTarget.RESET:
            return "usage_was_reset"
        if reservation.settlement_target != QuotaSettlementTarget.APPLIED or reservation.settled_usage_id is None:
            return "unattributed_settlement"

        usage = await self._db.scalar(
            select(QuotaUsageModel)
            .join(QuotaModel, QuotaUsageModel.quota_id == QuotaModel.id)
            .where(
                QuotaUsageModel.id == reservation.settled_usage_id,
                QuotaUsageModel.workspace_id == self._workspace_id,
                QuotaUsageModel.deleted.is_(False),
                QuotaUsageModel.period_start < QuotaUsageModel.period_end,
                QuotaModel.workspace_id == self._workspace_id,
                QuotaModel.scope_id == reservation.scope_id,
                QuotaModel.resource_type == reservation.resource_type,
                QuotaModel.scope == reservation.scope,
                QuotaModel.window_type == reservation.window_type,
                QuotaModel.deleted.is_(False),
            )
            .with_for_update(of=QuotaUsageModel)
            .execution_options(populate_existing=True)
        )
        if usage is None:
            return "invalid_usage_target"

        unrelated_usage = usage.used_value - previous
        # Subtraction can leave a tiny negative value when prior charges were
        # accumulated as floats. A substantive shortfall means the old debit
        # cannot be accounted for on this row.
        if not math.isfinite(unrelated_usage) or unrelated_usage < -2 * math.ulp(previous):
            return "unaccounted_prior_usage"
        if units != previous:
            revised = max(0.0, unrelated_usage) + units
            if not math.isfinite(revised):
                return "invalid_usage_total"
            usage.used_value = revised
            usage.last_updated = datetime.now(UTC)
        return None

    async def can_reserve_units(self, units: int) -> bool:
        """Read whether the quota has headroom for the reservation's input meter units."""
        if units < 0:
            raise ValueError("reservation units must be non-negative")
        return _fits_in_window(units * self._unit_scale, await self.remaining())

    async def remaining(self) -> float:
        if self._factory is not None:
            async with self._factory.begin() as db:
                return await self._transaction_ledger(db).remaining()
        await self._lock_scope()
        quota = await self._quota()
        if quota is None:
            return float("inf")
        usage = await current_quota_usage(self._db, quota, quota_module.datetime.now(UTC))
        used = usage.used_value if usage is not None else 0.0
        return self._remaining_window(quota, used, await self._open_reservations_total())

    async def _read_attempt(self, invocation_id: str, reservation_id: str | None) -> QuotaReservationModel | None:
        """The row a reader sees: the bound attempt, else the attempt that owns the key."""
        if reservation_id is None:
            return await self._reservation(invocation_id)
        return self._bound(await self._attempts(invocation_id), reservation_id)[0]

    async def usage_for(self, invocation_id: str, *, reservation_id: str | None = None) -> UsageRecord | None:
        if self._factory is not None:
            async with self._factory.begin() as db:
                return await self._transaction_ledger(db).usage_for(invocation_id, reservation_id=reservation_id)
        reservation = await self._read_attempt(invocation_id, reservation_id)
        if reservation is None or reservation.usage_status is None:
            return None
        return UsageRecord(
            invocation_id=reservation.invocation_key,
            units=round((reservation.settled_units or 0) / self._unit_scale),
            status=_status_from_record(reservation),
            detail=reservation.detail or "",
        )

    async def reservation_state(
        self, invocation_id: str, *, reservation_id: str | None = None
    ) -> dict[str, Any] | None:
        """Read one reservation's lifecycle facts without mutating anything.

        The workflow reclaim sweep classifies a step's hold (settled / already
        released / an open hold it may close) from this record instead of
        guessing from ``usage_for``'s settle-only view. Without a binding the
        record is the attempt that owns the key; with one it is exactly that
        attempt.
        """

        if self._factory is not None:
            async with self._factory.begin() as db:
                return await self._transaction_ledger(db).reservation_state(
                    invocation_id, reservation_id=reservation_id
                )
        reservation = await self._read_attempt(invocation_id, reservation_id)
        if reservation is None:
            return None
        return self._state_of(reservation)

    def _state_of(self, reservation: QuotaReservationModel) -> dict[str, Any]:
        return {
            "invocation_key": reservation.invocation_key,
            "units": round((reservation.units or 0.0) / self._unit_scale),
            "released": bool(reservation.released),
            "settled": bool(reservation.settled),
            "unknown_hold": bool(reservation.unknown_hold),
            "usage_status": reservation.usage_status,
        }


def _utc(value: datetime) -> datetime:
    """Read a timestamp as UTC.

    SQLite hands back naive stamps for tz-aware columns while a usage row
    created moments ago is still aware; comparing the two must not fail.
    """
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _fits_in_window(units: float, remaining: float) -> bool:
    # A Float window can lose a few representable steps during subtraction.
    # A zero balance still rejects any positive reservation.
    return math.isfinite(units) and (units <= remaining or (remaining > 0 and units - remaining <= 2 * math.ulp(units)))


def _status_from_record(reservation: QuotaReservationModel) -> UsageStatus:
    return UsageStatus(reservation.usage_status or "actual")


def _period_end(now: datetime, window_type: str) -> datetime:
    return _period_bounds(window_type, now)[1]
