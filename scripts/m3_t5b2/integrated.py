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
from datetime import UTC, datetime
from pathlib import Path

from . import acceptance
from .report import OUTPUT_ENV

ROOT = Path(__file__).resolve().parents[2]
ROW_FILES = ("checks.jsonl", "reconciliation.jsonl", "timeline.jsonl", "approval-race.jsonl", "joint.jsonl")
PROJECT_PREFIXES = ("hecate-source-", "hecate-restore-")


def write_json(path: Path, data: object) -> None:
    path.write_text(json.dumps(data, indent=2, allow_nan=False, default=str) + "\n", encoding="utf-8")


def read_rows(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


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
    verdict: 0 only for a complete, uncontradicted acceptance.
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
    for number in range(1, rounds + 1) if ready else ():
        subdir = folder / f"round-{number}"
        subdir.mkdir()
        round_started = time.monotonic()
        processes: dict[str, dict] = {}
        checks: list[dict] = []
        approval_races: list[dict] = []
        round_reconciliation: list[dict] = []
        round_joint: list[dict] = []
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
            checks.extend(read_rows(directory / "checks.jsonl"))
            round_reconciliation.extend(read_rows(directory / "reconciliation.jsonl"))
            approval_races.extend(read_rows(directory / "approval-race.jsonl"))
            round_joint.extend(read_rows(directory / "joint.jsonl"))
            timelines.extend(read_rows(directory / "timeline.jsonl"))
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
            checks=checks,
            reconciliation=round_reconciliation,
            approval_races=approval_races,
            required=acceptance.MATRIX,
            joint=round_joint,
        )
        verdict["round"] = number
        verdict["processes"] = processes
        write_json(subdir / "verdict.json", verdict)
        summary["rounds"].append(
            {"round": number, "processes": processes, "reasons": list(verdict["reasons"]), "cases": verdict["cases"]}
        )
        verdicts.append(verdict)
        reconciliation.extend(round_reconciliation)
        joint.extend(round_joint)
    final = acceptance.evaluate_run(verdicts, trees=[summary["git_tree"]], dirty=dirty)
    reasons = set(final.reasons)
    if not external_ready:
        summary["reason"] = "environment_missing"
        status, code = "unverified", 2
    elif environment_reasons:
        status, code = "incomplete", 2
    else:
        status, code = final.status, 0 if final.status == "passed" else 1
    reasons.update(environment_reasons)
    summary["verification_status"] = status
    summary["reasons"] = sorted(reasons)
    summary["matrix"] = final.matrix
    summary["sample_count"] = len(timelines)
    summary["reconciliation"] = acceptance.count_evidence(
        acceptance.real_rows(reconciliation), *acceptance.RECONCILIATION_COUNTS
    )
    summary["findings"] = dict(
        Counter(finding for row in acceptance.real_rows(reconciliation) for finding in row["findings"])
    )
    summary["joint_evidence"] = dict(Counter(row["code"] for row in joint if row.get("passed") is True))
    leftovers = leftover_projects()
    if leftovers:
        summary["resources_pending_cleanup"] = leftovers
    write_json(
        folder / "joint-acceptance.json",
        {
            "verdict": {
                "status": final.status,
                "reasons": list(final.reasons),
                "matrix": final.matrix,
                "details": final.details,
            },
            "rounds": verdicts,
        },
    )
    (folder / "joint-acceptance.md").write_text(
        acceptance.render_markdown(final, summary, acceptance.MATRIX), encoding="utf-8"
    )
    _flatten(folder, rounds, ready)
    return code


def _environment_reasons(missing: Mapping[str, tuple[str, ...]]) -> list[str]:
    """Name every missing variable group by group, or nothing when the environment is complete."""
    names = [f"{group}:{name}" for group, group_names in missing.items() for name in group_names]
    return ["environment_missing", *names] if names else []


def _flatten(folder: Path, rounds: int, ready: list[str]) -> None:
    """Write run-wide allowlisted JSONL files from the per-group rows."""
    for name in ROW_FILES:
        rows = [
            row
            for number in range(1, rounds + 1)
            for group in ready
            for row in read_rows(folder / f"round-{number}" / group / name)
        ]
        if rows:
            (folder / name).write_text(
                "".join(json.dumps(row, allow_nan=False) + "\n" for row in rows), encoding="utf-8"
            )
