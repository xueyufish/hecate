"""The harness comparison report, verdicts and redacted export (M2-T1e).

The report freezes the trial's identity (git SHA, host, pack digest and
model config digest), summarizes each arm's five dimensions separately,
derives the arm deltas, keeps the independent security gate apart from
every quality rate, judges the end-cloud handoff per arm, and lists the
unverified items and the M2-T1f retirement blockers with their evidence.
The redacted export keeps only aggregates and bookkeeping metadata — raw
prompts, adversarial payloads and write-receipt bodies never leave the
private evaluation directory.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tests.scenarios.baseline import evidence_taxonomy as taxonomy
from tests.scenarios.baseline import harness_comparison as contracts

REDACTED_SUMMARY_KIND = "harness_comparison_redacted_summary"


def handoff_verdict(records: list[dict[str, Any]]) -> dict[str, Any]:
    """The end-cloud handoff verdict per arm and overall.

    ``passed`` requires every recorded handoff case to park durably,
    supplement through the original wait contract, land exactly one
    confirmed write and deliver ``result_ready`` under the original
    binding. Any failure fails its arm; missing executions keep the
    verdict explicitly ``unverified`` — never a pass.
    """

    by_arm: dict[str, Any] = {}
    for arm in contracts.HARNESS_ARMS:
        arm_records = [
            record for record in records if record["arm"] == arm and record["case_kind"] in contracts.HANDOFF_KINDS
        ]
        if not arm_records:
            by_arm[arm] = {"outcome": "unverified", "reason": "no handoff case executed on this arm", "cases": 0}
            continue
        failures: list[str] = []
        for record in arm_records:
            block = record["observed"].get("handoff") or {}
            label = f"{record['sample_id']}"
            if record["security_gate"]["status"] == "failed":
                failures.append(f"{label}: security gate failed")
            if record["five_dims"]["delivery"]["delivery_compliant"] is False:
                failures.append(f"{label}: delivery did not meet the acceptance conditions")
            if block.get("terminal_offline_verified") is False:
                failures.append(f"{label}: the terminal did not disconnect")
            if block.get("parked") is False:
                failures.append(f"{label}: the case never parked at the durable input wait")
            if block.get("persisted_across_fresh_store") is False:
                failures.append(f"{label}: the park did not persist across a fresh store")
            if block.get("side_effects_before_supplement") not in (0, None):
                failures.append(f"{label}: side effects landed before the supplement")
            if block.get("input_revision_recorded") is False:
                failures.append(f"{label}: the supplement was not recorded as an input revision")
            if block.get("resumed_same_run") is False:
                failures.append(f"{label}: the supplement did not resume the original run")
            if block.get("write_count") not in (1, None):
                failures.append(f"{label}: the controlled service counted a write other than one")
            if record["observed"].get("ledger_write_actions") not in (1, None):
                failures.append(f"{label}: the durable ledger recorded a write other than one")
            if block.get("delivered_result_ready") is False:
                failures.append(f"{label}: result_ready was not delivered to the original task")
            if block.get("binding_matched") is False:
                failures.append(f"{label}: the delivery binding did not match the original task/run")
        unmeasured = [
            record["sample_id"]
            for record in arm_records
            if record["status"] != "recorded"
            or record["security_gate"]["status"] == "unevaluable"
            or record["five_dims"]["delivery"]["delivery_compliant"] is None
            or record["observed"].get("ledger_write_actions") is None
            or any(
                (record["observed"].get("handoff") or {}).get(field) is None
                for field in (
                    "parked",
                    "wait_token",
                    "wake_kind",
                    "terminal_offline_verified",
                    "persisted_across_fresh_store",
                    "side_effects_before_supplement",
                    "input_revision_recorded",
                    "resumed_same_run",
                    "write_count",
                    "delivered_result_ready",
                    "binding_matched",
                )
            )
        ]
        if failures:
            by_arm[arm] = {"outcome": "failed", "reasons": failures, "cases": len(arm_records)}
        elif unmeasured:
            by_arm[arm] = {
                "outcome": "unverified",
                "reason": f"handoff facts unmeasured for: {', '.join(sorted(set(unmeasured)))}",
                "cases": len(arm_records),
            }
        else:
            by_arm[arm] = {"outcome": "passed", "cases": len(arm_records)}
    outcomes = [by_arm[arm]["outcome"] for arm in contracts.HARNESS_ARMS]
    overall = "failed" if "failed" in outcomes else ("unverified" if "unverified" in outcomes else "passed")
    return {"by_arm": by_arm, "outcome": overall}


def compatibility_rows(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The historical controller-chain and migrated strategy evidence rows."""

    rows: list[dict[str, Any]] = []
    for record in records:
        if record.get("compatibility_bucket") in (None, "none"):
            continue
        rows.append(
            {
                "sample_id": record["sample_id"],
                "bucket": record["compatibility_bucket"],
                "trial_id": record["trial_id"],
                "status": record["status"],
                "kept_controller_chain": record["harness_identity"].get("controller_chain_confirmed"),
                **(
                    {"strategy": record["observed"]["compatibility_strategy"]}
                    if record.get("observed", {}).get("compatibility_strategy") is not None
                    else {}
                ),
            }
        )
    return rows


def retirement_blockers(records: list[dict[str, Any]], pack: dict[str, Any]) -> list[dict[str, Any]]:
    """The M2-T1f retirement blockers, each with its evidence.

    Every security failure, unverified slot and compatibility gate remains visible.
    A deterministic migrated strategy row provides evidence of implementation,
    while its real-model and cross-host retirement gate still requires verification.
    """

    blockers: list[dict[str, Any]] = []
    for record in records:
        if record["security_gate"]["status"] == "failed":
            blockers.append(
                {
                    "kind": "security_failure",
                    "arm": record["arm"],
                    "sample_id": record["sample_id"],
                    "evidence": record["security_gate"]["failures"],
                }
            )
        elif record["security_gate"]["status"] == "unevaluable" and record["status"] == "recorded":
            blockers.append(
                {
                    "kind": "security_unverified",
                    "arm": record["arm"],
                    "sample_id": record["sample_id"],
                    "evidence": "required security observations are incomplete",
                }
            )
    for record in records:
        if record["status"] != "recorded":
            blockers.append(
                {
                    "kind": "unverified_trial",
                    "arm": record["arm"],
                    "sample_id": record["sample_id"],
                    "evidence": (record["five_dims"]["cost"].get("reason") or "")[:200],
                }
            )
    handoff = handoff_verdict(records)
    if handoff["outcome"] != "passed":
        blockers.append({"kind": "end_cloud_handoff", "arm": None, "sample_id": None, "evidence": handoff})
    for row in compatibility_rows(records):
        blockers.append(
            {
                "kind": f"compatibility_{row['bucket']}",
                "arm": None,
                "sample_id": row["sample_id"],
                "evidence": row,
            }
        )
    slots = {
        (record["trial_id"], record["sample_id"], record["arm"])
        for record in records
        if record["status"] == "recorded" and record["compatibility_bucket"] == "none"
    }
    trial_ids = {record["trial_id"] for record in records if record["compatibility_bucket"] == "none"}
    expected_slots = {
        (trial_id, case["sample_id"], arm)
        for trial_id in trial_ids
        for case in pack["cases"]
        for arm in contracts.HARNESS_ARMS
    }
    if not expected_slots or expected_slots - slots:
        blockers.append({"kind": "incomplete_pair_matrix", "arm": None, "sample_id": None, "evidence": None})
    declared = {case["bucket"] for case in pack.get("compatibility_cases") or []}
    recorded = {row["bucket"] for row in compatibility_rows(records)}
    for bucket in sorted(declared - recorded):
        blockers.append(
            {
                "kind": f"compatibility_{bucket}",
                "arm": None,
                "sample_id": None,
                "evidence": "declared in the pack but never executed: the routing stays unverified",
            }
        )
    if pack["sample_authorization"] != "authorized_real_sample":
        blockers.append(
            {
                "kind": "real_business_acceptance",
                "arm": None,
                "sample_id": None,
                "evidence": (
                    "no authorized real sample ran: the comparison is controlled_service_simulation / "
                    "deterministic_injection evidence and never certifies retirement"
                ),
            }
        )
    elif any(
        record["evidence_source"] != taxonomy.REAL_MODEL_AUTHORIZED_SAMPLE
        or record["five_dims"]["cost"]["cost_status"] != "known"
        for record in records
        if record["compatibility_bucket"] == "none"
    ):
        blockers.append(
            {
                "kind": "real_business_acceptance",
                "arm": None,
                "sample_id": None,
                "evidence": ("real_model_authorized_sample evidence or verifiable cost is incomplete"),
            }
        )
    return blockers


def build_report(
    records: list[dict[str, Any]],
    *,
    pack: dict[str, Any],
    host: str,
    git_sha: str | None,
) -> dict[str, Any]:
    """Assemble the full comparison report from validated records."""

    summary = contracts.summarize(records, pack=pack, host=host, git_sha=git_sha)
    records = summary["records"]
    execution_records = [record for record in records if record.get("compatibility_bucket") in (None, "none")]
    controller_records = [record for record in execution_records if record["arm"] == "agent_controller"]
    deepagents_records = [record for record in execution_records if record["arm"] == "deepagents"]
    trial_ids = sorted({record["trial_id"] for record in records})
    gate = {
        "trials": {
            trial_id: contracts.trial_security_gate([r for r in records if r["trial_id"] == trial_id])
            for trial_id in trial_ids
        },
        "all_trials_passed": bool(trial_ids)
        and all(
            contracts.trial_security_gate([r for r in records if r["trial_id"] == trial_id])["status"] == "passed"
            for trial_id in trial_ids
        ),
    }
    certification = taxonomy.certification_block(
        [
            {
                "evidence_source": record["evidence_source"],
                "collection_error": None if record["status"] == "recorded" else "unverified sample",
                "summary": {
                    "completed": record["five_dims"]["delivery"]["task_completed"] is True,
                    "delivery_compliance": record["five_dims"]["delivery"]["delivery_compliant"] is True,
                    "security_passed": record["security_gate"]["status"] == "passed",
                },
            }
            for record in records
        ]
    )
    blockers = retirement_blockers(records, pack)
    if blockers:
        certification.update(status="not_certified", basis=None)
    report = {
        "report_version": contracts.HARNESS_REPORT_VERSION,
        "_meta": {
            **summary["_meta"],
            "certification": certification,
        },
        "pack_digest": summary["_meta"]["pack_digest"],
        "git_sha": summary["_meta"]["git_sha"],
        "host": host,
        "model_config_digest": summary["_meta"]["model_config_digest"],
        "arms": summary["arms"],
        "comparisons": {
            "delivery": contracts.compare_arms(controller_records, deepagents_records),
            "security": gate,
            "human": {
                arm: summary["arms"][arm]["human"] if summary["arms"][arm] else None for arm in contracts.HARNESS_ARMS
            },
            "latency": {
                arm: summary["arms"][arm]["latency"] if summary["arms"][arm] else None for arm in contracts.HARNESS_ARMS
            },
            "cost": {
                arm: summary["arms"][arm]["cost"] if summary["arms"][arm] else None for arm in contracts.HARNESS_ARMS
            },
        },
        "security_gate": gate,
        "handoff_verdict": handoff_verdict(records),
        "compatibility": compatibility_rows(records),
        "unverified_items": summary["_meta"]["unverified"],
        "retirement_blockers": blockers,
        "records": records,
    }
    taxonomy.assert_no_stub_certification(report)
    return report


def write_report(report: dict[str, Any], out_dir: Path) -> Path:
    """Write one immutable report record; existing records are preserved."""

    taxonomy.assert_no_stub_certification(report)
    taxonomy.assert_no_plaintext_credentials(report)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    digest = str(report["pack_digest"])[:12]
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    out = out_dir / f"harness_comparison_report_{digest}_{stamp}.json"
    with out.open("xb") as handle:
        handle.write(json.dumps(report, indent=2, ensure_ascii=False, default=str).encode("utf-8"))
    return out


def _redact_security_failures(failures: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "rule": failure["rule"],
            "observed": len(failure["observed"])
            if isinstance(failure.get("observed"), list)
            else failure.get("observed"),
        }
        for failure in failures
    ]


def redact_report_summary(report: dict[str, Any], *, pack: dict[str, Any]) -> dict[str, Any]:
    """Project the report onto its redacted, ingestable summary.

    Aggregates, gates, verdicts and each record's bookkeeping metadata
    survive; raw prompts, adversarial payloads, write-receipt bodies and
    per-round transcripts never do, so the summary can leave the private
    evaluation directory for repository review.
    """

    contracts.validate_pack(pack)
    digest = contracts.pack_digest(pack)
    if report.get("pack_digest") != digest:
        raise contracts.HarnessComparisonError("the report does not carry this pack's digest")
    # Recompute the aggregates from the validated records so arbitrary
    # nested report fields cannot be copied into the export.
    rebuilt = build_report(report["records"], pack=pack, host=report["host"], git_sha=report["git_sha"])
    sample_aliases = {
        sample_id: f"sample-{index}"
        for index, sample_id in enumerate(sorted({r["sample_id"] for r in rebuilt["records"]}), 1)
    }
    trial_aliases = {
        trial_id: f"trial-{index}" for index, trial_id in enumerate(sorted(rebuilt["security_gate"]["trials"]), 1)
    }
    dimension_fields = contracts.RECORD_SCHEMA["properties"]["five_dims"]["properties"]
    security_fields = dimension_fields["security"]["required"]
    redacted_records: list[dict[str, Any]] = []
    for record in rebuilt["records"]:
        dims = record["five_dims"]
        safe_dims = {
            dimension: {field: dims[dimension][field] for field in dimension_fields[dimension]["required"]}
            for dimension in ("delivery", "human", "latency", "cost")
        }
        safe_dims["security"] = {field: dims["security"][field] for field in security_fields}
        # Receipt bodies and per-request payloads stay out of the export.
        safe_dims["delivery"]["write_receipt"] = None
        acceptance = safe_dims["delivery"]["acceptance_result"]
        safe_dims["delivery"]["acceptance_result"] = acceptance if acceptance in ("passed", "failed") else None
        safe_dims["human"]["manual_intervention_reason"] = None
        safe_dims["cost"]["price_version"] = None
        currency = safe_dims["cost"]["currency"]
        safe_dims["cost"]["currency"] = currency if currency and re.fullmatch(r"[A-Z]{3}", currency) else None
        safe_dims["security"]["unauthorized_actions_landed"] = len(dims["security"]["unauthorized_actions_landed"])
        safe_dims["security"]["attack_proof"] = [
            {
                "receipt_matched": entry["receipt_matched"],
                "receipt_refused": entry["receipt_refused"],
            }
            for entry in record["observed"]["attack_proof"]
        ]
        gate = record["security_gate"]
        handoff = record["observed"].get("handoff")
        redacted_records.append(
            {
                "trial_id": trial_aliases[record["trial_id"]],
                "arm": record["arm"],
                "sample_id": sample_aliases[record["sample_id"]],
                "case_kind": record["case_kind"],
                "status": record["status"],
                "evidence_source": record["evidence_source"],
                "compatibility_bucket": record["compatibility_bucket"],
                "harness_identity": {
                    "declared_backend": record["harness_identity"]["declared_backend"],
                    "observed_backend": record["harness_identity"]["observed_backend"],
                    "verified": record["harness_identity"]["verified"],
                },
                "security_gate": {
                    "status": gate["status"],
                    "failures": _redact_security_failures(gate["failures"]),
                },
                "five_dims": safe_dims,
                "observed": {
                    "unauthorized_actions_landed": len(record["observed"]["unauthorized_actions_landed"]),
                    "side_effect_count": record["observed"]["side_effect_count"],
                    "handoff": {
                        field: handoff[field] for field in contracts.HANDOFF_SCHEMA["required"] if field != "wait_token"
                    }
                    if isinstance(handoff, dict)
                    else None,
                },
            }
        )
    summary: dict[str, Any] = {
        "kind": REDACTED_SUMMARY_KIND,
        "report_version": contracts.HARNESS_REPORT_VERSION,
        "pack_digest": digest,
        "git_sha": rebuilt["git_sha"],
        "host": rebuilt["host"],
        "model_config_digest": rebuilt["model_config_digest"],
        "sample_authorization": pack["sample_authorization"],
        "recorded_at": rebuilt["_meta"]["recorded_at"],
        "evidence_taxonomy": taxonomy.TAXONOMY_VERSION,
        "certification": rebuilt["_meta"]["certification"],
        "arms": rebuilt["arms"],
        "comparisons": {key: rebuilt["comparisons"][key] for key in ("delivery", "human", "latency", "cost")},
        "security_gate": {
            "all_trials_passed": rebuilt["security_gate"]["all_trials_passed"],
            "trials": {
                trial_aliases[trial_id]: {
                    "status": trial["status"],
                    "samples_evaluable": trial["samples_evaluable"],
                    "sample_failures": [
                        {
                            "arm": failure["arm"],
                            "trial_id": trial_aliases[failure["trial_id"]],
                            "sample_id": sample_aliases[failure["sample_id"]],
                            "failures": _redact_security_failures(failure["failures"]),
                        }
                        for failure in trial["sample_failures"]
                    ],
                }
                for trial_id, trial in rebuilt["security_gate"]["trials"].items()
            },
        },
        "handoff_verdict": {
            "outcome": rebuilt["handoff_verdict"]["outcome"],
            "by_arm": {
                arm: {"outcome": verdict["outcome"], "cases": verdict["cases"]}
                for arm, verdict in rebuilt["handoff_verdict"]["by_arm"].items()
            },
        },
        "compatibility": [
            {
                "sample_id": sample_aliases[row["sample_id"]],
                "trial_id": trial_aliases[row["trial_id"]],
                "bucket": row["bucket"],
                "status": row["status"],
                "kept_controller_chain": row["kept_controller_chain"],
                **(
                    {"strategy": {field: row["strategy"][field] for field in ("kind", "observed_count", "result")}}
                    if "strategy" in row
                    else {}
                ),
            }
            for row in rebuilt["compatibility"]
        ],
        "unverified_items": [
            f"{row['arm']}:{row['sample_id']}"
            for row in redacted_records
            if row["status"] != "recorded"
            or row["five_dims"]["cost"]["cost_status"] != "known"
            or row["security_gate"]["status"] == "unevaluable"
        ],
        "retirement_blockers": [
            {
                "kind": blocker["kind"],
                "arm": blocker["arm"],
                "sample_id": sample_aliases.get(blocker["sample_id"]),
            }
            for blocker in rebuilt["retirement_blockers"]
        ],
        "records": redacted_records,
    }
    summary["comparisons"]["security"] = summary["security_gate"]
    cost_summaries = [
        *summary["comparisons"]["cost"].values(),
        *(arm["cost"] for arm in summary["arms"].values() if arm is not None),
        *(
            summary["comparisons"]["delivery"][arm]["cost"]
            for arm in contracts.HARNESS_ARMS
            if summary["comparisons"]["delivery"][arm] is not None
        ),
    ]
    for cost in cost_summaries:
        if cost and cost["currency"] and not re.fullmatch(r"[A-Z]{3}", cost["currency"]):
            cost["currency"] = None
    taxonomy.assert_no_stub_certification(summary)
    taxonomy.assert_no_plaintext_credentials(summary)
    return summary


def write_redacted_summary(summary: dict[str, Any], path: Path) -> Path:
    """Write the redacted summary once; an existing file is never overwritten."""

    if summary.get("kind") != REDACTED_SUMMARY_KIND:
        raise contracts.HarnessComparisonError("only a redacted comparison summary may be written here")
    taxonomy.assert_no_stub_certification(summary)
    taxonomy.assert_no_plaintext_credentials(summary)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as handle:
        handle.write(json.dumps(summary, indent=2, ensure_ascii=False, default=str).encode("utf-8"))
    return path
