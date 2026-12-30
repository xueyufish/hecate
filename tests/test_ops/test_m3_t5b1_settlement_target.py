"""Regression coverage for revising the usage charged by a quota reservation."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from hecate_governance.usage import ReservationStatus, SettleStatus, UsageRecord, UsageStatus
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.models.quota import QuotaReservationModel, QuotaSettlementTarget, QuotaUsageModel
from hecate.ops import quota as quota_module
from hecate.ops.budget_reservations import QuotaBudgetLedger
from hecate.ops.quota import QuotaService
from scripts.m3_t5b1.settlement_reconciliation import reconciliation_rows


@pytest.fixture
def period_clock(monkeypatch: pytest.MonkeyPatch):
    """Move the usage clock across periods without changing the settlement path."""

    class Clock(datetime):
        instant = datetime(2026, 11, 30, 23, 59, 59, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.instant

    monkeypatch.setattr(quota_module, "datetime", Clock)
    return Clock


async def _create_quota(db: AsyncSession, workspace, *, window: str = "monthly"):
    return await QuotaService(db, workspace).create_quota(
        name="Settlement quota",
        resource_type="cost",
        scope="workspace",
        scope_id=workspace,
        limit_value=100,
        window_type=window,
    )


async def _usage(db: AsyncSession, quota_id) -> list[float]:
    return list(
        await db.scalars(
            select(QuotaUsageModel.used_value)
            .where(QuotaUsageModel.quota_id == quota_id)
            .order_by(QuotaUsageModel.period_start)
        )
    )


async def test_late_revisions_preserve_other_periods(db_session: AsyncSession, period_clock) -> None:
    """Revise November's charge twice while preserving December's separate use."""
    workspace = uuid4()
    quota = await _create_quota(db_session, workspace)
    ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
    assert (await ledger.reserve("late", 5)).status is ReservationStatus.RESERVED
    assert (await ledger.settle(UsageRecord("late", 4, UsageStatus.ESTIMATED))).status is SettleStatus.SETTLED

    period_clock.instant = datetime(2026, 12, 1, tzinfo=UTC)
    await QuotaService(db_session, workspace).record_usage("cost", "workspace", workspace, "monthly", 7)
    revised = await ledger.settle(UsageRecord("late", 2, UsageStatus.ACTUAL))
    assert revised.status is SettleStatus.REVISED
    assert await _usage(db_session, quota.id) == [2, 7]

    period_clock.instant = datetime(2027, 1, 1, tzinfo=UTC)
    final = UsageRecord("late", 6, UsageStatus.ACTUAL, "confirmed")
    assert (await ledger.settle(final)).status is SettleStatus.REVISED
    assert (await ledger.settle(final)).status is SettleStatus.IDEMPOTENT_CONFIRMED
    assert await _usage(db_session, quota.id) == [6, 7]


async def test_reset_invalidates_only_original_charges(db_session: AsyncSession, period_clock) -> None:
    """Ignore a changed pre-reset settlement and preserve use recorded after reset."""
    workspace = uuid4()
    service = QuotaService(db_session, workspace)
    quota = await _create_quota(db_session, workspace)
    ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
    assert (await ledger.reserve("reset-original", 5)).status is ReservationStatus.RESERVED
    original = UsageRecord("reset-original", 4, UsageStatus.ESTIMATED, "initial")
    assert (await ledger.settle(original)).status is SettleStatus.SETTLED
    assert await service.reset_quota(quota.id)
    assert await service.reset_quota(quota.id)
    await service.record_usage("cost", "workspace", workspace, "monthly", 7)

    changed = await ledger.settle(UsageRecord("reset-original", 2, UsageStatus.ACTUAL, "corrected"))
    assert changed.status is SettleStatus.CONFLICT
    assert (await ledger.settle(original)).status is SettleStatus.IDEMPOTENT_CONFIRMED
    assert await ledger.usage_for("reset-original") == original
    assert await _usage(db_session, quota.id) == [7]


@pytest.mark.parametrize("with_quota", [False, True], ids=["unmetered", "zero-charge"])
async def test_zero_settlement_records_its_target(db_session: AsyncSession, with_quota: bool) -> None:
    """Keep a zero debit's original target and avoid retroactive debits without a quota."""
    workspace = uuid4()
    quota = await _create_quota(db_session, workspace) if with_quota else None
    ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
    await ledger.reserve("zero", 8)
    assert (await ledger.settle(UsageRecord("zero", 0, UsageStatus.ESTIMATED))).status is SettleStatus.SETTLED
    reservation = await db_session.scalar(
        select(QuotaReservationModel).where(QuotaReservationModel.invocation_key == "zero")
    )
    assert reservation is not None
    if quota is None:
        assert reservation.settlement_target == QuotaSettlementTarget.UNMETERED
        assert reservation.settled_usage_id is None
        quota = await _create_quota(db_session, workspace)
        expected: list[float] = []
    else:
        assert reservation.settlement_target == QuotaSettlementTarget.APPLIED
        assert reservation.settled_usage_id is not None
        expected = [3]
    assert (await ledger.settle(UsageRecord("zero", 3, UsageStatus.ACTUAL))).status is SettleStatus.REVISED
    assert await _usage(db_session, quota.id) == expected


@pytest.mark.parametrize("invalid", ["legacy", "foreign", "deleted", "shortfall", "inconsistent"])
async def test_invalid_attribution_preserves_settled_facts(db_session: AsyncSession, invalid: str) -> None:
    """Allow exact replay while rejecting changed charges against an invalid target."""
    workspace = uuid4()
    quota_id = (await _create_quota(db_session, workspace)).id
    ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
    original = UsageRecord("original", 4, UsageStatus.ESTIMATED, "original")
    await ledger.reserve(original.invocation_id, 8)
    assert (await ledger.settle(original)).status is SettleStatus.SETTLED
    reservation = await db_session.scalar(
        select(QuotaReservationModel).where(QuotaReservationModel.invocation_key == "original")
    )
    usage = await db_session.get(QuotaUsageModel, reservation.settled_usage_id)
    foreign_id = None
    if invalid == "legacy":
        reservation.settlement_target = None
        reservation.settled_usage_id = None
    elif invalid == "deleted":
        usage.deleted = True
    elif invalid == "shortfall":
        usage.used_value = 1
    elif invalid == "inconsistent":
        reservation.settlement_target = QuotaSettlementTarget.UNMETERED
    else:
        other_workspace = uuid4()
        other = await _create_quota(db_session, other_workspace)
        foreign = await QuotaService(db_session, other_workspace).get_or_create_usage(other)
        foreign.used_value = 42
        reservation.settled_usage_id = foreign.id
        foreign_id = other.id
    await db_session.flush()

    replay = UsageRecord("original", 4, UsageStatus.ESTIMATED, "new detail")
    assert (await ledger.settle(replay)).status is SettleStatus.IDEMPOTENT_CONFIRMED
    revised = UsageRecord("original", 7, UsageStatus.ACTUAL, "must not be persisted")
    assert (await ledger.settle(revised)).status is SettleStatus.CONFLICT
    assert await ledger.usage_for("original") == original
    assert await _usage(db_session, quota_id) == ([1] if invalid == "shortfall" else [4])
    if foreign_id is not None:
        assert await _usage(db_session, foreign_id) == [42]


async def test_reset_rollback_preserves_target_and_unknown_hold(db_session: AsyncSession) -> None:
    """Roll back a reset with its target marker and preserve a separate unknown hold."""
    workspace = uuid4()
    service = QuotaService(db_session, workspace)
    quota_id = (await _create_quota(db_session, workspace)).id
    ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
    await ledger.reserve("applied", 5)
    await ledger.settle(UsageRecord("applied", 4, UsageStatus.ESTIMATED))
    await ledger.reserve("pending", 8)
    await ledger.settle(UsageRecord("pending", 0, UsageStatus.UNKNOWN))
    await db_session.commit()
    assert await service.reset_quota(quota_id)
    await db_session.rollback()

    assert (await ledger.settle(UsageRecord("applied", 2, UsageStatus.ACTUAL))).status is SettleStatus.REVISED
    assert await _usage(db_session, quota_id) == [2]

    assert await service.reset_quota(quota_id)
    assert (await ledger.reservation_state("pending"))["unknown_hold"]
    assert (await ledger.settle(UsageRecord("pending", 5, UsageStatus.ACTUAL))).status is SettleStatus.SETTLED
    assert await _usage(db_session, quota_id) == [5]


async def test_other_budget_window_cannot_take_over_key(db_session: AsyncSession) -> None:
    """Require the original budget window when settling and reading the invocation."""
    workspace = uuid4()
    monthly = QuotaBudgetLedger(db_session, workspace_id=workspace)
    daily = QuotaBudgetLedger(db_session, workspace_id=workspace, window_type="daily")
    await _create_quota(db_session, workspace)
    await _create_quota(db_session, workspace, window="daily")
    assert (await monthly.reserve("window-key", 5)).status is ReservationStatus.RESERVED
    assert (await daily.reserve("window-key", 5)).status is ReservationStatus.CONFLICT
    assert (await daily.settle(UsageRecord("window-key", 4, UsageStatus.ACTUAL))).status is SettleStatus.CONFLICT
    assert await daily.reservation_state("window-key") is None
    assert (await monthly.settle(UsageRecord("window-key", 4, UsageStatus.ACTUAL))).status is SettleStatus.SETTLED


async def test_reconciliation_inventory_is_workspace_scoped_and_redacted(db_session: AsyncSession) -> None:
    """Report only legacy and reset rows and omit invocation, payload and usage."""
    workspace, other = uuid4(), uuid4()
    q = await _create_quota(db_session, workspace)
    await _create_quota(db_session, other)
    ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
    neighbor = QuotaBudgetLedger(db_session, workspace_id=other)
    await ledger.reserve("settlement-reset", 5)
    await ledger.settle(UsageRecord("settlement-reset", 4, UsageStatus.ACTUAL, "private detail"))
    await QuotaService(db_session, workspace).reset_quota(q.id)
    for key, target_ledger in (("settlement-legacy", ledger), ("foreign-legacy", neighbor)):
        await target_ledger.reserve(key, 5)
        await target_ledger.settle(UsageRecord(key, 4, UsageStatus.ACTUAL))
        reservation = await db_session.scalar(
            select(QuotaReservationModel).where(QuotaReservationModel.invocation_key == key)
        )
        reservation.settlement_target = None
        reservation.settled_usage_id = None
    await db_session.flush()

    rows = [row async for row in reconciliation_rows(await db_session.connection(), workspace)]
    assert {row["reason"] for row in rows} == {"unattributed_settlement", "usage_was_reset"}
    assert len(rows) == 2
    assert all(set(row) == {"reservation_ref", "reason"} and len(row["reservation_ref"]) == 64 for row in rows)


async def test_revision_uses_old_definition_after_policy_replacement(db_session: AsyncSession) -> None:
    """Adjust the old policy's row even after a different definition takes effect."""
    workspace = uuid4()
    service = QuotaService(db_session, workspace)
    original = await _create_quota(db_session, workspace)
    ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
    await ledger.reserve("replacement", 5)
    await ledger.settle(UsageRecord("replacement", 4, UsageStatus.ESTIMATED))
    await service.update_quota(original.id, enabled=False)
    replacement = await _create_quota(db_session, workspace)
    await service.record_usage("cost", "workspace", workspace, "monthly", 7)
    assert (await ledger.settle(UsageRecord("replacement", 2, UsageStatus.ACTUAL))).status is SettleStatus.REVISED
    assert await _usage(db_session, original.id) == [2]
    assert await _usage(db_session, replacement.id) == [7]
