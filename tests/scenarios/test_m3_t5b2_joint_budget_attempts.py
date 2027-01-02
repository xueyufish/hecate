"""Joint budget-attempt verification on Agent C's final attempt semantics (JD23, JD24).

Each case pairs one reservation-attempt situation of the production
``QuotaBudgetLedger`` with a real pending business action of the same tenant:
the action is registered and claimed through the durable store exactly as a
worker that lost its receipt leaves it. The attempt rules under test are the
ones Agent C merged with P1-04: evidence bound to a ``reservation_id`` settles
that attempt alone, and unbound evidence for a key with several attempts is
refused instead of being guessed onto the newest row.
"""

from __future__ import annotations

import asyncio
import os
import uuid

import pytest
from hecate_durable.storage.lease import task_dispatch_lease_key
from hecate_governance.action import tool_arguments_digest
from hecate_governance.usage import ReleaseStatus, ReservationStatus, SettleStatus, UsageRecord, UsageStatus

from hecate.contracts.execution.durable import ActionIntent, ToolSideEffectClass
from hecate.ops.budget_reservations import MODEL_TOKEN_UNIT_SCALE, QuotaBudgetLedger
from scripts.m3_t5b2.report import record_joint
from tests.test_execution.conftest import HARNESS_WS as WS
from tests.test_execution.conftest import harness as harness
from tests.test_execution.test_m3_t5b2_postgres import _service, _submit
from tests.test_execution.test_m3_t5b2_postgres import authority as authority

pytestmark = [
    pytest.mark.skipif(
        not os.environ.get("HECATE_STEP6_POSTGRES_URL"), reason="requires isolated HECATE_STEP6_POSTGRES_URL"
    ),
    pytest.mark.timeout(150),
]
UNITS = 5


def _ledger(sessions) -> QuotaBudgetLedger:
    return QuotaBudgetLedger(None, workspace_id=WS, session_factory=sessions, unit_scale=MODEL_TOKEN_UNIT_SCALE)


async def _pending_action(harness) -> tuple[str, str]:
    """Register and claim one business action the way a worker that lost its receipt leaves it."""
    store = harness["store"]
    submitted = await _submit(harness)
    task_ref, run_ref = submitted.task_ref, submitted.run_ref
    action = uuid.uuid4().hex
    lease = await asyncio.to_thread(
        store.leases.acquire, task_dispatch_lease_key(task_ref.issuer_domain, task_ref.id), f"holder-{action}", 120
    )
    assert lease is not None
    await asyncio.to_thread(
        store.record_intent_ex,
        ActionIntent(
            action,
            "inventory.write",
            tool_arguments_digest({"sku": "order-1"}),
            ToolSideEffectClass.NON_IDEMPOTENT_WRITE,
        ),
        task_ref=task_ref,
        run_ref=run_ref,
        execution_id=action,
        lease=lease,
    )
    receipt, _ = await asyncio.to_thread(store.claim_ex, action, holder=lease.holder, lease=lease)
    assert receipt.claimed
    return submitted.task_ref.id, action


@pytest.mark.parametrize(
    "row", ["late_unknown_after_release", "old_actual_after_reopen", "duplicate_old_receipt_after_settlement"]
)
async def test_budget_attempts_stay_with_their_action(harness, authority, row):
    """One reservation-attempt rule next to one pending action; neither may rewrite the other."""
    admin, _ = authority
    sessions, store = harness["session_factory"], harness["store"]
    task_id, action = await _pending_action(harness)
    ledger = _ledger(sessions)
    key = f"model-{uuid.uuid4().hex}"
    facts: dict = {"row": row}
    if row == "late_unknown_after_release":
        # The original call was released; a late UNKNOWN must withdraw the release and hold the attempt.
        reserved = await ledger.reserve(key, UNITS)
        assert reserved.status is ReservationStatus.RESERVED and reserved.reservation_id
        assert await ledger.release(key, reservation_id=reserved.reservation_id) is ReleaseStatus.RELEASED
        late = await ledger.settle(UsageRecord(key, 0, UsageStatus.UNKNOWN, "outcome not established"))
        assert late.status is SettleStatus.SETTLED
        state = await ledger.reservation_state(key, reservation_id=reserved.reservation_id)
        assert state["unknown_hold"] and not state["released"] and not state["settled"]
        assert state["usage_status"] == "unknown"
        facts.update(late_unknown="release_withdrawn", released_and_held=0)
    elif row == "old_actual_after_reopen":
        # The key was reopened; the old attempt's ACTUAL may settle only its own attempt.
        first = await ledger.reserve(key, 8 * UNITS)
        assert await ledger.release(key, reservation_id=first.reservation_id) is ReleaseStatus.RELEASED
        second = await ledger.reserve(key, 3 * UNITS)
        assert second.status is ReservationStatus.RESERVED and second.reservation_id != first.reservation_id
        unbound = await ledger.settle(UsageRecord(key, 8 * UNITS, UsageStatus.ACTUAL))
        assert unbound.status is SettleStatus.CONFLICT  # never guessed onto the reopened attempt
        bound = await ledger.settle(
            UsageRecord(key, 8 * UNITS, UsageStatus.ACTUAL, reservation_id=first.reservation_id)
        )
        assert bound.status is SettleStatus.SETTLED
        current = await ledger.reservation_state(key, reservation_id=second.reservation_id)
        assert not current["settled"] and not current["released"] and not current["unknown_hold"]
        assert current["usage_status"] is None
        old = await ledger.reservation_state(key, reservation_id=first.reservation_id)
        assert old["settled"] and old["usage_status"] == "actual" and old["unknown_hold"] is False
        assert (await ledger.usage_for(key, reservation_id=second.reservation_id)) is None
        facts.update(late_actual="original_attempt_only", reopened_attempt="untouched", unbound_reports="refused")
    else:
        # The current attempt is settled; an old receipt arriving again never rewrites its usage.
        reserved = await ledger.reserve(key, UNITS)
        record = UsageRecord(key, UNITS, UsageStatus.ACTUAL, reservation_id=reserved.reservation_id)
        assert (await ledger.settle(record)).status is SettleStatus.SETTLED
        for _ in range(2):
            assert (await ledger.settle(record)).status is SettleStatus.IDEMPOTENT_CONFIRMED
        usage = await ledger.usage_for(key, reservation_id=reserved.reservation_id)
        assert usage is not None and usage.units == UNITS
        facts.update(settlement="idempotent_confirmed", settled_units=UNITS)
    # The business action stays pending throughout and remains readable by an authorized operator.
    recovery = await asyncio.to_thread(store.recovery, action)
    assert recovery.pending_reconciliation and recovery.last_outcome is None
    async with sessions.begin() as db:
        projection = await _service(db, harness).pending_reconciliation(WS, actor_user_id=admin)
    assert any((row_["task_id"], row_["action_key"]) == (task_id, action) for row_ in projection["actions"])
    attempts = await ledger.attempt_states(key)
    assert len(attempts) == (2 if row == "old_actual_after_reopen" else 1)
    facts.update(action="pending_reconciliation", attempts=len(attempts))
    record_joint("JD23" if row != "duplicate_old_receipt_after_settlement" else "JD24", tenant=str(WS), **facts)
