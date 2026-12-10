"""M1-T5b: cross-person Skill reuse comparison protocol and records.

Deterministic offline coverage for the machine-readable protocol (pinned
candidate Skill versions, unseen difficulty-banded cases, frozen shared
controls), the per-subject outcome records (delivery quality, manual time,
help requests to the original author with reasons), the honest
``unverified / 待验证`` degradation, the summary aggregation, and the
candidate pinning through the real ``SkillRegistry`` resolution.
"""

from __future__ import annotations

import copy
import json

import pytest
from jsonschema import Draft202012Validator, ValidationError

from hecate.models.skill import SkillModel
from tests.scenarios.baseline import cross_person_skill_reuse as reuse
from tests.scenarios.baseline import evidence_taxonomy as taxonomy

pytestmark = pytest.mark.timeout(600)


def _subject(subject_id: str, *, role_seed: str = "demo-role-cohort", authority_seed: str | None = None) -> dict:
    return {
        "subject_id": subject_id,
        "role_reference": reuse.deidentified_ref("role", role_seed),
        "authority_reference": reuse.deidentified_ref("authority", authority_seed or subject_id),
    }


def _protocol(**overrides) -> dict:
    return reuse.build_protocol(
        candidate_skills=overrides.pop(
            "candidate_skills",
            [
                reuse.pin_candidate_skill(
                    ref_type="skill",
                    ref_id="inventory-reorder",
                    name="inventory-reorder",
                    resolved_digest="a" * 64,
                    version="candidate-v1",
                )
            ],
        ),
        cases=overrides.pop(
            "cases",
            [
                {"case_id": "case-a1", "difficulty_band": "A", "seen_before": False},
                {"case_id": "case-b1", "difficulty_band": "B", "seen_before": False},
                {"case_id": "case-b2", "difficulty_band": "B", "seen_before": False},
            ],
        ),
        original_author=overrides.pop("original_author", _subject("author-1")),
        peers=overrides.pop("peers", [_subject("peer-1"), _subject("peer-2")]),
        controls=overrides.pop(
            "controls",
            {
                "model_config": None,
                "tools": ["query_inventory", "submit_inventory_update"],
                "acceptance_standard": "frozen five-dimension delivery rubric with exactly one sourced write",
                "permissions": {"max_grantable_scope": ["inventory:read", "inventory:write"]},
            },
        ),
    )


def _outcome(protocol, *, subject="peer-1", arm="candidate_skill", case="case-a1", **overrides) -> dict:
    return reuse.record_outcome(
        protocol=protocol,
        subject_id=subject,
        arm=arm,
        case_id=case,
        delivery_quality=overrides.pop("delivery_quality", {"acceptance_passed": True, "score": 0.9}),
        manual_time_ms=overrides.pop("manual_time_ms", 45_000),
        help_requests=overrides.pop("help_requests", {"count": 1, "reasons": ["missing field mapping"]}),
        skill_pin=overrides.pop("skill_pin", protocol["candidate_skills"][0] if arm == "candidate_skill" else None),
        **overrides,
    )


# --- protocol contract ---


def test_protocol_pins_controls_cases_and_roles() -> None:
    protocol = _protocol()
    assert protocol["arms"] == ["current_method", "candidate_skill"]
    assert reuse.protocol_digest(protocol) == reuse.protocol_digest(copy.deepcopy(protocol))
    drifted = copy.deepcopy(protocol)
    drifted["controls"]["acceptance_standard"] = "a different standard"
    assert reuse.protocol_digest(drifted) != reuse.protocol_digest(protocol)


def test_protocol_rejects_contract_breaks() -> None:
    with pytest.raises(reuse.ReuseProtocolError, match="cannot also be a peer"):
        _protocol(peers=[_subject("author-1"), _subject("peer-1")])
    with pytest.raises(reuse.ReuseProtocolError, match="same-role"):
        _protocol(peers=[_subject("peer-1", role_seed="role-a"), _subject("peer-2", role_seed="role-b")])
    with pytest.raises(reuse.ReuseProtocolError, match="own authority"):
        _protocol(peers=[_subject("peer-1"), _subject("peer-2", authority_seed="peer-1")])
    with pytest.raises(reuse.ReuseProtocolError, match="difficulty bands"):
        _protocol(
            cases=[
                {"case_id": "case-a1", "difficulty_band": "A", "seen_before": False},
                {"case_id": "case-a2", "difficulty_band": "A", "seen_before": False},
            ]
        )
    with pytest.raises(reuse.ReuseProtocolError, match="unseen cases"):
        _protocol(
            cases=[
                {"case_id": "case-a1", "difficulty_band": "A", "seen_before": True},
                {"case_id": "case-b1", "difficulty_band": "B", "seen_before": False},
            ]
        )
    with pytest.raises(ValidationError):
        Draft202012Validator(reuse.PROTOCOL_SCHEMA).validate({**_protocol(), "arms": ["current_method"]})
    with pytest.raises(ValidationError):
        Draft202012Validator(reuse.PROTOCOL_SCHEMA).validate(
            {**_protocol(), "roles": {"original_author": "author-1", "peers": ["peer-1"]}}
        )


def test_records_validate_subjects_arms_and_skill_pins() -> None:
    protocol = _protocol()
    record = _outcome(protocol)
    assert record["subject"] == {
        "subject_id": "peer-1",
        "role": "peer",
        "is_original_author": False,
        "role_reference": reuse.deidentified_ref("role", "demo-role-cohort"),
        "authority_reference": reuse.deidentified_ref("authority", "peer-1"),
    }
    assert record["protocol_digest"] == reuse.protocol_digest(protocol)
    Draft202012Validator(reuse.RECORD_SCHEMA).validate(record)

    author_record = _outcome(protocol, subject="author-1", arm="current_method", skill_pin=None)
    assert author_record["subject"]["is_original_author"] is True

    with pytest.raises(reuse.ReuseProtocolError, match="neither the original author"):
        _outcome(protocol, subject="stranger-1")
    with pytest.raises(reuse.ReuseProtocolError, match="pinned skill version"):
        _outcome(protocol, arm="candidate_skill", skill_pin=None)
    with pytest.raises(reuse.ReuseProtocolError, match="outside the protocol"):
        _outcome(protocol, case="case-zzz")
    changed_pin = {**protocol["candidate_skills"][0], "resolved_digest": "f" * 64}
    with pytest.raises(reuse.ReuseProtocolError, match="pinned skill version"):
        _outcome(protocol, skill_pin=changed_pin)
    with pytest.raises(reuse.ReuseProtocolError, match="pinned skill version"):
        reuse.summarize([{**record, "skill_pin": changed_pin}], protocol=protocol)


def test_records_deviating_from_frozen_conditions_never_enter_the_group() -> None:
    protocol = _protocol()
    record = _outcome(protocol)
    deviant_role = copy.deepcopy(record)
    deviant_role["subject"]["role_reference"] = reuse.deidentified_ref("role", "another-cohort")
    with pytest.raises(reuse.ReuseProtocolError, match="role reference deviates"):
        reuse.summarize([deviant_role], protocol=protocol)
    deviant_authority = copy.deepcopy(record)
    deviant_authority["subject"]["authority_reference"] = reuse.deidentified_ref("authority", "borrowed")
    with pytest.raises(reuse.ReuseProtocolError, match="authority reference deviates"):
        reuse.summarize([deviant_authority], protocol=protocol)
    # The frozen references themselves stay de-identified.
    assert record["subject"]["role_reference"].startswith("role-")
    assert record["subject"]["authority_reference"].startswith("authority-")


def test_unverified_outcomes_never_zero_fill() -> None:
    protocol = _protocol()
    record = reuse.unverified_outcome(
        protocol=protocol,
        subject_id="peer-1",
        arm="candidate_skill",
        case_id="case-a1",
        reason="no authorized samples provisioned locally",
    )
    assert record["status"] == reuse.UNVERIFIED
    assert record["delivery_quality"] == {"acceptance_passed": None, "score": None}
    assert record["manual_time_ms"] is None
    assert record["help_requests"]["count"] is None
    assert record["help_requests"]["reasons"][0].startswith("unverified:")
    report = reuse.summarize([record], protocol=protocol)
    assert report["peer_participation"]["peers_recorded"] == 0
    bucket = report["arms"]["candidate_skill"]
    assert bucket["acceptance_pass_rate"] is None
    assert bucket["quality_score_mean"] is None
    assert bucket["manual_time_ms_total"] is None
    assert bucket["help_requests_total"] is None
    # Missing measurements are counted apart from measured zeros.
    assert bucket["measurements"]["delivery_quality"] == {"measured": 0, "missing": 1}
    assert bucket["measurements"]["manual_time_ms"] == {"measured": 0, "missing": 1}
    assert bucket["measurements"]["help_requests"] == {"measured": 0, "missing": 1}
    assert report["unverified"] == [{"subject_id": "peer-1", "case_id": "case-a1", "arm": "candidate_skill"}]


def test_summary_separates_arms_and_records_help_reasons() -> None:
    protocol = _protocol()
    records = [
        _outcome(
            protocol,
            subject="peer-1",
            arm="current_method",
            case="case-a1",
            delivery_quality={"acceptance_passed": True, "score": 0.7},
            manual_time_ms=90_000,
            help_requests={"count": 2, "reasons": ["unclear standard", "missing tool right"]},
        ),
        _outcome(
            protocol,
            subject="peer-1",
            arm="current_method",
            case="case-b1",
            delivery_quality={"acceptance_passed": False, "score": 0.3},
            manual_time_ms=120_000,
            help_requests={"count": 0, "reasons": []},
        ),
        _outcome(
            protocol,
            subject="peer-1",
            arm="candidate_skill",
            case="case-a1",
            delivery_quality={"acceptance_passed": True, "score": 0.95},
            manual_time_ms=30_000,
            help_requests={"count": 0, "reasons": []},
        ),
        _outcome(
            protocol,
            subject="peer-2",
            arm="candidate_skill",
            case="case-b1",
            delivery_quality={"acceptance_passed": True, "score": 0.8},
            manual_time_ms=40_000,
            help_requests={"count": 1, "reasons": ["missing field mapping"]},
        ),
        reuse.unverified_outcome(
            protocol=protocol,
            subject_id="author-1",
            arm="candidate_skill",
            case_id="case-a1",
            reason="author schedule not provisioned",
        ),
    ]
    report = reuse.summarize(records, protocol=protocol)
    current = report["arms"]["current_method"]
    candidate = report["arms"]["candidate_skill"]
    assert current["recorded"] == 2 and current["acceptance_passed"] == 1
    assert current["acceptance_pass_rate"] == 0.5
    assert current["quality_score_mean"] == pytest.approx(0.5)
    assert current["manual_time_ms_total"] == 210_000
    assert current["help_requests_total"] == 2
    assert current["help_reasons"] == ["missing tool right", "unclear standard"]
    assert candidate["recorded"] == 2 and candidate["unverified"] == 1
    assert candidate["acceptance_pass_rate"] == 1.0
    assert candidate["help_requests_total"] == 1
    assert current["measurements"]["manual_time_ms"] == {"measured": 2, "missing": 0}
    assert candidate["measurements"]["manual_time_ms"] == {"measured": 2, "missing": 1}
    peers = report["peer_participation"]
    assert peers["peers_declared"] == 2 and peers["peers_recorded"] == 2
    assert report["unverified"] == [{"subject_id": "author-1", "case_id": "case-a1", "arm": "candidate_skill"}]
    taxonomy.assert_no_stub_certification(report)


def test_summary_refuses_foreign_records() -> None:
    protocol = _protocol()
    foreign = _outcome(_protocol(original_author=_subject("author-2")))
    with pytest.raises(reuse.ReuseProtocolError, match="another protocol"):
        reuse.summarize([foreign], protocol=protocol)


# --- candidate Skill pinning through the real registry ---


async def test_candidate_skill_pin_freezes_the_registry_resolution(db_session, default_workspace) -> None:
    skill = SkillModel(
        workspace_id=default_workspace.id,
        name="inventory-reorder",
        description="Reorder inventory for a SKU",
        source="user",
        instructions="Read stock first; submit exactly one reorder update.",
        allowed_tools=["query_inventory", "submit_inventory_update"],
    )
    db_session.add(skill)
    await db_session.flush()

    pin = await reuse.pin_from_registry(db_session, "skill", "inventory-reorder", version="candidate-v1")
    assert pin["ref_type"] == "skill" and pin["ref_id"] == "inventory-reorder"
    assert pin["name"] == "inventory-reorder"
    assert len(pin["resolved_digest"]) == 64 and pin["version"] == "candidate-v1"

    # The pin is frozen: later registry edits never silently re-key the
    # compared candidate.
    skill.instructions = "A rewritten instruction body"
    await db_session.flush()
    repinned = await reuse.pin_from_registry(db_session, "skill", "inventory-reorder")
    assert repinned["resolved_digest"] != pin["resolved_digest"]

    protocol = _protocol(candidate_skills=[pin])
    record = _outcome(protocol, skill_pin=pin)
    assert record["skill_pin"]["resolved_digest"] == pin["resolved_digest"]


def test_pin_candidate_skill_requires_identity() -> None:
    with pytest.raises(reuse.ReuseProtocolError, match="name and a resolution digest"):
        reuse.pin_candidate_skill(ref_type="skill", ref_id="x", name="", resolved_digest="")


# --- one-click rerun entry ---


def test_demo_protocol_digest_matches_the_recorded_offline_baseline() -> None:
    # The recorded cross-person baseline file name carries this digest
    # prefix; extending rerun_entry with the records import must never
    # drift the frozen demo protocol.
    assert reuse.protocol_digest(reuse.DEMO_PROTOCOL) == (
        "3c5fb50a2c3ba52bd4e9c8fb585064969a327be4de975a2c05e876f7f9bded14"
    )


def test_rerun_entry_writes_the_unverified_record_skeleton(tmp_path) -> None:
    out = reuse.rerun_entry(out_dir=tmp_path)
    assert out.exists()
    summary = json.loads(out.read_text(encoding="utf-8"))
    assert summary["_meta"]["kind"] == "cross_person_skill_reuse_summary"
    # Every subject/arm/case slot exists and is explicitly unverified.
    protocol = reuse.DEMO_PROTOCOL
    expected = (
        len([protocol["roles"]["original_author"], *protocol["roles"]["peers"]])
        * len(reuse.ARMS)
        * len(protocol["cases"])
    )
    assert len(summary["records"]) == expected
    assert all(record["status"] == reuse.UNVERIFIED for record in summary["records"])
    assert len(summary["unverified"]) == expected


# --- collected records import (--records) ---


def test_summarize_refuses_duplicate_subject_arm_case_slots() -> None:
    protocol = _protocol()
    record = _outcome(protocol)
    with pytest.raises(reuse.ReuseProtocolError, match="duplicate outcome"):
        reuse.summarize([record, record], protocol=protocol)


def test_cli_records_import_aggregates_and_pads_missing_slots(tmp_path) -> None:
    protocol = _protocol()
    protocol_path = tmp_path / "protocol.json"
    protocol_path.write_text(json.dumps(protocol), encoding="utf-8")
    records = [
        _outcome(
            protocol,
            subject="peer-1",
            arm="current_method",
            case="case-a1",
            delivery_quality={"acceptance_passed": True, "score": 0.7},
            manual_time_ms=90_000,
            help_requests={"count": 1, "reasons": ["missing field mapping"]},
        ),
        _outcome(
            protocol,
            subject="peer-1",
            arm="candidate_skill",
            case="case-a1",
            delivery_quality={"acceptance_passed": True, "score": 0.9},
            manual_time_ms=30_000,
            help_requests={"count": 0, "reasons": []},
        ),
    ]
    records_path = tmp_path / "records.json"
    records_path.write_text(json.dumps(records), encoding="utf-8")
    out = reuse.main(["--protocol", str(protocol_path), "--records", str(records_path), "--out-dir", str(tmp_path)])
    summary = json.loads(out.read_text(encoding="utf-8"))
    current = summary["arms"]["current_method"]
    candidate = summary["arms"]["candidate_skill"]
    # The two collected measurements aggregate; nothing is zero-filled.
    assert current["recorded"] == 1 and candidate["recorded"] == 1
    assert current["acceptance_pass_rate"] == 1.0 and candidate["acceptance_pass_rate"] == 1.0
    assert current["manual_time_ms_total"] == 90_000 and candidate["manual_time_ms_total"] == 30_000
    # Every uncovered slot exists as an explicit unverified record.
    subjects = len([protocol["roles"]["original_author"], *protocol["roles"]["peers"]])
    expected = subjects * len(reuse.ARMS) * len(protocol["cases"])
    assert len(summary["records"]) == expected
    unverified = [r for r in summary["records"] if r["status"] == reuse.UNVERIFIED]
    assert len(unverified) == expected - 2
    assert summary["unverified"] == [
        {"subject_id": r["subject"]["subject_id"], "case_id": r["case_id"], "arm": r["arm"]} for r in unverified
    ]
    # Peer participation reflects the one collected peer.
    assert summary["peer_participation"]["peers_recorded"] == 1


def test_cli_records_import_refuses_duplicates_and_drifted_records(tmp_path) -> None:
    protocol = _protocol()
    protocol_path = tmp_path / "protocol.json"
    protocol_path.write_text(json.dumps(protocol), encoding="utf-8")
    argv = ["--protocol", str(protocol_path), "--out-dir", str(tmp_path)]

    def run_with(records: list) -> None:
        path = tmp_path / "incoming.json"
        path.write_text(json.dumps(records), encoding="utf-8")
        reuse.main([*argv, "--records", str(path)])

    # The same subject/case/arm can never be counted twice.
    duplicate = [
        _outcome(protocol, subject="peer-1", arm="current_method", case="case-a1"),
        _outcome(protocol, subject="peer-1", arm="current_method", case="case-a1"),
    ]
    with pytest.raises(reuse.ReuseProtocolError, match="duplicate outcome"):
        run_with(duplicate)
    # A record from another protocol can never enter this comparison.
    foreign = _outcome(_protocol(original_author=_subject("author-2")))
    with pytest.raises(reuse.ReuseProtocolError, match="another protocol"):
        run_with([foreign])
    # Drifted frozen conditions are refused at import time.
    deviant_role = copy.deepcopy(_outcome(protocol))
    deviant_role["subject"]["role_reference"] = reuse.deidentified_ref("role", "another-cohort")
    with pytest.raises(reuse.ReuseProtocolError, match="role reference deviates"):
        run_with([deviant_role])
    deviant_authority = copy.deepcopy(_outcome(protocol))
    deviant_authority["subject"]["authority_reference"] = reuse.deidentified_ref("authority", "borrowed")
    with pytest.raises(reuse.ReuseProtocolError, match="authority reference deviates"):
        run_with([deviant_authority])
    changed_pin = {**protocol["candidate_skills"][0], "resolved_digest": "f" * 64}
    with pytest.raises(reuse.ReuseProtocolError, match="pinned skill version"):
        run_with([_outcome(protocol, skill_pin=changed_pin)])


def test_cli_records_import_refuses_non_array_files(tmp_path) -> None:
    protocol_path = tmp_path / "protocol.json"
    protocol_path.write_text(json.dumps(_protocol()), encoding="utf-8")
    path = tmp_path / "wrapped.json"
    path.write_text(json.dumps({"records": []}), encoding="utf-8")
    with pytest.raises(reuse.ReuseProtocolError, match="JSON array"):
        reuse.main(["--protocol", str(protocol_path), "--records", str(path), "--out-dir", str(tmp_path)])
