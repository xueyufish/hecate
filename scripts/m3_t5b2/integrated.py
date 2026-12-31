"""Execute the four-way joint acceptance: environment, rounds, verdict, exit code."""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from . import acceptance
from .evidence_contract import alias_collisions, scope_of
from .report import OUTPUT_ENV

ROOT = Path(__file__).resolve().parents[2]
ROW_FILES = (
    "checks.jsonl",
    "reconciliation.jsonl",
    "timeline.jsonl",
    "approval-race.jsonl",
    "joint.jsonl",
    "skill.jsonl",
)
PROJECT_PREFIXES = ("hecate-source-", "hecate-restore-")


def write_json(path: Path, data: object) -> None:
    path.write_text(json.dumps(data, indent=2, allow_nan=False, default=str) + "\n", encoding="utf-8")


def load_rows(path: Path) -> tuple[list[dict], list[str]]:
    """Parse one JSONL report; a truncated or damaged line is a named problem, never a crash."""
    if not path.is_file():
        return [], []
    rows: list[dict] = []
    problems: list[str] = []
    for number, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            problems.append(f"{path.name}:{number}:invalid_json")
            continue
        if not isinstance(row, dict):
            problems.append(f"{path.name}:{number}:not_an_object")
            continue
        rows.append(row)
    return rows, problems


def read_rows(path: Path) -> list[dict]:
    """Rows of one report file; damaged lines are skipped (use :func:`load_rows` to see them)."""
    return load_rows(path)[0]


def git_tree() -> str | None:
    """Tree of the checkout right now, or ``None`` without Git (a container inherits its identity)."""
    executable = shutil.which("git")
    if not executable:
        return None
    try:
        return subprocess.check_output(  # noqa: S603
            [executable, "rev-parse", "HEAD^{tree}"], cwd=ROOT, text=True, stderr=subprocess.DEVNULL, timeout=30
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return None


def _docker(*args: str) -> str | None:
    executable = shutil.which("docker")
    if not executable:
        return None
    try:
        return subprocess.check_output([executable, *args], text=True, timeout=60).strip()  # noqa: S603
    except (OSError, subprocess.SubprocessError):
        return None


def environment_facts(env: Mapping[str, str]) -> dict:
    """Collect non-secret facts about the tools and images this run depends on."""
    facts: dict[str, object] = {
        "python": platform.python_version(),
        "platform": platform.system(),
        "observed_at": datetime.now(UTC).isoformat(),
        "database": "postgresql",
        "object_storage": "minio",
        "docker": _docker("version", "--format", "{{.Server.Version}}"),
        "images": {
            name: {"tag": env[name], "id": _docker("image", "inspect", "--format", "{{.Id}}", env[name])}
            for names in acceptance.GROUPS.values()
            for name in names
            if name.endswith("_IMAGE") and env.get(name)
        },
    }
    return facts


def leftover_projects() -> list[str]:
    """Name reference Compose projects still present; the run never removes foreign ones."""
    output = _docker(
        "ps",
        "-a",
        "--filter",
        "label=com.docker.compose.project",
        "--format",
        '{{.Label "com.docker.compose.project"}}',
    )
    return sorted({name for name in (output or "").split() if name.startswith(PROJECT_PREFIXES)})


def run_group(group: str, directory: Path, *, probe_interval: float, concurrency: float, timeout: float) -> dict:
    """Run one environment group with the report plugin and return its process outcome."""
    try:
        proc = subprocess.run(  # noqa: S603
            [
                sys.executable,
                "-m",
                "pytest",
                "-p",
                "scripts.m3_t5b2.report",
                *acceptance.TARGETS[group],
                "-q",
                "--tb=no",
                "-o",
                "addopts=",
                "-p",
                "no:cacheprovider",
            ],
            cwd=ROOT,
            env={
                **os.environ,
                OUTPUT_ENV: str(directory),
                "HECATE_M3_T5B2_PROBE_INTERVAL": str(probe_interval),
                "HECATE_M3_T5B2_CONCURRENCY": str(concurrency),
            },
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
        return {"exit_code": proc.returncode, "reason": "pytest_failed" if proc.returncode else None}
    except subprocess.TimeoutExpired:
        return {"exit_code": None, "reason": "round_timeout"}


def _timed(outcome: dict, started: float) -> dict:
    return {**outcome, "seconds": round(time.monotonic() - started, 3)}


def _round_process(processes: Mapping[str, Mapping[str, object]]) -> tuple[int | None, str | None]:
    """Fold the group processes into one round outcome; a timeout dominates."""
    reasons = [item["reason"] for item in processes.values() if item["reason"]]
    if "round_timeout" in reasons:
        return None, "round_timeout"
    codes = [item["exit_code"] for item in processes.values() if isinstance(item["exit_code"], int)]
    failed = next((code for code in codes if code != 0), 0)
    return failed, "pytest_failed" if failed != 0 else None


def _load_group(directory: Path, number: int, group: str) -> tuple[dict[str, list[dict]], list[str]]:
    """Read one group's reports and bind every row to this round and process scope."""
    collected: dict[str, list[dict]] = {}
    problems: list[str] = []
    for name in ROW_FILES:
        rows, damaged = load_rows(directory / name)
        problems.extend(damaged)
        collected[name] = acceptance.stamp(rows, round=number, group=group)
    return collected, problems


def audit_reports(folder: Path, summary: Mapping[str, object]) -> list[str]:
    """JD31 at run level: the published reports must agree with the rows they summarize.

    Every flattened row carries a scope, aliases never collide, the summaries
    equal what the per-group files hold, and every report states the one verdict
    the process will exit with. Expected counts are recomputed from the per-group
    files so the flatten step itself is under test.
    """
    problems: list[str] = []
    rows = {name: read_rows(folder / name) for name in ROW_FILES}
    groups = sorted({path.parent for path in folder.glob("round-*/*/*.jsonl")})
    per_group = {name: [row for path in groups for row in read_rows(path / name)] for name in ROW_FILES}
    for name, source in rows.items():
        if any(scope_of(row) is None for row in source):
            problems.append(f"scope_missing:{name}")
        if len(source) != len(per_group[name]):
            problems.append(f"flatten_count_mismatch:{name}")
    if alias_collisions(rows.values()):
        problems.append("sample_alias_collision")
    reconciliation = [row for row in per_group["reconciliation.jsonl"] if not row.get("synthetic")]
    races = [row for row in per_group["approval-race.jsonl"] if not row.get("synthetic")]
    expected = json.loads(json.dumps(acceptance.count_evidence(reconciliation, *acceptance.RECONCILIATION_COUNTS)))
    expected_races = json.loads(
        json.dumps(
            acceptance.count_evidence(
                races,
                "contenders",
                "approval_check_attempts",
                "approval_consumptions",
                "dispatch_attempts",
                "downstream_requests",
                "downstream_commits",
            )
        )
    )
    path = folder / "reconciliation-summary.json"
    if path.is_file():
        published = json.loads(path.read_text(encoding="utf-8"))
        if published.get("reconciliation") != expected:
            problems.append("reconciliation_summary_mismatch")
        if published.get("approval_races") != expected_races:
            problems.append("approval_race_summary_mismatch")
        if published.get("verification_status") != summary["verification_status"]:
            problems.append("summary_status_mismatch")
    else:
        problems.append("reconciliation_summary_missing")
    published_summary = json.loads((folder / "summary.json").read_text(encoding="utf-8"))
    for key in ("verification_status", "reasons", "matrix"):
        if published_summary.get(key) != summary.get(key):
            problems.append(f"summary_mismatch:{key}")
    joint = json.loads((folder / "joint-acceptance.json").read_text(encoding="utf-8"))
    if joint["verdict"]["status"] != summary["verification_status"] or joint["verdict"]["matrix"] != summary["matrix"]:
        problems.append("joint_report_mismatch")
    markdown = (folder / "joint-acceptance.md").read_text(encoding="utf-8")
    if f"· {summary['verification_status']} ·" not in markdown:
        problems.append("markdown_status_mismatch")
    for number, round_summary in enumerate(cast("list[dict]", summary["rounds"]), start=1):
        published = json.loads((folder / f"round-{number}" / "verdict.json").read_text(encoding="utf-8"))
        if published["reasons"] != round_summary["reasons"] or published["round"] != number:
            problems.append(f"round_verdict_mismatch:{number}")
    return problems


def execute(
    *,
    folder: Path,
    rounds: int,
    deadline: float,
    probe_interval: float,
    concurrency: float,
    summary: dict,
    dirty: bool,
) -> int:
    """Run every ready group per round, judge the matrix and return 0, 1 or 2.

    The component group needs no environment and always runs. Without any external
    integration group the joint acceptance cannot start: the status is ``unverified``
    and the code is 2. With some external groups missing, the ready groups still run,
    the status is ``incomplete`` and the code is 2. Otherwise the code follows the
    verdict: 0 only for a complete, uncontradicted acceptance whose evidence is whole.
    """
    missing = acceptance.missing_environment(os.environ)
    ready = [group for group, names in missing.items() if not names]
    external_ready = [group for group in ready if group in acceptance.EXTERNAL]
    environment_reasons = _environment_reasons(missing)
    summary["groups"] = {group: list(names) for group, names in missing.items()}
    summary["environment_facts"] = environment_facts(os.environ)
    summary["rounds"] = []
    verdicts: list[dict] = []
    reconciliation: list[dict] = []
    timelines: list[dict] = []
    joint: list[dict] = []
    skills: list[dict] = []
    races: list[dict] = []
    trees = [summary["git_tree"]]
    started_tree = summary["git_tree"]
    for number in range(1, rounds + 1) if ready else ():
        subdir = folder / f"round-{number}"
        subdir.mkdir()
        round_started = time.monotonic()
        processes: dict[str, dict] = {}
        collected: dict[str, list[dict]] = {name: [] for name in ROW_FILES}
        problems: list[str] = []
        for group in ready:
            directory = subdir / group
            directory.mkdir()
            if group != ready[0]:
                # Let the previous group's containers and volumes disappear before the next one starts.
                time.sleep(min(acceptance.SETTLE_SECONDS, max(0.0, deadline - (time.monotonic() - round_started))))
            group_started = time.monotonic()
            outcome = _timed(
                run_group(
                    group,
                    directory,
                    probe_interval=probe_interval,
                    concurrency=concurrency,
                    timeout=max(1.0, deadline - (time.monotonic() - round_started)),
                ),
                group_started,
            )
            processes[group] = outcome
            group_rows, damaged = _load_group(directory, number, group)
            problems.extend(damaged)
            for name, rows in group_rows.items():
                collected[name].extend(rows)
            failure = directory / "first-failure.json"
            if (
                (outcome["exit_code"] != 0 or outcome["reason"])
                and not (folder / "first-failure.json").exists()
                and failure.is_file()
            ):
                shutil.copyfile(failure, folder / "first-failure.json")
        exit_code, reason = _round_process(processes)
        verdict = acceptance.evaluate_round(
            exit_code=exit_code,
            reason=reason,
            checks=collected["checks.jsonl"],
            reconciliation=collected["reconciliation.jsonl"],
            approval_races=collected["approval-race.jsonl"],
            timelines=collected["timeline.jsonl"],
            skills=collected["skill.jsonl"],
            joint=collected["joint.jsonl"],
            required=acceptance.MATRIX,
            problems=problems,
        )
        verdict["round"] = number
        verdict["processes"] = processes
        verdict["report_problems"] = problems
        tree = git_tree()
        trees.append(tree or started_tree)
        write_json(subdir / "verdict.json", verdict)
        summary["rounds"].append(
            {
                "round": number,
                "processes": processes,
                "reasons": list(verdict["reasons"]),
                "cases": verdict["cases"],
                "evidence_gaps": {code: len(rows) for code, rows in verdict["evidence"].items()},
            }
        )
        verdicts.append(verdict)
        reconciliation.extend(collected["reconciliation.jsonl"])
        timelines.extend(collected["timeline.jsonl"])
        joint.extend(collected["joint.jsonl"])
        skills.extend(collected["skill.jsonl"])
        races.extend(collected["approval-race.jsonl"])
    final = acceptance.evaluate_run(verdicts, trees=trees, dirty=dirty, expected_rounds=rounds if ready else None)
    reasons = set(final.reasons)
    if not external_ready:
        summary["reason"] = "environment_missing"
        status, code = "unverified", 2
    elif environment_reasons:
        status, code = "incomplete", 2
    else:
        status, code = final.status, 0 if final.status == "passed" else 1
    reasons.update(environment_reasons)
    # One verdict everywhere: the environment reasons join the evidence verdict, and every
    # published file (summary, joint JSON and Markdown, exit code) states this single status.
    final = replace(final, status=status, reasons=tuple(sorted(reasons)))
    summary["verification_status"] = status
    summary["reasons"] = list(final.reasons)
    summary["matrix"] = final.matrix
    summary["details"] = final.details
    summary["evidence"] = final.evidence
    summary["sample_count"] = len(timelines)
    summary["round_trees"] = trees
    summary["reconciliation"] = acceptance.count_evidence(
        acceptance.real_rows(reconciliation), *acceptance.RECONCILIATION_COUNTS
    )
    summary["findings"] = dict(
        Counter(finding for row in acceptance.real_rows(reconciliation) for finding in row.get("findings") or ())
    )
    summary["joint_evidence"] = dict(Counter(row.get("code") for row in joint if row.get("passed") is True))
    summary["skill_evidence"] = len(acceptance.real_rows(skills))
    leftovers = leftover_projects()
    if leftovers:
        summary["resources_pending_cleanup"] = leftovers
    write_json(folder / "joint-acceptance.json", {**_published(final), "rounds": verdicts})
    (folder / "joint-acceptance.md").write_text(
        acceptance.render_markdown(final, summary, acceptance.MATRIX), encoding="utf-8"
    )
    _flatten(folder, rounds, ready)
    return code


def _published(final: acceptance.Verdict) -> dict:
    """The run-level verdict as every report states it."""
    return {
        "verification_status": final.status,
        "verdict": {
            "status": final.status,
            "reasons": list(final.reasons),
            "matrix": final.matrix,
            "details": final.details,
            "evidence": final.evidence,
        },
    }


def finalize(folder: Path, summary: dict, code: int) -> int:
    """Audit the published reports after every file exists; a disagreement blocks acceptance.

    ``execute`` judges the rounds; the caller then publishes the summaries. This
    step reads those files back and checks that they state one verdict with the
    rows they summarize. Any disagreement marks JD31 failed, the status
    ``incomplete`` and the exit code 1.
    """
    problems = audit_reports(folder, summary)
    if not problems:
        return code
    matrix = {**summary["matrix"], "JD31": "failed"}
    details = {**summary.get("details", {}), "JD31": tuple(problems)}
    reasons = sorted({*summary["reasons"], "report_inconsistent"})
    published = json.loads((folder / "joint-acceptance.json").read_text(encoding="utf-8"))
    verdict = acceptance.Verdict(
        "incomplete", tuple(reasons), matrix, details, published["verdict"].get("evidence", {})
    )
    summary["verification_status"] = "incomplete"
    summary["reasons"] = reasons
    summary["matrix"] = matrix
    summary["details"] = details
    summary["report_problems"] = problems
    write_json(folder / "summary.json", summary)
    write_json(
        folder / "joint-acceptance.json",
        {**_published(verdict), "rounds": published["rounds"], "report_problems": problems},
    )
    (folder / "joint-acceptance.md").write_text(
        acceptance.render_markdown(verdict, summary, acceptance.MATRIX), encoding="utf-8"
    )
    path = folder / "reconciliation-summary.json"
    if path.is_file():
        report = json.loads(path.read_text(encoding="utf-8"))
        report["verification_status"] = "incomplete"
        report["reasons"] = reasons
        write_json(path, report)
    return code if code else 1


def _environment_reasons(missing: Mapping[str, tuple[str, ...]]) -> list[str]:
    """Name every missing variable group by group, or nothing when the environment is complete."""
    names = [f"{group}:{name}" for group, group_names in missing.items() for name in group_names]
    return ["environment_missing", *names] if names else []


def _flatten(folder: Path, rounds: int, ready: list[str]) -> None:
    """Write run-wide JSONL files from the per-group rows, each keeping its process scope."""
    for name in ROW_FILES:
        rows = [
            row
            for number in range(1, rounds + 1)
            for group in ready
            for row in acceptance.stamp(read_rows(folder / f"round-{number}" / group / name), round=number, group=group)
        ]
        if rows:
            (folder / name).write_text(
                "".join(json.dumps(row, allow_nan=False) + "\n" for row in rows), encoding="utf-8"
            )
