"""Budget input scale and retry invariants."""

from __future__ import annotations

from uuid import uuid4

import pytest
from hecate_governance.usage import ReservationStatus, SettleStatus, UsageRecord, UsageStatus
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.ops.budget_reservations import MODEL_TOKEN_UNIT_SCALE, QuotaBudgetLedger
from hecate.ops.quota import QuotaService


async def test_scaled_request_fits_exact_headroom(db_session: AsyncSession) -> None:
    """A reservation for the last model token units is admitted once."""
    workspace = uuid4()
    service = QuotaService(db_session, workspace)
    await service.create_quota(
        name="Scaled quota",
        resource_type="cost",
        scope="workspace",
        scope_id=workspace,
        window_type="monthly",
        limit_value=0.3,
    )
    ledger = QuotaBudgetLedger(db_session, workspace_id=workspace, unit_scale=MODEL_TOKEN_UNIT_SCALE)
    assert (await ledger.reserve("first", 20_000)).status is ReservationStatus.RESERVED
    exact = await ledger.reserve("last", 10_000)
    assert exact.status is ReservationStatus.RESERVED
    assert exact.remaining == pytest.approx(0, abs=1e-15)
    assert (await ledger.reserve("over", 1)).status is ReservationStatus.INSUFFICIENT
    assert (await ledger.reserve("last", 9_999)).status is ReservationStatus.CONFLICT
    assert (await ledger.settle(UsageRecord("last", 11_000, UsageStatus.ACTUAL))).status is SettleStatus.SETTLED
    assert (
        await ledger.settle(UsageRecord("last", 11_000, UsageStatus.ACTUAL))
    ).status is SettleStatus.IDEMPOTENT_CONFIRMED
    assert (await ledger.usage_for("last")).units == 11_000
    assert (await ledger.reserve("last", 10_000)).status is ReservationStatus.CONFLICT


async def test_unlimited_retry_reports_unlimited_headroom(db_session: AsyncSession) -> None:
    """Report unlimited headroom consistently for a repeated, open invocation."""
    ledger = QuotaBudgetLedger(db_session, workspace_id=uuid4())
    assert (await ledger.reserve("idempotent-unlimited", 1)).remaining == float("inf")
    again = await ledger.reserve("idempotent-unlimited", 1)
    assert again.status is ReservationStatus.RESERVED
    assert again.remaining == float("inf")
