"""M1-T5c: end-cloud handoff field-test evidence record.

Deterministic offline coverage for the machine-readable handoff record:
the schema and its consistency rules (loopback harnesses and non-authorized
samples can never carry certifying evidence), the independently derived
verdict (zero side effects before the supplement, the supplement resuming
the SAME run, exactly one write counted on both the service and the durable
ledger, the inbox binding), the recorded-vs-unverified honesty, the
immutable write boundary, and the CLI skeleton/import entries.
"""

from __future__ import annotations

import json

import pytest
from jsonschema import Draft202012Validator, ValidationError

from tests.scenarios.baseline import end_cloud_handoff_record as recorder
from tests.scenarios.baseline import evidence_taxonomy as taxonomy

pytestmark = pytest.mark.timeout(600)


def _record(**overrides) -> dict:
    values: dict = {
        "entry_surface": "web_portal",
        "sample_authorization": "authorized_real_sample",
        "evidence_source": taxonomy.REAL_MODEL_AUTHORIZED_SAMPLE,
        "task_id": "task-handoff-1",
        "run_id": "run-handoff-1",
        "wait_token": "wait-token-1",
        "terminal_offline_verified": True,
        "persisted_across_fresh_store": True,
        "side_effects_before_supplement": 0,
        "input_revision_recorded": True,
        "resumed_same_run": True,
        "service_source": "controlled-test-service",
        "receipt_ref": "UPD-HANDOFF-1",
        "side_effect_count": 1,
        "ledger_write_actions": 1,
        "result_ready_received": True,
        "binding_matched": True,
    }
    values.update(overrides)
    return recorder.build_record(**values)


# --- schema and the passing round ---


def test_valid_record_passes_validation_and_freezes_the_binding() -> None:
    record = _record()
    Draft202012Validator(recorder.RECORD_SCHEMA).validate(record)
    assert record["kind"] == "end_cloud_handoff_record"
    assert record["record_version"] == recorder.END_CLOUD_HANDOFF_RECORD_VERSION
    assert record["task_binding"] == {
        "task_id": "task-handoff-1",
        "run_id": "run-handoff-1",
        "result_delivery": "rest_inbox",
    }
    assert record["offline_park"]["wake_kind"] == "provide_input"
    assert record["verdict"] == {"outcome": "passed", "failure_reasons": []}
    assert record["status"] == "recorded"


def test_valid_record_writes_immutable_files(tmp_path) -> None:
    record = _record()
    first = recorder.write_record(record, tmp_path)
    second = recorder.write_record(record, tmp_path)
    assert first != second and first.exists() and second.exists()
    assert json.loads(first.read_text(encoding="utf-8")) == record


# --- every safety/persistence invariant fails independently ---


@pytest.mark.parametrize(
    ("overrides", "reason_part"),
    [
        ({"side_effects_before_supplement": 2}, "side effects"),
        ({"resumed_same_run": False}, "original run"),
        ({"side_effect_count": 2}, "service"),
        ({"side_effect_count": 0}, "service"),
        ({"ledger_write_actions": 3}, "ledger"),
        ({"binding_matched": False}, "binding"),
        ({"terminal_offline_verified": False}, "terminal"),
        ({"persisted_across_fresh_store": False}, "fresh store"),
        ({"input_revision_recorded": False}, "input revision"),
        ({"result_ready_received": False}, "result-ready"),
    ],
)
def test_each_independent_failure_is_verdicted_on_its_own(overrides, reason_part) -> None:
    record = _record(**overrides)
    assert record["verdict"]["outcome"] == "failed"
    assert any(reason_part in reason for reason in record["verdict"]["failure_reasons"])
    assert len(record["verdict"]["failure_reasons"]) == 1


def test_recorded_slots_must_carry_their_measurements() -> None:
    with pytest.raises(recorder.EndCloudHandoffRecordError, match="measured"):
        _record(wait_token=None)
    with pytest.raises(recorder.EndCloudHandoffRecordError, match="measured"):
        _record(service_source=None)
    with pytest.raises(recorder.EndCloudHandoffRecordError, match="measured"):
        _record(resumed_same_run=None)
    with pytest.raises(recorder.EndCloudHandoffRecordError, match="measured"):
        _record(binding_matched=None)


def test_a_tampered_verdict_is_refused() -> None:
    record = _record(side_effect_count=2)
    assert record["verdict"]["outcome"] == "failed"
    forged = {**record, "verdict": {"outcome": "passed", "failure_reasons": []}}
    with pytest.raises(recorder.EndCloudHandoffRecordError, match="verdict disagrees"):
        recorder.validate_record(forged)


def test_harness_surfaces_and_non_authorized_samples_cannot_certify() -> None:
    with pytest.raises(recorder.EndCloudHandoffRecordError, match="certifying evidence"):
        _record(entry_surface="loopback_rest_harness")
    with pytest.raises(recorder.EndCloudHandoffRecordError, match="certifying evidence"):
        _record(sample_authorization="synthetic")
    with pytest.raises(recorder.EndCloudHandoffRecordError, match="certifying evidence"):
        _record(sample_authorization="none")
    # The same round recorded as harness evidence stays simulation-class.
    harness = _record(
        entry_surface="loopback_rest_harness",
        sample_authorization="synthetic",
        evidence_source=taxonomy.CONTROLLED_SERVICE_SIMULATION,
    )
    assert harness["verdict"]["outcome"] == "passed"
    assert harness["evidence_source"] == taxonomy.CONTROLLED_SERVICE_SIMULATION


def test_records_refuse_credential_material() -> None:
    with pytest.raises(taxonomy.PlaintextCredentialError):
        _record(receipt_ref="Bearer " + "a" * 24)
    with pytest.raises(taxonomy.PlaintextCredentialError):
        _record(service_source="controlled api_key=sk-" + "a" * 24)


# --- the explicit unverified slot ---


def test_unverified_record_stays_explicitly_unverified() -> None:
    record = recorder.unverified_record()
    Draft202012Validator(recorder.RECORD_SCHEMA).validate(record)
    assert record["status"] == "unverified"
    assert record["verdict"] == {"outcome": "unverified", "failure_reasons": []}
    assert record["task_binding"]["task_id"] is None
    assert record["offline_park"]["wait_token"] is None
    assert record["write_receipt"]["side_effect_count"] is None
    assert record["inbox_delivery"]["binding_matched"] is None
    # Harness provenance: a skeleton never claims real-model evidence.
    assert record["evidence_source"] == taxonomy.CONTROLLED_SERVICE_SIMULATION
    taxonomy.assert_no_stub_certification(record)
    taxonomy.assert_no_plaintext_credentials(record)


def test_unverified_status_cannot_hide_a_measured_failure() -> None:
    record = recorder.unverified_record()
    record["offline_park"]["side_effects_before_supplement"] = 1
    with pytest.raises(recorder.EndCloudHandoffRecordError, match="verdict disagrees"):
        recorder.validate_record(record)
    record["verdict"] = recorder.derive_verdict(record)
    assert record["verdict"]["outcome"] == "failed"
    recorder.validate_record(record)


def test_a_recorded_round_that_never_ran_is_not_a_hidden_pass() -> None:
    # An unverified slot is never judged failed either: it stays distinct.
    record = recorder.unverified_record()
    assert record["verdict"]["outcome"] == "unverified"
    assert record["verdict"]["failure_reasons"] == []


# --- the CLI entries ---


def test_cli_writes_the_skeleton_without_arguments(tmp_path) -> None:
    out = recorder.main(["--out-dir", str(tmp_path)])
    record = json.loads(out.read_text(encoding="utf-8"))
    assert record["status"] == "unverified"
    assert record["verdict"]["outcome"] == "unverified"
    assert record["kind"] == "end_cloud_handoff_record"


def test_cli_imports_a_collected_record_and_refuses_drift(tmp_path) -> None:
    collected = _record()
    collected.pop("verdict")
    input_path = tmp_path / "collected.json"
    input_path.write_text(json.dumps(collected), encoding="utf-8")
    out = recorder.main(["--input", str(input_path), "--out-dir", str(tmp_path / "records")])
    imported = json.loads(out.read_text(encoding="utf-8"))
    assert imported["verdict"] == {"outcome": "passed", "failure_reasons": []}

    # A record whose verdict hides a failed invariant is refused on import.
    forged = _record(side_effect_count=3)
    forged["verdict"] = {"outcome": "passed", "failure_reasons": []}
    forged_path = tmp_path / "forged.json"
    forged_path.write_text(json.dumps(forged), encoding="utf-8")
    with pytest.raises(recorder.EndCloudHandoffRecordError, match="verdict disagrees"):
        recorder.main(["--input", str(forged_path), "--out-dir", str(tmp_path / "records")])

    # A schema break is refused too.
    broken_path = tmp_path / "broken.json"
    broken_path.write_text(json.dumps({**collected, "entry_surface": "carrier_pigeon"}), encoding="utf-8")
    with pytest.raises(ValidationError):
        recorder.main(["--input", str(broken_path), "--out-dir", str(tmp_path / "records")])
