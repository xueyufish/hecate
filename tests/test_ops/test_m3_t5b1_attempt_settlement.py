"""Reservation attempts on a retried key (M3-T5b-1-R2, defect P1-04).

A logical call that failed before it was sent releases its hold and may be
reserved again under the same ``invocation_id``. Before the fix a late ACTUAL
for the first attempt settled the reopened row, and every later report — the
new call's own figure, the old call's replays and corrections — revised that
same row. Each attempt is now identified by the ``reservation_id`` the ledger
mints: evidence bound to it settles exactly that attempt, and unbound
evidence for a key with several attempts is refused as a conflict instead of
being guessed onto the newest row. PostgreSQL races live in
``tests/scenarios/test_m3_t5b1_attempt_settlement_postgres.py``.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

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


def actual(key: str, units: int, reservation_id: str | None = None) -> UsageRecord:
    return UsageRecord(key, units, UsageStatus.ACTUAL, reservation_id=reservation_id)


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


async def _create_quota(db: AsyncSession, workspace, *, limit: float = 100, **overrides):
    return await QuotaService(db, workspace).create_quota(
        name="Attempt settlement quota",
        resource_type=overrides.get("resource_type", "cost"),
        scope="workspace",
        scope_id=workspace,
        limit_value=limit,
        window_type=overrides.get("window_type", "monthly"),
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


async def _attempt(db: AsyncSession, reservation_id: str) -> QuotaReservationModel:
    """Read one attempt by the identity the ledger returned (amounts and stamps can tie)."""
    row = await db.get(QuotaReservationModel, uuid.UUID(reservation_id))
    assert row is not None, reservation_id
    return row


async def _backdate(db: AsyncSession, key: str, instant: datetime) -> None:
    """Rewrite the reservation's creation stamp to an earlier metering period."""
    for row in await _rows(db, key):
        row.created_at = instant
    await db.flush()


async def _reopen(ledger: QuotaBudgetLedger, key: str, first: int, second: int):
    """Reserve ``first``, release it, reserve ``second``: two attempts on one key."""
    first_outcome = await ledger.reserve(key, first)
    assert first_outcome.status is ReservationStatus.RESERVED and first_outcome.reservation_id
    assert await ledger.release(key) is ReleaseStatus.RELEASED
    second_outcome = await ledger.reserve(key, second)
    assert second_outcome.status is ReservationStatus.RESERVED and second_outcome.reservation_id
    assert first_outcome.reservation_id != second_outcome.reservation_id
    return first_outcome.reservation_id, second_outcome.reservation_id


async def _assert_hold_invariant(db: AsyncSession) -> None:
    contradictory = list(
        await db.scalars(
            select(QuotaReservationModel).where(
                QuotaReservationModel.released.is_(True),
                QuotaReservationModel.unknown_hold.is_(True),
            )
        )
    )
    assert contradictory == [], [row.invocation_key for row in contradictory]


class TestReproduction:
    async def test_reported_reproduction_is_refused(self, db_session: AsyncSession) -> None:
        """RC2-01: the exact reported sequence through the key-only API.

        Before the fix the three reports returned SETTLED, REVISED, REVISED
        and the balance read 20 → 80 → 20 while the first row stayed released
        and every figure landed on the reopened 50 row.
        """
        workspace = uuid.uuid4()
        quota = await _create_quota(db_session, workspace)
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        assert (await ledger.reserve("retry", 80)).status is ReservationStatus.RESERVED
        assert await ledger.release("retry") is ReleaseStatus.RELEASED
        assert (await ledger.reserve("retry", 50)).status is ReservationStatus.RESERVED
        assert await ledger.remaining() == pytest.approx(50.0)

        late = UsageRecord("retry", 80, UsageStatus.ACTUAL)
        own = UsageRecord("retry", 20, UsageStatus.ACTUAL)
        assert (await ledger.settle(late)).status is SettleStatus.CONFLICT
        assert await ledger.remaining() == pytest.approx(50.0)
        assert (await ledger.settle(own)).status is SettleStatus.CONFLICT
        assert (await ledger.settle(late)).status is SettleStatus.CONFLICT
        assert await ledger.remaining() == pytest.approx(50.0)
        first, second = sorted(await _rows(db_session, "retry"), key=lambda row: row.units, reverse=True)
        assert first.released and not first.settled and first.usage_status is None
        assert not second.released and not second.settled and second.usage_status is None
        assert await _usage(db_session, quota.id) == [0], "nothing was charged on either attempt"

    async def test_unbound_late_actual_no_longer_pollutes_the_reopened_attempt(self, db_session: AsyncSession) -> None:
        """RC2-01 / RC2-03 / RC2-04: the reported 80 → release → 50 sequence.

        Before the fix the old call's late ACTUAL settled the new 50 row, the
        new call's figure revised it and the old replay revised it again, so
        the balance read 20 → 80 → 20 while the first row stayed released.
        """
        workspace = uuid.uuid4()
        quota = await _create_quota(db_session, workspace)
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        first, second = await _reopen(ledger, "retry", 80, 50)
        assert await ledger.remaining() == pytest.approx(50.0)

        assert (await ledger.settle(actual("retry", 80))).status is SettleStatus.CONFLICT
        assert await ledger.remaining() == pytest.approx(50.0)
        assert (await ledger.settle(actual("retry", 20))).status is SettleStatus.CONFLICT

        assert (await ledger.settle(actual("retry", 20, second))).status is SettleStatus.SETTLED
        assert await ledger.remaining() == pytest.approx(80.0)
        assert (await ledger.settle(actual("retry", 80))).status is SettleStatus.CONFLICT
        old, new = await _attempt(db_session, first), await _attempt(db_session, second)
        assert old.released and not old.settled and old.usage_status is None
        assert not new.released and new.settled and new.settled_units == 20
        assert await _usage(db_session, quota.id) == [20]
        assert await ledger.remaining() == pytest.approx(80.0)

    async def test_bound_late_actual_settles_the_original_attempt_alone(self, db_session: AsyncSession) -> None:
        """RC2-03 / RC2-05 / RC2-06 / RC2-14: both figures are trusted and land on their own rows."""
        workspace = uuid.uuid4()
        quota = await _create_quota(db_session, workspace)
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        first, second = await _reopen(ledger, "retry", 80, 50)

        assert (await ledger.settle(actual("retry", 80, first))).status is SettleStatus.SETTLED
        old, new = await _attempt(db_session, first), await _attempt(db_session, second)
        assert old.released and old.settled and old.settled_units == 80
        assert not new.settled and new.usage_status is None
        # 100 - 80 charged - 50 still held: the reopened attempt keeps its hold.
        assert await ledger.remaining() == 0.0

        assert (await ledger.settle(actual("retry", 20, second))).status is SettleStatus.SETTLED
        assert await _usage(db_session, quota.id) == [100]
        assert await ledger.remaining() == 0.0
        assert (await ledger.settle(actual("retry", 80, first))).status is SettleStatus.IDEMPOTENT_CONFIRMED
        assert await _usage(db_session, quota.id) == [100], "a replayed old receipt never charges twice"
        assert (await _attempt(db_session, second)).settled_units == 20
        await _assert_hold_invariant(db_session)

    async def test_old_result_arriving_after_the_new_attempt_settled_is_refused(self, db_session: AsyncSession) -> None:
        """RC2-19 / RC2-20: a settled reopened row is not revised by the older call either."""
        workspace = uuid.uuid4()
        quota = await _create_quota(db_session, workspace)
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        first, second = await _reopen(ledger, "retry", 80, 50)
        assert (await ledger.settle(actual("retry", 20, second))).status is SettleStatus.SETTLED
        assert await ledger.remaining() == pytest.approx(80.0)

        assert (await ledger.settle(actual("retry", 80))).status is SettleStatus.CONFLICT
        new = await _attempt(db_session, second)
        assert new.settled_units == 20 and new.usage_status == "actual"
        assert await ledger.remaining() == pytest.approx(80.0)

        # Bound to its own attempt, the same late figure is charged once.
        assert (await ledger.settle(actual("retry", 80, first))).status is SettleStatus.SETTLED
        assert await _usage(db_session, quota.id) == [100]
        assert (await _attempt(db_session, second)).settled_units == 20

    async def test_bound_revision_only_changes_its_own_attempt(self, db_session: AsyncSession) -> None:
        """RC2-15 / RC2-06: a trusted correction moves only the usage of the attempt it names."""
        workspace = uuid.uuid4()
        quota = await _create_quota(db_session, workspace)
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        first, second = await _reopen(ledger, "retry", 80, 50)
        await ledger.settle(actual("retry", 80, first))
        await ledger.settle(actual("retry", 20, second))
        assert await _usage(db_session, quota.id) == [100]

        assert (await ledger.settle(actual("retry", 70, first))).status is SettleStatus.REVISED
        assert await _usage(db_session, quota.id) == [90]
        assert (await _attempt(db_session, second)).settled_units == 20
        assert (await ledger.settle(actual("retry", 25, second))).status is SettleStatus.REVISED
        assert await _usage(db_session, quota.id) == [95]
        assert (await _attempt(db_session, first)).settled_units == 70
        assert (await ledger.settle(actual("retry", 70, first))).status is SettleStatus.IDEMPOTENT_CONFIRMED


class TestAttemptIdentity:
    async def test_equal_reservation_amounts_keep_attempts_apart(self, db_session: AsyncSession) -> None:
        """RC2-07: the reserved amount is never the identity — two 50s settle separately."""
        workspace = uuid.uuid4()
        quota = await _create_quota(db_session, workspace)
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        first, second = await _reopen(ledger, "retry", 50, 50)
        assert (await ledger.settle(actual("retry", 30))).status is SettleStatus.CONFLICT
        assert (await ledger.settle(actual("retry", 30, first))).status is SettleStatus.SETTLED
        assert (await ledger.settle(actual("retry", 30, second))).status is SettleStatus.SETTLED
        assert await _usage(db_session, quota.id) == [60]
        assert (
            (await _attempt(db_session, first)).settled_units
            == (await _attempt(db_session, second)).settled_units
            == 30
        )

    async def test_equal_actual_amounts_keep_attempts_apart(self, db_session: AsyncSession) -> None:
        """RC2-08: identical figures for two attempts are two charges, not one replay."""
        workspace = uuid.uuid4()
        quota = await _create_quota(db_session, workspace)
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        first, second = await _reopen(ledger, "retry", 80, 50)
        assert (await ledger.settle(actual("retry", 20, first))).status is SettleStatus.SETTLED
        assert (await ledger.settle(actual("retry", 20, second))).status is SettleStatus.SETTLED
        assert await _usage(db_session, quota.id) == [40]
        assert (await ledger.settle(actual("retry", 20, first))).status is SettleStatus.IDEMPOTENT_CONFIRMED
        assert await _usage(db_session, quota.id) == [40]

    async def test_three_reopens_settle_every_attempt_independently(self, db_session: AsyncSession) -> None:
        """RC2-09: three released holds and a fourth live one each keep their own evidence."""
        workspace = uuid.uuid4()
        quota = await _create_quota(db_session, workspace)
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        first, _ = await _reopen(ledger, "retry", 80, 30)
        second = (await _rows(db_session, "retry"))[1].id
        assert await ledger.release("retry") is ReleaseStatus.RELEASED
        third = await ledger.reserve("retry", 50)
        assert third.status is ReservationStatus.RESERVED
        assert len(await _rows(db_session, "retry")) == 3
        assert (await ledger.settle(actual("retry", 10))).status is SettleStatus.CONFLICT
        assert (await ledger.settle(UsageRecord("retry", 0, UsageStatus.UNKNOWN))).status is SettleStatus.CONFLICT

        assert (await ledger.settle(actual("retry", 50, third.reservation_id))).status is SettleStatus.SETTLED
        assert await ledger.remaining() == pytest.approx(50.0)
        assert (await ledger.settle(actual("retry", 80, first))).status is SettleStatus.SETTLED
        assert await ledger.remaining() == 0.0
        assert await _usage(db_session, quota.id) == [130]
        assert (await ledger.settle(actual("retry", 0, str(second)))).status is SettleStatus.SETTLED
        assert (await _attempt(db_session, str(second))).settled_units == 0
        await _assert_hold_invariant(db_session)

    async def test_unknown_outcomes_stay_with_their_attempt(self, db_session: AsyncSession) -> None:
        """RC2-11 / RC2-13 / RC2-16: an old UNKNOWN never freezes the new hold; the new one settles."""
        workspace = uuid.uuid4()
        quota = await _create_quota(db_session, workspace)
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        first, second = await _reopen(ledger, "retry", 80, 50)
        unknown = UsageRecord("retry", 0, UsageStatus.UNKNOWN)
        assert (await ledger.settle(unknown)).status is SettleStatus.CONFLICT
        assert await ledger.hold_for_reconciliation("retry") is False
        assert (await ledger.settle(UsageRecord("retry", 0, UsageStatus.UNKNOWN, reservation_id=first))).status is (
            SettleStatus.CONFLICT
        ), "restoring the released hold would open a second live row"
        old = await _attempt(db_session, first)
        assert old.released and not old.unknown_hold
        assert await ledger.remaining() == pytest.approx(50.0)

        assert (await ledger.settle(UsageRecord("retry", 0, UsageStatus.UNKNOWN, reservation_id=second))).status is (
            SettleStatus.SETTLED
        )
        new = await _attempt(db_session, second)
        assert new.unknown_hold and not new.released
        assert await ledger.remaining() == pytest.approx(50.0)
        assert (await ledger.settle(actual("retry", 20))).status is SettleStatus.CONFLICT
        assert (await ledger.settle(actual("retry", 20, second))).status is SettleStatus.SETTLED
        assert await ledger.remaining() == pytest.approx(80.0)
        assert (await ledger.settle(UsageRecord("retry", 0, UsageStatus.UNKNOWN, reservation_id=second))).status is (
            SettleStatus.CONFLICT
        ), "a confirmed charge does not regress to unknown"
        assert await _usage(db_session, quota.id) == [20]
        await _assert_hold_invariant(db_session)

    async def test_estimated_evidence_for_an_old_attempt_never_reaches_the_new_one(
        self, db_session: AsyncSession
    ) -> None:
        """RC2-12: ESTIMATED is evidence like ACTUAL — unbound it is refused, bound it settles its row."""
        workspace = uuid.uuid4()
        quota = await _create_quota(db_session, workspace)
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        first, second = await _reopen(ledger, "retry", 80, 50)
        estimated = UsageRecord("retry", 80, UsageStatus.ESTIMATED)
        assert (await ledger.settle(estimated)).status is SettleStatus.CONFLICT
        assert (await _attempt(db_session, second)).usage_status is None
        assert (await ledger.settle(UsageRecord("retry", 80, UsageStatus.ESTIMATED, reservation_id=first))).status is (
            SettleStatus.SETTLED
        )
        assert (await ledger.settle(actual("retry", 20, second))).status is SettleStatus.SETTLED
        assert await _usage(db_session, quota.id) == [100]
        assert (await _attempt(db_session, first)).usage_status == "estimated"
        assert (await _attempt(db_session, second)).usage_status == "actual"

    async def test_clean_cancel_still_releases_a_retried_key(self, db_session: AsyncSession) -> None:
        """RC2-17: a proven-unexecuted retry releases exactly like the first attempt."""
        workspace = uuid.uuid4()
        await _create_quota(db_session, workspace)
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        await _reopen(ledger, "retry", 80, 50)
        assert await ledger.release("retry") is ReleaseStatus.RELEASED
        assert await ledger.release("retry") is ReleaseStatus.NO_RESERVATION
        assert await ledger.remaining() == pytest.approx(100.0)
        assert [state["released"] for state in await ledger.attempt_states("retry")] == [True, True]

    async def test_binding_that_does_not_resolve_is_refused_without_fallback(self, db_session: AsyncSession) -> None:
        """RC2-10 / RC2-18: an unknown identity is a conflict, never a lookup by key."""
        workspace = uuid.uuid4()
        await _create_quota(db_session, workspace)
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        first, second = await _reopen(ledger, "retry", 80, 50)
        assert (await ledger.settle(actual("retry", 20, str(uuid.uuid4())))).status is SettleStatus.CONFLICT
        assert (await ledger.settle(actual("retry", 20, "not-a-reservation"))).status is SettleStatus.CONFLICT
        assert (
            await ledger.settle(UsageRecord("retry", 0, UsageStatus.UNKNOWN, reservation_id=str(uuid.uuid4())))
        ).status is (SettleStatus.CONFLICT)
        new = await _attempt(db_session, second)
        assert not new.settled and new.usage_status is None
        assert await ledger.remaining() == pytest.approx(50.0)
        assert await ledger.reservation_state("retry", reservation_id=str(uuid.uuid4())) is None
        assert await ledger.usage_for("retry", reservation_id=str(uuid.uuid4())) is None
        # The released attempt's own identity is trusted and settles that row.
        assert (await ledger.settle(actual("retry", 80, first))).status is SettleStatus.SETTLED
        assert (await _attempt(db_session, first)).settled_units == 80

    async def test_binding_cannot_cross_keys_tenants_resources_or_windows(self, db_session: AsyncSession) -> None:
        """RC2-25 / RC2-26: a reservation identity only resolves inside its own scope."""
        left, right = uuid.uuid4(), uuid.uuid4()
        await _create_quota(db_session, left)
        await _create_quota(db_session, right)
        left_ledger = QuotaBudgetLedger(db_session, workspace_id=left)
        right_ledger = QuotaBudgetLedger(db_session, workspace_id=right)
        _, left_second = await _reopen(left_ledger, "shared", 80, 50)
        await _reopen(right_ledger, "shared", 80, 50)
        assert (await right_ledger.settle(actual("shared", 20, left_second))).status is SettleStatus.CONFLICT
        assert (await left_ledger.settle(actual("shared", 20, left_second))).status is SettleStatus.SETTLED
        assert await left_ledger.remaining() == pytest.approx(80.0)
        assert await right_ledger.remaining() == pytest.approx(50.0)
        rows = await _rows(db_session, "shared")
        assert {row.scope_id for row in rows} == {left, right}

        # A reservation identity resolves only inside its own resource scope.
        tokens = QuotaBudgetLedger(db_session, workspace_id=left, resource_type="tokens")
        cost_key = await left_ledger.reserve("scoped-cost", 10)
        tokens_key = await tokens.reserve("scoped-tokens", 10)
        assert cost_key.status is tokens_key.status is ReservationStatus.RESERVED
        assert (
            await tokens.settle(actual("scoped-tokens", 3, cost_key.reservation_id))
        ).status is SettleStatus.CONFLICT
        assert (
            await tokens.settle(actual("scoped-tokens", 3, tokens_key.reservation_id))
        ).status is SettleStatus.SETTLED

        # Another budget window keeps its existing constraint on the same key.
        await _create_quota(db_session, left, window_type="daily")
        daily = QuotaBudgetLedger(db_session, workspace_id=left, window_type="daily")
        assert (await daily.reserve("scoped-cost", 10)).status is ReservationStatus.CONFLICT
        assert (await daily.settle(actual("scoped-cost", 3, cost_key.reservation_id))).status is SettleStatus.CONFLICT
        assert await daily.reservation_state("scoped-cost") is None


class TestHistory:
    async def test_late_bound_actual_charges_its_original_period(self, db_session: AsyncSession, period_clock) -> None:
        """RC2-21: the old attempt's late figure lands in the window it was held in, the new one in its own."""
        workspace = uuid.uuid4()
        quota = await _create_quota(db_session, workspace)
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        first = await ledger.reserve("retry", 80)
        await _backdate(db_session, "retry", datetime(2026, 11, 30, 23, 0, tzinfo=UTC))
        await ledger.release("retry")
        period_clock.instant = datetime(2026, 12, 1, tzinfo=UTC)
        await QuotaService(db_session, workspace).record_usage("cost", "workspace", workspace, "monthly", 7)
        november = await db_session.scalar(
            select(QuotaUsageModel.id).where(QuotaUsageModel.quota_id == quota.id, QuotaUsageModel.used_value == 0)
        )
        second = await ledger.reserve("retry", 50)
        assert second.status is ReservationStatus.RESERVED

        assert (await ledger.settle(actual("retry", 80, first.reservation_id))).status is SettleStatus.SETTLED
        assert await _usage(db_session, quota.id) == [80, 7]
        assert (await _attempt(db_session, first.reservation_id)).settled_usage_id == november
        assert (await ledger.settle(actual("retry", 20, second.reservation_id))).status is SettleStatus.SETTLED
        assert await _usage(db_session, quota.id) == [80, 27]
        assert await ledger.remaining() == pytest.approx(73.0)
        # The correction of the old attempt never touches the new window.
        assert (await ledger.settle(actual("retry", 70, first.reservation_id))).status is SettleStatus.REVISED
        assert await _usage(db_session, quota.id) == [70, 27]

    async def test_reset_history_keeps_the_old_attempt_revision_in_conflict(
        self, db_session: AsyncSession, period_clock
    ) -> None:
        """RC2-22: a reset old window refuses the old attempt's correction; the new window is untouched."""
        workspace = uuid.uuid4()
        quota = await _create_quota(db_session, workspace)
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        first = await ledger.reserve("retry", 80)
        await _backdate(db_session, "retry", datetime(2026, 11, 30, 23, 0, tzinfo=UTC))
        await ledger.release("retry")
        period_clock.instant = datetime(2026, 12, 1, tzinfo=UTC)
        second = await ledger.reserve("retry", 50)
        assert second.status is ReservationStatus.RESERVED
        estimated = UsageRecord("retry", 80, UsageStatus.ESTIMATED, reservation_id=first.reservation_id)
        assert (await ledger.settle(estimated)).status is SettleStatus.SETTLED
        assert await _usage(db_session, quota.id) == [80, 0]

        # The operator resets the window the old attempt was charged to.
        period_clock.instant = datetime(2026, 11, 30, 23, 59, 59, tzinfo=UTC)
        assert await QuotaService(db_session, workspace).reset_quota(quota.id)
        period_clock.instant = datetime(2026, 12, 1, tzinfo=UTC)
        await QuotaService(db_session, workspace).record_usage("cost", "workspace", workspace, "monthly", 7)
        assert await _usage(db_session, quota.id) == [0, 7]

        assert (await ledger.settle(actual("retry", 70, first.reservation_id))).status is SettleStatus.CONFLICT
        assert (await ledger.settle(actual("retry", 70))).status is SettleStatus.CONFLICT
        assert (await ledger.settle(estimated)).status is SettleStatus.IDEMPOTENT_CONFIRMED
        assert (await ledger.settle(actual("retry", 20, second.reservation_id))).status is SettleStatus.SETTLED
        assert await _usage(db_session, quota.id) == [0, 27]
        assert await ledger.remaining() == pytest.approx(73.0)
        old = await _attempt(db_session, first.reservation_id)
        assert old.settlement_target == QuotaSettlementTarget.RESET and old.settled_units == 80

    async def test_unmetered_attempts_stay_unmetered(self, db_session: AsyncSession) -> None:
        """RC2-23: retries made without a quota definition settle as UNMETERED and stay apart."""
        workspace = uuid.uuid4()
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        first, second = await _reopen(ledger, "retry", 80, 50)
        assert (await ledger.settle(actual("retry", 10))).status is SettleStatus.CONFLICT
        assert (await ledger.settle(actual("retry", 10, first))).status is SettleStatus.SETTLED
        assert (await ledger.settle(actual("retry", 5, second))).status is SettleStatus.SETTLED
        assert (await _attempt(db_session, first)).settlement_target == QuotaSettlementTarget.UNMETERED
        quota = await _create_quota(db_session, workspace)
        assert (await ledger.settle(actual("retry", 12, first))).status is SettleStatus.REVISED
        assert await _usage(db_session, quota.id) == []
        assert await ledger.remaining() == pytest.approx(100.0)

    async def test_missing_original_period_or_target_conflicts_conservatively(
        self, db_session: AsyncSession, period_clock
    ) -> None:
        """RC2-24: no trusted original row (missing period, legacy row without target) means conflict, not a guess."""
        workspace = uuid.uuid4()
        quota = await _create_quota(db_session, workspace)
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        first = await ledger.reserve("retry", 80)
        await _backdate(db_session, "retry", datetime(2026, 10, 15, tzinfo=UTC))
        await ledger.release("retry")
        period_clock.instant = datetime(2026, 12, 1, tzinfo=UTC)
        await QuotaService(db_session, workspace).record_usage("cost", "workspace", workspace, "monthly", 7)
        second = await ledger.reserve("retry", 50)

        assert (await ledger.settle(actual("retry", 4, first.reservation_id))).status is SettleStatus.CONFLICT
        old = await _attempt(db_session, first.reservation_id)
        assert old.released and not old.settled and old.usage_status is None
        assert (await ledger.settle(actual("retry", 20, second.reservation_id))).status is SettleStatus.SETTLED
        assert await _usage(db_session, quota.id) == [0, 27]

        # A row settled before migration 010 recorded its target: a bound
        # correction is refused exactly like the unbound one, the replay confirms.
        db_session.add(
            QuotaReservationModel(
                invocation_key="legacy",
                resource_type="cost",
                scope="workspace",
                scope_id=workspace,
                window_type="monthly",
                units=5,
                settled=True,
                settled_units=4,
                settlement_target=None,
                usage_status="actual",
            )
        )
        await db_session.flush()
        legacy_id = str((await _rows(db_session, "legacy"))[0].id)
        assert (await ledger.settle(actual("legacy", 2, legacy_id))).status is SettleStatus.CONFLICT
        assert (await ledger.settle(actual("legacy", 2))).status is SettleStatus.CONFLICT
        assert (await ledger.settle(actual("legacy", 4, legacy_id))).status is SettleStatus.IDEMPOTENT_CONFIRMED
        assert await _usage(db_session, quota.id) == [0, 27]

    async def test_over_consumption_is_recorded_not_dropped(self, db_session: AsyncSession) -> None:
        """RC2-27: real usage above the hold or the balance is charged in full; the balance floors at zero."""
        workspace = uuid.uuid4()
        quota = await _create_quota(db_session, workspace)
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        first, second = await _reopen(ledger, "retry", 50, 50)
        assert (await ledger.settle(actual("retry", 120, second))).status is SettleStatus.SETTLED
        assert await _usage(db_session, quota.id) == [120]
        assert await ledger.remaining() == 0.0
        spent = await ledger.reserve("other", 1)
        assert spent.status is ReservationStatus.INSUFFICIENT and spent.reservation_id is None
        assert (await ledger.settle(actual("retry", 30, first))).status is SettleStatus.SETTLED
        assert await _usage(db_session, quota.id) == [150]

    async def test_rolled_back_bound_settlement_leaves_both_attempts_untouched(self, db_session: AsyncSession) -> None:
        """RC2-33: a rolled-back bound settlement leaves the released and the live row exactly as they were."""
        workspace = uuid.uuid4()
        quota = await _create_quota(db_session, workspace)
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        first, second = await _reopen(ledger, "retry", 80, 50)
        await db_session.commit()
        assert (await ledger.settle(actual("retry", 80, first))).status is SettleStatus.SETTLED
        await db_session.rollback()

        old, new = await _attempt(db_session, first), await _attempt(db_session, second)
        assert old.released and not old.settled and old.usage_status is None
        assert not new.released and not new.settled
        assert await ledger.remaining() == pytest.approx(50.0)
        assert await _usage(db_session, quota.id) == [0]


class TestAttemptReads:
    async def test_reservation_outcomes_carry_the_attempt_identity(self, db_session: AsyncSession) -> None:
        workspace = uuid.uuid4()
        await _create_quota(db_session, workspace)
        unmetered = QuotaBudgetLedger(db_session, workspace_id=uuid.uuid4())
        reserved = await unmetered.reserve("free", 5)
        assert reserved.status is ReservationStatus.RESERVED and reserved.reservation_id
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        first = await ledger.reserve("retry", 80)
        again = await ledger.reserve("retry", 80)
        assert again.reservation_id == first.reservation_id, "an idempotent reserve names the same attempt"
        assert (await ledger.reserve("retry", 30)).reservation_id is None
        assert (await ledger.reserve("other", 100)).reservation_id is None  # insufficient
        await ledger.release("retry")
        reopened = await ledger.reserve("retry", 50)
        assert reopened.reservation_id and reopened.reservation_id != first.reservation_id
        assert {str(row.id) for row in await _rows(db_session, "retry")} == {
            reopened.reservation_id,
            first.reservation_id,
        }

    async def test_attempt_states_and_bound_reads_see_one_attempt_each(self, db_session: AsyncSession) -> None:
        workspace = uuid.uuid4()
        await _create_quota(db_session, workspace)
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        first, second = await _reopen(ledger, "retry", 80, 50)
        states = await ledger.attempt_states("retry")
        assert {state["reservation_id"] for state in states} == {first, second}
        assert {key for key in states[0]} == {
            "reservation_id",
            "invocation_key",
            "units",
            "released",
            "settled",
            "unknown_hold",
            "usage_status",
        }
        by_id = {state["reservation_id"]: state for state in states}
        assert (by_id[second]["units"], by_id[second]["released"]) == (50, False)
        assert (by_id[first]["units"], by_id[first]["released"]) == (80, True)
        assert await ledger.attempt_states("absent") == []

        await ledger.settle(actual("retry", 20, second))
        assert await ledger.reservation_state("retry", reservation_id=first) == {
            "invocation_key": "retry",
            "units": 80,
            "released": True,
            "settled": False,
            "unknown_hold": False,
            "usage_status": None,
        }
        assert (await ledger.reservation_state("retry"))["settled"] is True
        assert (await ledger.usage_for("retry", reservation_id=second)).units == 20
        assert await ledger.usage_for("retry", reservation_id=first) is None

    async def test_bound_release_and_hold_address_one_attempt(self, db_session: AsyncSession) -> None:
        workspace = uuid.uuid4()
        await _create_quota(db_session, workspace)
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        first, second = await _reopen(ledger, "retry", 80, 50)
        assert await ledger.release("retry", reservation_id=first) is ReleaseStatus.NO_RESERVATION
        assert await ledger.hold_for_reconciliation("retry", reservation_id=first) is False
        assert await ledger.release("retry", reservation_id=str(uuid.uuid4())) is ReleaseStatus.NO_RESERVATION
        assert await ledger.release("retry", reservation_id=second) is ReleaseStatus.RELEASED
        assert await ledger.remaining() == pytest.approx(100.0)
        assert await ledger.hold_for_reconciliation("retry", reservation_id=first) is True
        assert await ledger.remaining() == pytest.approx(20.0)
        assert await ledger.release("retry") is ReleaseStatus.HELD_FOR_RECONCILIATION
        await _assert_hold_invariant(db_session)

    async def test_superseded_attempts_are_listed_separately_from_the_default_inventory(
        self, db_session: AsyncSession
    ) -> None:
        """A released attempt behind a reopened key holds no budget; it is inventoried only on request."""
        from scripts.m3_t5b1.settlement_reconciliation import superseded_attempt_rows

        workspace = uuid.uuid4()
        await _create_quota(db_session, workspace)
        ledger = QuotaBudgetLedger(db_session, workspace_id=workspace)
        first, second = await _reopen(ledger, "retry", 80, 50)
        conn = await db_session.connection()
        assert [row async for row in reconciliation_rows(conn, workspace)] == []
        superseded = [row async for row in superseded_attempt_rows(conn, workspace)]
        assert [(row["reason"], row["invocation_key"]) for row in superseded] == [("superseded_attempt", "retry")]
        assert len(superseded[0]["reservation_ref"]) == 64

        await ledger.settle(actual("retry", 20, second))
        assert [row async for row in superseded_attempt_rows(conn, workspace)] == superseded
        await ledger.settle(actual("retry", 80, first))
        assert [row async for row in superseded_attempt_rows(conn, workspace)] == []
        assert [row async for row in reconciliation_rows(conn, workspace)] == []
