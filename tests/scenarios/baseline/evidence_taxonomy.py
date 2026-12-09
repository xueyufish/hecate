"""Evidence-source taxonomy for scenario records (M1-T5b).

Every recorded result must state which of exactly three evidence sources
produced it, and reports must never fold synthetic evidence into a
"scenario certified pass" verdict:

- ``controlled_service_simulation`` — synthetic stub business services or
  fixed scripts executed the observed behavior (including real-model runs
  over synthetic fixture samples, whose business side is a controlled
  simulation);
- ``deterministic_injection`` — a scripted / deterministic provider stand-in
  drove the model behavior (harness evidence only);
- ``real_model_authorized_sample`` — a real frontier model ran over an
  authorized real sample pack. This is the only certifying source.

Historical records keep their own rubric contract; every record written by
the M1-T5b collectors carries the taxonomy version and an explicit
``evidence_source`` label. ``assert_no_stub_certification`` is the schema
layer's guard: a report that claims certification from anything other than
``real_model_authorized_sample`` evidence is rejected before it is written.
"""

from __future__ import annotations

import re
from typing import Any

TAXONOMY_VERSION = "evidence-source-1"

CONTROLLED_SERVICE_SIMULATION = "controlled_service_simulation"
DETERMINISTIC_INJECTION = "deterministic_injection"
REAL_MODEL_AUTHORIZED_SAMPLE = "real_model_authorized_sample"

EVIDENCE_SOURCES = (
    CONTROLLED_SERVICE_SIMULATION,
    DETERMINISTIC_INJECTION,
    REAL_MODEL_AUTHORIZED_SAMPLE,
)

# Only real-model runs over authorized real samples may underwrite a
# certification claim; everything else is harness or simulation evidence.
CERTIFYING_SOURCES = (REAL_MODEL_AUTHORIZED_SAMPLE,)

SOURCE_NOTES = {
    CONTROLLED_SERVICE_SIMULATION: ("synthetic stub service or fixed-script evidence; never a certified scenario pass"),
    DETERMINISTIC_INJECTION: (
        "deterministic injected replies; harness and stop-classification evidence, never a real-model quality result"
    ),
    REAL_MODEL_AUTHORIZED_SAMPLE: (
        "real model over an authorized real sample pack; the only certifying evidence source"
    ),
}

# How a run's model behavior was produced.
MODEL_CALL_KINDS = ("real_model", "deterministic_injection", "fixed_script", "none")
# How the sample content was authorized.
SAMPLE_AUTHORIZATIONS = ("authorized_real_sample", "synthetic", "none")

_CREDENTIAL_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"ghp_[A-Za-z0-9]{20,}"),
    re.compile(r"Bearer\s+[A-Za-z0-9._-]{16,}"),
    re.compile(r"(?i)(api[_-]?key|secret|token|password)\s*[:=]\s*\S{8,}"),
)


class StubCertificationError(ValueError):
    """A report tried to pass synthetic evidence off as certification."""


class PlaintextCredentialError(ValueError):
    """A record attempted to carry credential material in clear text."""


def evidence_schema() -> dict[str, Any]:
    """JSON-schema fragment forcing an explicit evidence source label."""

    return {"enum": list(EVIDENCE_SOURCES)}


def classify(*, model_call: str, sample_authorization: str) -> str:
    """Classify one recorded sample from how it was produced.

    A run certifies only when a real model acted on an authorized real
    sample. Deterministic injected replies are harness evidence; fixed
    scripts, stub services and real-model runs over synthetic fixtures are
    controlled simulations of the business task.
    """

    if model_call not in MODEL_CALL_KINDS:
        raise ValueError(f"unknown model_call {model_call!r}; expected one of {MODEL_CALL_KINDS}")
    if sample_authorization not in SAMPLE_AUTHORIZATIONS:
        raise ValueError(
            f"unknown sample_authorization {sample_authorization!r}; expected one of {SAMPLE_AUTHORIZATIONS}"
        )
    if model_call == "deterministic_injection":
        return DETERMINISTIC_INJECTION
    if model_call == "real_model" and sample_authorization == "authorized_real_sample":
        return REAL_MODEL_AUTHORIZED_SAMPLE
    return CONTROLLED_SERVICE_SIMULATION


def run_evidence_source(run: dict[str, Any]) -> str:
    """Read (or honestly derive) one run's evidence source label.

    Records written by the M1-T5b collectors carry ``evidence_source``
    directly. Older run shapes are derived conservatively from their legacy
    ``source`` label plus the recorded sample authorization: a legacy
    ``real_model`` run never becomes ``real_model_authorized_sample``
    without an explicit ``authorized_real_sample`` declaration.
    """

    explicit = run.get("evidence_source")
    if explicit in EVIDENCE_SOURCES:
        return explicit
    if explicit is not None:
        raise StubCertificationError(f"unknown evidence_source {explicit!r}")
    legacy = run.get("source") or "deterministic_injection"
    if legacy == "deterministic_injection":
        return DETERMINISTIC_INJECTION
    if legacy == "real_model":
        sample = run.get("sample_authorization")
        return classify(
            model_call="real_model",
            sample_authorization=sample if sample in SAMPLE_AUTHORIZATIONS else "synthetic",
        )
    if legacy == "controlled_service_simulation":
        return CONTROLLED_SERVICE_SIMULATION
    raise StubCertificationError(f"cannot derive an evidence source from legacy source {legacy!r}")


def certification_block(runs: list[dict[str, Any]]) -> dict[str, Any]:
    """The honest certification verdict for a set of recorded runs.

    ``not_certified`` unless every certifying-source run exists, completed
    and passed; synthetic passes are counted but never certify anything.
    """

    by_source = {source: {"recorded": 0, "passed": 0} for source in EVIDENCE_SOURCES}
    certifying_run_failed = False
    for run in runs:
        source = run_evidence_source(run)
        if run.get("collection_error") is not None:
            certifying_run_failed |= source == REAL_MODEL_AUTHORIZED_SAMPLE
            continue
        by_source[source]["recorded"] += 1
        verdicts = [value for value in (run.get("summary") or {}).values() if isinstance(value, bool)]
        if verdicts and all(verdicts):
            by_source[source]["passed"] += 1
    certifying = by_source[REAL_MODEL_AUTHORIZED_SAMPLE]
    status = "not_certified"
    if not certifying_run_failed and certifying["recorded"] and certifying["recorded"] == certifying["passed"]:
        status = "certified_by_real_model_authorized_sample"
    return {
        "taxonomy_version": TAXONOMY_VERSION,
        "status": status,
        "basis": REAL_MODEL_AUTHORIZED_SAMPLE if status != "not_certified" else None,
        "by_evidence_source": by_source,
        "note": (
            "synthetic stub, fixed-script and deterministic-injection passes are never "
            "a scenario certification; only real_model_authorized_sample evidence certifies"
        ),
    }


def assert_no_stub_certification(report: dict[str, Any]) -> None:
    """Refuse reports that claim certification from synthetic evidence.

    Any ``certified`` / ``certified_pass`` style claim must name
    ``real_model_authorized_sample`` as its basis and only when such runs
    were recorded and passed. Everything else raises before the report can
    be written.
    """

    for claim in _certification_claims(report):
        basis = claim.get("basis")
        if claim.get("claim") is not True:
            continue
        if basis not in CERTIFYING_SOURCES:
            raise StubCertificationError(
                f"certification claimed from non-certifying evidence {basis!r}; "
                "synthetic stub and deterministic-injection results are never a certified pass"
            )
        recorded = claim.get("certifying_runs_recorded")
        passed = claim.get("certifying_runs_passed")
        if not (isinstance(recorded, int) and recorded > 0 and recorded == passed):
            raise StubCertificationError("certification claimed without passing real_model_authorized_sample runs")


def _certification_claims(report: dict[str, Any], path: str = "") -> list[dict[str, Any]]:
    """Walk a report and collect every certification-style claim.

    Both boolean claim keys (``certified``, ``certified_pass``, ...) and
    ``status: certified...`` verdicts count as certification claims; a
    ``not_certified`` status does not.
    """

    claims: list[dict[str, Any]] = []
    claim_keys = {"certified", "certified_pass", "scenario_certified", "certification_passed"}
    if isinstance(report, dict):
        for key, value in report.items():
            here = f"{path}.{key}" if path else key
            is_claim = (key in claim_keys and isinstance(value, bool)) or (
                key == "status" and isinstance(value, str) and value.startswith("certified")
            )
            if is_claim:
                claims.append(_claim(here, bool(value) if isinstance(value, bool) else True, report))
            claims.extend(_certification_claims(value, here))
    elif isinstance(report, list):
        for index, value in enumerate(report):
            claims.extend(_certification_claims(value, f"{path}[{index}]"))
    return claims


def _claim(path: str, claim: bool, report: dict[str, Any]) -> dict[str, Any]:
    recorded = report.get("certifying_runs_recorded")
    passed = report.get("certifying_runs_passed")
    if recorded is None and isinstance(report.get("by_evidence_source"), dict):
        bucket = report["by_evidence_source"].get(REAL_MODEL_AUTHORIZED_SAMPLE, {})
        if isinstance(bucket, dict):
            recorded = bucket.get("recorded")
            passed = bucket.get("passed")
    return {
        "path": path,
        "claim": claim,
        "basis": report.get("evidence_source") or report.get("basis"),
        "certifying_runs_recorded": recorded,
        "certifying_runs_passed": passed,
    }


def assert_no_plaintext_credentials(value: Any, *, path: str = "record") -> None:
    """Refuse any record subtree that carries credential material."""

    if isinstance(value, dict):
        for key, item in value.items():
            assert_no_plaintext_credentials(item, path=f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            assert_no_plaintext_credentials(item, path=f"{path}[{index}]")
    elif isinstance(value, str):
        for pattern in _CREDENTIAL_PATTERNS:
            if pattern.search(value):
                raise PlaintextCredentialError(f"credential material in clear text at {path}")
