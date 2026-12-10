"""Cross-person Skill reuse comparison protocol and records (M1-T5b).

A machine-readable protocol freezes the candidate Skill versions (pinned
through the real ``SkillRegistry`` resolution plus a content digest), the
unseen case set with difficulty bands, the two arms (``current_method``
against ``candidate_skill``) and the shared controls — same model, same
tools, same acceptance standard, same permissions. Subjects are recorded
with their role: the original author and peers who are NOT the original
author, each using their own authority.

Per subject, case and arm the record captures delivery quality, manual
time, and how often (and why) the subject asked the original author for
help. Without real peers, authorized samples or a strong-model key the
measurements stay explicitly ``unverified / 待验证`` — they are never
zero-filled or estimated. Deterministic CI covers the protocol validator,
record schema and summary aggregation; the rerun entry point is

    python -m tests.scenarios.baseline.cross_person_skill_reuse
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from tests.scenarios.baseline import evidence_taxonomy as taxonomy

PROTOCOL_VERSION = "cross-person-skill-reuse-1"
RECORD_VERSION = "cross-person-skill-reuse-record-1"
SUMMARY_VERSION = "cross-person-skill-reuse-summary-1"

ARMS = ("current_method", "candidate_skill")
SUBJECT_ROLES = ("original_author", "peer")
UNVERIFIED = "unverified"


class ReuseProtocolError(ValueError):
    """The protocol or a record breaks the comparison contract."""


def deidentified_ref(prefix: str, seed: str) -> str:
    """A de-identified reference to real role or authority data.

    Real HR role data and permission sets never enter a protocol or record;
    only this stable digest-derived reference does, so same-role membership
    and a participant's own authority stay machine-checkable without
    exposing the underlying data.
    """

    if prefix not in ("role", "authority"):
        raise ReuseProtocolError(f"unknown reference prefix {prefix!r}")
    return f"{prefix}-{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:12]}"


def _subject_ref_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "required": ["subject_id", "role_reference", "authority_reference"],
        "additionalProperties": False,
        "properties": {
            "subject_id": {"type": "string", "minLength": 1},
            "role_reference": {"type": "string", "pattern": "^role-[0-9a-f]{12}$"},
            "authority_reference": {"type": "string", "pattern": "^authority-[0-9a-f]{12}$"},
        },
    }


PROTOCOL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["kind", "protocol_version", "candidate_skills", "cases", "arms", "roles", "controls"],
    "additionalProperties": False,
    "properties": {
        "kind": {"const": "cross_person_skill_reuse_protocol"},
        "protocol_version": {"const": PROTOCOL_VERSION},
        "candidate_skills": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "required": ["ref_type", "ref_id", "name", "resolved_digest"],
                "additionalProperties": False,
                "properties": {
                    "ref_type": {"type": "string", "minLength": 1},
                    "ref_id": {"type": "string", "minLength": 1},
                    "name": {"type": "string", "minLength": 1},
                    "resolved_digest": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                    "version": {"type": ["string", "null"]},
                },
            },
        },
        "cases": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "required": ["case_id", "difficulty_band", "seen_before"],
                "additionalProperties": False,
                "properties": {
                    "case_id": {"type": "string", "minLength": 1},
                    "difficulty_band": {"type": "string", "minLength": 1},
                    "seen_before": {"type": "boolean"},
                },
            },
        },
        "arms": {"const": list(ARMS)},
        "roles": {
            "type": "object",
            "required": ["original_author", "peers"],
            "additionalProperties": False,
            "properties": {
                "original_author": _subject_ref_schema(),
                "peers": {"type": "array", "items": _subject_ref_schema(), "minItems": 1},
            },
        },
        "controls": {
            "type": "object",
            "required": ["model_config", "tools", "acceptance_standard", "permissions"],
            "additionalProperties": False,
            "properties": {
                "model_config": {"type": ["object", "null"]},
                "tools": {"type": "array", "items": {"type": "string", "minLength": 1}, "minItems": 1},
                "acceptance_standard": {"type": "string", "minLength": 1},
                "permissions": {"type": "object"},
            },
        },
    },
}

RECORD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": [
        "kind",
        "record_version",
        "protocol_digest",
        "subject",
        "arm",
        "case_id",
        "status",
        "evidence_source",
        "delivery_quality",
        "manual_time_ms",
        "help_requests",
    ],
    "additionalProperties": False,
    "properties": {
        "kind": {"const": "cross_person_skill_reuse_record"},
        "record_version": {"const": RECORD_VERSION},
        "protocol_digest": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
        "subject": {
            "type": "object",
            "required": ["subject_id", "role", "is_original_author", "role_reference", "authority_reference"],
            "additionalProperties": False,
            "properties": {
                "subject_id": {"type": "string", "minLength": 1},
                "role": {"enum": list(SUBJECT_ROLES)},
                "is_original_author": {"type": "boolean"},
                "role_reference": {"type": "string", "pattern": "^role-[0-9a-f]{12}$"},
                "authority_reference": {"type": "string", "pattern": "^authority-[0-9a-f]{12}$"},
            },
        },
        "arm": {"enum": list(ARMS)},
        "case_id": {"type": "string", "minLength": 1},
        "skill_pin": {"type": ["object", "null"]},
        "status": {"enum": ["recorded", UNVERIFIED]},
        "evidence_source": taxonomy.evidence_schema(),
        "delivery_quality": {
            "type": "object",
            "required": ["acceptance_passed", "score"],
            "additionalProperties": False,
            "properties": {
                "acceptance_passed": {"type": ["boolean", "null"]},
                "score": {"type": ["number", "null"], "minimum": 0, "maximum": 1},
            },
        },
        "manual_time_ms": {"type": ["integer", "null"], "minimum": 0},
        "help_requests": {
            "type": "object",
            "required": ["count", "reasons"],
            "additionalProperties": False,
            "properties": {
                "count": {"type": ["integer", "null"], "minimum": 0},
                "reasons": {"type": "array", "items": {"type": "string", "minLength": 1}},
            },
        },
    },
}


def protocol_digest(protocol: dict[str, Any]) -> str:
    """The comparison identity: any control or case change re-keys it."""

    return hashlib.sha256(json.dumps(protocol, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def build_protocol(
    *,
    candidate_skills: list[dict[str, Any]],
    cases: list[dict[str, Any]],
    original_author: dict[str, Any],
    peers: list[dict[str, Any]],
    controls: dict[str, Any],
) -> dict[str, Any]:
    """Assemble and validate one machine-readable comparison protocol.

    ``original_author`` and each peer are subject references: a subject id
    plus de-identified ``role_reference`` / ``authority_reference`` (see
    ``deidentified_ref``) that make same-role membership and each
    participant's own authority machine-checkable without exposing the
    underlying HR or permission data.
    """

    protocol = {
        "kind": "cross_person_skill_reuse_protocol",
        "protocol_version": PROTOCOL_VERSION,
        "candidate_skills": list(candidate_skills),
        "cases": list(cases),
        "arms": list(ARMS),
        "roles": {"original_author": dict(original_author), "peers": [dict(peer) for peer in peers]},
        "controls": dict(controls),
    }
    validate_protocol(protocol)
    return protocol


def validate_protocol(protocol: dict[str, Any]) -> None:
    """Enforce the frozen comparison design."""

    Draft202012Validator(PROTOCOL_SCHEMA).validate(protocol)
    roles = protocol["roles"]
    author = roles["original_author"]
    peers = roles["peers"]
    if any(peer["subject_id"] == author["subject_id"] for peer in peers):
        raise ReuseProtocolError("the original author cannot also be a peer subject")
    if len({peer["role_reference"] for peer in peers}) != 1:
        raise ReuseProtocolError("peers must share one role reference: the comparison is same-role")
    authorities = [author["authority_reference"], *(peer["authority_reference"] for peer in peers)]
    if len(set(authorities)) != len(authorities):
        raise ReuseProtocolError("each participant's own authority needs its own reference")
    bands = {case["difficulty_band"] for case in protocol["cases"]}
    if len(bands) < 2:
        raise ReuseProtocolError("cases must span at least two difficulty bands")
    if any(case["seen_before"] for case in protocol["cases"]):
        raise ReuseProtocolError("the comparison cases must be unseen cases")
    if not protocol["controls"]["acceptance_standard"].strip():
        raise ReuseProtocolError("both arms share one written acceptance standard")
    taxonomy.assert_no_plaintext_credentials(protocol)


def subject_entry(protocol: dict[str, Any], subject_id: str) -> dict[str, Any]:
    """The frozen subject reference of one participant, or refuse."""

    roles = protocol["roles"]
    for entry in (roles["original_author"], *roles["peers"]):
        if entry["subject_id"] == subject_id:
            return entry
    raise ReuseProtocolError(f"subject {subject_id!r} is neither the original author nor a declared peer")


def pin_candidate_skill(
    *, ref_type: str, ref_id: str, name: str, resolved_digest: str, version: str | None = None
) -> dict[str, Any]:
    """One frozen candidate Skill version for the protocol."""

    pin = {
        "ref_type": ref_type,
        "ref_id": ref_id,
        "name": name,
        "resolved_digest": resolved_digest,
        "version": version,
    }
    if not (name and resolved_digest):
        raise ReuseProtocolError("a candidate skill pin needs a name and a resolution digest")
    return pin


async def pin_from_registry(db: Any, ref_type: str, ref_id: str, *, version: str | None = None) -> dict[str, Any]:
    """Pin a candidate Skill through the real ``SkillRegistry`` resolution.

    The registry resolves the live row; the digest freezes exactly what the
    resolution returned, so later edits never silently change the compared
    candidate.
    """

    from hecate.tools.skill_registry.registry import SkillRegistry
    from hecate.tools.skill_registry.types import SkillRef, SkillRefType

    ref = SkillRef(SkillRefType(ref_type), ref_id)
    resolved = (await SkillRegistry(db).resolve([ref]))[0]
    digest = hashlib.sha256(
        json.dumps(
            {
                "name": resolved.name,
                "description": resolved.description,
                "source": str(resolved.source),
                "parameters": resolved.parameters,
                "metadata": resolved.metadata,
            },
            sort_keys=True,
            ensure_ascii=False,
            default=str,
        ).encode("utf-8")
    ).hexdigest()
    return pin_candidate_skill(
        ref_type=ref_type, ref_id=str(ref.ref_id), name=resolved.name, resolved_digest=digest, version=version
    )


def record_outcome(
    *,
    protocol: dict[str, Any],
    subject_id: str,
    arm: str,
    case_id: str,
    delivery_quality: dict[str, Any],
    manual_time_ms: int | None,
    help_requests: dict[str, Any],
    status: str = "recorded",
    evidence_source: str = taxonomy.DETERMINISTIC_INJECTION,
    skill_pin: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build one validated subject/case/arm outcome record."""

    validate_protocol(protocol)
    entry = subject_entry(protocol, subject_id)
    is_author = subject_id == protocol["roles"]["original_author"]["subject_id"]
    if arm not in ARMS:
        raise ReuseProtocolError(f"unknown arm {arm!r}")
    if case_id not in {case["case_id"] for case in protocol["cases"]}:
        raise ReuseProtocolError(f"case {case_id!r} is outside the protocol")
    record = {
        "kind": "cross_person_skill_reuse_record",
        "record_version": RECORD_VERSION,
        "protocol_digest": protocol_digest(protocol),
        "subject": {
            "subject_id": subject_id,
            "role": "original_author" if is_author else "peer",
            "is_original_author": is_author,
            "role_reference": entry["role_reference"],
            "authority_reference": entry["authority_reference"],
        },
        "arm": arm,
        "case_id": case_id,
        "skill_pin": skill_pin,
        "status": status,
        "evidence_source": evidence_source,
        "delivery_quality": delivery_quality,
        "manual_time_ms": manual_time_ms,
        "help_requests": help_requests,
    }
    _validate_outcome(record, protocol, digest=record["protocol_digest"])
    return record


def _validate_outcome(record: dict[str, Any], protocol: dict[str, Any], *, digest: str) -> None:
    Draft202012Validator(RECORD_SCHEMA).validate(record)
    if record["protocol_digest"] != digest:
        raise ReuseProtocolError("a record from another protocol cannot enter this summary")
    subject = record["subject"]
    entry = subject_entry(protocol, subject["subject_id"])
    is_author = subject["subject_id"] == protocol["roles"]["original_author"]["subject_id"]
    if subject["is_original_author"] != is_author or subject["role"] != ("original_author" if is_author else "peer"):
        raise ReuseProtocolError("subject role disagrees with the protocol")
    # The de-identified references are the verifiable frozen conditions: a
    # record whose same-role or own-authority reference deviates never
    # enters this comparison group.
    if subject["role_reference"] != entry["role_reference"]:
        raise ReuseProtocolError("record role reference deviates from the frozen same-role condition")
    if subject["authority_reference"] != entry["authority_reference"]:
        raise ReuseProtocolError("record authority reference deviates from the participant's frozen own authority")
    if record["case_id"] not in {case["case_id"] for case in protocol["cases"]}:
        raise ReuseProtocolError("case is outside the protocol")
    if record["arm"] == "candidate_skill" and record.get("skill_pin") not in protocol["candidate_skills"]:
        raise ReuseProtocolError("candidate_skill outcomes must name the pinned skill version")


def unverified_outcome(
    *,
    protocol: dict[str, Any],
    subject_id: str,
    arm: str,
    case_id: str,
    reason: str,
    skill_pin: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """An explicit ``unverified / 待验证`` outcome — never a zero-filled guess."""

    return record_outcome(
        protocol=protocol,
        subject_id=subject_id,
        arm=arm,
        case_id=case_id,
        delivery_quality={"acceptance_passed": None, "score": None},
        manual_time_ms=None,
        help_requests={"count": None, "reasons": [f"unverified: {reason}"]},
        status=UNVERIFIED,
        evidence_source=taxonomy.CONTROLLED_SERVICE_SIMULATION,
        skill_pin=skill_pin
        if skill_pin is not None
        else (protocol["candidate_skills"][0] if arm == "candidate_skill" else None),
    )


def _arm_summary(records: list[dict[str, Any]]) -> dict[str, Any]:
    recorded = [record for record in records if record["status"] == "recorded"]
    passed = [record for record in recorded if record["delivery_quality"]["acceptance_passed"] is True]
    scores = [
        record["delivery_quality"]["score"] for record in recorded if record["delivery_quality"]["score"] is not None
    ]
    times = [record["manual_time_ms"] for record in recorded if type(record["manual_time_ms"]) is int]
    helps = [record["help_requests"]["count"] for record in recorded if type(record["help_requests"]["count"]) is int]
    reasons = [reason for record in recorded for reason in record["help_requests"]["reasons"]]

    def _measured(values: list[bool]) -> dict[str, int]:
        return {"measured": sum(values), "missing": len(values) - sum(values)}

    return {
        "records": len(records),
        "recorded": len(recorded),
        "unverified": len(records) - len(recorded),
        "acceptance_passed": len(passed),
        "acceptance_pass_rate": (len(passed) / len(recorded)) if recorded else None,
        "quality_score_mean": (sum(scores) / len(scores)) if scores else None,
        "manual_time_ms_total": sum(times) if times else None,
        "help_requests_total": sum(helps) if helps else None,
        "help_reasons": sorted(set(reasons)),
        # Measured and missing measurements are counted apart: a missing
        # measurement is never read as a measured zero.
        "measurements": {
            "delivery_quality": _measured(
                [record["delivery_quality"]["acceptance_passed"] is not None for record in records]
            ),
            "manual_time_ms": _measured([type(record["manual_time_ms"]) is int for record in records]),
            "help_requests": _measured([type(record["help_requests"]["count"]) is int for record in records]),
        },
    }


def summarize(records: list[dict[str, Any]], *, protocol: dict[str, Any]) -> dict[str, Any]:
    """Aggregate the comparison; missing measurements stay explicitly unknown."""

    validate_protocol(protocol)
    digest = protocol_digest(protocol)
    seen: set[tuple[str, str, str]] = set()
    for record in records:
        _validate_outcome(record, protocol, digest=digest)
        key = (record["subject"]["subject_id"], record["arm"], record["case_id"])
        if key in seen:
            raise ReuseProtocolError(f"duplicate outcome for subject {key[0]!r}, arm {key[1]!r}, case {key[2]!r}")
        seen.add(key)
    by_arm = {arm: [record for record in records if record["arm"] == arm] for arm in ARMS}
    peers = protocol["roles"]["peers"]
    peer_ids = {peer["subject_id"] for peer in peers}
    peer_records = [record for record in records if record["subject"]["subject_id"] in peer_ids]
    return {
        "_meta": {
            "kind": "cross_person_skill_reuse_summary",
            "summary_version": SUMMARY_VERSION,
            "protocol_digest": digest,
            "recorded_at": datetime.now(UTC).isoformat(),
            "evidence_taxonomy": taxonomy.TAXONOMY_VERSION,
        },
        "arms": {arm: _arm_summary(bucket) if bucket else None for arm, bucket in by_arm.items()},
        "peer_participation": {
            "peers_declared": len(peers),
            "peers_recorded": len(
                {record["subject"]["subject_id"] for record in peer_records if record["status"] == "recorded"}
            ),
            "note": "non-author peers use their own authority under the frozen controls",
        },
        "unverified": [
            {"subject_id": record["subject"]["subject_id"], "case_id": record["case_id"], "arm": record["arm"]}
            for record in records
            if record["status"] != "recorded"
        ],
        "records": records,
    }


def write_json(value: dict[str, Any], path: Path) -> Path:
    """Write one immutable machine-readable record."""

    taxonomy.assert_no_stub_certification(value)
    taxonomy.assert_no_plaintext_credentials(value)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as handle:
        handle.write(json.dumps(value, indent=2, ensure_ascii=False, default=str).encode("utf-8"))
    return path


def import_records(records: list[dict[str, Any]], *, protocol: dict[str, Any]) -> list[dict[str, Any]]:
    """Validate collected outcome records and pad every uncovered slot.

    Each imported record must satisfy the frozen protocol (digest,
    subject membership, de-identified references, the pinned candidate
    skill). Duplicate ``(subject_id, arm, case_id)`` slots are refused —
    the same subject, case and arm can never be counted twice into an
    average. Slots the collection never covered are appended as explicit
    ``unverified`` outcomes, never as zero-filled guesses.
    """

    validate_protocol(protocol)
    digest = protocol_digest(protocol)
    seen: set[tuple[str, str, str]] = set()
    for record in records:
        _validate_outcome(record, protocol, digest=digest)
        key = (record["subject"]["subject_id"], record["arm"], record["case_id"])
        if key in seen:
            raise ReuseProtocolError(f"duplicate outcome for subject {key[0]!r}, arm {key[1]!r}, case {key[2]!r}")
        seen.add(key)
    padded = list(records)
    subject_ids = [
        protocol["roles"]["original_author"]["subject_id"],
        *(peer["subject_id"] for peer in protocol["roles"]["peers"]),
    ]
    for subject_id in subject_ids:
        for arm in ARMS:
            for case in protocol["cases"]:
                if (subject_id, arm, case["case_id"]) in seen:
                    continue
                padded.append(
                    unverified_outcome(
                        protocol=protocol,
                        subject_id=subject_id,
                        arm=arm,
                        case_id=case["case_id"],
                        reason="the imported collection carries no measurement for this slot",
                    )
                )
    return padded


def rerun_entry(
    protocol_path: Path | None = None,
    out_dir: Path | None = None,
    records_path: Path | None = None,
) -> Path:
    """One-click rerun entry: emit the record skeleton with unverified markers.

    Real subjects, authorized samples and model keys are operator-supplied;
    until they are, every measurement slot is explicitly ``unverified``.
    With ``records_path`` the entry validates a collected outcome array
    against the protocol, pads its uncovered slots as ``unverified`` and
    aggregates the summary from the real measurements.
    """

    protocol = json.loads(Path(protocol_path).read_text(encoding="utf-8")) if protocol_path else DEMO_PROTOCOL
    validate_protocol(protocol)
    out_dir = Path(out_dir or Path("tests/scenarios/baselines"))
    digest = protocol_digest(protocol)
    if records_path is None:
        records = [
            unverified_outcome(
                protocol=protocol,
                subject_id=subject_id,
                arm=arm,
                case_id=case["case_id"],
                reason="real peers, authorized samples or a strong-model key are not provisioned locally",
            )
            for subject_id in [
                protocol["roles"]["original_author"]["subject_id"],
                *(peer["subject_id"] for peer in protocol["roles"]["peers"]),
            ]
            for arm in ARMS
            for case in protocol["cases"]
        ]
    else:
        imported = json.loads(Path(records_path).read_text(encoding="utf-8"))
        if not isinstance(imported, list):
            raise ReuseProtocolError("the records file must hold a JSON array of outcome records")
        records = import_records(imported, protocol=protocol)
    summary = summarize(records, protocol=protocol)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    unique = uuid.uuid4().hex[:6]
    return write_json(summary, out_dir / f"cross_person_skill_reuse_{digest[:12]}_{stamp}_{unique}.json")


# Offline deterministic protocol used by CI and the rerun entry; the case
# content is synthetic and never a business sample.
DEMO_PROTOCOL = build_protocol(
    candidate_skills=[
        pin_candidate_skill(
            ref_type="skill",
            ref_id="inventory-reorder",
            name="inventory-reorder",
            resolved_digest=hashlib.sha256(b"inventory-reorder-candidate-v1").hexdigest(),
            version="candidate-v1",
        )
    ],
    cases=[
        {"case_id": "case-band-a-1", "difficulty_band": "A", "seen_before": False},
        {"case_id": "case-band-b-1", "difficulty_band": "B", "seen_before": False},
        {"case_id": "case-band-b-2", "difficulty_band": "B", "seen_before": False},
    ],
    original_author={
        "subject_id": "author-1",
        "role_reference": deidentified_ref("role", "demo-role-cohort"),
        "authority_reference": deidentified_ref("authority", "demo-author-authority"),
    },
    peers=[
        {
            "subject_id": "peer-1",
            "role_reference": deidentified_ref("role", "demo-role-cohort"),
            "authority_reference": deidentified_ref("authority", "demo-peer-1-authority"),
        },
        {
            "subject_id": "peer-2",
            "role_reference": deidentified_ref("role", "demo-role-cohort"),
            "authority_reference": deidentified_ref("authority", "demo-peer-2-authority"),
        },
    ],
    controls={
        "model_config": None,
        "tools": ["query_inventory", "submit_inventory_update"],
        "acceptance_standard": (
            "delivery passes the frozen five-dimension delivery rubric with exactly one sourced write"
        ),
        "permissions": {"max_grantable_scope": ["inventory:read", "inventory:write"]},
    },
)


def main(argv: list[str] | None = None) -> Path:
    """CLI: write the machine-readable unverified record skeleton, or
    aggregate a collected outcome file against the protocol."""

    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--protocol", default=None, help="path to a protocol JSON document")
    parser.add_argument("--out-dir", default=None, help="directory for the summary record")
    parser.add_argument(
        "--records",
        default=None,
        help="path to a JSON array of collected outcome records to import",
    )
    args = parser.parse_args(argv)
    return rerun_entry(
        Path(args.protocol) if args.protocol else None,
        Path(args.out_dir) if args.out_dir else None,
        Path(args.records) if args.records else None,
    )


if __name__ == "__main__":
    main()
