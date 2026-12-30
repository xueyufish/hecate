"""Quota-backed budget ledger (step7, task 4.1).

Maps the governance ``BudgetLedger`` seam onto the platform quota storage:
reservations are rows in ``quota_reservations`` (one open reservation per
``invocation_key`` via a partial unique index), settlements record usage
against the applicable quotas idempotently, and unknown outcomes hold the
reservation until reconciliation. The remaining budget is the quota limit
minus settled usage minus open (unreleased, unsettled) reservations.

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
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from hecate.models.quota import QuotaModel, QuotaReservationModel, QuotaSettlementTarget, QuotaUsageModel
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
        result = await self._db.execute(
            select(QuotaReservationModel).where(
                QuotaReservationModel.resource_type == self._resource_type,
                QuotaReservationModel.scope == self._scope,
                QuotaReservationModel.scope_id == self._workspace_id,
                QuotaReservationModel.window_type == self._window_type,
                QuotaReservationModel.released.is_(False),
                QuotaReservationModel.settled.is_(False),
                QuotaReservationModel.deleted.is_(False),
            )
        )
        return sum(row.units for row in result.scalars())

    async def _reservation(self, invocation_key: str, *, any_window: bool = False) -> QuotaReservationModel | None:
        stmt = select(QuotaReservationModel).where(
            QuotaReservationModel.invocation_key == invocation_key,
            QuotaReservationModel.resource_type == self._resource_type,
            QuotaReservationModel.scope == self._scope,
            QuotaReservationModel.scope_id == self._workspace_id,
            QuotaReservationModel.deleted.is_(False),
        )
        if not any_window:
            stmt = stmt.where(QuotaReservationModel.window_type == self._window_type)
        return (
            await self._db.execute(
                stmt.execution_options(populate_existing=True)
                .order_by(QuotaReservationModel.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()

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
                    return ReservationOutcome(ReservationStatus.RESERVED, float("inf"))
                usage = await get_or_create_quota_usage(self._db, quota)
                remaining = self._remaining_window(quota, usage.used_value, await self._open_reservations_total())
                return ReservationOutcome(ReservationStatus.RESERVED, remaining)
            return ReservationOutcome(ReservationStatus.CONFLICT, 0.0)
        if existing is not None and existing.settled:
            return ReservationOutcome(ReservationStatus.CONFLICT, 0.0)
        quota = await self._quota()
        if quota is None:
            # No quota definition for this scope: unlimited headroom.
            self._db.add(
                QuotaReservationModel(
                    invocation_key=invocation_id,
                    resource_type=self._resource_type,
                    scope=self._scope,
                    scope_id=self._workspace_id,
                    window_type=self._window_type,
                    units=float(units),
                )
            )
            await self._db.flush()
            return ReservationOutcome(ReservationStatus.RESERVED, float("inf"))
        usage = await get_or_create_quota_usage(self._db, quota)
        remaining = self._remaining_window(quota, usage.used_value, await self._open_reservations_total())
        if not _fits_in_window(units, remaining):
            return ReservationOutcome(ReservationStatus.INSUFFICIENT, remaining)
        self._db.add(
            QuotaReservationModel(
                invocation_key=invocation_id,
                resource_type=self._resource_type,
                scope=self._scope,
                scope_id=self._workspace_id,
                window_type=self._window_type,
                units=float(units),
            )
        )
        await self._db.flush()
        return ReservationOutcome(ReservationStatus.RESERVED, max(0.0, remaining - units))

    async def release(self, invocation_id: str) -> ReleaseStatus:
        if self._factory is not None:
            async with self._factory.begin() as db:
                return await self._transaction_ledger(db).release(invocation_id)
        await self._lock_scope()
        reservation = await self._reservation(invocation_id)
        if reservation is None or reservation.released or reservation.settled:
            return ReleaseStatus.NO_RESERVATION
        if reservation.unknown_hold:
            return ReleaseStatus.HELD_FOR_RECONCILIATION
        reservation.released = True
        await self._db.flush()
        return ReleaseStatus.RELEASED

    async def hold_for_reconciliation(self, invocation_id: str) -> bool:
        if self._factory is not None:
            async with self._factory.begin() as db:
                return await self._transaction_ledger(db).hold_for_reconciliation(invocation_id)
        await self._lock_scope()
        reservation = await self._reservation(invocation_id)
        if reservation is None or reservation.released or reservation.settled:
            return False
        reservation.unknown_hold = True
        await self._db.flush()
        return True

    async def settle(self, record: UsageRecord) -> SettleOutcome:
        if self._factory is not None:
            async with self._factory.begin() as db:
                return await self._transaction_ledger(db).settle(record)
        await self._lock_scope()
        reservation = await self._reservation(record.invocation_id)
        if reservation is None:
            return SettleOutcome(SettleStatus.CONFLICT, None)
        if reservation.settled and record.status is UsageStatus.UNKNOWN:
            return SettleOutcome(SettleStatus.CONFLICT, None)
        if record.status is UsageStatus.UNKNOWN:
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
            quota = await self._quota()
            if quota is None:
                reservation.settlement_target = QuotaSettlementTarget.UNMETERED
            else:
                usage = await get_or_create_quota_usage(self._db, quota)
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
        usage = await current_quota_usage(self._db, quota, datetime.now(UTC))
        used = usage.used_value if usage is not None else 0.0
        return self._remaining_window(quota, used, await self._open_reservations_total())

    async def usage_for(self, invocation_id: str) -> UsageRecord | None:
        if self._factory is not None:
            async with self._factory.begin() as db:
                return await self._transaction_ledger(db).usage_for(invocation_id)
        reservation = await self._reservation(invocation_id)
        if reservation is None or reservation.usage_status is None:
            return None
        return UsageRecord(
            invocation_id=reservation.invocation_key,
            units=round((reservation.settled_units or 0) / self._unit_scale),
            status=_status_from_record(reservation),
            detail=reservation.detail or "",
        )

    async def reservation_state(self, invocation_id: str) -> dict[str, Any] | None:
        """Read one reservation's lifecycle facts without mutating anything.

        The workflow reclaim sweep classifies a step's hold (settled / already
        released / an open hold it may close) from this record instead of
        guessing from ``usage_for``'s settle-only view.
        """

        if self._factory is not None:
            async with self._factory.begin() as db:
                return await self._transaction_ledger(db).reservation_state(invocation_id)
        reservation = await self._reservation(invocation_id)
        if reservation is None:
            return None
        return {
            "invocation_key": reservation.invocation_key,
            "units": round((reservation.units or 0.0) / self._unit_scale),
            "released": bool(reservation.released),
            "settled": bool(reservation.settled),
            "unknown_hold": bool(reservation.unknown_hold),
            "usage_status": reservation.usage_status,
        }


def _fits_in_window(units: float, remaining: float) -> bool:
    # A Float window can lose a few representable steps during subtraction.
    # A zero balance still rejects any positive reservation.
    return math.isfinite(units) and (units <= remaining or (remaining > 0 and units - remaining <= 2 * math.ulp(units)))


def _status_from_record(reservation: QuotaReservationModel) -> UsageStatus:
    return UsageStatus(reservation.usage_status or "actual")


def _period_end(now: datetime, window_type: str) -> datetime:
    return _period_bounds(window_type, now)[1]
