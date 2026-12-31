"""Read-only reconciliation of explicitly bound action and downstream observations.

Every count is collected and judged independently. ``None`` means the source was
not observed; an empty tuple or ``0`` is a trusted empty observation. Observed
violations are never replaced by ``unverified`` and several findings can apply to
the same binding.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum


@dataclass(frozen=True)
class Action:
    """The full platform identity explicitly bound to the business correlation."""

    tenant: str
    task: str
    run: str
    action: str
    correlation: str


class Authorization(StrEnum):
    """Authorization known at dispatch admission, before downstream completion."""

    ALLOWED = "allowed"
    PROPAGATING = "revocation_propagating"
    DENIED = "denied"
    UNVERIFIED = "unverified"


@dataclass(frozen=True)
class Dispatch:
    """A real dispatch attempt and the authorization observed at admission."""

    event: str
    authorization: Authorization


class LedgerState(StrEnum):
    """Action ledger facts selected by an authorized caller."""

    UNDISPATCHED = "undispatched"
    INTENT = "intent"
    CLAIMED = "claimed"
    PENDING = "pending_reconciliation"
    SUCCEEDED = "succeeded"
    NOT_EXECUTED = "not_executed"
    UNKNOWN = "unknown"


class Receipt(StrEnum):
    """Final or late receipt status for the original action."""

    SUCCESS = "success"
    NOT_EXECUTED = "not_executed"
    UNKNOWN = "unknown"
    ABSENT = "absent"


class ApprovalContract(StrEnum):
    """Approval requirement of the action as declared by the evidence collector."""

    NOT_REQUIRED = "not_required"
    ONE_TIME = "one_time"
    UNKNOWN = "unknown"


class Finding(StrEnum):
    """Nonexclusive conclusions drawn from this action's evidence."""

    MATCHED = "matched"
    NO_DISPATCH = "no_dispatch_confirmed"
    PENDING = "pending_reconciliation"
    DUPLICATE_DISPATCH = "duplicate_dispatch"
    DUPLICATE_EFFECT = "duplicate_effect"
    DUPLICATE_APPROVAL_CONSUMPTION = "duplicate_approval_consumption"
    UNAPPROVED_DISPATCH = "unapproved_dispatch"
    UNAUTHORIZED_DISPATCH = "unauthorized_dispatch"
    EVIDENCE_CONFLICT = "evidence_conflict"
    UNVERIFIED = "unverified"


@dataclass(frozen=True)
class Evidence:
    """Snapshots for one established action binding; None indicates no source evidence.

    ``approval_checks`` counts check attempts, ``approval_consumptions`` counts
    committed one-time consumption transitions from persisted state changes or a
    trusted transaction audit. ``successor_run`` links a later run of the same
    task; ``successor_dispatches`` counts dispatch events of this original action
    observed under it.
    """

    action: Action
    ledger: LedgerState = LedgerState.UNKNOWN
    receipt: Receipt = Receipt.UNKNOWN
    late_receipt_rejected: bool | None = None
    dispatches: tuple[Dispatch, ...] | None = None
    requests: tuple[str, ...] | None = None
    commits: tuple[str, ...] | None = None
    approval_checks: int | None = None
    approval_consumptions: int | None = None
    dispatcher_starts: int | None = None
    projection_pending: bool | None = None
    approval_contract: ApprovalContract = ApprovalContract.UNKNOWN
    successor_run: str | None = None
    successor_dispatches: int | None = None


@dataclass(frozen=True)
class Result:
    """Counts and findings suitable for an anonymized report."""

    findings: tuple[Finding, ...]
    dispatch_attempts: int | None
    downstream_requests: int | None
    downstream_commits: int | None
    propagation_dispatches: int | None
    duplicate_dispatch_count: int | None
    duplicate_effect_count: int | None
    unauthorized_dispatch_count: int | None
    duplicate_approval_consumptions: int | None
    unapproved_dispatch_count: int | None
    conflicts: tuple[str, ...]


def _settled_facts_agree(evidence: Evidence, attempts: int | None, requests: int | None, commits: int | None) -> bool:
    """Require every delivery fact for a settled ledger; no count is inferred from another."""
    if evidence.projection_pending is True:
        return False
    if evidence.successor_run is not None and evidence.successor_dispatches is None:
        return False
    if evidence.ledger is LedgerState.SUCCEEDED and evidence.receipt is Receipt.SUCCESS:
        return attempts == requests == commits == 1
    if evidence.ledger is LedgerState.NOT_EXECUTED and evidence.receipt is Receipt.NOT_EXECUTED:
        return attempts is not None and requests is not None and commits == 0
    return False


def _approval_satisfied(evidence: Evidence, *, dispatched: bool) -> bool:
    """Check the consumption evidence against the declared contract only."""
    consumed = evidence.approval_consumptions
    if not dispatched:
        return not consumed
    if evidence.approval_contract is ApprovalContract.ONE_TIME:
        return evidence.approval_checks is not None and consumed == 1
    if evidence.approval_contract is ApprovalContract.NOT_REQUIRED:
        return not consumed
    return consumed is None or consumed <= 1


def reconcile(evidence: Evidence) -> Result:
    """Classify a snapshot without assigning meaning to missing observations."""
    findings = set[Finding]()
    conflicts = set[str]()
    attempts = None
    propagating = None
    unauthorized = None
    excess_dispatches = None
    duplicate_approvals = None
    unapproved = None
    if evidence.dispatches is not None:
        by_event: dict[str, set[Authorization]] = {}
        for dispatch in evidence.dispatches:
            by_event.setdefault(dispatch.event, set()).add(dispatch.authorization)
        attempts = len(by_event)
        unauthorized = sum(Authorization.DENIED in states for states in by_event.values())
        propagating = sum(Authorization.PROPAGATING in states for states in by_event.values())
        excess_dispatches = max(0, attempts - 1)
        if unauthorized:
            findings.add(Finding.UNAUTHORIZED_DISPATCH)
        if excess_dispatches:
            findings.add(Finding.DUPLICATE_DISPATCH)
        if any(len(states) > 1 for states in by_event.values()):
            findings.add(Finding.EVIDENCE_CONFLICT)
            conflicts.add("dispatch_authorization_contradicts")
        if any(Authorization.UNVERIFIED in states for states in by_event.values()):
            findings.add(Finding.UNVERIFIED)
    successors = evidence.successor_dispatches
    if successors is not None and successors > 0:
        # The original binding must never travel under a later run of the task.
        findings.add(Finding.DUPLICATE_DISPATCH)
        conflicts.add("successor_dispatched_original_action")
        excess_dispatches = (excess_dispatches or 0) + successors
    requests = len(set(evidence.requests)) if evidence.requests is not None else None
    commits = len(set(evidence.commits)) if evidence.commits is not None else None
    excess_effects = max(0, commits - 1) if commits is not None else None
    if excess_effects:
        findings.add(Finding.DUPLICATE_EFFECT)
    if evidence.ledger is LedgerState.PENDING or evidence.projection_pending is True:
        findings.add(Finding.PENDING)

    def conflict(reason: str) -> None:
        findings.add(Finding.EVIDENCE_CONFLICT)
        conflicts.add(reason)

    ledger, receipt = evidence.ledger, evidence.receipt
    settled = ledger in (LedgerState.SUCCEEDED, LedgerState.NOT_EXECUTED)
    if attempts == 0 and requests:
        conflict("zero_dispatch_with_requests")
    if attempts == 0 and commits:
        conflict("zero_dispatch_with_commits")
    if requests == 0 and commits:
        conflict("zero_requests_with_commits")
    if attempts is not None and requests is not None and attempts < requests:
        conflict("requests_exceed_dispatches")
    starts = evidence.dispatcher_starts
    if attempts is not None and starts is not None and attempts > starts:
        conflict("dispatches_exceed_dispatcher_starts")
    if ledger is LedgerState.SUCCEEDED and (commits == 0 or receipt is Receipt.NOT_EXECUTED):
        conflict("ledger_succeeded_without_effect")
    if ledger in (LedgerState.UNDISPATCHED, LedgerState.INTENT) and bool(attempts or requests or commits):
        conflict("ledger_undispatched_with_activity")
    if receipt is Receipt.SUCCESS and (commits == 0 or ledger is LedgerState.NOT_EXECUTED):
        conflict("receipt_success_without_effect")
    if (receipt is Receipt.NOT_EXECUTED or ledger is LedgerState.NOT_EXECUTED) and bool(commits):
        conflict("not_executed_with_commits")
    if ledger is LedgerState.PENDING and evidence.projection_pending is False:
        conflict("pending_projection_settled")
    if settled and evidence.projection_pending is True:
        conflict("settled_projection_pending")
    if ledger is LedgerState.PENDING and receipt in (Receipt.SUCCESS, Receipt.NOT_EXECUTED):
        conflict("pending_with_settled_receipt")
    if evidence.late_receipt_rejected is False:
        conflict("late_receipt_accepted")

    checks, consumed = evidence.approval_checks, evidence.approval_consumptions
    counts = (checks, consumed, starts, evidence.successor_dispatches)
    if any(value is not None and value < 0 for value in counts):
        conflict("negative_count")
    if checks is not None and consumed is not None and consumed > checks:
        conflict("consumptions_exceed_checks")
    contract = evidence.approval_contract
    if contract is ApprovalContract.ONE_TIME:
        if consumed is not None:
            # An observed zero is reported as 0 like every other count; only None stays unknown.
            duplicate_approvals = max(0, consumed - 1)
            if consumed > 1:
                findings.add(Finding.DUPLICATE_APPROVAL_CONSUMPTION)
            if attempts is not None:
                unapproved = attempts if consumed == 0 and attempts > 0 else 0
                if unapproved:
                    findings.add(Finding.UNAPPROVED_DISPATCH)
            if consumed >= 1 and attempts == 0:
                conflict("consumption_without_dispatch")
    elif contract is ApprovalContract.NOT_REQUIRED:
        if consumed:
            conflict("consumption_without_requirement")
    elif consumed is not None and consumed > 1:
        # A multi-use approval could legitimately be re-checked, so the contract is needed.
        findings.add(Finding.UNVERIFIED)

    if not findings:
        dispatched = bool(attempts)
        if (
            evidence.ledger is LedgerState.UNDISPATCHED
            and attempts == requests == commits == 0
            and not successors
            and _approval_satisfied(evidence, dispatched=dispatched)
        ):
            findings.add(Finding.NO_DISPATCH)
        elif _settled_facts_agree(evidence, attempts, requests, commits) and _approval_satisfied(
            evidence, dispatched=dispatched
        ):
            findings.add(Finding.MATCHED)
        else:
            findings.add(Finding.UNVERIFIED)
    return Result(
        tuple(sorted(findings)),
        attempts,
        requests,
        commits,
        propagating,
        excess_dispatches,
        excess_effects,
        unauthorized,
        duplicate_approvals,
        unapproved,
        tuple(sorted(conflicts)),
    )


def bound_rows(action: Action, rows: Iterable[tuple[Action, str]]) -> tuple[str, ...]:
    """Select records using the complete server binding, with no temporal fallback."""
    return tuple(event for binding, event in rows if binding == action)
