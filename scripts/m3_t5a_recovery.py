"""Run a real, isolated backup and recovery rehearsal with Docker Compose."""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import secrets
import shutil
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

COMPOSE = Path(__file__).resolve().parents[1] / "deploy" / "reference" / "compose.yml"
RECOVERY_PREFIX = "hecate-restore-"
SOURCE_PREFIX = "hecate-source-"


class RehearsalError(RuntimeError):
    """A rehearsal error whose message contains only operator-safe data."""


def docker(args: list[str], *, timeout: int = 180, check: bool = True) -> subprocess.CompletedProcess[str]:
    """Run an explicit Docker command with bounded execution and captured output."""
    executable = shutil.which("docker")
    if executable is None:
        raise RehearsalError("docker_unavailable")
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("COMPOSE_", "REFERENCE_", "HECATE_REFERENCE_"))
    }
    result = subprocess.run(  # noqa: S603
        [executable, *args], env=env, capture_output=True, text=True, timeout=timeout, check=False, encoding="utf-8"
    )
    if check and result.returncode:
        raise RehearsalError(f"docker_exit_{result.returncode}")
    return result


@dataclass(frozen=True)
class Project:
    """A Compose project with an explicit private settings file."""

    name: str
    env_file: Path

    def compose(self, *args: str, timeout: int = 180, check: bool = True) -> subprocess.CompletedProcess[str]:
        """Run a command against this Compose project."""
        return docker(
            ["compose", "--project-name", self.name, "--env-file", str(self.env_file), "-f", str(COMPOSE), *args],
            timeout=timeout,
            check=check,
        )

    def fresh(self) -> None:
        """Verify the project has no existing containers, volumes or networks."""
        label = f"label=com.docker.compose.project={self.name}"
        for args in (["ps", "-aq"], ["volume", "ls", "-q"], ["network", "ls", "-q"]):
            if docker([*args, "--filter", label]).stdout.strip():
                raise RehearsalError("compose_project_already_exists")

    def maintenance(self, *args: str, exchange: Path | None = None, writable: bool = False) -> dict:
        """Run an operation and return only its structured, sanitized result."""
        mount = () if exchange is None else ("--volume", f"{exchange}:/exchange:{'rw' if writable else 'ro'}")
        result = self.compose("run", "--rm", "--no-deps", "-T", *mount, "maintenance", *args, timeout=1200, check=False)
        if result.returncode:
            for line in reversed(result.stderr.splitlines()):
                if line.startswith("{"):
                    report = json.loads(line)
                    reason = report.get("reason", "")
                    if isinstance(reason, str) and re.fullmatch(r"[A-Za-z0-9_,:]+", reason):
                        raise RehearsalError(f"{report.get('status', 'failed')}:{reason}")
            raise RehearsalError(f"reference_operation_exit_{result.returncode}")
        return json.loads(result.stdout.strip().splitlines()[-1])

    def probe_paused(self, *, restart: bool = False) -> None:
        """Verify the real application process exits at the recovery guard."""
        if restart:
            self.compose("restart", "hecate")
        else:
            self.compose("up", "-d", "--no-build", "--no-deps", "hecate")
        container = self.compose("ps", "-a", "-q", "hecate").stdout.strip()
        if not re.fullmatch(r"[0-9a-f]{12,64}", container):
            raise RehearsalError("recovery_process_not_identifiable")
        for _ in range(30):
            state = docker(["inspect", "--format", "{{.State.Status}} {{.State.ExitCode}}", container]).stdout.strip()
            if state == "exited 1":
                logs = self.compose("logs", "--no-color", "--no-log-prefix", "hecate")
                if any(
                    stream.strip().splitlines()[-1:] == ["Reference deployment guard: recovery_dispatch_paused"]
                    for stream in (logs.stdout, logs.stderr)
                ):
                    return
                break
            time.sleep(0.5)
        self.compose("stop", "hecate")
        raise RehearsalError("dispatch_guard_not_observed")


def available_subnet() -> str:
    """Select an isolated Docker subnet without modifying existing networks."""
    networks = docker(["network", "ls", "-q"]).stdout.split()
    occupied = []
    for start in range(0, len(networks), 30):
        result = docker(["network", "inspect", "--format", "{{json .IPAM.Config}}", *networks[start : start + 30]])
        for line in result.stdout.splitlines():
            for config in json.loads(line) or []:
                if config.get("Subnet") and ":" not in config["Subnet"]:
                    occupied.append(ipaddress.IPv4Network(config["Subnet"], strict=False))
    candidates = list(ipaddress.IPv4Network("10.254.0.0/16").subnets(new_prefix=28))
    secrets.SystemRandom().shuffle(candidates)
    for candidate in candidates:
        if not any(candidate.overlaps(network) for network in occupied):
            return str(candidate)
    raise RehearsalError("temporary_network_pool_exhausted")


def private_env(path: Path, *, mode: str, image: str, audit: bool) -> None:
    """Create a private file with credentials unique to the disposable project."""
    env = {
        "REFERENCE_DB_PASSWORD": uuid.uuid4().hex,
        "REFERENCE_MINIO_USER": "hecate" + uuid.uuid4().hex,
        "REFERENCE_MINIO_PASSWORD": uuid.uuid4().hex,
        "REFERENCE_JWT_SECRET": uuid.uuid4().hex + uuid.uuid4().hex,
        "REFERENCE_AUDIT_ARCHIVE": str(audit).lower(),
        "REFERENCE_HTTP_PORT": "0",
        "REFERENCE_NETWORK_SUBNET": available_subnet(),
        "HECATE_REFERENCE_MODE": mode,
        "HECATE_REFERENCE_IMAGE": image,
    }
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as file:
        file.writelines(f"{key}={value}\n" for key, value in env.items())


def _run(args: argparse.Namespace, report: dict, owned: list[Project]) -> None:
    report["stage"] = "prepare_source"
    root = args.work_dir.resolve()
    root.mkdir(mode=0o700)
    exchange = root / "bundles"
    exchange.mkdir(mode=0o700)
    if args.source_project:
        source = Project(args.source_project, args.source_env.resolve())
        if not source.env_file.is_file():
            raise RehearsalError("source_environment_missing")
        source.compose("config", "--quiet")
        if len(source.compose("ps", "--status", "running", "-q", "postgres", "minio").stdout.splitlines()) != 2:
            raise RehearsalError("source_infrastructure_not_started")
    else:
        source = Project(SOURCE_PREFIX + uuid.uuid4().hex, root / "source.env")
        source.fresh()
        private_env(source.env_file, mode="source", image=args.image, audit=args.audit)
        owned.append(source)
        source.compose("config", "--quiet")
        if args.build:
            source.compose("build", "maintenance", timeout=1200)
        report["stage"] = "start_source"
        source.compose("up", "-d", "--wait", "--wait-timeout", "120", "--no-build", "hecate")
        report["source_startup"] = "healthy"
    report["source_project"] = source.name

    target = Project(args.target_project or RECOVERY_PREFIX + uuid.uuid4().hex, root / "target.env")
    target.fresh()
    private_env(target.env_file, mode="recovery", image=args.image, audit=args.audit)
    owned.append(target)
    report["target_project"] = target.name
    target.compose("config", "--quiet")

    report["stage"] = "quiesce_source"
    source_running = bool(source.compose("ps", "--status", "running", "-q", "hecate").stdout.strip())
    command = ("python", "-m", "hecate.ops.backup.reference")
    if source_running:
        try:
            source.maintenance(*command, "backup", args.set_id, exchange=exchange, writable=True)
        except RehearsalError as error:
            if str(error) != "unverified:reference_deployment_busy":
                raise
        else:
            raise RehearsalError("backup_did_not_require_quiescence")
        report["backup_while_dispatch_running"] = "refused"
    try:
        if source_running:
            source.compose("stop", "--timeout", "90", "hecate")
        if not args.source_project:
            report["seed"] = source.maintenance("python", "deploy/reference/seed.py")
        report["stage"] = "backup"
        report["backup"] = source.maintenance(*command, "backup", args.set_id, exchange=exchange, writable=True)
        report["verification"] = source.maintenance(*command, "verify", args.set_id, exchange=exchange)
    finally:
        if source_running and args.source_project:
            source.compose("up", "-d", "--wait", "--no-build", "hecate")

    report["stage"] = "start_target"
    target.compose("up", "-d", "--wait", "--no-build", "postgres", "minio")
    target.probe_paused()
    report["guard_before_restore"] = "process_exit_without_asgi_startup"
    report["stage"] = "restore"
    report["restore"] = target.maintenance(*command, "restore", args.set_id, exchange=exchange)
    try:
        target.maintenance(*command, "restore", args.set_id, exchange=exchange)
    except RehearsalError as error:
        if str(error) != "failed:fresh_target_required":
            raise
    else:
        raise RehearsalError("target_reuse_was_not_blocked")
    report["restore_retry_on_same_target"] = "refused"
    target.probe_paused(restart=True)
    report["guard_after_restart"] = "process_exit_without_asgi_startup"
    if args.release:
        report["stage"] = "release"
        flags = ("--accept-unresolved",) if args.accept_unresolved else ()
        report["release"] = target.maintenance(*command, "release", args.set_id, *flags, exchange=exchange)
        target.compose("up", "-d", "--wait", "--wait-timeout", "120", "--no-build", "hecate")
        report["released_startup"] = "healthy"
        if not args.source_project:
            report["synthetic_dispatch"] = target.maintenance("python", "deploy/reference/dispatch_probe.py")
    report["stage"] = "complete"
    report["status"] = "complete"


def main() -> int:
    """Run the reference rehearsal and report each completed stage."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", type=Path, required=True, help="New private directory for bundles and env files")
    parser.add_argument("--source-project", help="Existing reference Compose project populated by the caller")
    parser.add_argument("--source-env", type=Path)
    parser.add_argument(
        "--target-project", help="Unused hecate-restore- project name followed by 32 lowercase hex digits"
    )
    parser.add_argument("--image", default="hecate-reference:local")
    parser.add_argument("--audit", action="store_true")
    parser.add_argument("--build", action="store_true", help="Build the image for a new demo source")
    parser.add_argument("--release", action="store_true", help="Explicitly release the verified target")
    parser.add_argument("--accept-unresolved", action="store_true")
    parser.add_argument("--cleanup", action="store_true", help="Remove only Compose projects created by this run")
    args = parser.parse_args()
    if bool(args.source_project) != bool(args.source_env) or (args.source_project and args.build):
        parser.error("--source-project and --source-env are required together and cannot be combined with --build")
    if args.source_project and (
        not re.fullmatch(r"[a-z0-9][a-z0-9_-]+", args.source_project) or args.source_project.startswith(RECOVERY_PREFIX)
    ):
        parser.error("Invalid source project")
    if args.target_project and not re.fullmatch(r"hecate-restore-[0-9a-f]{32}", args.target_project):
        parser.error("Invalid recovery project")
    if not re.fullmatch(r"[A-Za-z0-9_./:@-]+", args.image):
        parser.error("Invalid image name")
    args.set_id = uuid.uuid4().hex
    report: dict = {"status": "failed", "set_id": args.set_id}
    owned: list[Project] = []
    try:
        _run(args, report, owned)
    except (RehearsalError, OSError, ValueError, subprocess.TimeoutExpired) as error:
        report["reason"] = str(error) if isinstance(error, RehearsalError) else type(error).__name__
    finally:
        if args.cleanup:
            report["cleanup"] = {}
            for project in reversed(owned):
                try:
                    project.compose("--profile", "*", "down", "--volumes")
                    report["cleanup"][project.name] = "removed"
                except (RehearsalError, OSError, subprocess.TimeoutExpired):
                    report["cleanup"][project.name] = "failed"
                    report["status"] = "failed"
    print(json.dumps(report, sort_keys=True))
    return 0 if report["status"] == "complete" else 1


if __name__ == "__main__":
    raise SystemExit(main())
