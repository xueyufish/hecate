"""Write only allowlisted rehearsal evidence and pytest outcomes."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Generator
from dataclasses import asdict
from datetime import UTC
from itertools import count
from pathlib import Path

import pytest

from .reconciliation import Evidence, reconcile
from .timeline import METRICS, Interval, Point, Stamp, denial_window, elapsed

OUTPUT_ENV = "HECATE_M3_T5B2_OUTPUT"
BUDGET_KEYS = ("model_calls", "reservations", "settled", "unknown_hold", "released", "settled_units")
SKILL_KEYS = (
    "skill_executions",
    "frozen_version_pinned",
    "frozen_version_executed",
    "later_version_published",
    "later_version_used",
    "binding_verified",
    "model_calls_in_chain",
    "chain_reservations",
    "control_reservations",
    "approval_checks",
    "approval_consumptions",
    "dispatch_attempts",
    "downstream_requests",
    "downstream_commits",
    "original_worker_exited",
    "takeover_fencing",
    "late_receipt_rejected",
    "dispatcher_starts",
    "restored_identity_redispatches",
)
UNKNOWN_TENANT = "tenant-unspecified"
_SAFE_PARAMS = re.compile(r"[A-Za-z0-9]+(?:[-_][A-Za-z0-9]+)*")
_SAFE_FACT = re.compile(r"[a-z][a-z0-9_]*(?:[./-][a-z0-9_]+)*")
_HEX = re.compile(r"[0-9a-f]+")
_observations = count(1)
_cases = count(1)
_tenants: dict[str, str] = {}
# The test currently running: every evidence row it writes carries that case,
# so the acceptance can prove which scenario produced which observation.
_current_item: pytest.Item | None = None
# Outcome rows always go to the directory the session started with; a test that
# redirects OUTPUT_ENV for its own synthetic rows must not hide its own outcome.
_session_output: Path | None = None


def pytest_configure(config: pytest.Config) -> None:
    """Freeze the outcome directory before any test can redirect the evidence environment."""
    global _session_output
    value = os.environ.get(OUTPUT_ENV)
    _session_output = Path(value) if value else None


@pytest.hookimpl(trylast=True)
def pytest_runtest_setup(item: pytest.Item) -> None:
    """Bind evidence written by this test (and its fixtures) to its case key."""
    global _current_item
    _current_item = item


@pytest.hookimpl(wrapper=True, trylast=True)
def pytest_runtest_teardown(item: pytest.Item, nextitem: pytest.Item | None) -> Generator[None, None, None]:
    """Release the binding only after the test's own teardown finished."""
    global _current_item
    result = yield
    if _current_item is item:
        _current_item = None
    return result


def current_case() -> str | None:
    """Matrix key of the running test, or ``None`` outside a test.

    The plugin hooks bind the exact item; without the plugin (a plain pytest
    run) pytest's own ``PYTEST_CURRENT_TEST`` marker names the node instead.
    """
    item = _current_item
    if item is not None:
        return case_id(item.path, item.config.rootpath, item.name)
    marker = os.environ.get("PYTEST_CURRENT_TEST", "")
    node = marker.rsplit(" (", 1)[0]
    file, separator, name = node.partition("::")
    if not separator or not file.startswith("tests/"):
        return None
    return case_id(Path(file), Path(), name)


def _directory() -> Path | None:
    value = os.environ.get(OUTPUT_ENV)
    return Path(value) if value else None


def _append(name: str, data: dict[str, object], output: Path | None = None) -> None:
    target = output if output is not None else _directory()
    if target is not None:
        with (target / name).open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(data, allow_nan=False) + "\n")


def tenant_alias(tenant: str | None) -> str:
    """Alias one real tenant per process; the identifier itself never reaches a report."""
    if tenant is None:
        return UNKNOWN_TENANT
    return _tenants.setdefault(tenant, f"tenant-{len(_tenants) + 1}")


def case_id(path: Path, root: Path, name: str) -> str:
    """Stable test key for the acceptance matrix; parameter values are reduced to safe ids."""
    try:
        file = path.relative_to(root).as_posix()
    except ValueError:
        file = path.name
    base, separator, params = name.partition("[")
    if separator and _safe_params(params.rstrip("]")):
        return f"{file}::{base}[{params}"
    return f"{file}::{base}"


def _safe_params(params: str) -> bool:
    """Accept readable pytest ids and refuse anything that looks like an identifier."""
    if not _SAFE_PARAMS.fullmatch(params):
        return False
    parts = params.split("-")
    return not (all(_HEX.fullmatch(part) for part in parts) and sum(map(len, parts)) >= 16)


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
    tenant: str | None = None,
    sample_alias: str | None = None,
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
    observation = next(_observations)
    _append(
        "timeline.jsonl",
        {
            "case": current_case(),
            "sample_alias": sample_alias or f"sample-{observation}",
            "tenant_alias": tenant_alias(tenant),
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


def record_reconciliation(
    evidence: Evidence,
    *,
    original_worker_exited: bool,
    takeover_verified: bool,
    budget: dict[str, int | float | None] | None = None,
    synthetic: bool = False,
    sample_alias: str | None = None,
) -> str:
    """Emit derived counts without the internal join keys or receipt body.

    ``synthetic`` rows exercise the classifier with invented violations and are
    excluded from real rehearsal statistics and from the acceptance verdict.
    """
    observation = next(_observations)
    action_alias = f"action-{observation}"
    row = {
        "case": current_case(),
        "sample_alias": sample_alias or f"sample-{observation}",
        "tenant_alias": tenant_alias(evidence.action.tenant),
        "action_alias": action_alias,
        "synthetic": synthetic,
        "ledger": evidence.ledger,
        "receipt_status": evidence.receipt,
        "approval_contract": evidence.approval_contract,
        "successor_run_linked": True if evidence.successor_run is not None else None,
        "approval_check_attempts": evidence.approval_checks,
        "approval_consumptions": evidence.approval_consumptions,
        "dispatcher_starts": evidence.dispatcher_starts,
        "projection_pending": evidence.projection_pending,
        "late_receipt_rejected": evidence.late_receipt_rejected,
        "original_worker_exited": original_worker_exited,
        "takeover_verified": takeover_verified,
        **asdict(reconcile(evidence)),
    }
    if budget is not None:
        row["budget"] = {key: budget.get(key) for key in BUDGET_KEYS}
    _append("reconciliation.jsonl", row)
    return action_alias


def record_approval_race(
    *,
    contenders: int,
    approval_consumptions: int | None,
    dispatch_attempts: int,
    approval_check_attempts: int | None = None,
    downstream_requests: int | None = None,
    downstream_commits: int | None = None,
) -> str:
    """Report the committed approval and separately counted registry invocations."""
    alias = f"sample-{next(_observations)}"
    _append(
        "approval-race.jsonl",
        {
            "case": current_case(),
            "sample_alias": alias,
            "contenders": contenders,
            "approval_check_attempts": approval_check_attempts,
            "approval_consumptions": approval_consumptions,
            "dispatch_attempts": dispatch_attempts,
            "downstream_requests": downstream_requests,
            "downstream_commits": downstream_commits,
        },
    )
    return alias


def record_joint(
    code: str, *, tenant: str | None = None, passed: bool = True, sample_alias: str | None = None, **facts: object
) -> str:
    """Record one acceptance code with the scalar facts its own assertion proved.

    Facts are limited to numbers, booleans and fixed lowercase categories so a
    joint row can never carry identifiers, bodies or connection material.
    """
    if not re.fullmatch(r"JD\d{2}", code):
        raise ValueError("unknown acceptance code")
    safe: dict[str, object] = {}
    for key, value in facts.items():
        if (
            isinstance(value, bool | int | float)
            or value is None
            or isinstance(value, str)
            and _SAFE_FACT.fullmatch(value)
        ):
            safe[key] = value
        else:
            raise ValueError("joint facts must be scalars or fixed categories")
    observation = next(_observations)
    alias = sample_alias or f"sample-{observation}"
    _append(
        "joint.jsonl",
        {
            "case": current_case(),
            "code": code,
            "sample_alias": alias,
            "tenant_alias": tenant_alias(tenant),
            "passed": passed,
            "facts": safe,
        },
    )
    return alias


def record_skill(
    *,
    action_alias: str,
    tenant: str | None = None,
    sample_alias: str | None = None,
    synthetic: bool = False,
    **observations: object,
) -> str:
    """Record the frozen-Skill execution facts of one bound business action.

    Only the allowlisted counts and categories survive; Skill content, package
    digests, tool arguments and version identifiers stay in the test context.
    """
    if not re.fullmatch(r"action-\d+", action_alias):
        raise ValueError("skill evidence requires a local action alias")
    safe: dict[str, object] = {}
    for key in SKILL_KEYS:
        value = observations.pop(key, None)
        if (
            value is not None
            and not isinstance(value, bool | int | float)
            and not (isinstance(value, str) and _SAFE_FACT.fullmatch(value))
        ):
            raise ValueError("skill evidence must be counts or fixed categories")
        safe[key] = value
    if observations:
        raise ValueError(f"unknown skill evidence: {sorted(observations)}")
    observation = next(_observations)
    alias = sample_alias or f"sample-{observation}"
    _append(
        "skill.jsonl",
        {
            "case": current_case(),
            "sample_alias": alias,
            "tenant_alias": tenant_alias(tenant),
            "action_alias": action_alias,
            "synthetic": synthetic,
            "observations": safe,
        },
    )
    return alias


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    """Log stable diagnostic categories before test resource teardown."""
    report = yield
    if report.passed and report.when != "call":
        return report
    output = _session_output
    if output is None:
        return report
    # Parametrization and exception messages can contain private values.
    outcome: str = report.outcome
    if outcome == "skipped" and hasattr(report, "wasxfail"):
        outcome = "xfail"
    row = {
        "case_alias": f"case-{next(_cases)}",
        "case": case_id(item.path, item.config.rootpath, item.name),
        "test_file": item.path.name,
        "test": item.name.split("[", 1)[0],
        "phase": report.when,
        "result": outcome,
        "exception": _exception_category(call),
        "reason": "test_failure"
        if report.failed
        else "expected_failure"
        if outcome == "xfail"
        else "test_skipped"
        if report.skipped
        else None,
    }
    _append("checks.jsonl", row, output)
    if report.failed:
        try:
            with (output / "first-failure.json").open("x", encoding="utf-8") as stream:
                json.dump(row, stream)
        except FileExistsError:
            pass
    return report


def _exception_category(call: pytest.CallInfo[None]) -> str | None:
    exception = call.excinfo.typename if call.excinfo else None
    if exception in {"AssertionError", "TimeoutError", "OperationalError", "ProgrammingError", "ExceptionGroup"}:
        return exception
    return "other" if exception else None
