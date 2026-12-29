"""Write only allowlisted rehearsal evidence and pytest outcomes."""

from __future__ import annotations

import json
import os
from collections.abc import Generator
from dataclasses import asdict
from datetime import UTC
from itertools import count
from pathlib import Path

import pytest

from .reconciliation import Evidence, reconcile
from .timeline import METRICS, Interval, Point, Stamp, denial_window, elapsed

OUTPUT_ENV = "HECATE_M3_T5B2_OUTPUT"
_observations = count(1)
_cases = count(1)


def _directory() -> Path | None:
    value = os.environ.get(OUTPUT_ENV)
    return Path(value) if value else None


def _append(name: str, data: dict[str, object]) -> None:
    output = _directory()
    if output is not None:
        with (output / name).open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(data, allow_nan=False) + "\n")


def record_timeline(
    *,
    subject: str,
    load: str,
    points: dict[Point, Stamp],
    wake_allowed: Stamp | None,
    dispatch_allowed: Stamp | None,
    probe_interval_ms: float,
    pool_wait_ms: float | None = None,
    directory: bool = False,
    unavailable_held: bool | None = None,
    action_alias: str | None = None,
    authority_reads: int | None = None,
    last_authority_allowed: Stamp | None = None,
    background_transaction_ms: list[float] | None = None,
    probe_failure: str | None = None,
) -> None:
    """Emit the fixed timeline schema with relative timing and sample-local aliases."""
    if subject not in {"principal", "sponsor", "initiator"} or load not in {"L1", "L2", "L3", "L4", "L5", "L6"}:
        raise ValueError("unknown rehearsal subject or load")
    if probe_failure not in {None, "observation_failed", "timeout"}:
        raise ValueError("unknown probe failure")
    metrics = {}
    for name, (start, end) in METRICS.items():
        if probe_failure and end in {Point.OBSERVED, Point.WAKE_DENIED, Point.DISPATCH_DENIED} and end not in points:
            metrics[name] = asdict(Interval(reason=probe_failure))
        else:
            metrics[name] = asdict(elapsed(points.get(start), points.get(end)))
    _append(
        "timeline.jsonl",
        {
            "sample_alias": f"sample-{next(_observations)}",
            "tenant_alias": "tenant-1",
            "scenario": "crash-recovery" if action_alias else "revocation",
            "action_alias": action_alias,
            "subject_kind": subject,
            "load": load,
            "authority_source": "mock_directory"
            if directory
            else ("platform_principal_registry" if subject == "principal" else "membership_fault_injection"),
            "authority_version_alias": "version-2" if directory else None,
            "clock_quality": "same_host_monotonic",
            "probe_interval_ms": probe_interval_ms,
            "connection_wait_ms": pool_wait_ms,
            "source_unavailable_held": unavailable_held,
            "authority_reads": authority_reads,
            "last_authority_allowed": last_authority_allowed.utc.isoformat() if last_authority_allowed else None,
            "background_transactions": len(background_transaction_ms)
            if background_transaction_ms is not None
            else None,
            "max_background_transaction_ms": max(background_transaction_ms) if background_transaction_ms else None,
            "points": {
                point.value: points[point].utc.astimezone(UTC).isoformat() if point in points else None
                for point in Point
            },
            "wake_last_allowed": wake_allowed.utc.isoformat() if wake_allowed else None,
            "dispatch_last_allowed": dispatch_allowed.utc.isoformat() if dispatch_allowed else None,
            "wake_window": asdict(denial_window(wake_allowed, points.get(Point.WAKE_DENIED))),
            "dispatch_window": asdict(denial_window(dispatch_allowed, points.get(Point.DISPATCH_DENIED))),
            "metrics": metrics,
            "probe_failure": probe_failure,
        },
    )


def record_reconciliation(evidence: Evidence, *, original_worker_exited: bool, takeover_verified: bool) -> str:
    """Emit derived counts without the internal join keys or receipt body."""
    observation = next(_observations)
    action_alias = f"action-{observation}"
    _append(
        "reconciliation.jsonl",
        {
            "sample_alias": f"sample-{observation}",
            "tenant_alias": "tenant-1",
            "action_alias": action_alias,
            "ledger": evidence.ledger,
            "receipt_status": evidence.receipt,
            "approval_check_attempts": evidence.approval_checks,
            "approval_consumptions": evidence.approval_consumptions,
            "dispatcher_starts": evidence.dispatcher_starts,
            "projection_pending": evidence.projection_pending,
            "late_receipt_rejected": evidence.late_receipt_rejected,
            "original_worker_exited": original_worker_exited,
            "takeover_verified": takeover_verified,
            **asdict(reconcile(evidence)),
        },
    )
    return action_alias


def record_approval_race(*, contenders: int, approval_consumptions: int | None, dispatch_attempts: int) -> None:
    """Report the committed approval and separately counted registry invocations."""
    _append(
        "approval-race.jsonl",
        {
            "sample_alias": f"sample-{next(_observations)}",
            "contenders": contenders,
            "approval_check_attempts": None,
            "approval_consumptions": approval_consumptions,
            "dispatch_attempts": dispatch_attempts,
            "downstream_requests": None,
            "downstream_commits": None,
        },
    )


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    """Log stable diagnostic categories before test resource teardown."""
    report = yield
    if report.passed and report.when != "call":
        return report
    output = _directory()
    if output is None:
        return report
    # Parametrization and exception messages can contain private values.
    file = item.path.name
    test = item.name.split("[", 1)[0]
    exception = call.excinfo.typename if call.excinfo else None
    exception = (
        exception
        if exception in {"AssertionError", "TimeoutError", "OperationalError", "ProgrammingError", "ExceptionGroup"}
        else ("other" if exception else None)
    )
    row = {
        "case_alias": f"case-{next(_cases)}",
        "test_file": file,
        "test": test,
        "phase": report.when,
        "result": report.outcome,
        "exception": exception,
        "reason": "test_failure" if report.failed else "test_skipped" if report.skipped else None,
    }
    _append("checks.jsonl", row)
    if report.failed:
        try:
            with (output / "first-failure.json").open("x", encoding="utf-8") as stream:
                json.dump(row, stream)
        except FileExistsError:
            pass
    return report
