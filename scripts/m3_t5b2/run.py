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

from . import acceptance, integrated
from .evidence_contract import scope_of
from .report import OUTPUT_ENV
from .statistics import summarize
from .timeline import Interval

ROOT = integrated.ROOT
EXECUTION = "tests/test_execution/"
ENTERPRISE = "tests/test_enterprise/"
PG = EXECUTION + "test_m3_t5b2_postgres.py"
BASELINE_PG = EXECUTION + "test_m3_t2_postgres.py"

SCENARIOS = {
    "smoke": (
        EXECUTION + "test_m3_t5b2_timeline.py",
        EXECUTION + "test_m3_t5b2_evidence.py",
        EXECUTION + "test_m3_t5b2_reconciliation.py",
        EXECUTION + "test_m3_t5b2_acceptance.py",
        acceptance.COMPLETENESS,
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
    "crash-recovery": (PG + "::test_s05_bound_business_effect_survives_revocation", acceptance.SKILL_CHAIN),
    "approval-race": (
        PG + "::test_s06_approval_race_evidence",
        PG + "::test_s06_approval_rejects_changed_object_or_recipient",
    ),
    "reconciliation": (
        EXECUTION + "test_m3_t5b2_evidence.py",
        EXECUTION + "test_m3_t5b2_reconciliation.py",
        PG + "::test_s05_bound_business_effect_survives_revocation",
    ),
    "latency": (PG + "::test_revocation_latency",),
    "tenant-isolation": (
        BASELINE_PG + "::test_s05_crash_recovery_keeps_revoked_tasks_write_visible",
        EXECUTION + "test_m3_t5b2_evidence.py::test_full_binding_keeps_tenants_isolated",
    ),
}
MODES = (*SCENARIOS, "integrated", "all")
_json = integrated.write_json
_rows = integrated.read_rows


def _git(*args: str) -> str:
    executable = shutil.which("git")
    if not executable:
        raise RuntimeError("Git is required to identify the rehearsal tree")
    return subprocess.check_output([executable, *args], cwd=ROOT, text=True).strip()  # noqa: S603


GIT_COMMIT_ENV = "HECATE_M3_T5B2_GIT_COMMIT"
GIT_TREE_ENV = "HECATE_M3_T5B2_GIT_TREE"
GIT_DIRTY_ENV = "HECATE_M3_T5B2_GIT_DIRTY"


def _identity() -> dict:
    """Identify the tree with Git, or inherit the host identity inside a container that has no Git."""
    try:
        commit, tree = _git("rev-parse", "HEAD"), _git("rev-parse", "HEAD^{tree}")
    except (RuntimeError, OSError, subprocess.CalledProcessError):
        commit, tree = os.environ.get(GIT_COMMIT_ENV), os.environ.get(GIT_TREE_ENV)
        if not commit or not tree:
            raise
        return {
            "git_commit": commit,
            "git_tree": tree,
            "dirty_worktree": os.environ.get(GIT_DIRTY_ENV) == "1",
            "git_identity": "inherited_from_environment",
        }
    return {
        "git_commit": commit,
        "git_tree": tree,
        "dirty_worktree": bool(_git("status", "--porcelain")),
        "git_identity": "git",
    }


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


def _latency_summary(timelines: list[dict]) -> dict:
    metrics: dict[str, dict] = {}
    for row in timelines:
        group = row["load"] if row["scenario"] == "revocation" else row["scenario"]
        for metric, sample in (row.get("metrics") or {}).items():
            metrics.setdefault(group, {}).setdefault(metric, []).append(Interval(**sample))
    return {
        load: {metric: asdict(summarize(samples)) for metric, samples in group.items()}
        for load, group in metrics.items()
    }


def _acceptance(
    folder: Path,
    summary: dict,
    timelines: list[dict],
    reconciliation: list[dict],
    races: list[dict],
    skills: list[dict],
) -> None:
    """Publish the redacted summaries; every file states the run's single verdict."""
    _json(folder / "latency-summary.json", _latency_summary(timelines))
    _json(
        folder / "reconciliation-summary.json",
        {
            "verification_status": summary["verification_status"],
            "reasons": summary["reasons"],
            "test_run_id": summary["test_run_id"],
            "git_tree": summary["git_tree"],
            "reconciliation": acceptance.count_evidence(
                acceptance.real_rows(reconciliation), *acceptance.RECONCILIATION_COUNTS
            ),
            "findings": dict(
                Counter(
                    finding for row in acceptance.real_rows(reconciliation) for finding in row.get("findings") or ()
                )
            ),
            "synthetic_rows_excluded": len(reconciliation) - len(acceptance.real_rows(reconciliation)),
            "approval_races": acceptance.count_evidence(
                acceptance.real_rows(races),
                "contenders",
                "approval_check_attempts",
                "approval_consumptions",
                "dispatch_attempts",
                "downstream_requests",
                "downstream_commits",
            ),
            "skill_evidence_rows": len(acceptance.real_rows(skills)),
            "scopes": dict(
                Counter(
                    f"{scope['round']}:{scope['group']}"
                    for row in (*reconciliation, *races, *timelines, *skills)
                    if (scope := scope_of(row)) is not None
                )
            ),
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
    """Run the selected modes and return 0 only for complete, uncontradicted evidence."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=MODES)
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
    identity = _identity()
    dirty = identity["dirty_worktree"]
    folder.mkdir(parents=True, exist_ok=False)
    print(folder, flush=True)
    selected = args.scenario or args.mode
    summary = {
        "report_version": 2,
        "test_run_id": identifier,
        **identity,
        "scenario": selected,
        "requested_rounds": args.rounds,
        "environment": "component" if selected == "smoke" else "controlled_reference",
        "verification_status": "unverified",
        "rounds": [],
    }
    if args.mode == "integrated":
        code = integrated.execute(
            folder=folder,
            rounds=args.rounds,
            deadline=args.deadline,
            probe_interval=args.probe_interval,
            concurrency=args.concurrency,
            summary=summary,
            dirty=dirty,
        )
        _acceptance(
            folder,
            summary,
            _rows(folder / "timeline.jsonl"),
            _rows(folder / "reconciliation.jsonl"),
            _rows(folder / "approval-race.jsonl"),
            _rows(folder / "skill.jsonl"),
        )
        return integrated.finalize(folder, summary, code)

    targets = _select(args.mode, args.scenario)
    reason = _preflight(targets)
    if reason:
        summary["reason"] = reason
        summary["reasons"] = [reason]
        _acceptance(folder, summary, [], [], [], [])
        return 2

    expression = " and ".join(value for value in (args.subject, args.load.lower() if args.load else None) if value)
    timelines: list[dict] = []
    reconciliation_rows: list[dict] = []
    approval_rows: list[dict] = []
    joint_rows: list[dict] = []
    skill_rows: list[dict] = []
    verdicts: list[dict] = []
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
                    "-p",
                    "no:cacheprovider",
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
            result, reason = proc.returncode, "pytest_failed" if proc.returncode else None
        except subprocess.TimeoutExpired:
            result, reason = None, "round_timeout"
        collected = {
            name: acceptance.stamp(rows, round=number, group=selected)
            for name in integrated.ROW_FILES
            for rows in [integrated.read_rows(subdir / name)]
        }
        problems = [problem for name in integrated.ROW_FILES for problem in integrated.load_rows(subdir / name)[1]]
        checks = collected["checks.jsonl"]
        timelines.extend(collected["timeline.jsonl"])
        reconciliation_rows.extend(collected["reconciliation.jsonl"])
        approval_rows.extend(collected["approval-race.jsonl"])
        joint_rows.extend(collected["joint.jsonl"])
        skill_rows.extend(collected["skill.jsonl"])
        verdict = acceptance.evaluate_round(
            exit_code=result,
            reason=reason,
            checks=checks,
            reconciliation=collected["reconciliation.jsonl"],
            approval_races=collected["approval-race.jsonl"],
            timelines=collected["timeline.jsonl"],
            skills=collected["skill.jsonl"],
            joint=collected["joint.jsonl"],
            # An independent mode judges the codes whose every case it selected; the
            # evidence of every selected scenario is judged regardless.
            required=acceptance.applicable(acceptance.case_outcomes(checks)),
            problems=problems,
        )
        verdict["round"] = number
        verdict["report_problems"] = problems
        _json(subdir / "verdict.json", verdict)
        summary["rounds"].append(
            {
                "round": number,
                "exit_code": result,
                "cases": verdict["cases"],
                "reasons": list(verdict["reasons"]),
                "evidence_gaps": {code: len(rows) for code, rows in verdict["evidence"].items()},
            }
        )
        verdicts.append(verdict)
        if verdict["reasons"]:
            _first_failure(folder, subdir, identifier, summary["git_tree"], summary["rounds"][-1])
    final = acceptance.evaluate_run(
        verdicts,
        trees=[summary["git_tree"]],
        dirty=False,
        expected_rounds=args.rounds,
    )
    summary["verification_status"] = "passed" if final.status == "passed" else "incomplete"
    summary["reasons"] = list(final.reasons)
    summary["matrix"] = final.matrix
    summary["details"] = final.details
    summary["evidence"] = final.evidence
    summary["sample_count"] = len(timelines)
    _acceptance(folder, summary, timelines, reconciliation_rows, approval_rows, skill_rows)
    return 0 if final.status == "passed" else 1


def _first_failure(folder: Path, subdir: Path, identifier: str, tree: str, report: dict) -> None:
    """Keep the first failing round's diagnostic; later rounds never overwrite it."""
    failure = subdir / "first-failure.json"
    detail = json.loads(failure.read_text(encoding="utf-8")) if failure.is_file() else None
    try:
        with (folder / "first-failure.json").open("x", encoding="utf-8") as stream:
            json.dump({**report, "test_run_id": identifier, "git_tree": tree, "detail": detail}, stream)
    except FileExistsError:
        pass


if __name__ == "__main__":
    raise SystemExit(main())
