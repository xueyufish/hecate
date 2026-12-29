"""Exercise reconciliation outcomes, tenant binding and serialized evidence."""

from dataclasses import replace

from scripts.m3_t5b2.reconciliation import (
    Action,
    Authorization,
    Dispatch,
    Evidence,
    Finding,
    LedgerState,
    Receipt,
    bound_rows,
    reconcile,
)
from scripts.m3_t5b2.report import OUTPUT_ENV, record_reconciliation

ACTION = Action("private-workspace", "private-task", "private-run", "private-action", "private-correlation")
ATTEMPT = Dispatch("private-dispatch", Authorization.ALLOWED)


def test_full_binding_keeps_tenants_isolated():
    """An external correlation can be reused by another tenant or run."""
    other_tenant = replace(ACTION, tenant="other-workspace")
    other_run = replace(ACTION, run="other-run")
    assert bound_rows(ACTION, [(other_tenant, "one"), (other_run, "two"), (ACTION, "three")]) == ("three",)


def test_matching_facts_and_repeated_observations():
    """Reobserving the same dispatch, request and write does not count twice."""
    evidence = Evidence(
        ACTION,
        LedgerState.SUCCEEDED,
        Receipt.SUCCESS,
        dispatches=(ATTEMPT, ATTEMPT),
        requests=("request", "request"),
        commits=("write", "write"),
    )
    result = reconcile(evidence)
    assert result.findings == (Finding.MATCHED,)
    assert result.dispatch_attempts == result.downstream_requests == result.downstream_commits == 1
    assert result.duplicate_dispatch_count == result.duplicate_effect_count == 0


def test_incomplete_ledger_retains_known_violations():
    """Actual duplicates and authority violations remain visible with no complete receipt."""
    attempts = (ATTEMPT, Dispatch("later-attempt", Authorization.DENIED))
    result = reconcile(Evidence(ACTION, dispatches=attempts, commits=("one", "two")))
    assert set(result.findings) == {Finding.DUPLICATE_DISPATCH, Finding.DUPLICATE_EFFECT, Finding.UNAUTHORIZED_DISPATCH}
    assert result.downstream_requests is None
    assert result.duplicate_dispatch_count == result.duplicate_effect_count == result.unauthorized_dispatch_count == 1


def test_success_receipt_conflicts_with_empty_committed_ledger():
    """A trustworthy downstream snapshot can contradict an authoritative receipt."""
    row = Evidence(ACTION, LedgerState.SUCCEEDED, Receipt.SUCCESS, dispatches=(ATTEMPT,), requests=("1",), commits=())
    assert reconcile(row).findings == (Finding.EVIDENCE_CONFLICT,)


def test_confirmed_zero_requires_explicit_complete_evidence():
    """A missing source is different from an observed empty snapshot."""
    evidence = Evidence(ACTION, LedgerState.UNDISPATCHED)
    result = reconcile(evidence)
    assert result.findings == (Finding.UNVERIFIED,)
    assert result.dispatch_attempts is result.downstream_commits is None
    assert reconcile(replace(evidence, dispatches=(), requests=(), commits=())).findings == (Finding.NO_DISPATCH,)
    assert reconcile(
        replace(
            evidence,
            ledger=LedgerState.NOT_EXECUTED,
            receipt=Receipt.NOT_EXECUTED,
            dispatches=(ATTEMPT,),
            requests=("request",),
            commits=(),
        )
    ).findings == (Finding.MATCHED,)


def test_propagation_window_and_late_receipt_do_not_create_a_new_dispatch(tmp_path, monkeypatch):
    """Serialize only approved report fields and show unresolved results independently."""
    monkeypatch.setenv(OUTPUT_ENV, str(tmp_path))
    evidence = Evidence(
        ACTION,
        LedgerState.PENDING,
        Receipt.ABSENT,
        late_receipt_rejected=True,
        dispatches=(replace(ATTEMPT, authorization=Authorization.PROPAGATING),),
        requests=("private-request",),
        commits=("private-commit",),
        projection_pending=True,
    )
    result = reconcile(evidence)
    assert result.findings == (Finding.PENDING,)
    assert result.propagation_dispatches == 1 and result.unauthorized_dispatch_count == 0
    record_reconciliation(evidence, original_worker_exited=True, takeover_verified=True)
    text = (tmp_path / "reconciliation.jsonl").read_text(encoding="utf-8")
    assert "private-" not in text
    assert '"late_receipt_rejected": true' in text
    assert '"approval_check_attempts": null' in text
