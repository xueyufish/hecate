"""Run selected controlled rehearsals and publish only redacted evidence."""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from .report import OUTPUT_ENV
from .statistics import summarize
from .timeline import Interval

ROOT = Path(__file__).resolve().parents[2]
EXECUTION = "tests/test_execution/"
ENTERPRISE = "tests/test_enterprise/"
PG = EXECUTION + "test_m3_t5b2_postgres.py"
BASELINE_PG = EXECUTION + "test_m3_t2_postgres.py"

SCENARIOS = {
    "smoke": (
        EXECUTION + "test_m3_t5b2_timeline.py",
        EXECUTION + "test_m3_t5b2_evidence.py",
    ),
    "identity": (
        EXECUTION + "test_m3_t3_principal_status.py",
        ENTERPRISE + "test_m3_t3_scim_enrollment.py",
        ENTERPRISE + "test_m3_t3_scim_freshness.py",
        ENTERPRISE + "test_m3_t3_scim_restrictions.py",
        EXECUTION + "test_m3_t3_identity_postgres.py",
    ),
    "wake": (
        EXECUTION + "test_m3_t2_wake_authorization.py",
        BASELINE_PG + "::test_s04_waiting_user_revocation_is_read_in_new_process",
        PG + "::test_revocation_latency",
        PG + "::test_revoked_timer_does_not_consume_wait",
        PG + "::test_child_callback_rechecks_revoked_parent",
    ),
    "crash-recovery": (PG + "::test_s05_bound_business_effect_survives_revocation",),
    "approval-race": (
        PG + "::test_s06_approval_race_evidence",
        PG + "::test_s06_approval_rejects_changed_object_or_recipient",
    ),
    "reconciliation": (
        EXECUTION + "test_m3_t5b2_evidence.py",
        PG + "::test_s05_bound_business_effect_survives_revocation",
    ),
    "latency": (PG + "::test_revocation_latency",),
    "tenant-isolation": (
        BASELINE_PG + "::test_s05_crash_recovery_keeps_revoked_tasks_write_visible",
        EXECUTION + "test_m3_t5b2_evidence.py::test_full_binding_keeps_tenants_isolated",
    ),
}


def _json(path: Path, data: object) -> None:
    path.write_text(json.dumps(data, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def _rows(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _git(*args: str) -> str:
    executable = shutil.which("git")
    if not executable:
        raise RuntimeError("Git is required to identify the rehearsal tree")
    return subprocess.check_output([executable, *args], cwd=ROOT, text=True).strip()  # noqa: S603


def _preflight(scenarios: tuple[str, ...]) -> str | None:
    if any(not (ROOT / target.split("::", 1)[0]).is_file() for target in scenarios):
        return "test_target_missing"
    if any(target.startswith((PG, BASELINE_PG)) for target in scenarios):
        from sqlalchemy.engine import make_url
        from sqlalchemy.exc import ArgumentError

        try:
            dsn = make_url(os.environ["HECATE_STEP6_POSTGRES_URL"])
        except (KeyError, ValueError):
            return "isolated_postgres_required"
        except ArgumentError:
            return "invalid_postgres_configuration"
        if (
            dsn.drivername != "postgresql+psycopg"
            or dsn.host not in {"localhost", "127.0.0.1", "::1"}
            or not dsn.database
            or not dsn.database.startswith(("hecate_m3_t3_", "hecate_m3_t5b2_", "hecate_test"))
        ):
            return "isolated_loopback_postgres_required"
    return None


def _select(mode: str, scenario: str | None) -> tuple[str, ...]:
    if scenario:
        return SCENARIOS[scenario]
    if mode != "all":
        return SCENARIOS.get(mode, ())
    targets = dict.fromkeys(target for group in SCENARIOS.values() for target in group)
    return tuple(target for target in targets if "::" not in target or target.split("::", 1)[0] not in targets)


def _count_evidence(rows: list[dict], *keys: str) -> dict[str, dict[str, int | None]]:
    totals = {}
    for key in keys:
        values = [row[key] for row in rows if row.get(key) is not None]
        totals[key] = {
            "observed_samples": len(values),
            "unknown_samples": len(rows) - len(values),
            "total": sum(values) if values else None,
        }
    return totals


def _acceptance(folder: Path, summary: dict, timelines: list[dict]) -> None:
    metrics: dict[str, dict] = {}
    for row in timelines:
        group = row["load"] if row["scenario"] == "revocation" else row["scenario"]
        for metric, sample in row["metrics"].items():
            metrics.setdefault(group, {}).setdefault(metric, []).append(Interval(**sample))
    _json(
        folder / "latency-summary.json",
        {
            load: {metric: asdict(summarize(samples)) for metric, samples in group.items()}
            for load, group in metrics.items()
        },
    )
    _json(folder / "summary.json", summary)
    status = summary["verification_status"]
    (folder / "acceptance.md").write_text(
        f"# Controlled rehearsal\n\nRun {summary['test_run_id']} · {status}\n\n"
        "See the repository rehearsal guide for the acceptance matrix. "
        "The run status applies to selected checks in the reference environment.\n",
        encoding="utf-8",
    )


def main() -> int:
    """Run the selected modes and return a nonzero code for incomplete evidence."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=(*SCENARIOS, "integrated", "all"))
    parser.add_argument("--output-dir", type=Path, default=Path(tempfile.gettempdir()) / "hecate-m3-t5b2")
    parser.add_argument("--rounds", type=int, default=1)
    parser.add_argument("--deadline", type=float, default=900, help="maximum seconds per round")
    parser.add_argument("--probe-interval", type=float, default=0.025, help="polling delay in seconds")
    parser.add_argument("--concurrency", type=int, default=4, help="load readers per benchmark sample")
    parser.add_argument("--subject", choices=("principal", "sponsor", "initiator"))
    parser.add_argument("--load", choices=("L1", "L2", "L3", "L4", "L5", "L6"))
    parser.add_argument("--scenario", choices=tuple(SCENARIOS), help="run one subset with all mode")
    args = parser.parse_args()
    if not all(
        math.isfinite(value) and value > 0
        for value in (args.rounds, args.deadline, args.probe_interval, args.concurrency)
    ):
        parser.error("rounds, deadline, probe interval and concurrency must be positive")
    if args.scenario and args.mode != "all":
        parser.error("--scenario requires all mode")
    if (args.subject or args.load) and args.mode != "latency":
        parser.error("--subject and --load require latency mode")
    identifier = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:12]
    folder = (args.output_dir / identifier).resolve()
    dirty = bool(_git("status", "--porcelain"))
    folder.mkdir(parents=True, exist_ok=False)
    print(folder, flush=True)
    summary = {
        "report_version": 1,
        "test_run_id": identifier,
        "git_commit": _git("rev-parse", "HEAD"),
        "git_tree": _git("rev-parse", "HEAD^{tree}"),
        "dirty_worktree": dirty,
        "scenario": args.scenario or args.mode,
        "requested_rounds": args.rounds,
        "environment": "component" if (args.scenario or args.mode) == "smoke" else "controlled_reference",
        "verification_status": "unverified",
        "rounds": [],
    }
    targets = _select(args.mode, args.scenario)
    reason = "joint_regression_pending" if args.mode == "integrated" else _preflight(targets)
    if reason:
        summary["reason"] = reason
        _acceptance(folder, summary, [])
        return 2

    expression = " and ".join(value for value in (args.subject, args.load.lower() if args.load else None) if value)
    reports: list[dict] = []
    timeline_rows: list[dict] = []
    reconciliation_rows: list[dict] = []
    approval_rows: list[dict] = []
    exit_code = 0
    for number in range(1, args.rounds + 1):
        subdir = folder / f"round-{number}"
        subdir.mkdir()
        try:
            proc = subprocess.run(  # noqa: S603
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "-p",
                    "scripts.m3_t5b2.report",
                    *targets,
                    "-q",
                    "--tb=no",
                    "-o",
                    "addopts=",
                    *(["-k", expression] if expression else []),
                ],
                cwd=ROOT,
                env={
                    **os.environ,
                    OUTPUT_ENV: str(subdir),
                    "HECATE_M3_T5B2_PROBE_INTERVAL": str(args.probe_interval),
                    "HECATE_M3_T5B2_CONCURRENCY": str(args.concurrency),
                },
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=args.deadline,
                check=False,
            )
            result = proc.returncode
            reason = "pytest_failed" if result else None
        except subprocess.TimeoutExpired:
            result, reason = 124, "round_timeout"
        checks = Counter(row["result"] for row in _rows(subdir / "checks.jsonl"))
        timeline_rows.extend(_rows(subdir / "timeline.jsonl"))
        reconciliation_rows.extend(_rows(subdir / "reconciliation.jsonl"))
        approval_rows.extend(_rows(subdir / "approval-race.jsonl"))
        reports.append({"round": number, "exit_code": result, "checks": dict(checks), "reason": reason})
        if result or checks["skipped"] or not checks["passed"]:
            exit_code = 1
            try:
                with (folder / "first-failure.json").open("x", encoding="utf-8") as stream:
                    failure = subdir / "first-failure.json"
                    detail = json.loads(failure.read_text(encoding="utf-8")) if failure.is_file() else None
                    json.dump(
                        {**reports[-1], "test_run_id": identifier, "git_tree": summary["git_tree"], "detail": detail},
                        stream,
                    )
            except FileExistsError:
                pass
    summary["rounds"] = reports
    summary["verification_status"] = "incomplete" if exit_code else "passed"
    summary["sample_count"] = len(timeline_rows)
    _json(
        folder / "reconciliation-summary.json",
        {
            "reconciliation": _count_evidence(
                reconciliation_rows,
                "approval_check_attempts",
                "approval_consumptions",
                "dispatcher_starts",
                "dispatch_attempts",
                "downstream_requests",
                "downstream_commits",
                "duplicate_dispatch_count",
                "duplicate_effect_count",
                "unauthorized_dispatch_count",
                "propagation_dispatches",
            ),
            "findings": dict(Counter(finding for row in reconciliation_rows for finding in row["findings"])),
            "approval_races": _count_evidence(
                approval_rows,
                "contenders",
                "approval_check_attempts",
                "approval_consumptions",
                "dispatch_attempts",
                "downstream_requests",
                "downstream_commits",
            ),
        },
    )
    _acceptance(folder, summary, timeline_rows)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
