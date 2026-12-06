"""Contract equivalence: the in-memory stub and the SQL store must satisfy the
same action-ledger assertions (M1-T3 / C test-base rework).

The shared assertions cover the business contracts that must hold regardless
of the backing implementation: one winner per concurrent action claim,
idempotent intent replay that conflicts on a changed digest, and the
unknown-outcome recovery semantics — ``pending_reconciliation`` is held and
recovery never re-dispatches an action whose outcome is unknown or settled.

The stub is process-local by design, so the cross-process dimensions
(claims surviving a restart, lease takeover, approval consumption) stay
exclusive to the SQL tiers in the fault-injection suite and are not asserted
here. Approval one-time consumption is platform-governed: the stub fleet has
no SQL approval table to consume, so that contract is covered by the SQL
tiers and the platform-side governance suites.
"""

from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest
from _helpers import POSTGRES_URL
from hecate_durable.contracts.durable import (
    ActionIntent,
    ActionLedgerState,
    ActionOutcome,
    ActionOutcomeRecord,
    IdempotencyConflictError,
)
from hecate_durable.contracts.tools import ToolSideEffectClass
from hecate_durable.storage import SqlDurableStore
from hecate_durable.stub import InMemoryActionLedger


def equivalence_dialects() -> list[str]:
    return ["stub", "sqlite"] + (["postgres"] if POSTGRES_URL else [])


# The PostgreSQL tier shares one physical database across the whole suite:
# every action key must be unique per pytest process so a previous run's
# active claims cannot leak into these assertions.
_RUN = uuid.uuid4().hex[:8]


def _key(name: str) -> str:
    return f"contract-{_RUN}-{name}"


def _digest(seed: str) -> str:
    return (seed * 2)[:64].ljust(64, "0")


def _intent(key: str, digest: str) -> ActionIntent:
    return ActionIntent(
        action_key=key,
        action_name="stub_ticket",
        arguments_digest=digest,
        side_effect_class=ToolSideEffectClass.EXTERNAL_SIDE_EFFECT,
    )


def _outcome(key: str, outcome: ActionOutcome) -> ActionOutcomeRecord:
    return ActionOutcomeRecord(action_key=key, outcome=outcome)


@pytest.fixture(params=equivalence_dialects(), ids=lambda d: d)
def ledger(request: pytest.FixtureRequest, tmp_path: Path):
    """The ledger surface under test: the stub double or the SQL store."""

    if request.param == "stub":
        yield InMemoryActionLedger()
        return
    if request.param == "sqlite":
        store = SqlDurableStore(f"sqlite:///{tmp_path / 'contract.db'}")
    else:
        store = SqlDurableStore(POSTGRES_URL)
    store.create_schema()
    try:
        yield store
    finally:
        store.dispose()


def test_concurrent_claims_admit_exactly_one_winner(ledger) -> None:
    key = _key("one-winner")
    ledger.record_intent(_intent(key, _digest("intent-one-winner")))
    ready = Barrier(2, timeout=5)

    def contend():
        ready.wait()
        return ledger.claim(key)

    with ThreadPoolExecutor(max_workers=2) as executor:
        contenders = [executor.submit(contend) for _ in range(2)]
        receipts = [contender.result() for contender in contenders]
    assert sum(receipt.claimed for receipt in receipts) == 1, receipts
    assert receipts[0].recovery.state is receipts[1].recovery.state


def test_intent_replay_conflicts_on_changed_digest(ledger) -> None:
    key = _key("digest-conflict")
    ledger.record_intent(_intent(key, _digest("original-digest")))
    with pytest.raises(IdempotencyConflictError):
        ledger.record_intent(_intent(key, _digest("changed-digest")))


def test_unknown_outcome_holds_pending_reconciliation_and_refuses_redispatch(ledger) -> None:
    key = _key("unknown-hold")
    ledger.record_intent(_intent(key, _digest("unknown-outcome")))
    assert ledger.claim(key).claimed is True

    # The write happened (or may have) but the result never came back: the
    # action holds for reconciliation instead of being re-dispatched.
    ledger.record_outcome(_outcome(key, ActionOutcome.UNKNOWN))
    recovery = ledger.recovery(key)
    assert recovery.state is ActionLedgerState.OUTCOME_UNKNOWN
    assert recovery.pending_reconciliation is True
    assert recovery.last_outcome is not None and recovery.last_outcome.outcome is ActionOutcome.UNKNOWN
    assert ledger.claim(key).claimed is False, "recovery must not re-dispatch an action with an unknown outcome"


def test_settled_success_refuses_redispatch_without_reconciliation(ledger) -> None:
    key = _key("settled")
    ledger.record_intent(_intent(key, _digest("settled-success")))
    assert ledger.claim(key).claimed is True
    ledger.record_outcome(_outcome(key, ActionOutcome.SUCCEEDED))

    assert ledger.claim(key).claimed is False
    recovery = ledger.recovery(key)
    assert recovery.pending_reconciliation is False
