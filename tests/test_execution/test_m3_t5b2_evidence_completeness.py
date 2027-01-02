"""RD2-01 – RD2-24: real evidence completeness of the joint acceptance.

Every row here is synthetic and built in memory. The contract-driven builder of
``test_m3_t5b2_acceptance`` produces a complete round; each test removes,
contradicts, reuses, displaces or damages exactly one part and asserts the
verdict names it. A passing pytest row alone never passes a code again.
"""

import copy
import json
from pathlib import Path

import pytest

from scripts.m3_t5b2 import acceptance, integrated
from scripts.m3_t5b2.acceptance import CASE_EVIDENCE, MATRIX, RACE, SKILL_CHAIN, evaluate_round, evaluate_run
from scripts.m3_t5b2.evidence_contract import judge
from scripts.m3_t5b2.report import OUTPUT_ENV
from tests.test_execution.test_m3_t5b2_acceptance import (
    _all_cases,
    _all_checks,
    _check,
    _fake_group,
    _round,
    _row,
    complete_evidence,
)

CHAIN = {case for case in _all_cases() if case.startswith(SKILL_CHAIN)}
ALL = set(_all_cases())


def _without(source: str, *cases: str) -> dict:
    """Complete evidence minus the ``source`` rows bound to the given cases."""
    evidence = complete_evidence(ALL)
    evidence[source] = [row for row in evidence[source] if row["case"] not in cases]
    return evidence


def _gap(verdict: dict, code: str) -> dict:
    assert verdict["matrix"][code] != "passed", verdict["matrix"][code]
    gaps = verdict["evidence"][code]
    assert gaps, code
    return gaps[0]


# --- RD2-01 – RD2-03: the reproduced mis-acceptance ---------------------------------------


def test_rd2_01_empty_real_reconciliation_no_longer_passes():
    """Before the fix: 57 passed checks, no reconciliation row, ``passed``."""
    verdict = _round(_all_checks(), {**complete_evidence(ALL), "reconciliation": []})
    assert verdict["matrix"]["JD25"] == verdict["matrix"]["JD26"] == verdict["matrix"]["JD27"] == "no_evidence"
    assert {"evidence_missing", "jd_matrix_incomplete"} <= set(verdict["reasons"])
    assert evaluate_run([verdict], trees=["t"], dirty=False).status == "incomplete"


def test_rd2_02_synthetic_only_reconciliation_no_longer_passes():
    """Before the fix: one ``synthetic`` row, zero real rows, ``passed``."""
    evidence = complete_evidence(ALL)
    evidence["reconciliation"] = [
        {**row, "synthetic": True} for row in evidence["reconciliation"] if row["case"] in CHAIN
    ]
    verdict = _round(_all_checks(), evidence)
    gap = _gap(verdict, "JD26")
    assert gap["source"] == "reconciliation" and gap["status"] == "synthetic_only"
    assert "evidence_missing" in verdict["reasons"]
    assert evaluate_run([verdict], trees=["t"], dirty=False).status == "incomplete"


def test_rd2_03_pending_with_unverified_authority_no_longer_passes():
    """Before the fix: ``pending_reconciliation`` + ``unverified`` with every count present passed."""
    evidence = complete_evidence(ALL)
    rows = evidence["reconciliation"]
    chain_rows = [row for row in rows if row["case"] in CHAIN]
    assert chain_rows
    for row in chain_rows:
        row["findings"] = ["pending_reconciliation", "unverified"]
    verdict = _round(_all_checks(), evidence)
    assert "unverified_reconciliation" in verdict["reasons"]
    assert verdict["matrix"]["JD26"] == "failed"
    assert any("finding_not_allowed:unverified" in item for item in verdict["details"]["JD26"])
    # The row-level classifier alone also reports it now, whatever else the row carries.
    assert acceptance.reconciliation_reasons([_row(["pending_reconciliation", "unverified"])]) == (
        "unverified_reconciliation",
    )


# --- RD2-04 – RD2-12: missing, unrelated, reused, displaced and damaged evidence ----------


@pytest.mark.parametrize("subject", ["principal", "sponsor", "initiator", "directory"])
def test_rd2_04_each_chain_subject_needs_its_own_real_reconciliation(subject):
    """Removing one subject's reconciliation row leaves only that subject's codes without evidence."""
    case = f"{SKILL_CHAIN}[{subject}]"
    verdict = _round(_all_checks(), _without("reconciliation", case))
    assert verdict["matrix"]["JD25"] == "no_evidence"
    assert "reconciliation:chain:no_rows" in verdict["details"]["JD25"]  # the check itself passed
    assert any(gap["case"] == case and gap["problems"] == ["no_rows"] for gap in verdict["evidence"]["JD25"])


def test_rd2_05_missing_approval_race_evidence_blocks():
    """The one-time approval race must leave its contenders and committed consumption behind."""
    verdict = _round(_all_checks(), _without("approval-race", RACE))
    assert verdict["matrix"]["JD26"] == "no_evidence"
    assert _gap(verdict, "JD26")["source"] == "approval-race"
    assert "evidence_missing" in verdict["reasons"]


def test_rd2_05b_partial_selection_judges_only_what_ran():
    """The approval-race mode judges its race row and never a code it did not select."""
    cases = [
        RACE,
        "tests/test_execution/test_m3_t5b2_postgres.py::test_s06_approval_rejects_changed_object_or_recipient[sku-different-order]",
        "tests/test_execution/test_m3_t5b2_postgres.py::test_s06_approval_rejects_changed_object_or_recipient[recipient-different-receiver]",
    ]
    checks = [_check(case) for case in cases]
    evidence = complete_evidence(set(cases))
    assert evidence["approval-race"] and evidence["joint"]

    def judge(races: list[dict]) -> dict:
        return evaluate_round(
            exit_code=0,
            reason=None,
            checks=checks,
            reconciliation=evidence["reconciliation"],
            approval_races=races,
            timelines=evidence["timeline"],
            skills=evidence["skill"],
            joint=evidence["joint"],
            required=acceptance.applicable(acceptance.case_outcomes(checks)),
        )

    verdict = judge(evidence["approval-race"])
    assert verdict["reasons"] == () and verdict["matrix"] == {}
    assert "evidence_missing" in judge([])["reasons"]


@pytest.mark.parametrize(
    ("case", "code"),
    [("l1-principal", "JD17"), ("l3-initiator", "JD18"), ("l4-sponsor", "JD19"), ("l6-principal", "JD20")],
)
def test_rd2_06_missing_timeline_blocks_its_scenario(case, code):
    """A latency case without its timeline row is a code without evidence."""
    full = f"tests/test_execution/test_m3_t5b2_postgres.py::test_revocation_latency[{case}]"
    verdict = _round(_all_checks(), _without("timeline", full))
    assert verdict["matrix"][code] == "no_evidence"
    assert _gap(verdict, code)["case"] == full and _gap(verdict, code)["source"] == "timeline"
    # The other loads of the same code keep their own rows: the gap is named per scenario.
    assert sum(gap["case"] == full for gap in verdict["evidence"][code]) == 1


def test_rd2_06b_timeline_must_belong_to_its_load_and_show_the_denial():
    """A timeline row of the wrong load, or one without a measured denial, does not satisfy the case."""
    evidence = complete_evidence(ALL)
    case = "tests/test_execution/test_m3_t5b2_postgres.py::test_revocation_latency[l4-sponsor]"
    row = next(row for row in evidence["timeline"] if row["case"] == case)
    row["load"] = "L1"
    verdict = _round(_all_checks(), evidence)
    assert verdict["matrix"]["JD19"] == "failed"
    assert any("value_mismatch:load" in item for item in verdict["details"]["JD19"])
    evidence = complete_evidence(ALL)
    row = next(row for row in evidence["timeline"] if row["case"] == case)
    row["dispatch_window"]["milliseconds"] = None
    verdict = _round(_all_checks(), evidence)
    assert verdict["matrix"]["JD19"] == "no_evidence"  # an unmeasured denial is a gap, not a contradiction
    assert any("field_missing:dispatch_window.milliseconds" in item for item in verdict["details"]["JD19"])


def test_rd2_06c_timeline_points_must_be_readable_instants():
    """A present but unreadable point is a damaged observation, never a measurement."""
    evidence = complete_evidence(ALL)
    case = "tests/test_execution/test_m3_t5b2_postgres.py::test_revocation_latency[l1-principal]"
    row = next(row for row in evidence["timeline"] if row["case"] == case)
    row["points"]["t3"] = "not-a-timestamp"
    verdict = _round(_all_checks(), evidence)
    assert verdict["matrix"]["JD17"] == "failed"
    assert any("invalid_timestamp:points.t3" in item for item in verdict["details"]["JD17"])


def test_rd2_06d_confirmed_zeros_after_revocation_are_required_per_row():
    """A pending action must show no new, duplicate or unauthorized effect after the revocation."""
    evidence = complete_evidence(ALL)
    chain = next(row for row in evidence["reconciliation"] if row["case"] in CHAIN)
    chain["unauthorized_dispatch_count"] = 1
    chain["findings"] = ["pending_reconciliation", "unauthorized_dispatch"]
    verdict = _round(_all_checks(), evidence)
    assert verdict["matrix"]["JD26"] == "failed"
    assert "unauthorized_dispatch" in verdict["reasons"]  # the row-level classifier names it too
    assert any("value_mismatch:unauthorized_dispatch_count" in item for item in verdict["details"]["JD26"])
    assert any("finding_not_allowed:unauthorized_dispatch" in item for item in verdict["details"]["JD26"])


def test_rd2_07_synthetic_samples_never_replace_real_joint_evidence():
    """Synthetic rows of every source are excluded together."""
    evidence = complete_evidence(ALL)
    for source in evidence.values():
        for row in source:
            if row["case"] in CHAIN:
                row["synthetic"] = True
    verdict = _round(_all_checks(), evidence)
    assert {verdict["matrix"][code] for code in ("JD25", "JD26", "JD27", "JD28")} == {"no_evidence"}
    assert all(gap["status"] == "synthetic_only" for gap in verdict["evidence"]["JD25"])


def test_rd2_08_one_unrelated_row_satisfies_no_code():
    """A single real reconciliation row bound to another scenario leaves every chain code open."""
    evidence = complete_evidence(ALL)
    evidence["reconciliation"] = [row for row in evidence["reconciliation"] if row["case"] not in CHAIN][:1]
    evidence["skill"] = []
    verdict = _round(_all_checks(), evidence)
    assert verdict["matrix"]["JD26"] != "passed"
    assert all(gap["source"] in {"reconciliation", "skill", "timeline"} for gap in verdict["evidence"]["JD26"])
    assert acceptance.real_rows(evidence["reconciliation"])  # the row is real, just unrelated


def test_rd2_09_one_parametrized_scenario_without_evidence_blocks():
    """One subject of the chain without its skill row is named; the other subjects stay complete."""
    case = f"{SKILL_CHAIN}[initiator]"
    verdict = _round(_all_checks(), _without("skill", case))
    assert verdict["matrix"]["JD25"] == "no_evidence"
    gaps = [gap for gap in verdict["evidence"]["JD25"] if gap["source"] == "skill"]
    assert [gap["case"] for gap in gaps] == [case] and gaps[0]["problems"] == ["no_rows"]


def test_rd2_10_a_row_cannot_satisfy_an_unrelated_scenario():
    """Identical content bound to another case is refused: binding is by case, never by content."""
    evidence = complete_evidence(ALL)
    donor = next(row for row in evidence["skill"] if row["case"] == f"{SKILL_CHAIN}[sponsor]")
    evidence["skill"] = [row for row in evidence["skill"] if row["case"] != f"{SKILL_CHAIN}[principal]"]
    evidence["skill"].append({**donor, "case": f"{SKILL_CHAIN}[sponsor]", "sample_alias": "sample-donor"})
    verdict = _round(_all_checks(), evidence)
    assert verdict["matrix"]["JD25"] == "no_evidence"
    skill_gaps = [gap for gap in verdict["evidence"]["JD25"] if gap["source"] == "skill"]
    assert [gap["case"] for gap in skill_gaps] == [f"{SKILL_CHAIN}[principal]"]
    assert skill_gaps[0]["problems"] == ["no_rows"]  # the sponsor's row never stood in for it


def test_rd2_11_rounds_never_fill_each_others_gaps():
    """A complete round cannot lend its evidence to a round that lacks it."""
    complete = _round(_all_checks())
    lacking = _round(_all_checks(), _without("skill", f"{SKILL_CHAIN}[directory]"))
    final = evaluate_run([complete, lacking], trees=["t", "t"], dirty=False, expected_rounds=2)
    assert final.status == "incomplete" and final.matrix["JD26"] == "no_evidence"
    assert "evidence_missing" in final.reasons
    assert evaluate_run([complete, complete], trees=["t", "t"], dirty=False, expected_rounds=2).status == "passed"


def test_rd2_12_damaged_reports_block(tmp_path):
    """Truncated, non-object and keyless rows are named problems, never silently dropped."""
    report = tmp_path / "reconciliation.jsonl"
    report.write_text('{"case": "a", "synthetic": false}\n{"case": "b"\n[1, 2]\n\n', encoding="utf-8")
    rows, problems = integrated.load_rows(report)
    assert rows == [{"case": "a", "synthetic": False}]
    assert problems == ["reconciliation.jsonl:2:invalid_json", "reconciliation.jsonl:3:not_an_object"]
    verdict = _round(_all_checks(), problems=problems)
    assert "report_corrupted" in verdict["reasons"]
    keyless = evaluate_round(exit_code=0, reason=None, checks=[{"phase": "call", "result": "passed"}])
    assert "report_corrupted" in keyless["reasons"] and keyless["cases"] == {}
    unknown = evaluate_round(exit_code=0, reason=None, checks=[_check("a", "error")])
    assert "report_corrupted" in unknown["reasons"]
    assert integrated.load_rows(tmp_path / "missing.jsonl") == ([], [])


# --- RD2-13 – RD2-18: reconciliation judgement ---------------------------------------------


def test_rd2_13_pending_plus_unknown_authorization_blocks_the_complete_pass():
    """``pending_reconciliation`` with unknown authorization is not a clean pending action."""
    rows = [_row(["pending_reconciliation", "unverified"], case=next(iter(CHAIN)))]
    assert acceptance.reconciliation_reasons(rows) == ("unverified_reconciliation",)
    assert (
        evaluate_run(
            [_round(_all_checks(), {**complete_evidence(ALL), "reconciliation": rows})], trees=["t"], dirty=False
        ).status
        == "incomplete"
    )


def test_rd2_14_legitimate_pending_with_complete_evidence_passes():
    """A real pending action with every required count and no violation passes."""
    verdict = _round(_all_checks())
    assert verdict["matrix"]["JD26"] == "passed" and verdict["reasons"] == ()
    rows = complete_evidence(ALL)["reconciliation"]
    assert rows and acceptance.reconciliation_reasons(rows) == ()
    assert all(row["findings"] == ["pending_reconciliation"] for row in rows)


def test_rd2_15_every_violation_stays_visible_next_to_unverified():
    """Several findings on one row are all reported; ``unverified`` hides none of them."""
    rows = [
        _row(["pending_reconciliation", "duplicate_dispatch", "unverified"], duplicate_dispatch_count=1),
        _row(
            ["duplicate_effect", "unauthorized_dispatch", "unverified"],
            duplicate_effect_count=1,
            unauthorized_dispatch_count=1,
        ),
        _row(["duplicate_approval_consumption", "unverified"], duplicate_approval_consumptions=1),
    ]
    reasons = acceptance.reconciliation_reasons(rows)
    assert {
        "duplicate_dispatch",
        "duplicate_effect",
        "unauthorized_dispatch",
        "duplicate_approval_consumption",
        "unverified_reconciliation",
    } <= set(reasons)


def test_rd2_16_confirmed_zero_and_unknown_stay_apart():
    """An observed zero violation is 0; a missing source is unknown; neither becomes the other."""
    rows = [
        _row(["pending_reconciliation"], duplicate_approval_consumptions=0),
        _row(["pending_reconciliation"], duplicate_approval_consumptions=None),
    ]
    totals = acceptance.count_evidence(rows, "duplicate_approval_consumptions")
    assert totals["duplicate_approval_consumptions"] == {"observed_samples": 1, "unknown_samples": 1, "total": 0}
    assert acceptance.reconciliation_reasons(rows) == ()


def test_rd2_17_missing_one_time_consumption_evidence_blocks():
    """No committed consumption count means the action's approval evidence is missing."""
    evidence = complete_evidence(ALL)
    for row in evidence["reconciliation"]:
        if row["case"] in CHAIN:
            row["approval_consumptions"] = None
    verdict = _round(_all_checks(), evidence)
    assert verdict["matrix"]["JD26"] == "no_evidence"
    assert any("field_missing:approval_consumptions" in item for item in verdict["details"]["JD26"])
    assert "reconciliation_evidence_missing" in verdict["reasons"]


def test_rd2_18_actions_without_approval_keep_their_contract():
    """A matched action under a ``not_required`` contract raises no approval reason."""
    row = _row(["matched"], approval_contract="not_required", approval_check_attempts=0, approval_consumptions=0)
    assert acceptance.reconciliation_reasons([row]) == ()
    spec = next(spec for spec in CASE_EVIDENCE[RACE] if spec.source == "approval-race")
    assert (
        judge(
            [{"case": RACE, "contenders": 2, "approval_consumptions": 1, "dispatch_attempts": 1}],
            (RACE,),
            spec,
            passed={RACE},
        ).status
        == "complete"
    )
    assert (
        judge(
            [{"case": RACE, "contenders": 1, "approval_consumptions": 1, "dispatch_attempts": 1}],
            (RACE,),
            spec,
            passed={RACE},
        ).status
        == "invalid"
    )


# --- RD2-19 – RD2-22: aliases, scopes and rounds ------------------------------------------


def test_rd2_19_same_local_aliases_in_different_processes_never_merge():
    """Two processes that both start their counters at ``tenant-1`` / ``action-1`` / ``sample-1`` stay apart."""
    first = complete_evidence(CHAIN, scoped=True)
    second = copy.deepcopy(first)
    for row in second.values():
        for item in row:
            item["scope"]["group"] = "other"
    reconciliation = [*first["reconciliation"], *second["reconciliation"]]
    whole = complete_evidence(ALL, scoped=True)
    aliases = {(row["scope"]["group"], row["action_alias"]) for row in reconciliation}
    assert {alias for _, alias in aliases} == {row["action_alias"] for row in first["reconciliation"]}
    assert {group for group, _ in aliases} == {"test", "other"}  # same local names, two scopes
    verdict = evaluate_round(
        exit_code=0,
        reason=None,
        checks=_all_checks(),
        reconciliation=[*whole["reconciliation"], *second["reconciliation"]],
        timelines=[*whole["timeline"], *second["timeline"]],
        joint=whole["joint"],
        skills=[*whole["skill"], *second["skill"]],
        approval_races=whole["approval-race"],
        required=MATRIX,
    )
    assert "report_inconsistent" not in verdict["reasons"] and verdict["matrix"]["JD26"] == "passed"
    # Inside one process scope a sample alias must be unique across sources.
    collision = [*first["timeline"], {**first["skill"][0], "sample_alias": first["timeline"][0]["sample_alias"]}]
    verdict = evaluate_round(
        exit_code=0,
        reason=None,
        checks=_all_checks(),
        reconciliation=first["reconciliation"],
        timelines=first["timeline"],
        skills=collision,
        joint=first["joint"],
        approval_races=first["approval-race"],
        required=MATRIX,
    )
    assert "report_inconsistent" in verdict["reasons"]


def test_rd2_20_same_local_ids_across_tenants_stay_isolated():
    """A timeline of one scope citing ``action-1`` cannot borrow the reconciliation of another scope."""
    first = complete_evidence(CHAIN, scoped=True)
    other = complete_evidence(CHAIN, scoped=True)
    for row in other.values():
        for item in row:
            item["scope"]["group"] = "tenant-b"
    verdict = evaluate_round(
        exit_code=0,
        reason=None,
        checks=_all_checks(),
        reconciliation=other["reconciliation"],
        timelines=first["timeline"],
        joint=first["joint"],
        skills=first["skill"],
        approval_races=first["approval-race"],
        required=MATRIX,
    )
    assert "report_inconsistent" in verdict["reasons"]
    assert verdict["matrix"]["JD26"] == "no_evidence"  # the borrowed timeline leaves this scope's codes open


def test_rd2_21_rounds_do_not_pollute_each_other():
    """A round judged with a timeline from another round is inconsistent, never completed."""
    round_one = complete_evidence(CHAIN, scoped=True)
    round_two = complete_evidence(CHAIN, scoped=True)
    for row in round_two.values():
        for item in row:
            item["scope"]["round"] = 2
    verdict = evaluate_round(
        exit_code=0,
        reason=None,
        checks=_all_checks(),
        reconciliation=round_one["reconciliation"],
        timelines=round_two["timeline"],
        joint=round_two["joint"],
        skills=round_two["skill"],
        approval_races=round_two["approval-race"],
        required=MATRIX,
    )
    assert "report_inconsistent" in verdict["reasons"]


def test_rd2_22_timeline_reconciliation_budget_and_joint_reports_correlate():
    """The complete round links every timeline to its action and every joint row to its case."""
    evidence = complete_evidence(CHAIN, scoped=True)
    actions = {row["action_alias"] for row in evidence["reconciliation"]}
    assert actions and all(row["action_alias"] in actions for row in evidence["timeline"])
    assert all(row["case"] in CHAIN for row in evidence["skill"] + evidence["joint"])
    chain = next(row for row in evidence["reconciliation"] if row["case"] in CHAIN)
    assert chain["budget"] and chain["takeover_verified"] and chain["original_worker_exited"]
    assert {json.dumps(row["scope"], sort_keys=True) for row in evidence["timeline"] + evidence["reconciliation"]} == {
        '{"group": "test", "round": 1}'
    }


# --- RD2-23 – RD2-24: one verdict everywhere, redacted diagnostics ------------------------


def _publish(folder: Path, summary: dict, code: int) -> int:
    from scripts.m3_t5b2.run import _acceptance

    _acceptance(
        folder,
        summary,
        integrated.read_rows(folder / "timeline.jsonl"),
        integrated.read_rows(folder / "reconciliation.jsonl"),
        integrated.read_rows(folder / "approval-race.jsonl"),
        integrated.read_rows(folder / "skill.jsonl"),
    )
    return integrated.finalize(folder, summary, code)


def test_rd2_23_summary_joint_matrix_and_exit_code_agree(tmp_path, monkeypatch):
    """A clean run states one verdict in every file; a tampered report blocks with code 1."""
    for name in (name for names in acceptance.GROUPS.values() for name in names):
        monkeypatch.setenv(name, "configured")
    monkeypatch.setattr(integrated, "run_group", _fake_group)
    monkeypatch.setattr(integrated, "environment_facts", lambda env: {})
    monkeypatch.setattr(integrated, "leftover_projects", lambda: [])
    monkeypatch.setattr(integrated, "git_tree", lambda: "tree")
    monkeypatch.setattr(acceptance, "SETTLE_SECONDS", 0)
    summary = {"git_tree": "tree", "test_run_id": "run"}
    code = integrated.execute(
        folder=tmp_path, rounds=1, deadline=60, probe_interval=0.01, concurrency=1, summary=summary, dirty=False
    )
    assert code == 0
    assert _publish(tmp_path, summary, code) == 0
    assert json.loads((tmp_path / "joint-acceptance.json").read_text(encoding="utf-8"))["verdict"]["status"] == "passed"
    assert "· passed ·" in (tmp_path / "joint-acceptance.md").read_text(encoding="utf-8")
    assert (
        json.loads((tmp_path / "reconciliation-summary.json").read_text(encoding="utf-8"))["verification_status"]
        == "passed"
    )
    assert json.loads((tmp_path / "round-1" / "verdict.json").read_text(encoding="utf-8"))["reasons"] == []
    # Tamper with one published summary: the audit alone must now say incomplete and fail JD31.
    path = tmp_path / "reconciliation-summary.json"
    report = json.loads(path.read_text(encoding="utf-8"))
    report["reconciliation"]["dispatch_attempts"]["total"] += 1
    path.write_text(json.dumps(report), encoding="utf-8")
    assert integrated.finalize(tmp_path, summary, 0) == 1
    assert summary["verification_status"] == "incomplete" and summary["matrix"]["JD31"] == "failed"
    assert (
        "report_inconsistent" in summary["reasons"] and "reconciliation_summary_mismatch" in summary["report_problems"]
    )
    for name in ("summary.json", "joint-acceptance.json", "reconciliation-summary.json"):
        published = json.loads((tmp_path / name).read_text(encoding="utf-8"))
        assert published["verification_status"] == "incomplete", name
    assert "· incomplete ·" in (tmp_path / "joint-acceptance.md").read_text(encoding="utf-8")
    assert "| JD31 | failed |" in (tmp_path / "joint-acceptance.md").read_text(encoding="utf-8")


def test_rd2_24_first_failure_and_diagnostics_stay_redacted(tmp_path, monkeypatch):
    """Gap details, evidence statuses and report problems carry fixed categories only."""
    verdict = _round(
        _all_checks(), _without("skill", f"{SKILL_CHAIN}[sponsor]"), problems=["joint.jsonl:7:invalid_json"]
    )
    assert "report_corrupted" in verdict["reasons"] and "evidence_missing" in verdict["reasons"]
    text = json.dumps(verdict)
    for private in ("private-", "workspace", "postgres", "token", "eyJ"):
        assert private not in text
    assert set(verdict["evidence"]["JD26"][0]) == {"case", "source", "label", "rows", "status", "problems", "unknown"}
    monkeypatch.setenv(OUTPUT_ENV, str(tmp_path))
    from scripts.m3_t5b2.reconciliation import Evidence, LedgerState, Receipt
    from scripts.m3_t5b2.report import record_reconciliation, record_skill
    from tests.test_execution.test_m3_t5b2_acceptance import ACTION

    alias = record_reconciliation(
        Evidence(ACTION, LedgerState.PENDING, Receipt.ABSENT), original_worker_exited=True, takeover_verified=True
    )
    record_skill(
        action_alias=alias, tenant=ACTION.tenant, skill_executions=1, frozen_version_executed=True, dispatcher_starts=2
    )
    with pytest.raises(ValueError, match="local action alias"):
        record_skill(action_alias=ACTION.action)
    with pytest.raises(ValueError, match="fixed categories"):
        record_skill(action_alias=alias, takeover_fencing="sha256:abcdef")
    with pytest.raises(ValueError, match="unknown skill evidence"):
        record_skill(action_alias=alias, package_sha256="a" * 64)
    text = (tmp_path / "skill.jsonl").read_text(encoding="utf-8")
    assert "private-" not in text and "workspace" not in text
    row = json.loads(text)
    assert (
        row["case"]
        == "tests/test_execution/test_m3_t5b2_evidence_completeness.py::"
        + "test_rd2_24_first_failure_and_diagnostics_stay_redacted"
    )
    assert row["observations"]["later_version_used"] is None  # not observed, not claimed
