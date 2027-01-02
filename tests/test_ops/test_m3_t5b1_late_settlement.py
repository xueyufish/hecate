"""Late usage evidence that arrives after its reservation was released (M3-T5b-1-R1).

Covers the P1-01 contradiction ``released=true`` together with
``unknown_hold=true`` and the related late-settlement semantics on the SQL
quota ledger. PostgreSQL races live in
``tests/scenarios/test_m3_t5b1_late_settlement_postgres.py``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from hecate_governance.usage import ReleaseStatus, ReservationStatus, SettleStatus, UsageRecord, UsageStatus
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.models.quota import QuotaReservationModel, QuotaSettlementTarget, QuotaUsageModel
from hecate.ops import quota as quota_module
from hecate.ops.budget_reservations import QuotaBudgetLedger
from hecate.ops.quota import QuotaService
from scripts.m3_t5b1.settlement_reconciliation import reconciliation_rows

UNKNOWN = UsageRecord("late", 0, UsageStatus.UNKNOWN, "outcome not established")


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


async def _create_quota(db: AsyncSession, workspace, *, limit: float = 100) -> None:
    await QuotaService(db, workspace).create_quota(
        name="Late settlement quota",
        resource_type="cost",
        scope="workspace",
        scope_id=workspace,
        limit_value=limit,
        window_type="monthly",
    )


async def _usage(db: AsyncSession, quota_id) -> list[float]:
    return list(
        await db.scalars(
            select(QuotaUsageModel.used_value)
            .where(QuotaUsageModel.quota_id == quota_id)
            .order_by(QuotaUsageModel.period_start)
        )
    )


async def _rows(db: AsyncSession, key: str) -> list[QuotaReservationModel]:
    return list(await db.scalars(select(QuotaReservationModel).where(QuotaReservationModel.invocation_key == key)))


async def _row(db: AsyncSession, key: str, units: float) -> QuotaReservationModel:
    """Pick one attempt by its reserved amount; creation stamps can tie within a second."""
    return await db.scalar(
        select(QuotaReservationModel).where(
            QuotaReservationModel.invocation_key == key, QuotaReservationModel.units == units
        )
    )


async def _backdate(db: AsyncSession, key: str, instant: datetime) -> None:
    """Rewrite the reservation's creation stamp to an earlier metering period."""
    for row in await _rows(db, key):
        row.created_at = instant
    await db.flush()


async def _assert_hold_invariant(db: AsyncSession) -> None:
    """RC03: a released reservation never carries an unknown hold."""
    contradictory = list(
        await db.scalars(
            select(QuotaReservationModel).where(
                QuotaReservationModel.released.is_(True),
                QuotaReservationModel.unknown_hold.is_(True),
            )
        )
    )
    assert contradictory == [], [row.invocation_key for row in contradictory]


class TestReleasedThenUnknown:
    async def test_released_reservation_receiving_unknown_holds_budget_again(self, db_session: AsyncSession) -> None:
        """RC01 / RC13: the original 100-limit, 80-reservation reproduction."""
        workspace = uuid4()
        await _create_quota(db_session, workspace)
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        assert (await ledger.reserve("late", 80)).status is ReservationStatus.RESERVED
        assert await ledger.release("late") is ReleaseStatus.RELEASED
        assert await ledger.remaining() == pytest.approx(100.0)

        assert (await ledger.settle(UNKNOWN)).status is SettleStatus.SETTLED

        state = await ledger.reservation_state("late")
        assert state == {
            "invocation_key": "late",
            "units": 80,
            "released": False,
            "settled": False,
            "unknown_hold": True,
            "usage_status": "unknown",
        }
        assert await ledger.remaining() == pytest.approx(20.0)
        spent = await ledger.reserve("other", 100)
        assert spent.status is ReservationStatus.INSUFFICIENT and spent.remaining == pytest.approx(20.0)
        await _assert_hold_invariant(db_session)

    async def test_clean_cancel_still_releases(self, db_session: AsyncSession) -> None:
        """RC04: a proven-unexecuted call releases and never receives a hold."""
        workspace = uuid4()
        await _create_quota(db_session, workspace)
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        await ledger.reserve("cancel", 80)
        assert await ledger.release("cancel") is ReleaseStatus.RELEASED
        assert await ledger.release("cancel") is ReleaseStatus.NO_RESERVATION
        assert await ledger.remaining() == pytest.approx(100.0)
        assert (await ledger.reserve("again", 100)).status is ReservationStatus.RESERVED
        state = await ledger.reservation_state("cancel")
        assert state["released"] and not state["unknown_hold"] and state["usage_status"] is None

    async def test_restored_hold_survives_headroom_already_respent(self, db_session: AsyncSession) -> None:
        """RC06: a late unknown hold counts even after the freed budget was reused."""
        workspace = uuid4()
        await _create_quota(db_session, workspace)
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        await ledger.reserve("late", 80)
        await ledger.release("late")
        assert (await ledger.reserve("other", 100)).status is ReservationStatus.RESERVED
        assert (await ledger.settle(UNKNOWN)).status is SettleStatus.SETTLED
        assert await ledger.remaining() == 0.0
        assert (await ledger.reserve("third", 1)).status is ReservationStatus.INSUFFICIENT
        assert await ledger.release("late") is ReleaseStatus.HELD_FOR_RECONCILIATION

    async def test_restored_hold_closes_only_on_trusted_usage(self, db_session: AsyncSession) -> None:
        """RC05 / RC10 / RC16: release cannot free the hold; actual usage closes it once."""
        workspace = uuid4()
        await _create_quota(db_session, workspace)
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        await ledger.reserve("late", 80)
        await ledger.release("late")
        await ledger.settle(UNKNOWN)
        assert await ledger.release("late") is ReleaseStatus.HELD_FOR_RECONCILIATION
        assert await ledger.remaining() == pytest.approx(20.0)

        over = UsageRecord("late", 100, UsageStatus.ACTUAL)
        assert (await ledger.settle(over)).status is SettleStatus.SETTLED
        assert await ledger.remaining() == 0.0
        assert (await ledger.settle(over)).status is SettleStatus.IDEMPOTENT_CONFIRMED
        state = await ledger.reservation_state("late")
        assert state["settled"] and not state["unknown_hold"] and state["usage_status"] == "actual"
        quota_id = (await ledger._quota()).id  # noqa: SLF001 — read the single definition for the usage check
        assert await _usage(db_session, quota_id) == [100]
        await _assert_hold_invariant(db_session)

    async def test_repeated_unknown_does_not_stack_holds(self, db_session: AsyncSession) -> None:
        """RC09: the same late unknown report keeps exactly one hold."""
        workspace = uuid4()
        await _create_quota(db_session, workspace)
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        await ledger.reserve("late", 80)
        await ledger.release("late")
        for _ in range(3):
            assert (await ledger.settle(UNKNOWN)).status is SettleStatus.SETTLED
            assert await ledger.remaining() == pytest.approx(20.0)
        assert len(await _rows(db_session, "late")) == 1

    async def test_unknown_without_any_reservation_is_a_conflict(self, db_session: AsyncSession) -> None:
        """RC12: no trusted original reservation means an explicit conflict."""
        workspace = uuid4()
        await _create_quota(db_session, workspace)
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        assert (await ledger.settle(UNKNOWN)).status is SettleStatus.CONFLICT
        assert await ledger.hold_for_reconciliation("late") is False
        assert await ledger.reservation_state("late") is None
        assert await ledger.remaining() == pytest.approx(100.0)

    async def test_actual_then_unknown_never_regresses(self, db_session: AsyncSession) -> None:
        """RC08: an established charge, with or without a release, rejects a later unknown."""
        workspace = uuid4()
        await _create_quota(db_session, workspace)
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        await ledger.reserve("open", 50)
        await ledger.settle(UsageRecord("open", 30, UsageStatus.ACTUAL))
        assert (await ledger.settle(UsageRecord("open", 0, UsageStatus.UNKNOWN))).status is SettleStatus.CONFLICT

        await ledger.reserve("released", 50)
        await ledger.release("released")
        await ledger.settle(UsageRecord("released", 30, UsageStatus.ACTUAL))
        assert (await ledger.settle(UsageRecord("released", 0, UsageStatus.UNKNOWN))).status is SettleStatus.CONFLICT
        assert await ledger.hold_for_reconciliation("released") is False
        for key in ("open", "released"):
            state = await ledger.reservation_state(key)
            assert state["settled"] and not state["unknown_hold"] and state["usage_status"] == "actual"
        assert await ledger.remaining() == pytest.approx(40.0)
        await _assert_hold_invariant(db_session)


class TestReleasedThenActual:
    async def test_late_actual_charges_once_and_keeps_revisions(self, db_session: AsyncSession) -> None:
        """RC07 / RC11: trusted usage after release is recorded once and revises its own row."""
        workspace = uuid4()
        quota = await QuotaService(db_session, workspace).create_quota(
            name="Late actual",
            resource_type="cost",
            scope="workspace",
            scope_id=workspace,
            limit_value=100,
            window_type="monthly",
        )
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        await ledger.reserve("late", 80)
        await ledger.release("late")
        actual = UsageRecord("late", 30, UsageStatus.ACTUAL)
        assert (await ledger.settle(actual)).status is SettleStatus.SETTLED
        assert (await ledger.settle(actual)).status is SettleStatus.IDEMPOTENT_CONFIRMED
        assert await _usage(db_session, quota.id) == [30]
        assert await ledger.remaining() == pytest.approx(70.0)
        state = await ledger.reservation_state("late")
        assert state["released"] and state["settled"] and not state["unknown_hold"]
        assert state["usage_status"] == "actual"

        assert (await ledger.settle(UsageRecord("late", 20, UsageStatus.ACTUAL))).status is SettleStatus.REVISED
        assert await _usage(db_session, quota.id) == [20]
        assert (await ledger.reserve("late", 5)).status is ReservationStatus.CONFLICT
        await _assert_hold_invariant(db_session)

    async def test_zero_actual_after_release_is_distinct_from_unknown(self, db_session: AsyncSession) -> None:
        """RC15 / RC17: a trusted zero frees the hold; an unknown keeps the full estimate."""
        workspace = uuid4()
        quota = await QuotaService(db_session, workspace).create_quota(
            name="Zero",
            resource_type="cost",
            scope="workspace",
            scope_id=workspace,
            limit_value=100,
            window_type="monthly",
        )
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        await ledger.reserve("zero", 80)
        await ledger.release("zero")
        await ledger.reserve("unknown", 80)
        await ledger.release("unknown")
        assert (await ledger.settle(UsageRecord("zero", 0, UsageStatus.ACTUAL))).status is SettleStatus.SETTLED
        assert await ledger.remaining() == pytest.approx(100.0)
        assert (await ledger.settle(UsageRecord("unknown", 0, UsageStatus.UNKNOWN))).status is SettleStatus.SETTLED
        assert await ledger.remaining() == pytest.approx(20.0)
        assert await _usage(db_session, quota.id) == [0]
        zero, unknown = await ledger.reservation_state("zero"), await ledger.reservation_state("unknown")
        assert zero["settled"] and not zero["unknown_hold"]
        assert not unknown["settled"] and unknown["unknown_hold"]
        await _assert_hold_invariant(db_session)

    async def test_late_actual_charges_its_original_period(self, db_session: AsyncSession, period_clock) -> None:
        """RC07 / RC19: usage reserved last month is never charged to the current month."""
        workspace = uuid4()
        quota = await QuotaService(db_session, workspace).create_quota(
            name="Periods",
            resource_type="cost",
            scope="workspace",
            scope_id=workspace,
            limit_value=100,
            window_type="monthly",
        )
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        await ledger.reserve("late", 5)
        await _backdate(db_session, "late", datetime(2026, 11, 30, 23, 0, tzinfo=UTC))
        await ledger.release("late")
        period_clock.instant = datetime(2026, 12, 1, tzinfo=UTC)
        await QuotaService(db_session, workspace).record_usage("cost", "workspace", workspace, "monthly", 7)
        november = await db_session.scalar(
            select(QuotaUsageModel.id).where(QuotaUsageModel.quota_id == quota.id, QuotaUsageModel.used_value == 0)
        )

        assert (await ledger.settle(UsageRecord("late", 4, UsageStatus.ACTUAL))).status is SettleStatus.SETTLED
        assert await _usage(db_session, quota.id) == [4, 7]
        [row] = await _rows(db_session, "late")
        assert row.settled_usage_id == november
        assert row.settlement_target == QuotaSettlementTarget.APPLIED
        assert await ledger.remaining() == pytest.approx(93.0)

        # A later correction still lands on the original row (migration 010 semantics).
        assert (await ledger.settle(UsageRecord("late", 2, UsageStatus.ACTUAL))).status is SettleStatus.REVISED
        assert await _usage(db_session, quota.id) == [2, 7]
        assert await ledger.remaining() == pytest.approx(93.0)

    async def test_late_actual_in_a_fresh_window_charges_the_original_row(
        self, db_session: AsyncSession, period_clock
    ) -> None:
        """RC07 / RC19: the late figure arrives before the new window has any usage row."""
        workspace = uuid4()
        quota = await QuotaService(db_session, workspace).create_quota(
            name="Fresh window",
            resource_type="cost",
            scope="workspace",
            scope_id=workspace,
            limit_value=100,
            window_type="monthly",
        )
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        await ledger.reserve("late", 5)
        await _backdate(db_session, "late", datetime(2026, 11, 30, 23, 0, tzinfo=UTC))
        await ledger.release("late")
        november = await db_session.scalar(
            select(QuotaUsageModel.id).where(QuotaUsageModel.quota_id == quota.id, QuotaUsageModel.used_value == 0)
        )
        period_clock.instant = datetime(2026, 12, 1, 0, 0, 1, tzinfo=UTC)

        assert (await ledger.settle(UsageRecord("late", 4, UsageStatus.ACTUAL))).status is SettleStatus.SETTLED
        assert await _usage(db_session, quota.id) == [4]
        [row] = await _rows(db_session, "late")
        assert row.settled_usage_id == november and row.settlement_target == QuotaSettlementTarget.APPLIED
        assert await ledger.remaining() == pytest.approx(100.0)

    async def test_late_actual_stamp_inside_the_new_window_charges_the_current_row(
        self, db_session: AsyncSession, period_clock
    ) -> None:
        """A row created in memory for the new window compares cleanly with the stored stamp."""
        workspace = uuid4()
        quota = await QuotaService(db_session, workspace).create_quota(
            name="Current window",
            resource_type="cost",
            scope="workspace",
            scope_id=workspace,
            limit_value=100,
            window_type="monthly",
        )
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        await ledger.reserve("late", 5)
        await _backdate(db_session, "late", datetime(2026, 12, 15, tzinfo=UTC))
        await ledger.release("late")
        period_clock.instant = datetime(2026, 12, 1, 0, 0, 1, tzinfo=UTC)

        assert (await ledger.settle(UsageRecord("late", 4, UsageStatus.ACTUAL))).status is SettleStatus.SETTLED
        assert await _usage(db_session, quota.id) == [0, 4]
        [row] = await _rows(db_session, "late")
        assert row.settled_usage_id == await db_session.scalar(
            select(QuotaUsageModel.id).where(QuotaUsageModel.used_value == 4)
        )
        assert await ledger.remaining() == pytest.approx(96.0)

    async def test_unknown_then_actual_across_periods_charges_the_original_row(
        self, db_session: AsyncSession, period_clock
    ) -> None:
        """RC07 / RC19: a hold restored by a late unknown still settles into the window it was held in."""
        workspace = uuid4()
        quota = await QuotaService(db_session, workspace).create_quota(
            name="Restored across periods",
            resource_type="cost",
            scope="workspace",
            scope_id=workspace,
            limit_value=100,
            window_type="monthly",
        )
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        await ledger.reserve("late", 5)
        await _backdate(db_session, "late", datetime(2026, 11, 30, 23, 0, tzinfo=UTC))
        await ledger.release("late")
        period_clock.instant = datetime(2026, 12, 1, tzinfo=UTC)
        await QuotaService(db_session, workspace).record_usage("cost", "workspace", workspace, "monthly", 7)
        november = await db_session.scalar(
            select(QuotaUsageModel.id).where(QuotaUsageModel.quota_id == quota.id, QuotaUsageModel.used_value == 0)
        )
        assert (await ledger.settle(UsageRecord("late", 0, UsageStatus.UNKNOWN))).status is SettleStatus.SETTLED

        assert (await ledger.settle(UsageRecord("late", 4, UsageStatus.ACTUAL))).status is SettleStatus.SETTLED
        assert await _usage(db_session, quota.id) == [4, 7]
        [row] = await _rows(db_session, "late")
        assert row.settled_usage_id == november
        assert await ledger.remaining() == pytest.approx(93.0)

    async def test_unknown_hold_settles_into_its_own_window(self, db_session: AsyncSession, period_clock) -> None:
        """A call interrupted last month and reconciled this month never charges this month."""
        workspace = uuid4()
        quota = await QuotaService(db_session, workspace).create_quota(
            name="Interrupted",
            resource_type="cost",
            scope="workspace",
            scope_id=workspace,
            limit_value=100,
            window_type="monthly",
        )
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        await ledger.reserve("hold", 5)
        await _backdate(db_session, "hold", datetime(2026, 11, 30, 23, 0, tzinfo=UTC))
        assert (await ledger.settle(UsageRecord("hold", 0, UsageStatus.UNKNOWN))).status is SettleStatus.SETTLED
        period_clock.instant = datetime(2026, 12, 1, tzinfo=UTC)
        await QuotaService(db_session, workspace).record_usage("cost", "workspace", workspace, "monthly", 7)

        assert (await ledger.settle(UsageRecord("hold", 4, UsageStatus.ACTUAL))).status is SettleStatus.SETTLED
        assert await _usage(db_session, quota.id) == [4, 7]
        assert await ledger.remaining() == pytest.approx(93.0)

    async def test_late_actual_without_original_usage_row_conflicts(
        self, db_session: AsyncSession, period_clock
    ) -> None:
        """RC22: no trusted original target means the usage is kept for reconciliation, not misattributed."""
        workspace = uuid4()
        quota = await QuotaService(db_session, workspace).create_quota(
            name="Missing",
            resource_type="cost",
            scope="workspace",
            scope_id=workspace,
            limit_value=100,
            window_type="monthly",
        )
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        await ledger.reserve("late", 5)
        await _backdate(db_session, "late", datetime(2026, 10, 15, tzinfo=UTC))
        await ledger.release("late")
        period_clock.instant = datetime(2026, 12, 1, tzinfo=UTC)
        await QuotaService(db_session, workspace).record_usage("cost", "workspace", workspace, "monthly", 7)

        assert (await ledger.settle(UsageRecord("late", 4, UsageStatus.ACTUAL))).status is SettleStatus.CONFLICT
        assert await _usage(db_session, quota.id) == [0, 7]
        state = await ledger.reservation_state("late")
        assert state["released"] and not state["settled"] and not state["unknown_hold"]
        assert state["usage_status"] is None

    async def test_late_actual_then_reset_then_revision_conflicts(self, db_session: AsyncSession, period_clock) -> None:
        """RC20: a reset invalidates the late charge's target without touching other usage."""
        workspace = uuid4()
        quota = await QuotaService(db_session, workspace).create_quota(
            name="Reset",
            resource_type="cost",
            scope="workspace",
            scope_id=workspace,
            limit_value=100,
            window_type="monthly",
        )
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        await ledger.reserve("late", 5)
        await _backdate(db_session, "late", datetime(2026, 11, 30, 23, 0, tzinfo=UTC))
        await ledger.release("late")
        assert (await ledger.settle(UsageRecord("late", 4, UsageStatus.ESTIMATED))).status is SettleStatus.SETTLED
        assert await QuotaService(db_session, workspace).reset_quota(quota.id)
        await QuotaService(db_session, workspace).record_usage("cost", "workspace", workspace, "monthly", 7)

        assert (await ledger.settle(UsageRecord("late", 2, UsageStatus.ACTUAL))).status is SettleStatus.CONFLICT
        replay = UsageRecord("late", 4, UsageStatus.ESTIMATED)
        assert (await ledger.settle(replay)).status is SettleStatus.IDEMPOTENT_CONFIRMED
        assert await _usage(db_session, quota.id) == [7]

    async def test_unmetered_late_actual_stays_unmetered(self, db_session: AsyncSession) -> None:
        """RC21: a released call made without a quota definition never charges retroactively."""
        workspace = uuid4()
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        await ledger.reserve("late", 5)
        await ledger.release("late")
        assert (await ledger.settle(UsageRecord("late", 3, UsageStatus.ACTUAL))).status is SettleStatus.SETTLED
        [row] = await _rows(db_session, "late")
        assert row.settlement_target == QuotaSettlementTarget.UNMETERED
        quota = await QuotaService(db_session, workspace).create_quota(
            name="Later",
            resource_type="cost",
            scope="workspace",
            scope_id=workspace,
            limit_value=100,
            window_type="monthly",
        )
        assert (await ledger.settle(UsageRecord("late", 9, UsageStatus.ACTUAL))).status is SettleStatus.REVISED
        assert await _usage(db_session, quota.id) == []
        assert await ledger.remaining() == pytest.approx(100.0)


class TestReusedInvocationKey:
    async def test_reopened_key_is_read_by_state_not_timestamp(self, db_session: AsyncSession) -> None:
        """Same-second rows (SQLite keeps whole seconds): the live attempt, not the released one, owns the key."""
        workspace = uuid4()
        await _create_quota(db_session, workspace)
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        await ledger.reserve("retry", 80)
        await ledger.release("retry")
        reopened = await ledger.reserve("retry", 50)
        assert reopened.status is ReservationStatus.RESERVED and reopened.remaining == pytest.approx(50.0)
        assert len(await _rows(db_session, "retry")) == 2

        state = await ledger.reservation_state("retry")
        assert (state["units"], state["released"], state["settled"], state["usage_status"]) == (50, False, False, None)
        again = await ledger.reserve("retry", 50)
        assert again.status is ReservationStatus.RESERVED and again.remaining == pytest.approx(50.0)
        assert (await ledger.reserve("retry", 30)).status is ReservationStatus.CONFLICT
        assert len(await _rows(db_session, "retry")) == 2

        # The reopened attempt settles on its own row through the identity the
        # reservation returned; an unbound figure could describe either
        # attempt and is refused (M3-T5b-1-R2).
        assert (await ledger.settle(UsageRecord("retry", 20, UsageStatus.ACTUAL))).status is SettleStatus.CONFLICT
        settled = await ledger.settle(
            UsageRecord("retry", 20, UsageStatus.ACTUAL, reservation_id=reopened.reservation_id)
        )
        assert settled.status is SettleStatus.SETTLED
        record = await ledger.usage_for("retry")
        assert record is not None and record.units == 20 and record.status is UsageStatus.ACTUAL
        state = await ledger.reservation_state("retry")
        assert (state["units"], state["settled"], state["usage_status"]) == (50, True, "actual")
        assert await ledger.remaining() == pytest.approx(80.0)

    async def test_late_unknown_does_not_touch_reopened_reservation(self, db_session: AsyncSession) -> None:
        """RC18: evidence that cannot be attributed never lands on the newer open row."""
        workspace = uuid4()
        await _create_quota(db_session, workspace)
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        await ledger.reserve("retry", 80)
        await ledger.release("retry")
        reopened = await ledger.reserve("retry", 50)
        assert reopened.status is ReservationStatus.RESERVED and reopened.remaining == pytest.approx(50.0)

        assert (await ledger.settle(UsageRecord("retry", 0, UsageStatus.UNKNOWN))).status is SettleStatus.CONFLICT
        assert await ledger.hold_for_reconciliation("retry") is False
        first, second = await _row(db_session, "retry", 80), await _row(db_session, "retry", 50)
        assert first.released and not first.unknown_hold and first.usage_status is None
        assert not second.released and not second.unknown_hold and second.usage_status is None
        assert await ledger.remaining() == pytest.approx(50.0)

        # The reopened call settles normally on its own row.
        settled = await ledger.settle(
            UsageRecord("retry", 20, UsageStatus.ACTUAL, reservation_id=reopened.reservation_id)
        )
        assert settled.status is SettleStatus.SETTLED
        assert not first.settled and second.settled
        assert await ledger.remaining() == pytest.approx(80.0)
        await _assert_hold_invariant(db_session)

    async def test_late_unknown_refuses_several_released_attempts(self, db_session: AsyncSession) -> None:
        """RC06 / RC12: a late report is only trusted when exactly one released attempt could own it."""
        workspace = uuid4()
        await _create_quota(db_session, workspace)
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        await ledger.reserve("retry", 80)
        await ledger.release("retry")
        await ledger.reserve("retry", 30)
        await ledger.release("retry")
        assert (await ledger.settle(UsageRecord("retry", 0, UsageStatus.UNKNOWN))).status is SettleStatus.CONFLICT
        assert await ledger.hold_for_reconciliation("retry") is False
        for units in (80, 30):
            row = await _row(db_session, "retry", units)
            assert row.released and not row.unknown_hold
        assert await ledger.remaining() == pytest.approx(100.0)
        await _assert_hold_invariant(db_session)


class TestLegacyContradictoryRows:
    async def test_released_hold_still_counts_and_normalizes_on_release(self, db_session: AsyncSession) -> None:
        """RC03 / RC14: rows written before the fix keep holding budget and heal on write."""
        workspace = uuid4()
        quota = await QuotaService(db_session, workspace).create_quota(
            name="Legacy",
            resource_type="cost",
            scope="workspace",
            scope_id=workspace,
            limit_value=100,
            window_type="monthly",
        )
        db_session.add(
            QuotaReservationModel(
                invocation_key="legacy",
                resource_type="cost",
                scope="workspace",
                scope_id=workspace,
                window_type="monthly",
                units=80,
                released=True,
                unknown_hold=True,
                usage_status="unknown",
            )
        )
        await db_session.flush()
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        assert await ledger.remaining() == pytest.approx(20.0)
        assert (await ledger.reserve("other", 100)).status is ReservationStatus.INSUFFICIENT

        assert await ledger.release("legacy") is ReleaseStatus.HELD_FOR_RECONCILIATION
        [row] = await _rows(db_session, "legacy")
        assert not row.released and row.unknown_hold
        assert (await ledger.settle(UsageRecord("legacy", 10, UsageStatus.ACTUAL))).status is SettleStatus.SETTLED
        assert await _usage(db_session, quota.id) == [10]
        assert await ledger.remaining() == pytest.approx(90.0)
        await _assert_hold_invariant(db_session)

    async def test_unattributable_legacy_hold_is_listed_for_reconciliation(self, db_session: AsyncSession) -> None:
        """RC14 / RC22: a contradictory row behind a reopened key stays counted and visible."""
        workspace = uuid4()
        await _create_quota(db_session, workspace)
        db_session.add(
            QuotaReservationModel(
                invocation_key="legacy",
                resource_type="cost",
                scope="workspace",
                scope_id=workspace,
                window_type="monthly",
                units=80,
                released=True,
                unknown_hold=True,
                usage_status="unknown",
            )
        )
        await db_session.flush()
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        await ledger.reserve("legacy", 10)
        assert await ledger.remaining() == pytest.approx(10.0)
        # Same-second stamps: the live attempt still owns the key for readers.
        state = await ledger.reservation_state("legacy")
        assert (state["units"], state["released"], state["unknown_hold"]) == (10, False, False)
        assert await ledger.release("legacy") is ReleaseStatus.RELEASED
        legacy, live = await _row(db_session, "legacy", 80), await _row(db_session, "legacy", 10)
        assert legacy.released and legacy.unknown_hold
        assert live.released and not live.unknown_hold

        rows = [row async for row in reconciliation_rows(await db_session.connection(), workspace)]
        assert [row["reason"] for row in rows] == ["released_unknown_hold"]
        assert len(rows[0]["reservation_ref"]) == 64
        assert await ledger.remaining() == pytest.approx(20.0)


class TestTenantIsolation:
    async def test_same_invocation_key_in_two_tenants_is_isolated(self, db_session: AsyncSession) -> None:
        """RC30: two tenants may hold the same invocation key without sharing any budget state."""
        first, second = uuid4(), uuid4()
        await _create_quota(db_session, first)
        await _create_quota(db_session, second)
        left = QuotaBudgetLedger(db_session, workspace_id=first)
        right = QuotaBudgetLedger(db_session, workspace_id=second)
        assert (await left.reserve("shared", 80)).status is ReservationStatus.RESERVED
        assert (await right.reserve("shared", 80)).status is ReservationStatus.RESERVED
        assert await left.remaining() == pytest.approx(20.0)
        assert await right.remaining() == pytest.approx(20.0)

        await left.release("shared")
        assert await right.remaining() == pytest.approx(20.0)
        assert (await left.settle(UsageRecord("shared", 0, UsageStatus.UNKNOWN))).status is SettleStatus.SETTLED
        assert (await right.settle(UsageRecord("shared", 30, UsageStatus.ACTUAL))).status is SettleStatus.SETTLED

        left_state, right_state = await left.reservation_state("shared"), await right.reservation_state("shared")
        assert left_state["unknown_hold"] and not left_state["settled"]
        assert right_state["settled"] and not right_state["unknown_hold"]
        assert await left.remaining() == pytest.approx(20.0)
        assert await right.remaining() == pytest.approx(70.0)
        rows = await _rows(db_session, "shared")
        assert {row.scope_id for row in rows} == {first, second}
        await _assert_hold_invariant(db_session)


class TestRollback:
    async def test_rolled_back_restore_leaves_no_hold(self, db_session: AsyncSession) -> None:
        """RC28: a rolled-back late settlement leaves the released row exactly as it was."""
        workspace = uuid4()
        quota = await QuotaService(db_session, workspace).create_quota(
            name="Rollback",
            resource_type="cost",
            scope="workspace",
            scope_id=workspace,
            limit_value=100,
            window_type="monthly",
        )
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        await ledger.reserve("late", 80)
        await ledger.release("late")
        await db_session.commit()
        assert (await ledger.settle(UNKNOWN)).status is SettleStatus.SETTLED
        await db_session.rollback()

        state = await ledger.reservation_state("late")
        assert state["released"] and not state["unknown_hold"] and state["usage_status"] is None
        assert await ledger.remaining() == pytest.approx(100.0)
        assert await _usage(db_session, quota.id) == [0]


async def test_remaining_reads_the_usage_clock_not_the_wall_clock(db_session: AsyncSession, period_clock) -> None:
    """The balance follows the same period clock as settlement, whatever the real date is.

    Before the fix ``remaining()`` read the wall clock: from the month after the
    fixture period every cross-period case saw an empty current month and a full
    balance.
    """
    workspace = uuid4()
    await _create_quota(db_session, workspace)
    ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
    period_clock.instant = datetime(2026, 11, 30, 23, 0, tzinfo=UTC)
    await QuotaService(db_session, workspace).record_usage("cost", "workspace", workspace, "monthly", 30)
    period_clock.instant = datetime(2026, 12, 1, tzinfo=UTC)
    await QuotaService(db_session, workspace).record_usage("cost", "workspace", workspace, "monthly", 7)
    assert await ledger.remaining() == pytest.approx(93.0)
    period_clock.instant = datetime(2027, 1, 1, tzinfo=UTC)
    assert await ledger.remaining() == pytest.approx(100.0)
    period_clock.instant = datetime(2026, 12, 15, tzinfo=UTC)
    assert await ledger.remaining() == pytest.approx(93.0)
