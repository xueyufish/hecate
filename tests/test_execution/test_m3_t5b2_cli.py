"""Command-line contract of the rehearsal tool: modes, exit codes and redaction (RD17–RD28)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

import pytest

from scripts.m3_t5b2 import acceptance
from scripts.m3_t5b2.run import MODES, SCENARIOS

ROOT = Path(__file__).resolve().parents[2]
ALL_ENV = {name for names in acceptance.GROUPS.values() for name in names}
SECRET_ENV = {
    "HECATE_STEP6_POSTGRES_URL": "postgresql+psycopg://hecate:secret-password@127.0.0.1:55433/hecate_m3_t5b2_x"
}


def _run(*args: str, env: Mapping[str, str] | None = None, timeout: float = 600) -> tuple[int, dict, Path, str]:
    """Run the module in a clean child process and return its code, summary, folder and output."""
    scrubbed = {
        key: value for key, value in os.environ.items() if key not in ALL_ENV and key != "HECATE_M3_T5B2_OUTPUT"
    }
    proc = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "scripts.m3_t5b2.run", *args],
        cwd=ROOT,
        env={**scrubbed, **(env or {})},
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    folder = Path(proc.stdout.strip().splitlines()[-1])
    summary = json.loads((folder / "summary.json").read_text(encoding="utf-8"))
    return proc.returncode, summary, folder, proc.stdout + proc.stderr


def test_help_lists_every_mode_and_keeps_existing_arguments():
    """RD27: the independent modes and their arguments are still available."""
    proc = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "scripts.m3_t5b2.run", "--help"], cwd=ROOT, capture_output=True, text=True, check=False
    )
    assert proc.returncode == 0
    for mode in (
        "smoke",
        "identity",
        "wake",
        "crash-recovery",
        "approval-race",
        "reconciliation",
        "latency",
        "tenant-isolation",
        "all",
        "integrated",
    ):
        assert mode in proc.stdout
    for flag in ("--output-dir", "--rounds", "--deadline", "--probe-interval", "--concurrency"):
        assert flag in proc.stdout
    assert set(MODES) == {*SCENARIOS, "integrated", "all"}


def test_rd17_integrated_without_environment_reports_unverified(tmp_path):
    """RD19: no environment means a fixed reason, no round and exit code 2."""
    code, summary, folder, output = _run("integrated", "--output-dir", str(tmp_path), env=SECRET_ENV)
    assert code == 2
    assert summary["reason"] == "environment_missing" and summary["verification_status"] == "unverified"
    assert summary["rounds"] == [] and not list(folder.glob("round-*"))
    assert summary["groups"]["step6"] == ["HECATE_STEP6_POSTGRES_URL"]
    assert "HECATE_M3_T5B2_JOINT_IMAGE" in summary["groups"]["reference-d"]
    assert "joint_regression_pending" not in output
    assert "secret-password" not in json.dumps(summary)


@pytest.mark.timeout(900)
def test_rd19_partial_environment_runs_what_it_can_and_stays_incomplete(tmp_path):
    """Runnable groups still execute; the missing ones keep the run incomplete with exit 2."""
    code, summary, folder, output = _run("integrated", "--output-dir", str(tmp_path), "--deadline", "600")
    assert code == 2 and summary["verification_status"] == "incomplete"
    assert "environment_missing" in summary["reasons"]
    assert "step6:HECATE_STEP6_POSTGRES_URL" in summary["reasons"]
    assert summary["groups"]["tooling"] == [] and (folder / "round-1" / "tooling" / "checks.jsonl").is_file()
    assert not (folder / "round-1" / "step6").exists()
    assert (folder / "joint-acceptance.json").is_file() and (folder / "joint-acceptance.md").is_file()
    assert set(summary["matrix"]) == set(acceptance.REQUIRED_CODES)
    assert summary["matrix"]["JD31"] == "passed" and summary["matrix"]["JD26"] == "missing"
    assert summary["environment_facts"]["database"] == "postgresql"
    assert "secret" not in output.lower()
    text = "".join(path.read_text(encoding="utf-8") for path in folder.rglob("*.json*"))
    for private in ("private-workspace", "s02-private-original", "secret-password", "postgresql+psycopg://"):
        assert private not in text


def test_rd27_independent_mode_still_passes(tmp_path):
    """The smoke mode keeps its exit code contract and the redacted report files."""
    code, summary, folder, output = _run("smoke", "--output-dir", str(tmp_path))
    assert code == 0 and summary["verification_status"] == "passed", output
    assert summary["reasons"] == [] and summary["environment"] == "component"
    for name in ("summary.json", "latency-summary.json", "reconciliation-summary.json", "acceptance.md"):
        assert (folder / name).is_file()
    assert (
        json.loads((folder / "reconciliation-summary.json").read_text(encoding="utf-8"))["synthetic_rows_excluded"] == 0
    )
    # Every passed test keeps an outcome row, including tests that redirect the evidence environment themselves.
    rows = [json.loads(line) for line in (folder / "round-1" / "checks.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(rows) == summary["rounds"][0]["cases"]["passed"]
    assert any(row["case"].endswith("::test_reports_explain_each_other") and row["result"] == "passed" for row in rows)


def test_invalid_arguments_are_rejected_before_any_run(tmp_path):
    """Argument validation happens before a run folder is created."""
    for args in (
        ("integrated", "--rounds", "0"),
        ("smoke", "--deadline", "nan"),
        ("smoke", "--scenario", "wake"),
        ("smoke", "--load", "L1"),
        ("latency", "--rounds", "-1"),
    ):
        proc = subprocess.run(  # noqa: S603
            [sys.executable, "-m", "scripts.m3_t5b2.run", "--output-dir", str(tmp_path / "x"), *args],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 2, args
        assert not (tmp_path / "x").exists()
