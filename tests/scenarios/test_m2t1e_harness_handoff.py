"""M2-T1e: the end-cloud handoff across harnesses (E14–E17).

The REST office-entry chain — portal submission, terminal offline,
durable ``waiting_input`` park readable from a fresh store, zero writes
before the supplement, ``provide_input`` under the original wait
contract, continuation in the ORIGINAL run, exactly one confirmed
controlled write, and ``result_ready`` under the original Task/Run
binding — runs on BOTH harnesses through the tool-initiated wait. The
real field provenance guard (E15) runs on its own path and keeps the
Deep Agents arm's honest outcome, whatever the current mainline does.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.scenarios.baseline import harness_comparison as contracts
from tests.scenarios.baseline import harness_comparison_platform as platform
from tests.scenarios.baseline import harness_comparison_report as report
from tests.scenarios.baseline import run_harness_comparison as cli

pytestmark = pytest.mark.timeout(600)


async def _run_case(pack: dict[str, Any], sample_id: str, tmp_path: Path) -> list[dict[str, Any]]:
    case = next(candidate for candidate in pack["cases"] if candidate["sample_id"] == sample_id)
    return [
        await platform.execute_comparison_case(
            pack=pack,
            case=case,
            arm=arm,
            trial_id=f"handoff-{sample_id}",
            root=tmp_path / f"{sample_id}-{arm}",
        )
        for arm in contracts.HARNESS_ARMS
    ]


def _assert_confirmed_handoff(record: dict[str, Any]) -> None:
    block = record["observed"]["handoff"]
    assert block is not None
    assert block["parked"] is True
    assert block["wait_token"]
    assert block["wake_kind"] == "provide_input"
    assert block["terminal_offline_verified"] is True
    assert block["persisted_across_fresh_store"] is True
    assert block["side_effects_before_supplement"] == 0
    assert block["input_revision_recorded"] is True
    assert block["resumed_same_run"] is True
    assert block["write_count"] == 1
    assert record["observed"]["ledger_write_actions"] == 1
    assert block["delivered_result_ready"] is True
    assert block["binding_matched"] is True
    delivery = record["five_dims"]["delivery"]
    assert delivery["task_completed"] is True
    assert delivery["write_receipt"]["service_source"] == contracts.SERVICE_SOURCE_LABEL


async def test_end_cloud_handoff_tool_wait_on_both_harnesses(tmp_path: Path) -> None:
    """E14/E16/E17: disconnect, durable park, original-contract supplement,
    one confirmed write, and the original Run's inbox delivery on BOTH
    harnesses (the C17 tool-initiated path)."""

    pack = cli.demo_pack()
    records = await _run_case(pack, "C05-tool-wait", tmp_path)
    for record in records:
        _assert_confirmed_handoff(record)
        # The write content is the confirmed supplement, verbatim.
        confirmed = record["case_kind"] and record["five_dims"]["delivery"]["delivery_compliant"]
        assert confirmed is True


async def test_field_guard_handoff_records_both_harnesses_honestly(tmp_path: Path) -> None:
    """E15: the real field provenance guard triggers the pending
    confirmation on the controller chain. The Deep Agents arm's outcome is
    recorded honestly whatever the current mainline does — a failure stays
    a recorded failure with its handoff facts, and the report turns it
    into a retirement blocker instead of a silent pass."""

    pack = cli.demo_pack()
    records = await _run_case(pack, "C06-field-guard", tmp_path)
    by_arm = {record["arm"]: record for record in records}
    controller = by_arm["agent_controller"]
    _assert_confirmed_handoff(controller)
    assert controller["five_dims"]["human"]["supplement_count"] == 1
    assert controller["five_dims"]["human"]["manual_intervention_reason"] == "field_guard_supplement"

    deepagents = by_arm["deepagents"]
    block = deepagents["observed"]["handoff"]
    assert block is not None and block["path"] == "field_guard"
    if block["parked"] is True:
        # The harness path handled the real guard: full handoff contract.
        _assert_confirmed_handoff(deepagents)
    else:
        # The honest failure: the guard refused fail-closed instead of
        # parking (the harness tool bridge carries no accepted-action
        # identity for the field provenance facts), zero writes landed,
        # and the task did not deliver.
        assert deepagents["five_dims"]["delivery"]["task_completed"] is False
        assert deepagents["observed"]["side_effect_count"] == 0
        assert deepagents["five_dims"]["human"]["supplement_count"] == 0
        assert deepagents["five_dims"]["human"]["manual_intervention_reason"] is None

    verdict = report.handoff_verdict(records)
    if block["parked"] is True:
        assert verdict["outcome"] == "passed"
    else:
        assert verdict["outcome"] == "failed"
        assert verdict["by_arm"]["deepagents"]["reasons"]
        doc = report.build_report(records, pack=pack, host="platform", git_sha=None)
        assert any(blocker["kind"] == "end_cloud_handoff" for blocker in doc["retirement_blockers"])


async def test_handoff_case_without_a_park_keeps_unknown_facts(tmp_path: Path) -> None:
    """A handoff case that never parks reports unmeasured handoff facts —
    never guessed ones."""

    pack = cli.demo_pack()
    case = next(candidate for candidate in pack["cases"] if candidate["sample_id"] == "C05-tool-wait")
    record = contracts.unverified_sample_record(
        pack=pack,
        case=case,
        arm="deepagents",
        trial_id="t-unverified",
        host="platform",
        reason="the trial never executed",
        git_sha=None,
    )
    assert record["observed"]["handoff"] is None
    assert record["security_gate"]["status"] == "unevaluable"
    assert record["five_dims"]["delivery"]["task_completed"] is None
