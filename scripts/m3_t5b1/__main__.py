"""Run HECA-48 acceptance against an explicitly configured disposable PostgreSQL database."""

from __future__ import annotations

import argparse
import asyncio
import json
import platform
import re
import shutil
import subprocess
import sys
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from sqlalchemy import text

from scripts.m3_t5b1.budget import budget_rounds
from scripts.m3_t5b1.pool import pool_recovery
from scripts.m3_t5b1.probe import DATABASE_ENV, engine_for_probe
from scripts.m3_t5b1.publication import publication_contention
from scripts.m3_t5b1.stress import Load, run_load

SCENARIOS = (
    "smoke",
    "quota-contention",
    "budget-contention",
    "noisy-neighbor",
    "pool-recovery",
    "publication-contention",
)


def _git_metadata() -> tuple[str, str, bool]:
    git = shutil.which("git")
    if git is None:
        raise RuntimeError("Git is required to record the checkout revision")
    commit, tree = subprocess.check_output(  # noqa: S603 - fixed command and revision arguments
        [git, "rev-parse", "HEAD", "HEAD^{tree}"],
        text=True,
        stderr=subprocess.DEVNULL,
    ).splitlines()
    changed = subprocess.check_output(  # noqa: S603 - fixed command
        [git, "status", "--porcelain"],
        text=True,
        stderr=subprocess.DEVNULL,
    )
    return commit, tree, bool(changed.strip())


def _verified(phases: dict) -> bool:
    return all(
        phase["requests"] > 0
        and phase["tenants"]["tenant_0"]["successes"] > 0
        and not phase["unexpected_errors"]
        and not phase["timeouts"]
        and all(
            tenant["expected_usage"] == tenant["observed_usage"]
            and tenant["max_rows_per_period"] <= 1
            and not tenant["open_reservations"]
            and not tenant["unknown_holds"]
            and not tenant["settled_row_difference"]
            for tenant in phase["tenants"].values()
        )
        for phase in phases.values()
    )


async def _acceptance(args) -> dict:
    engine = engine_for_probe()
    try:
        async with engine.connect() as conn:
            database_version = await conn.scalar(text("SHOW server_version"))
    finally:
        await engine.dispose()
    start = perf_counter()
    commit, tree, changed = _git_metadata()
    report = {
        "run_id": uuid4().hex,
        "git_commit": commit,
        "git_tree": tree,
        "working_tree_changes": changed,
        "environment": f"{platform.system()} {platform.machine()}, Python {platform.python_version()}",
        "database_version": database_version,
        "scenarios": {},
    }
    for scenario in SCENARIOS if args.scenario == "all" else (args.scenario,):
        try:
            if scenario == "pool-recovery":
                evidence = await pool_recovery(args.pool_rounds)
                passed = True
            elif scenario == "publication-contention":
                evidence = await publication_contention()
                passed = True
            else:
                config = Load(
                    args.processes,
                    args.concurrency,
                    args.seconds,
                    args.warmup,
                    args.tenants,
                    args.quota_units,
                    args.window,
                    args.seed,
                    args.prefix,
                )
                phases = await run_load(config, scenario)
                evidence = {
                    "pool_configuration": {
                        "max_overflow": 0,
                        "pool_size_per_process": config.concurrency,
                        "pool_timeout_seconds": 2,
                    },
                    "tenant_count": config.tenants,
                    "duration_seconds": config.seconds,
                    "quota_units": config.quota_units,
                    "window": config.window,
                    "seed": config.seed,
                    "phases": phases,
                }
                passed = _verified(phases)
                if scenario == "budget-contention":
                    evidence["last_unit_races"] = await budget_rounds(args.budget_rounds)
                if scenario == "noisy-neighbor":
                    normal = [phases[phase]["tenants"]["tenant_0"] for phase in ("baseline", "competition", "recovery")]
                    evidence["normal_throughput_retained"] = (
                        normal[1]["throughput_per_second"] / normal[0]["throughput_per_second"]
                        if normal[0]["throughput_per_second"]
                        else None
                    )
                    passed = passed and any(
                        tenant["quota_rejections"]
                        for key, tenant in phases["competition"]["tenants"].items()
                        if key != "tenant_0"
                    )
            report["scenarios"][scenario] = {"passed": passed, "evidence": evidence}
        except Exception as exc:
            report["scenarios"][scenario] = {"passed": False, "first_failure_type": type(exc).__name__}
    report["duration_seconds"] = perf_counter() - start
    report["verification_status"] = (
        "passed" if all(outcome["passed"] for outcome in report["scenarios"].values()) else "failed"
    )
    return report


def _summary(report: dict) -> str:
    lines = [f"HECA-48 PostgreSQL acceptance · {report['verification_status']}"]
    for scenario, outcome in report["scenarios"].items():
        status = "passed" if outcome["passed"] else "failed"
        lines.append(f"- {scenario} · {status}")
        if "first_failure_type" in outcome:
            lines.append(f"  Failure category {outcome['first_failure_type']}")
        for phase, facts in outcome.get("evidence", {}).get("phases", {}).items():
            lines.append(
                f"  {phase} · {facts['requests']} requests, {facts['quota_rejections']} quota rejections, "
                f"{facts['throughput_per_second']:.1f} requests/s, p95 {facts['latency_ms']['p95']} ms"
            )
    return "\n".join(lines) + "\n"


def main() -> int:
    """Parse bounded local acceptance options and print or save sanitized results."""
    parser = argparse.ArgumentParser(description=__doc__, epilog=f"Set {DATABASE_ENV} to a local disposable database.")
    parser.add_argument("scenario", choices=(*SCENARIOS, "all"))
    parser.add_argument("--processes", type=int, choices=range(2, 5), default=2)
    parser.add_argument("--concurrency", type=int, choices=range(1, 9), default=2)
    parser.add_argument("--seconds", type=float, default=2)
    parser.add_argument("--warmup", type=float, default=0.2)
    parser.add_argument("--tenants", type=int, choices=range(2, 9), default=2)
    parser.add_argument("--quota-units", type=int, default=20)
    parser.add_argument("--window", choices=("daily", "monthly", "rolling_minute"), default="monthly")
    parser.add_argument("--budget-rounds", type=int, choices=range(1, 21), default=10)
    parser.add_argument("--pool-rounds", type=int, choices=range(3, 11), default=3)
    parser.add_argument("--seed", type=int, default=48)
    parser.add_argument("--prefix", default="heca48")
    parser.add_argument("--json", type=Path)
    parser.add_argument("--markdown", type=Path)
    args = parser.parse_args()
    if not (0.25 <= args.seconds <= 30 and 0 <= args.warmup <= 5 and 2 <= args.quota_units <= 100_000):
        parser.error("duration, warmup or quota size is outside the local test limits")
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,19}", args.prefix):
        parser.error("prefix must be 1–20 lowercase ASCII letters, digits or hyphens, starting with a letter")
    try:
        report = asyncio.run(_acceptance(args))
    except Exception as exc:
        # Never expose a DSN or arbitrary DBAPI error messages in a report.
        print(
            f"Acceptance setup failed ({type(exc).__name__}). Check the disposable database configuration.",
            file=sys.stderr,
        )
        return 1
    summary = _summary(report)
    if args.json:
        args.json.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    if args.markdown:
        args.markdown.write_text(summary, encoding="utf-8")
    print(summary, end="")
    return int(report["verification_status"] != "passed")


if __name__ == "__main__":
    sys.exit(main())
