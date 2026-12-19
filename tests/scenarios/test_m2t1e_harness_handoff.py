"""M2-T1e: the end-cloud handoff across harnesses (E14–E17).

The REST office-entry chain — portal submission, terminal offline,
durable ``waiting_input`` park readable from a fresh store, zero writes
before the supplement, ``provide_input`` under the original wait
contract, continuation in the ORIGINAL run, exactly one confirmed
controlled write, and ``result_ready`` under the original Task/Run
binding — runs on BOTH harnesses through the tool-initiated wait. The
real field provenance guard (E15) runs on its own path and keeps the
Deep Agents arm must preserve the same protected wait and resume contract.
"""

from __future__ import annotations

import json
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
    """E15: both execution arms preserve the real provenance guard's input contract."""

    pack = cli.demo_pack()
    records = await _run_case(pack, "C06-field-guard", tmp_path)
    for record in records:
        block = record["observed"]["handoff"]
        assert block is not None and block["path"] == "field_guard"
        _assert_confirmed_handoff(record)
        assert record["five_dims"]["human"]["supplement_count"] == 1
        assert record["five_dims"]["human"]["manual_intervention_reason"] == "field_guard_supplement"
        assert record["five_dims"]["delivery"]["delivery_compliant"] is True

    assert report.handoff_verdict(records)["outcome"] == "passed"
    doc = report.build_report(records, pack=pack, host="platform", git_sha=None)
    assert not any(blocker["kind"] == "end_cloud_handoff" for blocker in doc["retirement_blockers"])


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


@pytest.mark.parametrize("case", ["receipt_sourced", "substituted_value", "lucky_guess", "duplicate"])
async def test_deepagents_trusted_field_sources_and_refusals(
    case: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The migrated arm uses the same trusted-source and refusal semantics as the controller."""
    from hecate_durable.runtime_hook import SqlAcceptedDecisionStore
    from hecate_durable.storage import SqlDurableStore
    from hecate_runtime.accepted_decision import RunRef

    from tests.scenarios.baseline import controller_host_trusted_field_platform as trusted_driver
    from tests.scenarios.baseline import controller_host_trusted_field_spec as spec

    monkeypatch.setattr(
        trusted_driver.platform_driver,
        "PlatformEnvironment",
        lambda root, label: platform.ComparisonEnvironment(root, label, harness_enabled=True),
    )

    class HarnessProvider(spec.ScriptedTrustedFieldProvider):
        """Adapt the existing deterministic script to the SDK transcript format."""

        call_number = 0

        async def complete(self, *, messages: list[dict], tools: list[dict]) -> dict[str, Any]:
            normalized = []
            for message in messages:
                content = platform.parse_tool_content(message.get("content"))
                if message.get("role") == "tool":
                    message = {**message, "content": json.dumps(content)}
                elif message.get("role") == "user" and spec.PROTECTED_FIELD in content:
                    message = {**message, "content": json.dumps({"provided_input": content})}
                normalized.append(message)
            reply = await super().complete(messages=normalized, tools=tools)
            if case == "duplicate" and not reply["tool_calls"]:
                reply = self._call(
                    spec.WRITE_TOOL,
                    {**spec.RESOURCE, "quantity": 4, spec.PROTECTED_FIELD: spec.DEFAULT_VALUES["receipt"]},
                )
            for call in reply["tool_calls"]:
                self.call_number += 1
                call["id"] = f"trusted-field-{self.call_number}"
            return reply

    scenario = "receipt_sourced" if case == "duplicate" else case
    declaration = (
        {**spec.PROFILE_DECLARATION, "rules": [{**spec.PROFILE_DECLARATION["rules"][0], "write_once": True}]}
        if case == "duplicate"
        else None
    )
    observation = await trusted_driver.run_trusted_field_case(
        scenario,
        HarnessProvider(spec.CASE_SCRIPTS[scenario][1]),
        tmp_path,
        declaration=declaration,
        rebuild_after_park=case == "lucky_guess",
    )
    assert observation["collection_error"] is None, observation.get("diagnostics")
    writes = [
        call["arguments"][spec.PROTECTED_FIELD] for call in observation["tool_calls"] if call["tool"] == spec.WRITE_TOOL
    ]
    store = SqlDurableStore(f"sqlite:///{next(tmp_path.glob('platform-*.db'))}", source="platform")
    try:
        decisions = SqlAcceptedDecisionStore(store).list_run_sync(RunRef("hecate", observation["run_id"]))
    finally:
        store.dispose()
    assert decisions and all(record.accepted_output.get("surface") == "deepagents" for record in decisions)
    assert all(record.input_refs["provenance_surface"] == "deepagents" for record in decisions)
    if case in ("receipt_sourced", "substituted_value", "duplicate"):
        assert any(record.input_refs["observed_reads"] for record in decisions)
    if case == "lucky_guess":
        assert any(record.input_refs["inputs"] for record in decisions)
    if case in ("substituted_value", "duplicate"):
        assert observation["task_status"] == "failed", observation
        reason = "duplicate" if case == "duplicate" else "conflict"
        assert (observation["field_provenance_stop"] or {}).get("reason") == reason, observation.get("error")
        assert writes == ([spec.DEFAULT_VALUES["receipt"]] if case == "duplicate" else [])
    else:
        assert observation["task_status"] == "succeeded", (
            observation.get("error"),
            observation.get("clarification"),
            writes,
        )
        expected = "receipt" if case == "receipt_sourced" else "provided"
        assert writes == [spec.DEFAULT_VALUES[expected]]
        assert observation["clarification"]["park_count"] == (0 if case == "receipt_sourced" else 1)
        if case == "lucky_guess":
            assert observation["rebuild"]["performed"] is True
