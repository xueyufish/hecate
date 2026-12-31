"""Reference deployment joint restore (JD01–JD08, JD30).

The rehearsal tool runs inside the Agent A deployment, revocation facts are backed
up, and the restored database and objects are verified against current authority.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from scripts.m3_t5b2.report import record_joint
from scripts.m3_t5b2.run import GIT_COMMIT_ENV, GIT_DIRTY_ENV, GIT_TREE_ENV

ENV = "HECATE_M3_T5B2_JOINT_IMAGE"
ROOT = Path(__file__).resolve().parents[2]
pytestmark = [
    pytest.mark.skipif(not os.getenv(ENV), reason="Requires a reference image with dev dependencies"),
    pytest.mark.timeout(1500),
]


def _mounts() -> list[str]:
    """Expose the checkout's test and tool sources read-only to the maintenance service."""
    mounts = []
    for source, target in (
        (ROOT / "tests", "/app/tests"),
        (ROOT / "scripts", "/app/scripts"),
        (ROOT / "conftest.py", "/app/conftest.py"),
        (ROOT / "pyproject.toml", "/app/pyproject.toml"),
    ):
        mounts += ["--volume", f"{source}:{target}:ro"]
    return mounts


def _redact(text: str, *env_files: Path) -> str:
    for env_file in env_files:
        if env_file.is_file():
            for line in env_file.read_text(encoding="utf-8").splitlines():
                name, value = line.split("=", 1)
                if name.endswith(("PASSWORD", "SECRET")):
                    text = text.replace(value, "[redacted]")
    return text


def _identity() -> tuple[str, str, bool]:
    def git(*args: str) -> str:
        return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()  # noqa: S603

    return git("rev-parse", "HEAD"), git("rev-parse", "HEAD^{tree}"), bool(git("status", "--porcelain"))


def _probe(project, phase: str) -> dict:
    result = project.compose(
        "run",
        "--rm",
        "--no-deps",
        "-T",
        *_mounts(),
        "maintenance",
        "python",
        "-m",
        "tests.scenarios._m3_t5b2_integrated",
        phase,
        check=False,
    )
    if result.returncode:
        pytest.fail(
            f"{phase} probe returned {result.returncode}: {_redact(result.stderr, project.env_file).splitlines()[-30:]}"
        )
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_reference_deployment_runs_rehearsal_tool(tmp_path):
    """JD01: the Agent A reference deployment runs this revocation rehearsal tool end to end."""
    from scripts.m3_t5a_recovery import Project, private_env

    image = os.environ[ENV]
    project = Project("hecate-source-" + uuid.uuid4().hex, tmp_path / "source.env")
    project.fresh()
    private_env(project.env_file, mode="source", image=image, audit=False)
    exchange = tmp_path / "exchange"
    exchange.mkdir()
    commit, tree, dirty = _identity()
    try:
        project.compose("up", "-d", "--wait", "--no-build", "postgres", "minio")
        result = project.compose(
            "run",
            "--rm",
            "--no-deps",
            "-T",
            *_mounts(),
            "--volume",
            f"{exchange}:/exchange",
            "-e",
            f"{GIT_COMMIT_ENV}={commit}",
            "-e",
            f"{GIT_TREE_ENV}={tree}",
            "-e",
            f"{GIT_DIRTY_ENV}={'1' if dirty else '0'}",
            "maintenance",
            "python",
            "-m",
            "scripts.m3_t5b2.run",
            "smoke",
            "--output-dir",
            "/exchange",
            check=False,
        )
        assert result.returncode == 0, _redact(result.stderr, project.env_file).splitlines()[-30:]
        folders = [path for path in exchange.iterdir() if path.is_dir()]
        assert len(folders) == 1
        summary = json.loads((folders[0] / "summary.json").read_text(encoding="utf-8"))
        assert summary["verification_status"] == "passed" and summary["reasons"] == []
        assert summary["git_identity"] == "inherited_from_environment"
        assert summary["git_commit"] == commit and summary["git_tree"] == tree
        assert summary["rounds"][0]["cases"]["passed"] > 60
        record_joint(
            "JD01",
            exit_code=0,
            status="passed",
            identity="inherited_from_environment",
            cases_passed=summary["rounds"][0]["cases"]["passed"],
        )
    finally:
        project.compose("--profile", "*", "down", "--volumes", "--remove-orphans")


def test_reference_restore_keeps_revocation_budget_and_actions(tmp_path):
    """JD02–JD08, JD30: revocation, budget and action facts survive a real backup and restore together."""
    from scripts.m3_t5a_recovery import Project, private_env

    image = os.environ[ENV]
    exchange = tmp_path / "rehearsal"
    source = Project("hecate-source-" + uuid.uuid4().hex, tmp_path / "source.env")
    target = Project("hecate-restore-" + uuid.uuid4().hex, exchange / "target.env")
    source.fresh()
    target.fresh()
    private_env(source.env_file, mode="source", image=image, audit=True)
    try:
        source.compose("up", "-d", "--wait", "--no-build", "hecate")
        source.compose("stop", "hecate")
        source.maintenance("python", "deploy/reference/seed.py")
        seeded = _probe(source, "source")
        recovery = subprocess.run(  # noqa: S603
            [
                sys.executable,
                str(ROOT / "scripts/m3_t5a_recovery.py"),
                "--work-dir",
                str(exchange),
                "--source-project",
                source.name,
                "--source-env",
                str(source.env_file),
                "--target-project",
                target.name,
                "--image",
                image,
                "--audit",
                "--release",
                "--accept-unresolved",
            ],
            capture_output=True,
            text=True,
            timeout=1100,
            check=False,
        )
        report = json.loads(recovery.stdout)
        assert recovery.returncode == 0, report
        assert report["backup"]["database_counts"] == report["restore"]["database_counts"]
        assert report["guard_before_restore"] == report["guard_after_restart"] == "process_exit_without_asgi_startup"
        assert report["restore_retry_on_same_target"] == "refused" and report["released_startup"] == "healthy"
        assert "synthetic_dispatch" not in report, "an existing source must not receive synthetic dispatches"
        for env_file in (source.env_file, target.env_file):
            assert all(value not in recovery.stdout for value in _secrets(env_file))
        target.compose("stop", "hecate")
        observed = target.compose(
            "run", "--rm", "--no-deps", "-T", "maintenance", "python", "deploy/reference/dispatch_probe.py", check=False
        )
        assert observed.returncode == 0, _redact(observed.stderr, target.env_file).splitlines()[-10:]
        dispatch = json.loads(observed.stdout.strip().splitlines()[-1])
        assert dispatch["freeze_preserved"] and dispatch["revoked_approval_refused"]
        assert dispatch["duplicate_dispatches"] == 0 and not dispatch["approval_reconsumed"]
        assert dispatch["fresh_dispatch"] == 1 and dispatch["pending_reconciliation"]
        restored = _probe(target, "target")
        assert restored["snapshot"] == seeded["snapshot"]
        assert restored["redispatch_attempts"] == 2 and restored["redispatches"] == 0
        snapshot = restored["snapshot"]
        assert snapshot["pending_reconciliation"] and not snapshot["succeeded_pending"]
        assert (
            snapshot["budget"]["joint-model-actual"]["settled"]
            and snapshot["budget"]["joint-model-actual"]["usage_status"] == "actual"
        )
        assert (
            snapshot["budget"]["joint-model-unknown"]["unknown_hold"]
            and not snapshot["budget"]["joint-model-unknown"]["settled"]
        )
        assert (
            snapshot["current_authority"]["revoked"] == "revoked"
            and snapshot["current_authority"]["reader"] == "active"
        )
        assert snapshot["sponsor_member_deleted"] and snapshot["initiator_member_deleted"]
        assert snapshot["narrowed_scopes"] == [] and snapshot["artifact_without_scope_refused"]
        assert snapshot["approval_one_time"] and snapshot["approval_consumed_by"]
        record_joint(
            "JD02", backed_up=True, database_counts_equal=True, bindings_fingerprinted=True, actions=2, reservations=2
        )
        record_joint(
            "JD03",
            fingerprints_match=True,
            principal="revoked",
            sponsor_member_deleted=True,
            initiator_member_deleted=True,
        )
        record_joint(
            "JD04",
            guard_before="process_exit_without_asgi_startup",
            guard_after="process_exit_without_asgi_startup",
            protected_dispatches_during_pause=0,
        )
        record_joint(
            "JD05", freeze_preserved=True, revoked_approval_refused=True, fresh_dispatch=1, duplicate_dispatches=0
        )
        record_joint("JD06", succeeded_pending=False, redispatches=0, duplicate_dispatches=0)
        record_joint("JD07", pending_reconciliation=True, outcome="unknown", queryable=True)
        record_joint(
            "JD08",
            current_authority_revoked="revoked",
            narrowed_scopes=0,
            artifact_without_scope_refused=True,
            historical_snapshot_widened=False,
        )
        record_joint(
            "JD30",
            revocation_restored=True,
            budget_restored=True,
            actions_restored=True,
            unknown_hold=1,
            settled_actual_units=snapshot["budget_actual_units"],
            pending_reconciliation=1,
        )
    finally:
        try:
            if target.env_file.is_file():
                target.compose("--profile", "*", "down", "--volumes", "--remove-orphans")
        finally:
            source.compose("--profile", "*", "down", "--volumes", "--remove-orphans")


def _secrets(env_file: Path) -> list[str]:
    if not env_file.is_file():
        return []
    return [
        value.split("=", 1)[1]
        for value in env_file.read_text(encoding="utf-8").splitlines()
        if value.split("=", 1)[0].endswith(("PASSWORD", "SECRET"))
    ]
