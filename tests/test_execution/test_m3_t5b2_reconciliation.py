"""Synthetic negative coverage for the reconciliation rules (RD01–RD16).

Nothing here writes rehearsal evidence: the samples only prove that the
classifier reports the expected violation and never a false ``matched``.
"""

from dataclasses import asdict, replace

import pytest

from scripts.m3_t5b2.reconciliation import (
    Action,
    ApprovalContract,
    Authorization,
    Dispatch,
    Evidence,
    Finding,
    LedgerState,
    Receipt,
    bound_rows,
    reconcile,
)

ACTION = Action("private-workspace", "private-task", "private-run", "private-action", "private-correlation")
ATTEMPT = Dispatch("private-dispatch", Authorization.ALLOWED)
ONE = {"dispatches": (ATTEMPT,), "requests": ("request",), "commits": ("commit",)}
SUCCEEDED = {"ledger": LedgerState.SUCCEEDED, "receipt": Receipt.SUCCESS, "projection_pending": False}


def _one_time(**changes):
    """A governed write whose approval was checked and consumed exactly once."""
    return Evidence(
        ACTION,
        **{"approval_contract": ApprovalContract.ONE_TIME, "approval_checks": 1, "approval_consumptions": 1, **changes},
    )


def _evidence(**changes):
    """A settled write without any declared approval contract."""
    return Evidence(ACTION, **{**SUCCEEDED, **ONE, **changes})


def test_rd01_one_time_approval_consumed_twice_is_not_matched():
    """The reported false ``matched`` for a repeated consumption."""
    result = reconcile(_one_time(**SUCCEEDED, **ONE, approval_checks=2, approval_consumptions=2, dispatcher_starts=1))
    assert Finding.MATCHED not in result.findings
    assert Finding.DUPLICATE_APPROVAL_CONSUMPTION in result.findings
    assert result.duplicate_approval_consumptions == 1
    assert result.dispatch_attempts == result.downstream_requests == result.downstream_commits == 1
    assert result.duplicate_dispatch_count == result.duplicate_effect_count == 0


def test_rd02_zero_dispatch_with_downstream_request_is_a_conflict():
    """The reported false ``matched`` for a request nobody dispatched."""
    evidence = Evidence(
        ACTION,
        LedgerState.NOT_EXECUTED,
        Receipt.NOT_EXECUTED,
        dispatches=(),
        requests=("request",),
        commits=(),
        projection_pending=False,
    )
    result = reconcile(evidence)
    assert result.findings == (Finding.EVIDENCE_CONFLICT,)
    assert "zero_dispatch_with_requests" in result.conflicts
    assert reconcile(replace(evidence, requests=())).findings == (Finding.MATCHED,)


@pytest.mark.parametrize("consumed", [2, 3])
def test_rd03_repeated_one_time_consumption_is_reported(consumed):
    """Every consumption beyond the first is a confirmed violation."""
    result = reconcile(_one_time(**SUCCEEDED, **ONE, approval_checks=consumed, approval_consumptions=consumed))
    assert Finding.DUPLICATE_APPROVAL_CONSUMPTION in result.findings
    assert result.duplicate_approval_consumptions == consumed - 1
    assert Finding.EVIDENCE_CONFLICT not in result.findings


def test_rd04_repeated_checks_and_dispatcher_starts_stay_legal():
    """Checks and dispatcher restarts are independent from the single consumption."""
    result = reconcile(
        _one_time(**SUCCEEDED, **ONE, approval_checks=3, dispatcher_starts=2),
    )
    assert result.findings == (Finding.MATCHED,)
    assert result.duplicate_dispatch_count == result.duplicate_approval_consumptions == 0
    assert result.unapproved_dispatch_count == 0


def test_rd05_actions_without_approval_remain_compatible():
    """Legacy evidence and an explicit no-approval declaration are both accepted."""
    legacy = Evidence(ACTION, **SUCCEEDED, **ONE)
    assert reconcile(legacy).findings == (Finding.MATCHED,)
    declared = replace(
        legacy, approval_contract=ApprovalContract.NOT_REQUIRED, approval_checks=0, approval_consumptions=0
    )
    assert reconcile(declared).findings == (Finding.MATCHED,)
    untouched = replace(
        declared, ledger=LedgerState.UNDISPATCHED, receipt=Receipt.UNKNOWN, dispatches=(), requests=(), commits=()
    )
    assert reconcile(untouched).findings == (Finding.NO_DISPATCH,)


@pytest.mark.parametrize("missing", [{"approval_consumptions": None}, {"approval_checks": None}])
def test_rd06_missing_required_approval_evidence_is_not_matched(missing):
    """A one-time action without complete approval evidence stays unverified."""
    result = reconcile(_one_time(**SUCCEEDED, **ONE, **missing))
    assert result.findings == (Finding.UNVERIFIED,)


@pytest.mark.parametrize("ledger", [LedgerState.NOT_EXECUTED, LedgerState.UNDISPATCHED, LedgerState.INTENT])
def test_rd07_confirmed_zero_dispatch_with_request_is_reported(ledger):
    """Any downstream request contradicts a confirmed zero dispatch."""
    evidence = Evidence(ACTION, ledger, dispatches=(), requests=("request",), commits=(), projection_pending=False)
    result = reconcile(evidence)
    assert Finding.EVIDENCE_CONFLICT in result.findings
    assert "zero_dispatch_with_requests" in result.conflicts
    assert Finding.MATCHED not in result.findings and Finding.NO_DISPATCH not in result.findings


@pytest.mark.parametrize("ledger", [LedgerState.NOT_EXECUTED, LedgerState.UNDISPATCHED])
def test_rd08_confirmed_zero_dispatch_with_commit_is_reported(ledger):
    """A committed effect without a dispatch is a conflict, never ``not_executed``."""
    evidence = Evidence(ACTION, ledger, dispatches=(), requests=(), commits=("commit",))
    result = reconcile(evidence)
    assert "zero_dispatch_with_commits" in result.conflicts
    assert Finding.MATCHED not in result.findings


def test_rd09_confirmed_zero_requests_with_commit_is_reported():
    """The downstream's own request log contradicts its committed effects."""
    evidence = Evidence(ACTION, **SUCCEEDED, dispatches=(ATTEMPT,), requests=(), commits=("commit",))
    result = reconcile(evidence)
    assert result.findings == (Finding.EVIDENCE_CONFLICT,)
    assert "zero_requests_with_commits" in result.conflicts


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"commits": ()}, "ledger_succeeded_without_effect"),
        ({"receipt": Receipt.NOT_EXECUTED}, "ledger_succeeded_without_effect"),
        ({"ledger": LedgerState.NOT_EXECUTED, "receipt": Receipt.SUCCESS}, "receipt_success_without_effect"),
        ({"requests": (), "commits": ()}, "receipt_success_without_effect"),
        ({"ledger": LedgerState.NOT_EXECUTED, "receipt": Receipt.NOT_EXECUTED}, "not_executed_with_commits"),
        ({"requests": ("one", "two")}, "requests_exceed_dispatches"),
    ],
)
def test_rd10_platform_receipt_and_flow_contradictions_are_reported(changes, reason):
    """Settled platform facts are checked against the receipt and the flow."""
    result = reconcile(_one_time(**{**SUCCEEDED, **ONE, **changes}))
    assert reason in result.conflicts, result
    assert Finding.EVIDENCE_CONFLICT in result.findings
    assert Finding.MATCHED not in result.findings


def test_rd11_dispatcher_restarts_are_not_duplicate_dispatches():
    """Two dispatcher starts with one dispatch are a recovery, not a repeat."""
    recovered = reconcile(_one_time(**SUCCEEDED, **ONE, dispatcher_starts=2))
    assert recovered.findings == (Finding.MATCHED,) and recovered.duplicate_dispatch_count == 0
    repeated = Dispatch("later-attempt", Authorization.ALLOWED)
    twice_dispatched = {**ONE, "dispatches": (ATTEMPT, repeated)}
    twice = reconcile(_one_time(**SUCCEEDED, **twice_dispatched, dispatcher_starts=2))
    assert twice.findings == (Finding.DUPLICATE_DISPATCH,) and twice.duplicate_dispatch_count == 1
    impossible = reconcile(_one_time(**SUCCEEDED, **twice_dispatched, dispatcher_starts=1))
    assert "dispatches_exceed_dispatcher_starts" in impossible.conflicts


def test_rd12_repeated_rows_are_deduplicated_but_contradictions_are_kept():
    """The same identifiers observed twice count once; the same event cannot be both allowed and denied."""
    repeated = Evidence(
        ACTION,
        **SUCCEEDED,
        dispatches=(ATTEMPT, ATTEMPT, ATTEMPT),
        requests=("request", "request"),
        commits=("commit", "commit"),
    )
    result = reconcile(repeated)
    assert result.findings == (Finding.MATCHED,)
    assert (result.dispatch_attempts, result.downstream_requests, result.downstream_commits) == (1, 1, 1)
    contradictory = Dispatch("private-dispatch", Authorization.DENIED)
    conflict = reconcile(replace(repeated, dispatches=(ATTEMPT, contradictory)))
    assert conflict.findings == (Finding.EVIDENCE_CONFLICT, Finding.UNAUTHORIZED_DISPATCH)
    assert "dispatch_authorization_contradicts" in conflict.conflicts
    assert conflict.dispatch_attempts == 1 and conflict.unauthorized_dispatch_count == 1


def test_rd13_several_violations_coexist():
    """One binding can be a duplicate, unauthorized, unapproved and conflicting at once."""
    evidence = Evidence(
        ACTION,
        LedgerState.PENDING,
        Receipt.SUCCESS,
        dispatches=(ATTEMPT, Dispatch("second", Authorization.DENIED)),
        requests=("one", "two"),
        commits=("one", "two", "three"),
        approval_checks=1,
        approval_consumptions=2,
        dispatcher_starts=1,
        projection_pending=False,
        approval_contract=ApprovalContract.ONE_TIME,
        late_receipt_rejected=False,
    )
    result = reconcile(evidence)
    assert set(result.findings) == {
        Finding.PENDING,
        Finding.DUPLICATE_DISPATCH,
        Finding.DUPLICATE_EFFECT,
        Finding.DUPLICATE_APPROVAL_CONSUMPTION,
        Finding.UNAUTHORIZED_DISPATCH,
        Finding.EVIDENCE_CONFLICT,
    }
    assert result.duplicate_dispatch_count == 1
    assert result.duplicate_effect_count == 2
    assert result.duplicate_approval_consumptions == 1
    assert result.unauthorized_dispatch_count == 1
    assert {
        "consumptions_exceed_checks",
        "pending_projection_settled",
        "pending_with_settled_receipt",
        "late_receipt_accepted",
        "dispatches_exceed_dispatcher_starts",
    } <= set(result.conflicts)


def test_rd14_missing_evidence_does_not_hide_observed_violations():
    """Unknown sources stay unknown while known duplicates remain visible."""
    attempts = (ATTEMPT, Dispatch("later-attempt", Authorization.DENIED))
    result = reconcile(Evidence(ACTION, dispatches=attempts, commits=("one", "two")))
    assert set(result.findings) == {Finding.DUPLICATE_DISPATCH, Finding.DUPLICATE_EFFECT, Finding.UNAUTHORIZED_DISPATCH}
    assert result.downstream_requests is None
    assert result.duplicate_dispatch_count == result.duplicate_effect_count == result.unauthorized_dispatch_count == 1


def test_rd15_tenants_with_identical_local_identifiers_never_join():
    """Another tenant or run reusing the correlation cannot supply rows or evidence."""
    other_tenant = replace(ACTION, tenant="other-workspace")
    other_run = replace(ACTION, run="other-run")
    rows = [(other_tenant, "foreign-request"), (other_run, "foreign-request"), (ACTION, "own-request")]
    assert bound_rows(ACTION, rows) == ("own-request",)
    own = reconcile(
        _one_time(**SUCCEEDED, requests=bound_rows(ACTION, rows), commits=("own-commit",), dispatches=(ATTEMPT,))
    )
    assert own.findings == (Finding.MATCHED,)
    foreign = reconcile(_one_time(**SUCCEEDED, requests=bound_rows(other_tenant, rows), commits=(), dispatches=()))
    assert foreign.findings == (Finding.EVIDENCE_CONFLICT,)
    assert own.downstream_requests == 1 and foreign.downstream_requests == 1


def test_rd16_legacy_evidence_shape_and_report_fields_are_preserved():
    """Older collectors keep working and serialized results only gain keys."""
    legacy = Evidence(
        ACTION,
        LedgerState.SUCCEEDED,
        Receipt.SUCCESS,
        True,
        (ATTEMPT,),
        ("request",),
        ("commit",),
        1,
        1,
        1,
        False,
    )
    result = asdict(reconcile(legacy))
    assert result["findings"] == (Finding.MATCHED,) and result["conflicts"] == ()
    assert set(result) == {
        "findings",
        "dispatch_attempts",
        "downstream_requests",
        "downstream_commits",
        "propagation_dispatches",
        "duplicate_dispatch_count",
        "duplicate_effect_count",
        "unauthorized_dispatch_count",
        "duplicate_approval_consumptions",
        "unapproved_dispatch_count",
        "conflicts",
    }
    assert legacy.approval_contract is ApprovalContract.UNKNOWN and legacy.successor_run is None


@pytest.mark.parametrize(
    ("evidence", "finding", "reason"),
    [
        (_one_time(**SUCCEEDED, **ONE, approval_checks=0), Finding.EVIDENCE_CONFLICT, "consumptions_exceed_checks"),
        (_one_time(**SUCCEEDED, **ONE, approval_consumptions=0), Finding.UNAPPROVED_DISPATCH, None),
        (
            _one_time(ledger=LedgerState.UNDISPATCHED, dispatches=(), requests=(), commits=(), approval_consumptions=1),
            Finding.EVIDENCE_CONFLICT,
            "consumption_without_dispatch",
        ),
        (
            _evidence(approval_contract=ApprovalContract.NOT_REQUIRED, approval_consumptions=1),
            Finding.EVIDENCE_CONFLICT,
            "consumption_without_requirement",
        ),
        (
            Evidence(
                ACTION,
                LedgerState.PENDING,
                dispatches=(ATTEMPT,),
                requests=("r",),
                commits=("c",),
                projection_pending=False,
            ),
            Finding.EVIDENCE_CONFLICT,
            "pending_projection_settled",
        ),
        (_evidence(projection_pending=True), Finding.EVIDENCE_CONFLICT, "settled_projection_pending"),
        (_evidence(approval_checks=-1), Finding.EVIDENCE_CONFLICT, "negative_count"),
        (
            _one_time(**SUCCEEDED, **ONE, successor_run="successor", successor_dispatches=1),
            Finding.DUPLICATE_DISPATCH,
            "successor_dispatched_original_action",
        ),
        (_one_time(**SUCCEEDED, **ONE, successor_run="successor"), Finding.UNVERIFIED, None),
        (_evidence(approval_consumptions=2), Finding.UNVERIFIED, None),
    ],
)
def test_contract_and_binding_edge_cases(evidence, finding, reason):
    """Consumption, projection, successor and unknown-contract rules."""
    result = reconcile(evidence)
    assert finding in result.findings, result
    if reason:
        assert reason in result.conflicts
    assert Finding.MATCHED not in result.findings
    if finding is Finding.UNAPPROVED_DISPATCH:
        assert result.unapproved_dispatch_count == 1


def test_pending_binding_with_one_consumption_and_late_rejection_stays_pending():
    """The JD26 shape: receipt lost, takeover, stale receipt refused, outcome unknown."""
    evidence = _one_time(
        ledger=LedgerState.PENDING,
        receipt=Receipt.ABSENT,
        late_receipt_rejected=True,
        dispatches=(ATTEMPT,),
        requests=("request",),
        commits=("commit",),
        dispatcher_starts=2,
        projection_pending=True,
    )
    result = reconcile(evidence)
    assert result.findings == (Finding.PENDING,) and result.conflicts == ()
    assert result.propagation_dispatches == 0 and result.unauthorized_dispatch_count == 0
