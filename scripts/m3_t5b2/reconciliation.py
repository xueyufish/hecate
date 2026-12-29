"""Read-only reconciliation of explicitly bound action and downstream observations."""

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


class Finding(StrEnum):
    """Nonexclusive conclusions drawn from this action's evidence."""

    MATCHED = "matched"
    NO_DISPATCH = "no_dispatch_confirmed"
    PENDING = "pending_reconciliation"
    DUPLICATE_DISPATCH = "duplicate_dispatch"
    DUPLICATE_EFFECT = "duplicate_effect"
    UNAUTHORIZED_DISPATCH = "unauthorized_dispatch"
    EVIDENCE_CONFLICT = "evidence_conflict"
    UNVERIFIED = "unverified"


@dataclass(frozen=True)
class Evidence:
    """Snapshots for one established action binding; None indicates no source evidence."""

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


def reconcile(evidence: Evidence) -> Result:
    """Classify a snapshot without assigning meaning to missing observations."""
    findings = set[Finding]()
    attempts = None
    propagating = None
    unauthorized = None
    if evidence.dispatches is not None:
        by_event: dict[str, set[Authorization]] = {}
        for dispatch in evidence.dispatches:
            by_event.setdefault(dispatch.event, set()).add(dispatch.authorization)
        attempts = len(by_event)
        unauthorized = sum(Authorization.DENIED in states for states in by_event.values())
        propagating = sum(Authorization.PROPAGATING in states for states in by_event.values())
        if unauthorized:
            findings.add(Finding.UNAUTHORIZED_DISPATCH)
        if any(len(states) > 1 for states in by_event.values()):
            findings.add(Finding.EVIDENCE_CONFLICT)
        if any(Authorization.UNVERIFIED in states for states in by_event.values()):
            findings.add(Finding.UNVERIFIED)
    requests = len(set(evidence.requests)) if evidence.requests is not None else None
    commits = len(set(evidence.commits)) if evidence.commits is not None else None
    excess_dispatches = max(0, attempts - 1) if attempts is not None else None
    excess_effects = max(0, commits - 1) if commits is not None else None
    if excess_dispatches:
        findings.add(Finding.DUPLICATE_DISPATCH)
    if excess_effects:
        findings.add(Finding.DUPLICATE_EFFECT)
    if evidence.ledger is LedgerState.PENDING or evidence.projection_pending is True:
        findings.add(Finding.PENDING)
    settled = evidence.ledger in (LedgerState.SUCCEEDED, LedgerState.NOT_EXECUTED)
    conflict = (
        evidence.ledger is LedgerState.SUCCEEDED
        and (commits == 0 or evidence.receipt is Receipt.NOT_EXECUTED)
        or evidence.ledger in (LedgerState.UNDISPATCHED, LedgerState.INTENT)
        and bool(attempts or requests or commits)
        or evidence.receipt is Receipt.SUCCESS
        and (commits == 0 or evidence.ledger is LedgerState.NOT_EXECUTED)
        or (evidence.receipt is Receipt.NOT_EXECUTED or evidence.ledger is LedgerState.NOT_EXECUTED)
        and bool(commits)
        or evidence.ledger is LedgerState.PENDING
        and evidence.projection_pending is False
        or settled
        and evidence.projection_pending is True
    )
    if conflict:
        findings.add(Finding.EVIDENCE_CONFLICT)
    if not findings:
        if evidence.ledger is LedgerState.UNDISPATCHED and attempts == requests == commits == 0:
            findings.add(Finding.NO_DISPATCH)
        elif (
            evidence.ledger is LedgerState.SUCCEEDED
            and evidence.receipt is Receipt.SUCCESS
            and attempts == requests == commits == 1
        ) or (
            evidence.ledger is LedgerState.NOT_EXECUTED
            and evidence.receipt is Receipt.NOT_EXECUTED
            and attempts is not None
            and requests is not None
            and commits == 0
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
    )


def bound_rows(action: Action, rows: Iterable[tuple[Action, str]]) -> tuple[str, ...]:
    """Select records using the complete server binding, with no temporal fallback."""
    return tuple(event for binding, event in rows if binding == action)
