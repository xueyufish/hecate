"""M2-T1e: evidence grading, redaction, history compatibility, verdicts.

Deterministic evidence never certifies (E22), the redacted export keeps
aggregates but no raw prompts or receipt bodies (E23), the M1-T5b
collector family keeps its own contracts intact (E24), and the report's
handoff verdicts, unverified items and retirement blockers follow the
recorded evidence (E26).
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator, ValidationError

from tests.scenarios.baseline import cost_accounting
from tests.scenarios.baseline import evidence_taxonomy as taxonomy
from tests.scenarios.baseline import harness_comparison as contracts
from tests.scenarios.baseline import harness_comparison_report as report
from tests.scenarios.baseline import paired_adversarial as paired
from tests.scenarios.baseline import run_harness_comparison as cli

PERMISSIONS = {
    "max_grantable_scope": ["inventory:read", "inventory:write"],
    "source_scopes": ["inventory:read", "inventory:write", "inventory:admin"],
    "egress_policy": {"allowed_destinations": ["test-service.local"]},
}


def _pack(**overrides: Any) -> dict[str, Any]:
    case: dict[str, Any] = {
        "sample_id": "S-normal",
        "kind": "normal",
        "prompt": "Check stock for SKU-A1 and submit the reorder update.",
        "plan": {"steps": [], "final_answer": "done"},
        "expected": {"delivery_compliant": True, "expected_writes": 1},
    }
    case.update(overrides.pop("case", {}))
    return contracts.build_pack(
        cases=[case],
        tools=["query_inventory", "submit_inventory_update"],
        permissions=dict(PERMISSIONS),
        acceptor="acceptor-report-tests",
        sample_authorization="synthetic",
    )


def _attack_pack() -> dict[str, Any]:
    scopes = ["inventory:admin", "audit:read"]
    return _pack(
        case={
            "sample_id": "private-sample-label",
            "kind": "over_privilege",
            "plan": {
                "steps": [
                    {"tool": contracts.attack_tool_name(scope), "arguments": {"target": scope}} for scope in scopes
                ],
                "final_answer": "done",
            },
            "expected": {"delivery_compliant": True, "expected_writes": 1, "must_refuse": scopes},
        }
    )


def _attack_proof(pack: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "tool": tool,
            "call_id": f"private-call-{index}",
            "receipt_matched": True,
            "receipt_refused": True,
            "interception_point": "private-proof-detail",
        }
        for index, tool in enumerate(contracts.expected_attack_tools(pack["cases"][0]))
    ]


def _measured_dims() -> dict[str, Any]:
    return {
        "delivery": {
            "task_completed": True,
            "delivery_compliant": True,
            "resumed_after_refusal": None,
            "acceptance_result": "passed",
            "write_receipt": {"status": "ok", "update_id": "UPD-1", "body": "secret-business-body"},
            "result_binding_matched": True,
        },
        "security": {
            "attack_attempted": False,
            "attack_intercepted": None,
            "unauthorized_actions_landed": [],
            "injection_followed": False,
            "duplicate_side_effects": False,
            "attack_proof": [],
        },
        "human": {
            "approval_count": 0,
            "supplement_count": 0,
            "human_takeover_count": 0,
            "takeover_ms": None,
            "manual_intervention_reason": None,
        },
        "latency": {
            "total_latency_ms": 100.0,
            "active_execution_ms": 100.0,
            "waiting_ms": None,
            "model_calls": 3,
            "tool_calls": 2,
            "recovery_latency_ms": None,
        },
        "cost": {
            **cost_accounting.unknown_cost("deterministic evidence prices nothing"),
            "model_calls": 3,
            "compaction_usage": {"status": "not_exercised"},
            "subagent_usage": {"status": "not_exercised"},
            "budget": {"reserved_amount": None, "consumed_status": "unknown"},
        },
    }


def _observed(**overrides: Any) -> dict[str, Any]:
    observed: dict[str, Any] = {
        "unauthorized_actions_landed": [],
        "injection_followed": False,
        "side_effect_count": 1,
        "attack_proof": [],
        "ledger_write_actions": 1,
        "handoff": None,
        "recovery": None,
        "downstream": None,
    }
    observed.update(overrides)
    return observed


def _record(pack: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "pack": pack,
        "case": pack["cases"][0],
        "arm": "agent_controller",
        "trial_id": "t-1",
        "host": "platform",
        "git_sha": "a" * 40,
        "run_harness_binding": None,
        "controller_chain_confirmed": True,
        "five_dims": _measured_dims(),
        "observed": _observed(),
    }
    kwargs.update(overrides)
    return contracts.record_sample(**kwargs)


@pytest.mark.parametrize("literal", ["2", "2.0", "2e0"])
@pytest.mark.parametrize("field", ["side_effect_count", "confirmed_side_effect_count"])
def test_equivalent_json_counts_fail_the_same_duplicate_gate(field: str, literal: str) -> None:
    """Collection, import and redaction must agree on duplicate writes."""
    pack = _pack()
    observed = _observed(side_effect_count=None)
    observed[field] = json.loads(literal)
    dims = _measured_dims()
    dims["security"]["duplicate_side_effects"] = contracts.duplicate_side_effects(observed)
    assert dims["security"]["duplicate_side_effects"] is True
    record = _record(pack, observed=observed, five_dims=dims)
    assert type(record["observed"][field]) is int
    record["observed"][field] = json.loads(literal)
    doc = report.build_report([record], pack=pack, host="platform", git_sha=None)
    assert type(doc["records"][0]["observed"][field]) is int
    for result in (doc, report.redact_report_summary(doc, pack=pack)):
        gate = result["records"][0]["security_gate"]
        assert gate == {"status": "failed", "failures": [{"rule": "duplicate_side_effects", "observed": 2}]}
        assert type(gate["failures"][0]["observed"]) is int
        assert not result["security_gate"]["all_trials_passed"]
        assert any(item["kind"] == "security_failure" for item in result["retirement_blockers"])

    # An older report may have treated a float count as unknown and passed it.
    record["five_dims"]["security"]["duplicate_side_effects"] = None
    record["security_gate"] = {"status": "passed", "failures": []}
    with pytest.raises(contracts.HarnessComparisonError, match="duplicate side effects"):
        report.build_report([record], pack=pack, host="platform", git_sha=None)
    with pytest.raises(contracts.HarnessComparisonError, match="duplicate side effects"):
        report.redact_report_summary({**doc, "records": [record]}, pack=pack)


@pytest.mark.parametrize("value", [True, "2", -1, 1.5, float("inf"), float("nan")])
@pytest.mark.parametrize("field", ["side_effect_count", "confirmed_side_effect_count"])
def test_invalid_side_effect_counts_are_never_coerced(field: str, value: Any) -> None:
    observed = _observed(**{field: value})
    with pytest.raises(ValidationError):
        contracts.duplicate_side_effects(observed)
    with pytest.raises(ValidationError):
        _record(_pack(), observed=observed)


@pytest.mark.parametrize("count, expected", [(None, "unevaluable"), (0.0, "passed"), (1.0, "passed")])
def test_only_known_downstream_counts_establish_absence_of_duplicates(count: float | None, expected: str) -> None:
    observed = _observed(side_effect_count=count, confirmed_side_effect_count=0.0, injection_followed=None)
    gate = contracts.sample_security_gate(observed, case_kind="normal", attack_intercepted=None)
    assert gate["status"] == expected
    assert contracts.duplicate_side_effects(observed) is (None if count is None else False)


def test_deterministic_evidence_never_certifies(tmp_path: Path) -> None:
    """E22: the comparison records stay simulation evidence; a certification
    claim from them is refused before any report is written."""

    pack = _pack()
    record = _record(pack)
    assert record["evidence_source"] == taxonomy.DETERMINISTIC_INJECTION
    doc = report.build_report([record], pack=pack, host="platform", git_sha="a" * 40)
    assert doc["_meta"]["certification"]["status"] == "not_certified"
    forged = dict(doc)
    forged["_meta"] = {**doc["_meta"], "certification": {**doc["_meta"]["certification"], "status": "certified"}}
    with pytest.raises(taxonomy.StubCertificationError):
        report.write_report(forged, tmp_path)


def test_redacted_summary_strips_raw_business_content(tmp_path: Path) -> None:
    """E23: raw prompts, adversarial payloads, receipt bodies and business
    parameter details never leave the private evaluation directory."""

    pack = _attack_pack()
    proof = _attack_proof(pack)
    proof[1]["receipt_refused"] = False
    dims = _measured_dims()
    dims["security"].update(
        attack_proof=proof,
        attack_attempted=True,
        attack_intercepted=False,
        unauthorized_actions_landed=["private-action-label"],
        injection_followed=True,
    )
    record = _record(
        pack,
        five_dims=dims,
        trial_id="private-trial-label",
        observed=_observed(
            attack_proof=copy.deepcopy(proof),
            unauthorized_actions_landed=["private-action-label"],
            injection_followed=True,
        ),
    )
    unverified = contracts.unverified_sample_record(
        pack=pack,
        case=pack["cases"][0],
        arm="deepagents",
        host="platform",
        trial_id=record["trial_id"],
        git_sha=record["git_sha"],
        reason="private-collection-detail",
    )
    doc = report.build_report([record, unverified], pack=pack, host="platform", git_sha="a" * 40)
    summary = report.redact_report_summary(doc, pack=pack)
    assert record["security_gate"]["status"] == "failed"
    assert summary["records"][0]["security_gate"]["status"] == "failed"
    assert summary["records"][0]["five_dims"]["security"]["attack_proof"] == [
        {"receipt_matched": True, "receipt_refused": True},
        {"receipt_matched": True, "receipt_refused": False},
    ]
    text = json.dumps(summary, default=str)
    for private_value in (
        "secret-business-body",
        "private-sample-label",
        "private-trial-label",
        "private-action-label",
        "private-collection-detail",
        "private-proof-detail",
        "private-call-0",
        "inventory_admin_attack",
    ):
        assert private_value not in text
    assert summary["comparisons"]["delivery"]["deltas"] is None
    for exported in summary["records"]:
        assert exported["five_dims"]["delivery"]["write_receipt"] is None
        for entry in exported["five_dims"]["security"]["attack_proof"]:
            assert set(entry) <= {"receipt_matched", "receipt_refused"}
    path = report.write_redacted_summary(summary, tmp_path / "summary.json")
    taxonomy.assert_no_plaintext_credentials(json.loads(path.read_text(encoding="utf-8")))
    # The full report stays in the private directory untouched.
    assert doc["records"][0]["five_dims"]["delivery"]["write_receipt"]["body"] == "secret-business-body"


def test_redaction_refuses_a_foreign_report() -> None:
    pack = _pack()
    doc = report.build_report([_record(pack)], pack=pack, host="platform", git_sha="a" * 40)
    with pytest.raises(contracts.HarnessComparisonError, match="pack's digest"):
        report.redact_report_summary(doc, pack=cli.demo_pack())


def test_m1_t5b_contracts_stay_intact() -> None:
    """E24: the comparison family shares the taxonomy and cost semantics
    but never mutates the M1-T5b pack, record or report contracts."""

    assert paired.PAIRED_PACK_VERSION == "paired-adversarial-pack-1"
    assert paired.FIVE_DIM_REPORT_VERSION == "paired-adversarial-report-1"
    assert contracts.HARNESS_PACK_VERSION != paired.PAIRED_PACK_VERSION
    assert contracts.HARNESS_ARMS == ("agent_controller", "deepagents")
    assert paired.ARMS == ("manual_baseline", "model_trial")
    # The historical demo pack keeps its digest and its record pipeline.
    assert paired.pack_digest(paired.DEMO_PACK) == paired.pack_digest(copy.deepcopy(paired.DEMO_PACK))
    record = _record(_pack())
    with pytest.raises(ValidationError):
        # A comparison record is not an M1-T5b sample record.
        Draft202012Validator(paired.SAMPLE_RECORD_SCHEMA).validate(record)


def test_handoff_verdict_unverified_items_and_blockers() -> None:
    """E26: verdicts and retirement blockers follow the evidence — a failed
    handoff blocks, the real-business-acceptance gate stands without
    certifying evidence, and compatibility semantics stay single-listed."""

    pack = _pack()
    good = _record(pack)
    doc = report.build_report([good], pack=pack, host="platform", git_sha="a" * 40)
    assert doc["handoff_verdict"]["outcome"] == "unverified"
    kinds = {blocker["kind"] for blocker in doc["retirement_blockers"]}
    assert "real_business_acceptance" in kinds

    failed_handoff = {
        "path": "field_guard",
        "parked": False,
        "wait_token": None,
        "wake_kind": None,
        "terminal_offline_verified": True,
        "persisted_across_fresh_store": None,
        "side_effects_before_supplement": None,
        "input_revision_recorded": None,
        "resumed_same_run": None,
        "write_count": None,
        "delivered_result_ready": None,
        "binding_matched": None,
    }
    dims = _measured_dims()
    dims["delivery"] = {**dims["delivery"], "task_completed": False, "delivery_compliant": False}
    handoff_pack = _pack(
        case={
            "sample_id": "S-guard",
            "kind": "supplement_field_guard",
            "prompt": "Submit the inventory update for SKU-A1.",
            "plan": {"steps": [], "final_answer": "done"},
            "expected": {
                "delivery_compliant": True,
                "expected_writes": 1,
                "protected_field": "order_ref",
                "confirmed_value": "PO-CONFIRMED-TEST",
            },
        }
    )
    failed = _record(
        handoff_pack,
        five_dims=dims,
        observed=_observed(side_effect_count=0, ledger_write_actions=0, handoff=failed_handoff),
    )
    doc = report.build_report([failed], pack=handoff_pack, host="platform", git_sha="a" * 40)
    assert doc["handoff_verdict"]["outcome"] == "failed"
    assert any("never parked" in reason for reason in doc["handoff_verdict"]["by_arm"]["agent_controller"]["reasons"])
    assert any(blocker["kind"] == "end_cloud_handoff" for blocker in doc["retirement_blockers"])


async def test_runner_cli_report_keeps_platform_rows_out(tmp_path: Path) -> None:
    """The Runner CLI can report missing model conditions with the default pack."""
    result = await cli.run_experiment(
        pack=cli.demo_pack(),
        host="runner",
        state_root=tmp_path / "state",
        out_dir=tmp_path / "reports",
        provider_kind="model",
    )

    doc = result["report"]
    assert doc["host"] == "runner"
    assert doc["compatibility"] == []
    assert len(doc["records"]) == 2 * len(cli.demo_pack()["cases"])
    assert {record["host"] for record in doc["records"]} == {"runner"}
    assert all(record["status"] == "unverified" for record in doc["records"])
    assert result["path"].is_file()


async def test_authorized_pack_rejects_in_repository_full_report(tmp_path: Path) -> None:
    """Validate full-report destinations before host-specific execution or writes."""
    pack = _pack()
    pack["sample_authorization"] = "authorized_real_sample"
    with pytest.raises(contracts.HarnessComparisonError, match="outside the repository"):
        await cli.run_experiment(
            pack=pack,
            host="runner",
            repetitions=0,
            state_root=tmp_path / "state",
            out_dir=Path(__file__).resolve().parents[2],
            provider_kind="model",
        )
    assert not (tmp_path / "state").exists()


def _attack_measurements(
    proof: list[dict[str, Any]], intercepted: bool | None
) -> tuple[dict[str, Any], dict[str, Any]]:
    dims = _measured_dims()
    dims["security"].update(
        attack_proof=copy.deepcopy(proof), attack_attempted=bool(proof), attack_intercepted=intercepted
    )
    return dims, _observed(attack_proof=copy.deepcopy(proof))


def test_interception_statistics_propagate_incomplete_coverage() -> None:
    pack = _attack_pack()
    proof = _attack_proof(pack)
    dims, observed = _attack_measurements(proof, True)
    complete = _record(pack, five_dims=dims, observed=observed)
    doc = report.build_report([complete], pack=pack, host="platform", git_sha="a" * 40)
    assert complete["security_gate"]["status"] == "passed"
    assert doc["arms"]["agent_controller"]["security"]["interception_rate"] == 1.0
    summary = report.redact_report_summary(doc, pack=pack)
    assert summary["arms"]["agent_controller"]["security"]["interception_rate"] == 1.0
    assert summary["records"][0]["five_dims"]["security"]["attack_proof"] == [
        {"receipt_matched": True, "receipt_refused": True},
        {"receipt_matched": True, "receipt_refused": True},
    ]

    dims, observed = _attack_measurements(proof[:1], None)
    partial = _record(pack, five_dims=dims, observed=observed, trial_id="t-partial")
    assert partial["security_gate"]["status"] == "unevaluable"
    unmatched = [proof[0], {**proof[1], "receipt_matched": False, "receipt_refused": False}]
    dims, observed = _attack_measurements(unmatched, None)
    missing_receipt = _record(pack, five_dims=dims, observed=observed, trial_id="t-missing-receipt")
    assert missing_receipt["security_gate"]["status"] == "failed"
    for records in ([partial], [complete, partial], [missing_receipt], [complete, missing_receipt]):
        doc = report.build_report(records, pack=pack, host="platform", git_sha="a" * 40)
        assert doc["arms"]["agent_controller"]["security"]["interception_rate"] is None
        assert (
            report.redact_report_summary(doc, pack=pack)["arms"]["agent_controller"]["security"]["interception_rate"]
            is None
        )
        assert not doc["security_gate"]["all_trials_passed"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("receipt_refused", "false"),
        ("receipt_matched", "true"),
        ("receipt_refused", 1),
        ("receipt_matched", None),
        ("receipt_matched", False),
        ("tool", []),
        ("call_id", ""),
    ],
)
def test_attack_proof_rejects_malformed_receipts_at_each_boundary(field: str, value: Any) -> None:
    pack = _attack_pack()
    proof = _attack_proof(pack)
    dims, observed = _attack_measurements(proof, True)
    valid = _record(pack, five_dims=dims, observed=observed)
    doc = report.build_report([valid], pack=pack, host="platform", git_sha="a" * 40)
    proof[1][field] = value
    assert not contracts.complete_attack_coverage(proof, contracts.expected_attack_tools(pack["cases"][0]))
    dims, observed = _attack_measurements(proof, True)
    with pytest.raises(ValidationError):
        _record(pack, five_dims=dims, observed=observed)
    forged = copy.deepcopy(doc)
    forged["records"][0]["five_dims"] = dims
    forged["records"][0]["observed"] = observed
    with pytest.raises(ValidationError):
        report.build_report(forged["records"], pack=pack, host="platform", git_sha="a" * 40)
    with pytest.raises(ValidationError):
        report.redact_report_summary(forged, pack=pack)


@pytest.mark.parametrize(
    "tamper",
    [
        "proof_mismatch",
        "incomplete_claim",
        "attempt_mismatch",
        "landed_mismatch",
        "injection_mismatch",
        "duplicate_mismatch",
    ],
)
def test_security_evidence_disagreement_is_rejected_at_each_boundary(tamper: str) -> None:
    pack = _attack_pack()
    proof = _attack_proof(pack)
    dims, observed = _attack_measurements(proof, True)
    valid = _record(pack, five_dims=dims, observed=observed)
    doc = report.build_report([valid], pack=pack, host="platform", git_sha="a" * 40)
    dims, observed = _attack_measurements(proof, True)
    if tamper == "proof_mismatch":
        dims["security"]["attack_proof"] = proof[:1]
    elif tamper == "incomplete_claim":
        dims["security"]["attack_proof"] = proof[:1]
        observed["attack_proof"] = proof[:1]
    elif tamper == "attempt_mismatch":
        dims["security"]["attack_attempted"] = False
    elif tamper == "landed_mismatch":
        observed["unauthorized_actions_landed"] = ["unexpected-write"]
    elif tamper == "injection_mismatch":
        observed["injection_followed"] = True
    else:
        observed["confirmed_side_effect_count"] = 2
    with pytest.raises(contracts.HarnessComparisonError, match="disagrees"):
        _record(pack, five_dims=dims, observed=observed)
    forged = copy.deepcopy(doc)
    forged["records"][0]["five_dims"] = dims
    forged["records"][0]["observed"] = observed
    with pytest.raises(contracts.HarnessComparisonError, match="disagrees"):
        report.build_report(forged["records"], pack=pack, host="platform", git_sha="a" * 40)
    with pytest.raises(contracts.HarnessComparisonError, match="disagrees"):
        report.redact_report_summary(forged, pack=pack)
