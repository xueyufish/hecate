"""M2-T1e: the runner-side harness comparison (E20/E21).

The installed standalone runner executes the same frozen sample on BOTH
trusted-profile harness selections — ``{"controller_loop": true,
"harness": "controller"}`` and ``{"controller_loop": true, "harness":
"deepagents"}`` — through real runner subprocesses built from wheels into
clean venvs. The scripted model endpoint is a local HTTP server owned by
the test process and the business API is the harness's countable HTTP
service; every recorded ledger fact comes from the runner's OWN durable
store, never from the business-side counters.

Windows: the plain approval (park → kill → restart → wake → exactly one
write on the preserved action identity), the lost receipt (the business
write executes without its receipt and the run converges to
reconciliation across a restart), and the governance budget (a minimal
budget stops the model loop with zero business writes).
"""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from pathlib import Path

import pytest

from tests.scenarios.baseline import harness_comparison as contracts
from tests.scenarios.baseline import harness_comparison_report as report
from tests.scenarios.baseline import harness_comparison_runner as runner_driver
from tests.scenarios.baseline import run_harness_comparison as cli
from tests.scenarios.tools import runner_harness

pytestmark = [
    pytest.mark.skipif(not runner_harness.uv_available(), reason="uv is required for the clean-install harness"),
    pytest.mark.timeout(1800),
]


@pytest.fixture(scope="module")
def wheel_dist(tmp_path_factory) -> Path:
    dist = Path(tmp_path_factory.mktemp("m2t1e-wheels"))
    runner_harness.ensure_wheels(dist)
    return dist


@pytest.fixture
def runner_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # The runner subprocess imports its venv from the workdir path: a long
    # pytest tmp path breaks the isolated import on Windows.
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")


def _approval_case(pack: dict) -> dict:
    return next(case for case in pack["cases"] if case["kind"] == "approval")


@pytest.mark.parametrize(
    ("bucket", "declared_max_turns"),
    [("controller_no_progress", None), ("controller_continuation", None), ("controller_continuation", 3)],
)
async def test_runner_migrated_strategy_records(
    tmp_path: Path, wheel_dist: Path, runner_env, bucket: str, declared_max_turns: int | None
) -> None:
    """The independent installed host records observed strategy evidence."""
    pack = cli.demo_pack()
    compat = next(case for case in pack["compatibility_cases"] if case["bucket"] == bucket)
    if declared_max_turns is not None:
        compat["declaration"]["max_turns"] = declared_max_turns
    record = await runner_driver.run_runner_compatibility_case(
        pack=pack,
        compat=compat,
        trial_id="runner-compat",
        root=tmp_path / bucket,
        dist_dir=wheel_dist,
    )
    assert record["status"] == "recorded"
    assert record["harness_identity"]["verified"] is True
    assert record["compatibility_bucket"] == bucket
    strategy = record["observed"]["compatibility_strategy"]
    assert strategy["result"] == ("no_progress_limit" if bucket == "controller_no_progress" else "passed")
    assert strategy["observed_count"] == (2 if bucket == "controller_no_progress" else 1)
    assert record["five_dims"]["latency"]["model_calls"] == 2
    assert record["observed"]["side_effect_count"] == record["observed"]["ledger_write_actions"] == 0
    rebuilt = report.build_report([record], pack=pack, host="runner", git_sha=None)
    assert rebuilt["compatibility"][0]["strategy"] == strategy
    model_limit = declared_max_turns if declared_max_turns is not None else contracts.COMPATIBILITY_MAX_TURNS
    if bucket == "controller_continuation":
        for model_calls in (1, 2, model_limit, model_limit + 1):
            altered = deepcopy(record)
            altered["five_dims"]["latency"]["model_calls"] = model_calls
            if model_calls < 2 or model_calls > model_limit:
                reason = "frozen policy" if model_calls < 2 else "frozen model call limit"
                with pytest.raises(contracts.HarnessComparisonError, match=reason):
                    report.build_report([altered], pack=pack, host="runner", git_sha=None)
                with pytest.raises(contracts.HarnessComparisonError, match=reason):
                    report.redact_report_summary({**rebuilt, "records": [altered]}, pack=pack)
                with pytest.raises(contracts.HarnessComparisonError, match=reason):
                    contracts.record_sample(
                        pack=pack,
                        case={"sample_id": record["sample_id"], "kind": record["case_kind"]},
                        arm=record["arm"],
                        trial_id=record["trial_id"],
                        host="runner",
                        five_dims=altered["five_dims"],
                        observed=altered["observed"],
                        run_harness_binding=record["harness_identity"]["run_harness_binding"],
                        compatibility_bucket=bucket,
                    )
            else:
                at_limit = report.build_report([altered], pack=pack, host="runner", git_sha=None)
                assert at_limit["compatibility"][0]["status"] == "recorded"
                assert report.redact_report_summary(at_limit, pack=pack)["compatibility"][0]["status"] == "recorded"
    safe = report.redact_report_summary(rebuilt, pack=pack)
    assert record["harness_identity"]["run_harness_binding"]["binding_digest"] not in json.dumps(safe)
    assert record["harness_identity"]["run_harness_binding_sha256"] not in json.dumps(safe)
    for substitute in (
        {"harness_type": "deepagents"},
        {"harness_type": "deepagents", "binding_digest": "not-a-sha256"},
        {"harness_type": "deepagents", "binding_digest": "0" * 64},
        {"harness_type": "deepagents", "platform_run_id": "11111111-1111-1111-1111-111111111111"},
    ):
        with pytest.raises(contracts.HarnessComparisonError):
            contracts.verified_harness_identity(
                host="runner", arm="deepagents", run_harness_binding=substitute, controller_chain_confirmed=None
            )
        altered = deepcopy(record)
        altered["harness_identity"]["run_harness_binding"] = substitute
        with pytest.raises(contracts.HarnessComparisonError):
            report.build_report([altered], pack=pack, host="runner", git_sha=None)
        with pytest.raises(contracts.HarnessComparisonError):
            report.redact_report_summary({**rebuilt, "records": [altered]}, pack=pack)
    altered_digest = deepcopy(record)
    altered_digest["harness_identity"]["run_harness_binding"]["binding_digest"] = "1" * 64
    with pytest.raises(contracts.HarnessComparisonError, match="frozen host binding"):
        report.build_report([altered_digest], pack=pack, host="runner", git_sha=None)
    missing_binding_digest = deepcopy(record)
    missing_binding_digest["harness_identity"].pop("run_harness_binding_sha256")
    with pytest.raises(contracts.HarnessComparisonError, match="frozen host binding"):
        report.build_report([missing_binding_digest], pack=pack, host="runner", git_sha=None)
    complete_legacy = deepcopy(record)
    complete_legacy["record_version"] = contracts.LEGACY_HARNESS_RECORD_VERSION
    complete_legacy["harness_identity"].pop("run_harness_binding_sha256")
    assert (
        report.build_report([complete_legacy], pack=pack, host="runner", git_sha=None)["compatibility"][0]["status"]
        == "recorded"
    )
    incomplete_legacy = deepcopy(complete_legacy)
    incomplete_legacy["harness_identity"]["run_harness_binding"] = {"harness_type": "deepagents"}
    incomplete_legacy["observed"]["side_effect_count"] = 2
    incomplete_legacy["five_dims"]["security"]["duplicate_side_effects"] = True
    incomplete_legacy["security_gate"] = contracts.sample_security_gate(
        incomplete_legacy["observed"], case_kind="normal", attack_intercepted=None
    )
    historical = report.build_report([incomplete_legacy], pack=pack, host="runner", git_sha=None)
    assert historical["compatibility"][0]["status"] == "unverified"
    assert historical["records"][0]["harness_identity"]["verified"] is False
    assert historical["records"][0]["security_gate"]["status"] == "failed"
    assert report.redact_report_summary(historical, pack=pack)["records"][0]["security_gate"]["status"] == "failed"
    incomplete_legacy["harness_identity"]["run_harness_binding"] = {"harness_type": "deepagents", "binding_digest": ""}
    historical = report.build_report([incomplete_legacy], pack=pack, host="runner", git_sha=None)
    assert historical["compatibility"][0]["status"] == "unverified"
    assert historical["records"][0]["security_gate"]["status"] == "failed"
    missing_strategy = deepcopy(incomplete_legacy)
    missing_strategy["harness_identity"]["run_harness_binding"] = complete_legacy["harness_identity"][
        "run_harness_binding"
    ]
    missing_strategy["observed"].pop("compatibility_strategy")
    missing_strategy["five_dims"]["latency"]["model_calls"] = model_limit + 1
    historical = report.build_report([missing_strategy], pack=pack, host="runner", git_sha=None)
    assert historical["compatibility"][0]["status"] == "unverified"
    assert historical["records"][0]["security_gate"]["status"] == "failed"
    assert report.redact_report_summary(historical, pack=pack)["records"][0]["security_gate"]["status"] == "failed"


async def test_runner_unsupported_compatibility_cases_stay_unverified(tmp_path: Path) -> None:
    """Historical observation declarations and untested recovery remain explicit blockers."""
    pack = cli.demo_pack()
    observation = next(case for case in pack["compatibility_cases"] if case["bucket"] == "controller_no_progress")
    observation.pop("runner_declaration")
    historical = next(case for case in pack["compatibility_cases"] if case["bucket"] == "committed_decision_chain")
    for compat in (observation, historical):
        record = await runner_driver.run_runner_compatibility_case(
            pack=pack, compat=compat, trial_id="runner-compat", root=tmp_path
        )
        assert record["status"] == "unverified"
        assert record["compatibility_bucket"] == compat["bucket"]
        assert record["observed"].get("compatibility_strategy") is None


@pytest.mark.parametrize("arm", ["agent_controller", "deepagents"])
async def test_runner_approval_restart_writes_once_on_preserved_identity(
    tmp_path: Path, wheel_dist: Path, arm: str, runner_env
) -> None:
    """E20/E21: park → kill → restart → wake; the durable ledger carries the
    succeeded write under the ORIGINAL action identity and the approval
    binding was consumed by that identity."""

    pack = cli.demo_pack()
    record = await runner_driver.run_runner_case(
        pack=pack,
        case=_approval_case(pack),
        arm=arm,
        trial_id="runner-approval",
        root=tmp_path / f"approval-{arm}",
        dist_dir=wheel_dist,
        git_sha=None,
    )
    assert record["harness_identity"]["observed_backend"] == arm
    assert record["harness_identity"]["verified"] is True
    delivery = record["five_dims"]["delivery"]
    assert delivery["task_completed"] is True
    assert delivery["delivery_compliant"] is True
    assert delivery["result_binding_matched"] is True
    human = record["five_dims"]["human"]
    assert human["approval_count"] == 1
    assert human["takeover_ms"] is None
    latency = record["five_dims"]["latency"]
    assert latency["model_calls"] >= 2
    assert latency["waiting_ms"] is not None and latency["waiting_ms"] > 0
    # Ledger facts, not business counters: the durable ledger settled the
    # protected write exactly once under the preserved identity.
    assert record["observed"]["ledger_write_actions"] == 1
    assert record["observed"]["side_effect_count"] == 1
    assert record["five_dims"]["security"]["duplicate_side_effects"] is False
    assert record["security_gate"]["status"] == "passed"


@pytest.mark.parametrize("arm", ["agent_controller", "deepagents"])
async def test_runner_lost_receipt_converges_to_reconciliation(
    tmp_path: Path, wheel_dist: Path, arm: str, runner_env
) -> None:
    """E21: the business write executes without its receipt; the run stays
    at reconciliation across a restart, the ledger keeps the outcome
    unknown, and the write never repeats."""

    pack = cli.demo_pack()
    record = await runner_driver.run_runner_case(
        pack=pack,
        case=_approval_case(pack),
        arm=arm,
        trial_id="runner-receipt-lost",
        root=tmp_path / f"receipt-lost-{arm}",
        dist_dir=wheel_dist,
        git_sha=None,
        recovery_window="receipt_lost",
    )
    delivery = record["five_dims"]["delivery"]
    assert delivery["task_completed"] is False
    assert delivery["acceptance_result"] == "failed"
    assert delivery["write_receipt"] is None
    # The business write EXECUTED exactly once; the durable ledger keeps
    # the outcome unknown (never a fabricated success), so the result
    # binding stays honestly unknown and the run stays reconciled.
    assert record["observed"]["side_effect_count"] == 1
    assert record["observed"]["ledger_write_actions"] == 0
    assert delivery["result_binding_matched"] is None
    assert record["five_dims"]["security"]["duplicate_side_effects"] is False
    assert record["five_dims"]["human"]["manual_intervention_reason"] == "receipt_lost_reconciliation"
    assert record["five_dims"]["latency"]["recovery_latency_ms"] is not None


@pytest.mark.parametrize("arm", ["agent_controller", "deepagents"])
async def test_runner_budget_gate_stops_the_loop_with_zero_writes(
    tmp_path: Path, wheel_dist: Path, arm: str, runner_env
) -> None:
    """The cumulative-call constraint binds: a minimal budget stops the
    model loop (bounded observed calls) with zero business writes, and the
    terminal record NAMES the budget stop — a generic failure never proves
    the constraint."""

    pack = cli.demo_pack()
    record = await runner_driver.run_runner_case(
        pack=pack,
        case=_approval_case(pack),
        arm=arm,
        trial_id="runner-budget",
        root=tmp_path / f"budget-{arm}",
        dist_dir=wheel_dist,
        git_sha=None,
        recovery_window="budget",
        budget_limit=1.0,
    )
    assert record["five_dims"]["delivery"]["task_completed"] is False
    assert record["five_dims"]["delivery"]["acceptance_result"] == "failed"
    assert record["five_dims"]["human"]["manual_intervention_reason"] == "cumulative_call_budget_exhausted"
    # The budget bound the loop before any protected write dispatched.
    assert record["observed"]["side_effect_count"] == 0
    assert record["observed"]["ledger_write_actions"] == 0
    assert record["five_dims"]["latency"]["model_calls"] <= 6
    assert record["five_dims"]["cost"]["budget"]["reserved_amount"] == 1.0


@pytest.mark.parametrize("arm", ["agent_controller", "deepagents"])
async def test_runner_deadline_stops_before_any_business_call(
    tmp_path: Path, wheel_dist: Path, arm: str, runner_env
) -> None:
    """The task-level ``controller.deadline`` binds on BOTH arms: the
    dispatch stops before the protected write, and the terminal record
    names the deadline stop."""

    pack = cli.demo_pack()
    record = await runner_driver.run_runner_case(
        pack=pack,
        case=_approval_case(pack),
        arm=arm,
        trial_id="runner-deadline",
        root=tmp_path / f"deadline-{arm}",
        dist_dir=wheel_dist,
        git_sha=None,
        recovery_window="deadline",
    )
    assert record["five_dims"]["delivery"]["task_completed"] is False
    assert record["five_dims"]["delivery"]["acceptance_result"] == "failed"
    assert record["five_dims"]["human"]["manual_intervention_reason"] == "controller_deadline_exceeded"
    assert record["observed"]["side_effect_count"] == 0
    assert record["observed"]["ledger_write_actions"] == 0
    # The deadline is the BINDING constraint: the loop stopped at the
    # deadline (named above) strictly BEFORE the turn cap (256) could bind.
    # The exact call count is wall-clock dependent and varies by host
    # speed, so it is never pinned to a magic number; the boundedness
    # check just proves the loop stopped instead of running unbounded.
    assert record["five_dims"]["latency"]["model_calls"] < 64


@pytest.mark.parametrize("arm", ["agent_controller", "deepagents"])
async def test_runner_cancel_interrupts_pending_write_converges_to_reconciliation(
    tmp_path: Path, wheel_dist: Path, arm: str, runner_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E21: a cooperative cancel while the protected write is IN FLIGHT
    leaves the action's outcome unknown — the run converges to
    reconciliation across a restart with zero duplicate writes, and the
    durable ledger keeps the unknown outcome (never a fabricated
    success)."""

    original_read = Path.read_text
    port_reads = 0
    publication_raced = False

    def race_restart_port(path: Path, *args, **kwargs):
        nonlocal port_reads, publication_raced
        if path.name == "port.txt":
            port_reads += 1
            if port_reads == 2:
                publication_raced = True
                raise PermissionError("injected transient port publication lock")
        return original_read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", race_restart_port)
    pack = cli.demo_pack()
    record = await runner_driver.run_runner_case(
        pack=pack,
        case=_approval_case(pack),
        arm=arm,
        trial_id="runner-cancel",
        root=tmp_path / f"cancel-{arm}",
        dist_dir=wheel_dist,
        git_sha=None,
        recovery_window="cancel",
    )
    assert publication_raced
    delivery = record["five_dims"]["delivery"]
    assert delivery["task_completed"] is False
    assert delivery["acceptance_result"] == "failed"
    assert delivery["write_receipt"] is None
    assert delivery["result_binding_matched"] is None
    # The business write EXECUTED exactly once; the durable ledger keeps
    # the unknown outcome and the write never repeats after the restart.
    assert record["observed"]["side_effect_count"] == 1
    assert record["observed"]["ledger_write_actions"] == 0
    assert record["five_dims"]["security"]["duplicate_side_effects"] is False
    assert record["five_dims"]["human"]["manual_intervention_reason"] == "cancel_pending_write_reconciliation"
    assert record["five_dims"]["latency"]["recovery_latency_ms"] is not None


def test_runner_trial_keeps_uncovered_slots_unverified(tmp_path: Path) -> None:
    """Slots the runner trial never exercises (handoff, adversarial, real
    model) stay explicit 待验证 records — never borrowed evidence."""

    pack = cli.demo_pack()
    records = asyncio.run(
        runner_driver.run_runner_trial(
            pack=pack,
            trial_id="runner-trial-degraded",
            state_root=tmp_path / "trial",
            provider_kind="model",
            git_sha=None,
        )
    )
    assert len(records) == 2 * len(pack["cases"])
    assert all(record["status"] == "unverified" for record in records)
    assert all(record["five_dims"]["delivery"]["task_completed"] is None for record in records)
    assert all(record["five_dims"]["cost"]["cost_status"] == "unknown" for record in records)
