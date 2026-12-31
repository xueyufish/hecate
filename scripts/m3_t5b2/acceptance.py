"""Joint acceptance matrix and the final verdict of the controlled rehearsals.

The verdict never folds a skipped, missing, crashed or contradicted check into
``passed``. Synthetic negative rows only prove that the classifier reports the
expected anomaly; they are excluded from real rehearsal statistics.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import cast

EXECUTION = "tests/test_execution/"
SCENARIOS = "tests/scenarios/"
ENTERPRISE = "tests/test_enterprise/"
OPS = "tests/test_ops/"
PG = EXECUTION + "test_m3_t5b2_postgres.py"
BASELINE_PG = EXECUTION + "test_m3_t2_postgres.py"
S02 = EXECUTION + "test_m2_t5_r1_artifact_transport.py"
JOINT_RECOVERY = SCENARIOS + "test_m3_t5b2_joint_recovery.py"
JOINT_ISOLATION = SCENARIOS + "test_m3_t5b2_joint_isolation.py"
JOINT_ARTIFACT = SCENARIOS + "test_m3_t5b2_joint_artifact.py"
JOINT_REFERENCE = SCENARIOS + "test_m3_t5b2_integrated.py"
RUNNER = SCENARIOS + "test_runner_managed_skill_gateway.py"
RESTORE = JOINT_REFERENCE + "::test_reference_restore_keeps_revocation_budget_and_actions"

# Environment groups: each key names the variables its targets need. The dict order is
# the execution order: the container-timing-sensitive runner group runs first on a quiet
# host, the timing-sensitive PostgreSQL group follows, and the reference deployments whose
# volume teardown keeps the Docker daemon busy run last.
GROUPS: dict[str, tuple[str, ...]] = {
    "tooling": (),
    "runner": ("HECATE_TEST_ISOLATED_RUNNER_IMAGE",),
    "identity": ("HECATE_M3_T3_POSTGRES_URL",),
    "quota": ("HECATE_M3_T5B1_POSTGRES_URL",),
    "step6": ("HECATE_STEP6_POSTGRES_URL",),
    "reference-a": ("HECATE_M3_T5A_TEST_IMAGE",),
    "reference-b": ("HECATE_M2_T5_R1_JOINT_IMAGE",),
    "reference-c": ("HECATE_M3_T5B1_JOINT_IMAGE",),
    "reference-d": ("HECATE_M3_T5B2_JOINT_IMAGE",),
}
# Pause between groups so a previous group's containers and volumes are gone before the next starts.
SETTLE_SECONDS = 20
# Groups that need an external integration environment; without any of them the joint acceptance
# cannot start, even though the component group still runs on its own.
EXTERNAL = frozenset(group for group, names in GROUPS.items() if names)

TARGETS: dict[str, tuple[str, ...]] = {
    "tooling": (
        EXECUTION + "test_m3_t5b2_timeline.py",
        EXECUTION + "test_m3_t5b2_evidence.py",
        EXECUTION + "test_m3_t5b2_reconciliation.py",
        EXECUTION + "test_m3_t5b2_acceptance.py",
        S02,
        JOINT_ARTIFACT,
        OPS + "test_budget_reservations.py",
        OPS + "test_m3_t5b1_budget_concurrency.py",
        OPS + "test_m3_t5b1_settlement_target.py",
        OPS + "test_m3_t5b1_late_settlement.py",
        EXECUTION + "test_m3_t5b1_s02_metering.py",
    ),
    "step6": (
        PG,
        BASELINE_PG,
        EXECUTION + "test_m3_t2_wake_authorization.py",
        JOINT_RECOVERY,
        JOINT_ISOLATION,
    ),
    "identity": (
        EXECUTION + "test_m3_t3_principal_status.py",
        ENTERPRISE + "test_m3_t3_scim_enrollment.py",
        ENTERPRISE + "test_m3_t3_scim_freshness.py",
        ENTERPRISE + "test_m3_t3_scim_restrictions.py",
        EXECUTION + "test_m3_t3_identity_postgres.py",
    ),
    "quota": (
        SCENARIOS + "test_m3_t5b1_quota_postgres.py",
        SCENARIOS + "test_m3_t5b1_settlement_postgres.py",
        SCENARIOS + "test_m3_t5b1_late_settlement_postgres.py",
        SCENARIOS + "test_m3_t5b1_noisy_neighbor.py",
        SCENARIOS + "test_m3_t5b1_pool_recovery.py",
        SCENARIOS + "test_m3_t5b1_publication_contention.py",
    ),
    "reference-a": (SCENARIOS + "test_m3_t5a_recovery.py",),
    "reference-b": (SCENARIOS + "test_m2_t5_r1_recovery_integration.py",),
    "reference-c": (SCENARIOS + "test_m3_t5b1_s02_recovery.py",),
    "reference-d": (JOINT_REFERENCE,),
    "runner": (RUNNER,),
}

VIOLATIONS = {
    "duplicate_dispatch": "duplicate_dispatch_count",
    "duplicate_effect": "duplicate_effect_count",
    "unauthorized_dispatch": "unauthorized_dispatch_count",
    "duplicate_approval_consumption": "duplicate_approval_consumptions",
    "unapproved_dispatch": "unapproved_dispatch_count",
}
RECONCILIATION_COUNTS = (
    "approval_check_attempts",
    "approval_consumptions",
    "dispatcher_starts",
    "dispatch_attempts",
    "downstream_requests",
    "downstream_commits",
    "duplicate_dispatch_count",
    "duplicate_effect_count",
    "unauthorized_dispatch_count",
    "duplicate_approval_consumptions",
    "unapproved_dispatch_count",
    "propagation_dispatches",
)


@dataclass(frozen=True)
class Requirement:
    """One acceptance code, the behaviour it proves and the cases that must pass."""

    code: str
    expectation: str
    cases: tuple[str, ...]


def _codes(first: int, last: int) -> list[str]:
    return [f"JD{number:02d}" for number in range(first, last + 1)]


def _latency(loads: str, *subjects: str, scim: bool = False) -> tuple[str, ...]:
    """Latency cases for every load digit and subject; pytest ids are lower case."""
    cases = [f"{PG}::test_revocation_latency[l{digit}-{subject}]" for digit in loads for subject in subjects]
    return (*cases, f"{PG}::test_revocation_latency[l1-sponsor-scim]") if scim else tuple(cases)


def _s02(mode: str, *harness: str) -> tuple[str, ...]:
    return tuple(f"{S02}::test_projected_write_never_replays_the_original_effect[{flag}-{mode}]" for flag in harness)


def _matrix() -> tuple[Requirement, ...]:
    subjects = ("principal", "sponsor", "initiator")
    return (
        Requirement(
            "JD01",
            "Agent A reference deployment runs the revocation rehearsal tool",
            (JOINT_REFERENCE + "::test_reference_deployment_runs_rehearsal_tool",),
        ),
        *(
            Requirement(code, expectation, (RESTORE,))
            for code, expectation in zip(
                _codes(2, 8),
                (
                    "Pre-revocation identity bindings and action facts are backed up",
                    "Restored Principal, Sponsor and Initiator bindings are verifiable",
                    "No protected business dispatch while the restore is paused",
                    "An existing Kill Switch keeps blocking after the restore",
                    "A succeeded action is not dispatched again after the restore",
                    "The original pending_reconciliation action stays queryable after the restore",
                    "Restored authorization follows current facts, not the historical snapshot",
                ),
                strict=True,
            )
        ),
        Requirement(
            "JD09",
            "Chat-produced Artifact: REST read is re-judged after revocation",
            (f"{S02}::test_rest_reads_the_chat_artifact_after_durable_retrieval[revoke]",),
        ),
        Requirement(
            "JD10",
            "REST-produced Artifact: Chat read is re-judged after revocation",
            (JOINT_ARTIFACT + "::test_rest_artifact_chat_read_rejudged_after_revocation",),
        ),
        Requirement(
            "JD11",
            "Child Run created before revocation is re-verified at execution",
            (
                f"{S02}::test_agent_child_retains_the_accepted_reference_outside_prompt_text[child]",
                f"{PG}::test_child_callback_rechecks_revoked_parent",
            ),
        ),
        Requirement(
            "JD12",
            "Revocation between the read and write segments stops unauthorized egress",
            (
                f"{S02}::test_agent_child_retains_the_accepted_reference_outside_prompt_text[return]",
                *_s02("checkpoint_revoked", "True"),
            ),
        ),
        Requirement(
            "JD13",
            "Narrowed Artifact source authorization forbids over-scope release",
            (
                f"{S02}::test_rest_reads_the_chat_artifact_after_durable_retrieval[release-drift]",
                f"{S02}::test_rest_reads_the_chat_artifact_after_durable_retrieval[revoke]",
            ),
        ),
        Requirement(
            "JD14",
            "Historical protected Offload and receipts do not widen after the restore",
            (SCENARIOS + "test_m2_t5_r1_recovery_integration.py::test_joint_artifact_recovery",),
        ),
        Requirement(
            "JD15",
            "Changed recipient or object re-judges revocation and approval by current rules",
            (
                f"{PG}::test_s06_approval_rejects_changed_object_or_recipient[sku-different-order]",
                f"{PG}::test_s06_approval_rejects_changed_object_or_recipient[recipient-different-receiver]",
                *_s02("account_refused", "True"),
            ),
        ),
        Requirement(
            "JD16",
            "A refused release or replay never changes the original settled fact",
            (*_s02("accept", "False", "True"), *_s02("lose_receipt", "False", "True")),
        ),
        Requirement("JD17", "Revocation propagation baseline without extra load", _latency("1", *subjects, scim=True)),
        Requirement("JD18", "Normal tenant latency stays measurable next to a hot tenant", _latency("23", *subjects)),
        Requirement("JD19", "Connection-pool contention never yields a false allow", _latency("4", *subjects)),
        Requirement("JD20", "A revoked identity stays restricted after the pool recovers", _latency("46", *subjects)),
        Requirement(
            "JD21",
            "Real model consumption before revocation is preserved",
            (f"{JOINT_RECOVERY}::test_pre_revocation_model_consumption_is_preserved",),
        ),
        Requirement(
            "JD22",
            "A refused new model request produces no consumption",
            tuple(
                f"{JOINT_RECOVERY}::test_post_revocation_model_request_has_no_consumption[{subject}]"
                for subject in ("principal", "sponsor")
            ),
        ),
        Requirement(
            "JD23",
            "unknown_hold and pending_reconciliation stay apart",
            (f"{JOINT_RECOVERY}::test_unknown_hold_and_pending_reconciliation_are_kept_apart",),
        ),
        Requirement(
            "JD24",
            "Takeover causes no duplicate dispatch or settlement",
            tuple(
                f"{JOINT_RECOVERY}::test_takeover_has_no_duplicate_dispatch_or_settlement[{subject}]"
                for subject in subjects
            ),
        ),
        *(
            Requirement(
                code,
                expectation,
                tuple(
                    f"{JOINT_RECOVERY}::test_jd26_receipt_loss_takeover[{subject}]"
                    for subject in (*subjects, "directory")
                ),
            )
            for code, expectation in (
                ("JD25", "Skill, approval, controlled write and identity timeline correlate"),
                ("JD26", "Write, lost receipt, exit, revocation and takeover close the loop"),
                ("JD27", "The original action stays pending without a duplicated write"),
            )
        ),
        Requirement(
            "JD28",
            "Identity restoration never re-dispatches the original pending action",
            tuple(
                f"{JOINT_RECOVERY}::test_identity_restore_does_not_redispatch[{subject}]"
                for subject in ("sponsor", "initiator", "directory")
            ),
        ),
        Requirement(
            "JD29",
            "Identity, budget, Artifact and reconciliation stay isolated under multi-tenant load",
            (JOINT_ISOLATION + "::test_same_local_identifiers_stay_isolated",),
        ),
        Requirement(
            "JD30",
            "Revocation, budget and action state are verified together after the restore",
            (RESTORE,),
        ),
        Requirement(
            "JD31",
            "Redacted reports share one correlation and explain their counts",
            (EXECUTION + "test_m3_t5b2_acceptance.py::test_reports_explain_each_other",),
        ),
        Requirement(
            "JD32",
            "Four-way affected regressions pass in the integrated tree",
            (
                SCENARIOS + "test_m3_t5a_recovery.py::test_reference_rehearsal_in_docker",
                SCENARIOS + "test_m2_t5_r1_recovery_integration.py::test_joint_artifact_recovery",
                SCENARIOS + "test_m3_t5b1_s02_recovery.py::test_concurrent_tenants_after_reference_restore",
                S02,
                EXECUTION + "test_m3_t5b1_s02_metering.py",
                OPS + "test_budget_reservations.py",
                OPS + "test_m3_t5b1_late_settlement.py",
                SCENARIOS + "test_m3_t5b1_late_settlement_postgres.py",
                RUNNER,
            ),
        ),
    )


MATRIX: tuple[Requirement, ...] = _matrix()
REQUIRED_CODES: tuple[str, ...] = tuple(requirement.code for requirement in MATRIX)
# Codes owned by this tool must also carry the assertion evidence their own tests record.
RECORDED_CODES = frozenset(
    {*(f"JD{number:02d}" for number in range(1, 9)), "JD10", *(f"JD{number:02d}" for number in range(21, 32))}
)


@dataclass(frozen=True)
class Verdict:
    """Final status with fixed reason categories and per-code matrix outcomes."""

    status: str
    reasons: tuple[str, ...]
    matrix: dict[str, str]
    details: dict[str, tuple[str, ...]]


_SEVERITY = {"passed": 0, "skipped": 1, "xfail": 1, "no_evidence": 2, "missing": 3, "failed": 4}


def missing_environment(env: Mapping[str, str], groups: Iterable[str] = tuple(GROUPS)) -> dict[str, tuple[str, ...]]:
    """Name the variables each group still needs; an empty tuple means ready."""
    return {group: tuple(name for name in GROUPS[group] if not env.get(name)) for group in groups}


def real_rows(rows: Iterable[Mapping[str, object]]) -> list[Mapping[str, object]]:
    """Drop synthetic negative samples from rehearsal statistics."""
    return [row for row in rows if not row.get("synthetic")]


def case_outcomes(checks: Iterable[Mapping[str, object]]) -> dict[str, str]:
    """Reduce check rows to one outcome per case; the worst phase wins."""
    outcomes: dict[str, str] = {}
    for row in checks:
        case = str(row["case"])
        result = str(row["result"])
        current = outcomes.get(case)
        if current is None or (current == "passed" and result != "passed"):
            outcomes[case] = result
    return outcomes


def evidence_missing(row: Mapping[str, object]) -> bool:
    """A declared contract or a recorded binding must carry every required count."""
    required = ["dispatch_attempts", "downstream_requests", "downstream_commits"]
    if row.get("approval_contract", "unknown") != "unknown":
        required += ["approval_check_attempts", "approval_consumptions"]
    return any(row.get(key) is None for key in required)


def _case_state(outcomes: Mapping[str, str], case: str) -> str:
    """Resolve one required case; a bare file path requires every collected case of that file."""
    if "::" in case:
        return outcomes.get(case, "missing")
    states = [state for key, state in outcomes.items() if key.split("::", 1)[0] == case]
    if not states:
        return "missing"
    for state in ("failed", "skipped", "xfail"):
        if state in states:
            return state
    return "passed"


def count_evidence(rows: Iterable[Mapping[str, object]], *keys: str) -> dict[str, dict[str, int | None]]:
    """Sum observed values and keep unknown samples apart from confirmed zeros."""
    totals = {}
    for key in keys:
        values = [row[key] for row in rows if row.get(key) is not None]
        totals[key] = {
            "observed_samples": len(values),
            "unknown_samples": len(rows) - len(values),
            "total": sum(values) if values else None,
        }
    return totals


def reconciliation_reasons(rows: Iterable[Mapping[str, object]]) -> tuple[str, ...]:
    """Confirmed violations, missing evidence and unexplained counts block acceptance."""
    reasons: Counter[str] = Counter()
    for row in real_rows(rows):
        findings = set(cast("Iterable[str]", row.get("findings") or ()))
        for finding in (*VIOLATIONS, "evidence_conflict"):
            if finding in findings:
                reasons[finding] += 1
        if findings == {"unverified"}:
            reasons["unverified_reconciliation"] += 1
        if evidence_missing(row):
            reasons["reconciliation_evidence_missing"] += 1
        if row.get("takeover_verified") is not True:
            reasons["takeover_unverified"] += 1
        for finding, count in VIOLATIONS.items():
            if (finding in findings) != bool(row.get(count)):
                reasons["report_inconsistent"] += 1
        if "matched" in findings and any(row.get(count) for count in VIOLATIONS.values()):
            reasons["report_inconsistent"] += 1
    return tuple(sorted(reasons))


def approval_race_reasons(rows: Iterable[Mapping[str, object]]) -> tuple[str, ...]:
    """A race must show two contenders, one committed consumption and one dispatch."""
    reasons: set[str] = set()
    for row in real_rows(rows):
        if row.get("approval_consumptions") is None:
            reasons.add("reconciliation_evidence_missing")
        if row.get("approval_consumptions") != 1 or row.get("dispatch_attempts") != 1:
            reasons.add("duplicate_approval_consumption")
        contenders = row.get("contenders")
        if not isinstance(contenders, int) or contenders < 2:
            reasons.add("approval_race_violation")
    return tuple(sorted(reasons))


def evaluate_round(
    *,
    exit_code: int | None,
    reason: str | None,
    checks: Iterable[Mapping[str, object]],
    reconciliation: Iterable[Mapping[str, object]],
    approval_races: Iterable[Mapping[str, object]],
    required: Iterable[Requirement] = (),
    joint: Iterable[Mapping[str, object]] = (),
) -> dict:
    """Judge one round: process outcome, test outcomes, violations and matrix coverage."""
    reasons: set[str] = set()
    if exit_code is None or reason == "round_timeout":
        reasons.add("round_timeout")
    elif exit_code:
        if exit_code < 0:
            reasons.add("process_crashed")
        else:
            reasons.add("pytest_failed")
    rows = list(checks)
    outcomes = case_outcomes(rows)
    if not rows:
        reasons.add("checks_missing")
    if "skipped" in outcomes.values():
        reasons.add("skipped_test")
    if "xfail" in outcomes.values():
        reasons.add("expected_failure_pending")
    if "failed" in outcomes.values():
        reasons.add("failed_test")
    if "passed" not in outcomes.values():
        reasons.add("no_passed_checks")
    reasons.update(reconciliation_reasons(reconciliation))
    reasons.update(approval_race_reasons(approval_races))
    matrix: dict[str, str] = {}
    details: dict[str, tuple[str, ...]] = {}
    recorded = {str(row.get("code")) for row in joint if row.get("passed") is True}
    for requirement in required:
        states = [_case_state(outcomes, case) for case in requirement.cases]
        if any(state == "failed" for state in states):
            matrix[requirement.code] = "failed"
        elif any(state == "skipped" for state in states):
            matrix[requirement.code] = "skipped"
        elif any(state == "xfail" for state in states):
            matrix[requirement.code] = "xfail"
        elif any(state == "missing" for state in states):
            matrix[requirement.code] = "missing"
        else:
            matrix[requirement.code] = "passed"
        if requirement.code in RECORDED_CODES and requirement.code not in recorded:
            # Codes owned by this tool must also carry their own recorded assertion evidence.
            matrix[requirement.code] = (
                matrix[requirement.code] if matrix[requirement.code] != "passed" else "no_evidence"
            )
        if matrix[requirement.code] != "passed":
            details[requirement.code] = tuple(
                f"{case.split('::', 1)[-1]}:{state}"
                for case, state in zip(requirement.cases, states, strict=True)
                if state != "passed"
            ) or ("recorded_evidence_missing",)
    if any(state != "passed" for state in matrix.values()):
        reasons.add("jd_matrix_incomplete")
    return {
        "reasons": tuple(sorted(reasons)),
        "matrix": matrix,
        "details": details,
        "cases": dict(Counter(outcomes.values())),
    }


def evaluate_run(verdicts: Iterable[Mapping[str, object]], *, trees: Iterable[str], dirty: bool | None) -> Verdict:
    """Combine per-round verdicts; every round must pass on one clean tree."""
    reasons: set[str] = set()
    matrix: dict[str, str] = {}
    details: dict[str, tuple[str, ...]] = {}
    verdicts = list(verdicts)
    if not verdicts:
        reasons.add("rounds_missing")
    for verdict in verdicts:
        reasons.update(cast("Iterable[str]", verdict["reasons"]))
        for code, state in verdict["matrix"].items():
            current = matrix.get(code)
            if current is None or _SEVERITY[str(state)] > _SEVERITY[current]:
                matrix[code] = str(state)
                details[code] = tuple(verdict["details"].get(code, ()))
    if len(set(trees)) > 1:
        reasons.add("git_tree_mixed")
    if dirty:
        reasons.add("dirty_worktree")
    passed = not reasons and all(state == "passed" for state in matrix.values())
    return Verdict(
        "passed" if passed else "incomplete",
        tuple(sorted(reasons)),
        dict(sorted(matrix.items())),
        details,
    )


def render_markdown(verdict: Verdict, summary: Mapping[str, object], requirements: Iterable[Requirement]) -> str:
    """Human-readable joint acceptance with one line per code."""
    lines = [
        "# Joint acceptance",
        "",
        f"Run {summary['test_run_id']} · {verdict.status} · tree `{summary['git_tree']}`",
        "",
        f"Reasons: {', '.join(verdict.reasons) or 'none'}",
        "",
        "| Code | Status | Expectation | Missing |",
        "| --- | --- | --- | --- |",
    ]
    for requirement in requirements:
        missing = ", ".join(verdict.details.get(requirement.code, ())) or "-"
        state = verdict.matrix.get(requirement.code, "missing")
        lines.append(f"| {requirement.code} | {state} | {requirement.expectation} | {missing} |")
    return "\n".join(lines) + "\n"
