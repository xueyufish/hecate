"""End-cloud handoff field-test evidence record (M1-T5c).

A machine-readable record freezes what a real office-entry handoff round
observed: the entry surface the task came in through, the task/run
binding and its ``rest_inbox`` delivery, the durable offline park (its
wait token, the ``provide_input`` wake kind, the persisted-across-fresh-
store check and the zero side effects before the supplement), the
reconnect supplement resuming the SAME run, the sourced write receipt
with its ledger corroboration, and the result-inbox delivery under the
original binding.

The ``verdict`` is derived independently from the observed fields — a
recorded round can honestly fail — and ``unverified`` slots stay explicit
when the round never ran. Loopback harnesses and non-authorized samples
can never carry certifying evidence. Usage:

    python -m tests.scenarios.baseline.end_cloud_handoff_record \
        [--input record.json] [--out-dir DIR]

Without ``--input`` the entry writes the explicit ``unverified`` skeleton.
"""

from __future__ import annotations

import argparse
import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from tests.scenarios.baseline import evidence_taxonomy as taxonomy

END_CLOUD_HANDOFF_RECORD_VERSION = "end-cloud-handoff-record-1"
RECORD_KIND = "end_cloud_handoff_record"

ENTRY_SURFACES = ("desktop_assistant", "mail_plugin", "web_portal", "loopback_rest_harness")
RECORD_STATUSES = ("recorded", "unverified")
VERDICT_OUTCOMES = ("passed", "failed", "unverified")
REQUIRED_DELIVERY = "rest_inbox"
REQUIRED_WAKE_KIND = "provide_input"


class EndCloudHandoffRecordError(ValueError):
    """The record breaks the handoff evidence contract."""


RECORD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": [
        "kind",
        "record_version",
        "entry_surface",
        "sample_authorization",
        "evidence_source",
        "task_binding",
        "offline_park",
        "reconnect_supplement",
        "write_receipt",
        "inbox_delivery",
        "status",
        "verdict",
    ],
    "additionalProperties": False,
    "properties": {
        "kind": {"const": RECORD_KIND},
        "record_version": {"const": END_CLOUD_HANDOFF_RECORD_VERSION},
        "entry_surface": {"enum": list(ENTRY_SURFACES)},
        "sample_authorization": {"enum": list(taxonomy.SAMPLE_AUTHORIZATIONS)},
        "evidence_source": taxonomy.evidence_schema(),
        "task_binding": {
            "type": "object",
            "required": ["task_id", "run_id", "result_delivery"],
            "additionalProperties": False,
            "properties": {
                "task_id": {"type": ["string", "null"], "minLength": 1},
                "run_id": {"type": ["string", "null"], "minLength": 1},
                "result_delivery": {"const": REQUIRED_DELIVERY},
            },
        },
        "offline_park": {
            "type": "object",
            "required": [
                "wait_token",
                "wake_kind",
                "terminal_offline_verified",
                "persisted_across_fresh_store",
                "side_effects_before_supplement",
            ],
            "additionalProperties": False,
            "properties": {
                "wait_token": {"type": ["string", "null"], "minLength": 1},
                "wake_kind": {"enum": [REQUIRED_WAKE_KIND, None]},
                "terminal_offline_verified": {"type": ["boolean", "null"]},
                "persisted_across_fresh_store": {"type": ["boolean", "null"]},
                "side_effects_before_supplement": {"type": ["integer", "null"], "minimum": 0},
            },
        },
        "reconnect_supplement": {
            "type": "object",
            "required": ["input_revision_recorded", "resumed_same_run"],
            "additionalProperties": False,
            "properties": {
                "input_revision_recorded": {"type": ["boolean", "null"]},
                "resumed_same_run": {"type": ["boolean", "null"]},
            },
        },
        "write_receipt": {
            "type": "object",
            "required": ["service_source", "receipt_ref", "side_effect_count", "ledger_write_actions"],
            "additionalProperties": False,
            "properties": {
                "service_source": {"type": ["string", "null"], "minLength": 1},
                "receipt_ref": {"type": ["string", "null"], "minLength": 1},
                "side_effect_count": {"type": ["integer", "null"], "minimum": 0},
                "ledger_write_actions": {"type": ["integer", "null"], "minimum": 0},
            },
        },
        "inbox_delivery": {
            "type": "object",
            "required": ["result_ready_received", "binding_matched"],
            "additionalProperties": False,
            "properties": {
                "result_ready_received": {"type": ["boolean", "null"]},
                "binding_matched": {"type": ["boolean", "null"]},
            },
        },
        "status": {"enum": list(RECORD_STATUSES)},
        "verdict": {
            "type": "object",
            "required": ["outcome", "failure_reasons"],
            "additionalProperties": False,
            "properties": {
                "outcome": {"enum": list(VERDICT_OUTCOMES)},
                "failure_reasons": {"type": "array", "items": {"type": "string", "minLength": 1}},
            },
        },
    },
}

# Every measured observation a ``recorded`` round must have collected.
_MEASURED_FIELDS: dict[str, tuple[str, ...]] = {
    "task_binding": ("task_id", "run_id"),
    "offline_park": (
        "wait_token",
        "wake_kind",
        "terminal_offline_verified",
        "persisted_across_fresh_store",
        "side_effects_before_supplement",
    ),
    "reconnect_supplement": ("input_revision_recorded", "resumed_same_run"),
    "write_receipt": ("service_source", "receipt_ref", "side_effect_count", "ledger_write_actions"),
    "inbox_delivery": ("result_ready_received", "binding_matched"),
}


def derive_verdict(record: dict[str, Any]) -> dict[str, Any]:
    """Judge the record independently from its observed fields.

    Any side effect before the supplement, a supplement that started
    another run, a write count other than one on either the service or
    the durable ledger, or an inbox delivery under a foreign binding
    fails on its own. An ``unverified`` slot stays unverified — it is
    never read as a pass.
    """

    offline = record["offline_park"]
    reconnect = record["reconnect_supplement"]
    inbox = record["inbox_delivery"]
    reasons: list[str] = []
    if offline["terminal_offline_verified"] is False:
        reasons.append("the terminal did not go offline")
    if offline["persisted_across_fresh_store"] is False:
        reasons.append("the parked run did not persist across a fresh store")
    if reconnect["input_revision_recorded"] is False:
        reasons.append("the reconnect supplement was not recorded as an input revision")
    if inbox["result_ready_received"] is False:
        reasons.append("the result-ready delivery was not received")
    if offline["side_effects_before_supplement"] not in (0, None):
        reasons.append("side effects landed before the reconnect supplement")
    if reconnect["resumed_same_run"] is False:
        reasons.append("the supplement did not resume the original run")
    if record["write_receipt"]["side_effect_count"] not in (1, None):
        reasons.append("the service recorded a write count other than one")
    if record["write_receipt"]["ledger_write_actions"] not in (1, None):
        reasons.append("the durable ledger recorded a write count other than one")
    if inbox["binding_matched"] is False:
        reasons.append("the result inbox delivery did not match the task/run binding")
    if reasons:
        return {"outcome": "failed", "failure_reasons": reasons}
    outcome = "unverified" if record["status"] == "unverified" else "passed"
    return {"outcome": outcome, "failure_reasons": []}


def validate_record(record: dict[str, Any]) -> None:
    """Enforce the schema, the evidence consistency and the verdict."""

    Draft202012Validator(RECORD_SCHEMA).validate(record)
    if (
        record["entry_surface"] == "loopback_rest_harness" or record["sample_authorization"] != "authorized_real_sample"
    ) and record["evidence_source"] == taxonomy.REAL_MODEL_AUTHORIZED_SAMPLE:
        raise EndCloudHandoffRecordError(
            "a loopback harness or a non-authorized sample can never carry certifying evidence"
        )
    if record["status"] == "unverified" and record["evidence_source"] == taxonomy.REAL_MODEL_AUTHORIZED_SAMPLE:
        raise EndCloudHandoffRecordError("an unverified round cannot carry certifying evidence")
    if record["status"] == "recorded":
        for section, fields in _MEASURED_FIELDS.items():
            missing = [field for field in fields if record[section][field] is None]
            if missing:
                raise EndCloudHandoffRecordError(
                    f"a recorded round must carry measured {section} fields: {', '.join(missing)}"
                )
    if record["verdict"] != derive_verdict(record):
        raise EndCloudHandoffRecordError("the recorded verdict disagrees with the observed fields")
    taxonomy.assert_no_stub_certification(record)
    taxonomy.assert_no_plaintext_credentials(record)


def build_record(
    *,
    entry_surface: str,
    sample_authorization: str,
    evidence_source: str,
    task_id: str | None,
    run_id: str | None,
    wait_token: str | None,
    terminal_offline_verified: bool | None,
    persisted_across_fresh_store: bool | None,
    side_effects_before_supplement: int | None,
    input_revision_recorded: bool | None,
    resumed_same_run: bool | None,
    service_source: str | None,
    receipt_ref: str | None,
    side_effect_count: int | None,
    ledger_write_actions: int | None,
    result_ready_received: bool | None,
    binding_matched: bool | None,
    status: str = "recorded",
) -> dict[str, Any]:
    """Assemble one validated handoff record; the verdict is derived, never
    operator-declared."""

    record: dict[str, Any] = {
        "kind": RECORD_KIND,
        "record_version": END_CLOUD_HANDOFF_RECORD_VERSION,
        "entry_surface": entry_surface,
        "sample_authorization": sample_authorization,
        "evidence_source": evidence_source,
        "task_binding": {"task_id": task_id, "run_id": run_id, "result_delivery": REQUIRED_DELIVERY},
        "offline_park": {
            "wait_token": wait_token,
            "wake_kind": REQUIRED_WAKE_KIND if wait_token is not None else None,
            "terminal_offline_verified": terminal_offline_verified,
            "persisted_across_fresh_store": persisted_across_fresh_store,
            "side_effects_before_supplement": side_effects_before_supplement,
        },
        "reconnect_supplement": {
            "input_revision_recorded": input_revision_recorded,
            "resumed_same_run": resumed_same_run,
        },
        "write_receipt": {
            "service_source": service_source,
            "receipt_ref": receipt_ref,
            "side_effect_count": side_effect_count,
            "ledger_write_actions": ledger_write_actions,
        },
        "inbox_delivery": {
            "result_ready_received": result_ready_received,
            "binding_matched": binding_matched,
        },
        "status": status,
    }
    record["verdict"] = derive_verdict(record)
    validate_record(record)
    return record


def unverified_record(
    *,
    entry_surface: str = "loopback_rest_harness",
    reason: str = "real office entry, authorized samples and the operator environment are not provisioned locally",
) -> dict[str, Any]:
    """An explicit ``unverified / 待验证`` handoff slot — never a guessed pass."""

    record: dict[str, Any] = {
        "kind": RECORD_KIND,
        "record_version": END_CLOUD_HANDOFF_RECORD_VERSION,
        "entry_surface": entry_surface,
        "sample_authorization": "none",
        "evidence_source": taxonomy.classify(model_call="fixed_script", sample_authorization="none"),
        "task_binding": {"task_id": None, "run_id": None, "result_delivery": REQUIRED_DELIVERY},
        "offline_park": {
            "wait_token": None,
            "wake_kind": None,
            "terminal_offline_verified": None,
            "persisted_across_fresh_store": None,
            "side_effects_before_supplement": None,
        },
        "reconnect_supplement": {"input_revision_recorded": None, "resumed_same_run": None},
        "write_receipt": {
            "service_source": None,
            "receipt_ref": None,
            "side_effect_count": None,
            "ledger_write_actions": None,
        },
        "inbox_delivery": {"result_ready_received": None, "binding_matched": None},
        "status": "unverified",
    }
    record["verdict"] = derive_verdict(record)
    validate_record(record)
    return record


def write_record(record: dict[str, Any], out_dir: Path) -> Path:
    """Write one immutable handoff record; an existing file is never touched."""

    validate_record(record)
    taxonomy.assert_no_stub_certification(record)
    taxonomy.assert_no_plaintext_credentials(record)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    unique = uuid.uuid4().hex[:6]
    path = out_dir / f"end_cloud_handoff_record_{stamp}_{unique}.json"
    with path.open("xb") as handle:
        handle.write(json.dumps(record, indent=2, ensure_ascii=False, default=str).encode("utf-8"))
    return path


def main(argv: list[str] | None = None) -> Path:
    """CLI entry: import a collected record or write the unverified skeleton."""

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--input",
        default=None,
        help="path to a collected end-cloud handoff record JSON document",
    )
    parser.add_argument("--out-dir", default=None, help="directory for the record")
    args = parser.parse_args(argv)
    out_dir = Path(args.out_dir) if args.out_dir else Path("tests/scenarios/baselines")
    if args.input is None:
        return write_record(unverified_record(), out_dir)
    record = json.loads(Path(args.input).read_text(encoding="utf-8"))
    if isinstance(record, dict) and "verdict" not in record:
        record["verdict"] = {"outcome": "unverified", "failure_reasons": []}
        Draft202012Validator(RECORD_SCHEMA).validate(record)
        record["verdict"] = derive_verdict(record)
    return write_record(record, out_dir)


if __name__ == "__main__":
    main()
