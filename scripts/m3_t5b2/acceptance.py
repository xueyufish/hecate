"""Joint acceptance matrix and the final verdict of the controlled rehearsals.

The verdict never folds a skipped, missing, crashed or contradicted check into
``passed``. Synthetic negative rows only prove that the classifier reports the
expected anomaly; they are excluded from real rehearsal statistics.

Beyond its passing check, every scenario that must leave evidence is bound to
the rows it writes (``CASE_EVIDENCE``): the acceptance judges those rows per
round, inside the process scope that produced them, and a code stays without
evidence until every declared source, field and legal value is present.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import cast

from .evidence_contract import SOURCES as EVIDENCE_SOURCES
from .evidence_contract import Evidence, EvidenceStatus, alias_collisions, judge, linkage, scope_key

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
JOINT_SKILL_CHAIN = SCENARIOS + "test_m3_t5b2_joint_skill_chain.py"
JOINT_BUDGET_ATTEMPTS = SCENARIOS + "test_m3_t5b2_joint_budget_attempts.py"
ATTEMPTS = JOINT_BUDGET_ATTEMPTS + "::test_budget_attempts_stay_with_their_action"
RUNNER = SCENARIOS + "test_runner_managed_skill_gateway.py"
RESTORE = JOINT_REFERENCE + "::test_reference_restore_keeps_revocation_budget_and_actions"
COMPLETENESS = EXECUTION + "test_m3_t5b2_evidence_completeness.py"
SKILL_CHAIN = JOINT_SKILL_CHAIN + "::test_jd26_frozen_skill_chain_takeover"
RACE = PG + "::test_s06_approval_race_evidence"
SUBJECTS = ("principal", "sponsor", "initiator")
CHAIN_SUBJECTS = (*SUBJECTS, "directory")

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
        COMPLETENESS,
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
        JOINT_SKILL_CHAIN,
        JOINT_BUDGET_ATTEMPTS,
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


def _s02(mode: str, *harness: str) -> tuple[str, ...]:
    return tuple(f"{S02}::test_projected_write_never_replays_the_original_effect[{flag}-{mode}]" for flag in harness)


def _chain_cases() -> tuple[str, ...]:
    return tuple(f"{SKILL_CHAIN}[{subject}]" for subject in CHAIN_SUBJECTS)


# --- required evidence -------------------------------------------------------------------


def _joint(*facts: Mapping[str, object]) -> tuple[Evidence, ...]:
    """One joint-row specification per distinct fact set the code must record."""
    return tuple(Evidence("joint", label="joint", equal=dict(fact)) for fact in facts)


def _pending(*, label: str, budget: bool = False) -> Evidence:
    """A real bound action that stays pending with one write and one consumption."""
    required = (
        "action_alias",
        "takeover_verified",
        "original_worker_exited",
        "ledger",
        "receipt_status",
        "approval_contract",
        "approval_check_attempts",
        "approval_consumptions",
        "dispatcher_starts",
        "dispatch_attempts",
        "downstream_requests",
        "downstream_commits",
        "late_receipt_rejected",
        "projection_pending",
    )
    return Evidence(
        "reconciliation",
        label=label,
        required=(*required, "budget") if budget else required,
        equal={
            "takeover_verified": True,
            "original_worker_exited": True,
            "ledger": "pending_reconciliation",
            "approval_contract": "one_time",
            "approval_consumptions": 1,
            "dispatch_attempts": 1,
            "downstream_commits": 1,
            "late_receipt_rejected": True,
            "projection_pending": True,
            # Confirmed zeros after the revocation: no new dispatch, duplicate or unauthorized effect.
            "propagation_dispatches": 0,
            "duplicate_dispatch_count": 0,
            "duplicate_effect_count": 0,
            "unauthorized_dispatch_count": 0,
            "unapproved_dispatch_count": 0,
            "duplicate_approval_consumptions": 0,
        },
        minimum={"approval_check_attempts": 1, "dispatcher_starts": 1, "downstream_requests": 1},
        findings_allow=("pending_reconciliation",),
    )


def _crash_timeline(subject: str) -> Evidence:
    """The revocation of one bound action, observed from its commit to the reconciliation read."""
    directory = subject == "directory"
    return Evidence(
        "timeline",
        label="crash-timeline",
        required=("action_alias", "subject_kind", "metrics", "points.t0", "points.t1", "points.t2", "points.t6")
        if directory
        else ("action_alias", "subject_kind", "metrics", "points.t1", "points.t2", "points.t6"),
        equal={
            "scenario": "crash-recovery",
            "subject_kind": "sponsor" if directory else subject,
            "authority_source": "mock_directory"
            if directory
            else ("platform_principal_registry" if subject == "principal" else "membership_fault_injection"),
            "clock_quality": "same_host_monotonic",
        },
        # No wake or dispatch probe runs in the crash scenario: those points stay unknown by design.
        allow_unknown=("points.t3", "points.t4", "points.t5"),
    )


def _latency_timeline(load: str, subject: str, directory: bool) -> Evidence:
    """One propagation observation; an unavailable authority source keeps its denial unknown."""
    if load == "L5":
        # The probe never reaches the expected state while the source is unavailable: the
        # sample keeps the receipt and commit points and reports the held task, nothing else.
        return Evidence(
            "timeline",
            label="latency",
            required=("metrics", "points.t1", "points.t2", "wake_last_allowed", "dispatch_last_allowed"),
            equal={
                "scenario": "revocation",
                "load": load,
                "subject_kind": subject,
                "authority_source": "membership_fault_injection",
                "clock_quality": "same_host_monotonic",
                "probe_failure": None,
                "source_unavailable_held": True,
            },
            allow_unknown=("points.t3", "points.t4", "points.t5", "wake_window.milliseconds"),
        )
    return Evidence(
        "timeline",
        label="latency",
        required=(
            "metrics",
            "points.t1",
            "points.t2",
            "points.t3",
            "points.t4",
            "points.t5",
            "wake_last_allowed",
            "dispatch_last_allowed",
        )
        + (("points.t0",) if directory else ()),
        equal={
            "scenario": "revocation",
            "load": load,
            "subject_kind": "sponsor" if directory else subject,
            "authority_source": "mock_directory"
            if directory
            else ("platform_principal_registry" if subject == "principal" else "membership_fault_injection"),
            "clock_quality": "same_host_monotonic",
            "probe_failure": None,
        },
        minimum={"wake_window.milliseconds": 0, "dispatch_window.milliseconds": 0},
    )


def _chain_skill() -> Evidence:
    """Real frozen-Skill execution facts of one bound business action (``observations.*``)."""
    return Evidence(
        "skill",
        label="skill",
        required=(
            "observations.dispatcher_starts",
            "observations.restored_identity_redispatches",
            "observations.downstream_requests",
        ),
        equal={
            "observations.skill_executions": 1,
            "observations.frozen_version_pinned": True,
            "observations.frozen_version_executed": True,
            "observations.later_version_published": True,
            "observations.later_version_used": False,
            "observations.binding_verified": True,
            "observations.original_worker_exited": True,
            "observations.takeover_fencing": "higher",
            "observations.late_receipt_rejected": True,
            "observations.approval_consumptions": 1,
            "observations.dispatch_attempts": 1,
            "observations.downstream_commits": 1,
            "observations.restored_identity_redispatches": 0,
        },
        minimum={
            "observations.model_calls_in_chain": 1,
            "observations.chain_reservations": 1,
            "observations.approval_checks": 1,
        },
    )


# Facts each acceptance code's own joint row must carry (a fixed label is no proof).
JOINT_FACTS: dict[str, tuple[Mapping[str, object], ...]] = {
    "JD01": ({"exit_code": 0, "status": "passed", "identity": "inherited_from_environment"},),
    "JD02": ({"backed_up": True, "database_counts_equal": True, "bindings_fingerprinted": True},),
    "JD03": (
        {
            "fingerprints_match": True,
            "principal": "revoked",
            "sponsor_member_deleted": True,
            "initiator_member_deleted": True,
        },
    ),
    "JD04": ({"protected_dispatches_during_pause": 0},),
    "JD05": ({"freeze_preserved": True, "revoked_approval_refused": True, "duplicate_dispatches": 0},),
    "JD06": ({"succeeded_pending": False, "redispatches": 0, "duplicate_dispatches": 0},),
    "JD07": ({"pending_reconciliation": True, "queryable": True},),
    "JD08": ({"current_authority_revoked": "revoked", "narrowed_scopes": 0, "artifact_without_scope_refused": True},),
    "JD10": ({"produced_by": "rest", "read_surface": "chat", "allowed_before": 1, "denied_after": 1},),
    "JD15": ({"consumed": False, "violation": "approval_binding_invalid"},),
    "JD21": ({"reservations": 1, "settled": 1, "preserved": True},),
    "JD22": ({"new_reservations": 0, "executions": 0},),
    "JD23": (
        {"apart": True, "unknown_hold": 1, "pending_reconciliation": 1},
        {"late_unknown": "release_withdrawn", "released_and_held": 0},
    ),
    "JD24": ({"dispatch_attempts": 1, "downstream_commits": 1, "settlement": "idempotent_confirmed"},),
    "JD25": ({"skill_executions": 1, "frozen_version": "frozen_a", "timeline_linked": True, "dispatch_attempts": 1},),
    "JD26": (
        {
            "original_worker_exited": True,
            "takeover_fencing": "higher",
            "approval_consumptions": 1,
            "dispatch_attempts": 1,
            "downstream_requests": 1,
            "downstream_commits": 1,
            "late_receipt": "rejected",
            "ledger": "pending_reconciliation",
        },
    ),
    "JD27": ({"duplicate_dispatches": 0, "duplicate_effects": 0, "ledger": "pending_reconciliation"},),
    "JD28": ({"redispatches": 0, "identity_restored": True, "ledger": "pending_reconciliation"},),
    "JD29": (
        {
            "tenants": 2,
            "identity_isolated": True,
            "budget_isolated": True,
            "artifact_isolated": True,
            "reconciliation_isolated": True,
        },
    ),
    "JD30": (
        {"revocation_restored": True, "budget_restored": True, "actions_restored": True, "pending_reconciliation": 1},
    ),
    "JD31": ({"findings_explain_counts": True, "private_values_leaked": 0},),
}
for _code, _facts in JOINT_FACTS.items():
    # A bare ``({...})`` is one dict, not a tuple of fact sets; refuse it at import.
    if not all(isinstance(facts, Mapping) for facts in _facts):
        raise TypeError(f"JOINT_FACTS[{_code}] must be a tuple of fact mappings")
RECORDED_CODES = frozenset(JOINT_FACTS)

# Evidence every selected scenario must leave, keyed by the exact matrix case. The same
# registry serves the independent modes: a passed case without its rows never passes.
CASE_EVIDENCE: dict[str, tuple[Evidence, ...]] = {}


def _requires(cases: Iterable[str], *specs: Evidence) -> None:
    for case in cases:
        known = CASE_EVIDENCE.setdefault(case, ())
        # A case shared by two codes (L4 serves JD19 and JD20) declares its rows once.
        CASE_EVIDENCE[case] = (*known, *(spec for spec in specs if spec not in known))


def _joint_spec(code: str) -> tuple[Evidence, ...]:
    """A joint row must name the code, pass, and carry the facts its own assertion proved."""
    return tuple(
        Evidence(
            "joint", label="joint", equal={"code": code, "passed": True, **{f"facts.{k}": v for k, v in facts.items()}}
        )
        for facts in JOINT_FACTS[code]
    )


def _latency_requirements(code: str, expectation: str, parameters: tuple[tuple[str, str, bool], ...]) -> Requirement:
    """One latency case per load, subject and source; each must leave its own timeline row."""
    cases = tuple(
        f"{PG}::test_revocation_latency[l{load[1].lower()}-{subject}{'-scim' if directory else ''}]"
        for load, subject, directory in parameters
    )
    for case, (load, subject, directory) in zip(cases, parameters, strict=True):
        _requires([case], _latency_timeline(load, subject, directory))
    return Requirement(code, expectation, cases)


def _matrix() -> tuple[Requirement, ...]:
    chain = _chain_cases()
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
        _latency_requirements(
            "JD17",
            "Revocation propagation baseline without extra load",
            tuple(("L1", subject, False) for subject in SUBJECTS) + (("L1", "sponsor", True),),
        ),
        _latency_requirements(
            "JD18",
            "Normal tenant latency stays measurable next to a hot tenant",
            tuple((load, subject, False) for load in ("L2", "L3") for subject in SUBJECTS),
        ),
        _latency_requirements(
            "JD19",
            "Connection-pool contention never yields a false allow",
            tuple(("L4", subject, False) for subject in SUBJECTS),
        ),
        _latency_requirements(
            "JD20",
            "A revoked identity stays restricted after the pool recovers",
            tuple((load, subject, False) for load in ("L4", "L6") for subject in SUBJECTS),
        ),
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
            (
                f"{JOINT_RECOVERY}::test_unknown_hold_and_pending_reconciliation_are_kept_apart",
                f"{JOINT_RECOVERY}::test_late_unknown_after_clean_release_restores_the_hold",
                f"{ATTEMPTS}[late_unknown_after_release]",
                f"{ATTEMPTS}[old_actual_after_reopen]",
            ),
        ),
        Requirement(
            "JD24",
            "Takeover causes no duplicate dispatch or settlement",
            (
                *(
                    f"{JOINT_RECOVERY}::test_takeover_has_no_duplicate_dispatch_or_settlement[{subject}]"
                    for subject in SUBJECTS
                ),
                f"{ATTEMPTS}[duplicate_old_receipt_after_settlement]",
            ),
        ),
        Requirement(
            "JD25",
            "Frozen Skill, approval, controlled write, budget and identity timeline correlate",
            chain,
        ),
        Requirement(
            "JD26",
            "Real Skill write, lost receipt, exit, revocation and takeover close the loop",
            (*chain, RACE),
        ),
        Requirement(
            "JD27",
            "The original action stays pending without a duplicated write",
            chain,
        ),
        Requirement(
            "JD28",
            "Identity restoration never re-dispatches the original pending action",
            tuple(f"{SKILL_CHAIN}[{subject}]" for subject in ("sponsor", "initiator", "directory")),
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

# Scenarios outside the matrix core keep their component value; the independent modes
# judge their evidence exactly like the integrated rounds do.
for _subject in SUBJECTS:
    _requires(
        [f"{PG}::test_s05_bound_business_effect_survives_revocation[{_subject}]"],
        _pending(label="s05"),
        _crash_timeline(_subject),
    )
    _requires(
        [f"{JOINT_RECOVERY}::test_reference_dispatcher_receipt_loss_takeover[{_subject}]"],
        _pending(label="reference", budget=True),
        _crash_timeline(_subject),
    )
_requires(
    [f"{JOINT_RECOVERY}::test_reference_dispatcher_receipt_loss_takeover[directory]"],
    _pending(label="reference", budget=True),
    _crash_timeline("directory"),
)
for _case in (
    "test_pre_revocation_model_consumption_is_preserved",
    "test_post_revocation_model_request_has_no_consumption[principal]",
    "test_post_revocation_model_request_has_no_consumption[sponsor]",
    "test_unknown_hold_and_pending_reconciliation_are_kept_apart",
    "test_takeover_has_no_duplicate_dispatch_or_settlement[principal]",
    "test_takeover_has_no_duplicate_dispatch_or_settlement[sponsor]",
    "test_takeover_has_no_duplicate_dispatch_or_settlement[initiator]",
):
    _requires([f"{JOINT_RECOVERY}::{_case}"], _pending(label="reference", budget=True))
_requires([f"{JOINT_ISOLATION}::test_same_local_identifiers_stay_isolated"], _pending(label="isolation"))
for _subject in CHAIN_SUBJECTS:
    _requires(
        [f"{SKILL_CHAIN}[{_subject}]"],
        _pending(label="chain", budget=True),
        _chain_skill(),
        _crash_timeline(_subject),
    )
_requires(
    [RACE],
    Evidence(
        "approval-race",
        label="race",
        minimum={"contenders": 2},
        equal={"approval_consumptions": 1, "dispatch_attempts": 1},
    ),
)
# Agent C's attempt semantics (P1-04): each case records its own rule next to a pending action.
_ATTEMPT_ROWS: dict[tuple[str, str], dict[str, object]] = {
    ("JD23", "late_unknown_after_release"): {"facts.late_unknown": "release_withdrawn"},
    (
        "JD23",
        "old_actual_after_reopen",
    ): {
        "facts.late_actual": "original_attempt_only",
        "facts.reopened_attempt": "untouched",
        "facts.unbound_reports": "refused",
    },
    ("JD24", "duplicate_old_receipt_after_settlement"): {"facts.settlement": "idempotent_confirmed"},
}
for (_attempt_code, _attempt_row), _attempt_facts in _ATTEMPT_ROWS.items():
    _requires(
        [f"{ATTEMPTS}[{_attempt_row}]"],
        Evidence(
            "joint",
            label="attempt",
            equal={"code": _attempt_code, "passed": True, "facts.action": "pending_reconciliation", **_attempt_facts},
        ),
    )


@dataclass(frozen=True)
class Verdict:
    """Final status with fixed reason categories and per-code matrix outcomes."""

    status: str
    reasons: tuple[str, ...]
    matrix: dict[str, str]
    details: dict[str, tuple[str, ...]]
    evidence: dict[str, list[dict]] = field(default_factory=dict)


_SEVERITY = {"passed": 0, "skipped": 1, "xfail": 1, "no_evidence": 2, "missing": 3, "failed": 4}


def missing_environment(env: Mapping[str, str], groups: Iterable[str] = tuple(GROUPS)) -> dict[str, tuple[str, ...]]:
    """Name the variables each group still needs; an empty tuple means ready."""
    return {group: tuple(name for name in GROUPS[group] if not env.get(name)) for group in groups}


def real_rows(rows: Iterable[Mapping[str, object]]) -> list[Mapping[str, object]]:
    """Drop synthetic negative samples from rehearsal statistics."""
    return [row for row in rows if not row.get("synthetic")]


def case_outcomes(checks: Iterable[Mapping[str, object]]) -> dict[str, str]:
    """Reduce check rows to one outcome per case; the worst phase wins.

    A row without a case or an outcome is a damaged report (:func:`check_problems`
    names it) and takes no part in the reduction.
    """
    outcomes: dict[str, str] = {}
    for row in checks:
        case, result = row.get("case"), row.get("result")
        if not isinstance(case, str) or not case or not isinstance(result, str):
            continue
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


def _ran(outcomes: Mapping[str, str], case: str) -> bool:
    return case in outcomes or any(key.startswith(f"{case}::") for key in outcomes)


def applicable(outcomes: Mapping[str, str]) -> tuple[Requirement, ...]:
    """Codes whose every case the round selected; an independent subset never judges a partial code."""
    return tuple(requirement for requirement in MATRIX if all(_ran(outcomes, case) for case in requirement.cases))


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
        if "unverified" in findings:
            # Unknown authorization never leaves a clean pending action, whatever else the row carries.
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


def stamp(rows: Iterable[Mapping[str, object]], *, round: int, group: str) -> list[dict]:
    """Bind collected rows to the process scope that produced them.

    Local aliases (``tenant-N``, ``action-N``, ``sample-N``) restart in every
    pytest process; the scope keeps same-named aliases of different groups or
    rounds apart without carrying a real identifier into a report.
    """
    return [dict(row, scope={"round": round, "group": group}) for row in rows]


def check_problems(checks: Iterable[Mapping[str, object]]) -> tuple[str, ...]:
    """Check rows must name a case and a known outcome; anything else is a damaged report."""
    problems: set[str] = set()
    for row in checks:
        if not isinstance(row.get("case"), str) or not row["case"]:
            problems.add("check_case_missing")
        if row.get("result") not in {"passed", "failed", "skipped", "xfail"}:
            problems.add("check_result_unknown")
    return tuple(sorted(problems))


def audit_evidence(
    outcomes: Mapping[str, str],
    sources: Mapping[str, Iterable[Mapping[str, object]]],
    *,
    scoped: bool | None = None,
) -> tuple[dict[str, list[EvidenceStatus]], dict[str, list[EvidenceStatus]]]:
    """Judge the evidence of every scenario that passed in this round.

    Per case, the rows it declared; per recorded code, the joint rows bound to
    the code's own cases. A case that did not run or did not pass is judged by
    the matrix or the test reasons, never here.
    """
    rows = {name: list(sources.get(name, ())) for name in EVIDENCE_SOURCES}
    passed = {case for case, result in outcomes.items() if result == "passed"}
    actions = {(scope_key(row), row.get("action_alias")) for row in rows["reconciliation"] if not row.get("synthetic")}
    per_case: dict[str, list[EvidenceStatus]] = {}
    for case, specs in CASE_EVIDENCE.items():
        if case not in passed:
            continue
        judged = [
            judge(rows[spec.source], (case,), spec, passed=passed, scoped=scoped, actions=actions) for spec in specs
        ]
        if any(status.status != "complete" for status in judged):
            per_case[case] = judged
    joint: dict[str, list[EvidenceStatus]] = {}
    for requirement in MATRIX:
        code = requirement.code
        # A code's joint rows are judged only when the round selected the whole code; a partial
        # independent subset (an approval-race mode) never judges a code it did not run.
        if code not in RECORDED_CODES or not all(_ran(outcomes, case) for case in requirement.cases):
            continue
        joint[code] = [
            judge(
                [row for row in rows["joint"] if row.get("code") == code],
                requirement.cases,
                spec,
                passed=passed,
                scoped=scoped,
            )
            for spec in _joint_spec(code)
        ]
    return per_case, joint


def evidence_reasons(statuses: Iterable[EvidenceStatus]) -> set[str]:
    reasons: set[str] = set()
    for status in statuses:
        if status.status in {"missing", "synthetic_only"}:
            reasons.add("evidence_missing")
        elif status.status == "invalid":
            reasons.add("evidence_contract_violation")
    return reasons


def evaluate_round(
    *,
    exit_code: int | None,
    reason: str | None,
    checks: Iterable[Mapping[str, object]],
    reconciliation: Iterable[Mapping[str, object]] = (),
    approval_races: Iterable[Mapping[str, object]] = (),
    timelines: Iterable[Mapping[str, object]] = (),
    skills: Iterable[Mapping[str, object]] = (),
    joint: Iterable[Mapping[str, object]] = (),
    required: Iterable[Requirement] = (),
    problems: Iterable[str] = (),
) -> dict:
    """Judge one round: process outcome, test outcomes, row violations, evidence and matrix coverage."""
    problems = list(problems)
    reasons: set[str] = {"report_corrupted"} if problems else set()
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
    if check_problems(rows):
        reasons.add("report_corrupted")
    if "skipped" in outcomes.values():
        reasons.add("skipped_test")
    if "xfail" in outcomes.values():
        reasons.add("expected_failure_pending")
    if "failed" in outcomes.values():
        reasons.add("failed_test")
    if "passed" not in outcomes.values():
        reasons.add("no_passed_checks")
    reconciliation_rows, race_rows, timeline_rows = list(reconciliation), list(approval_races), list(timelines)
    joint_rows, skill_rows = list(joint), list(skills)
    reasons.update(reconciliation_reasons(reconciliation_rows))
    reasons.update(approval_race_reasons(race_rows))
    if linkage(timeline_rows, reconciliation_rows) or alias_collisions(
        (reconciliation_rows, race_rows, timeline_rows, joint_rows, skill_rows)
    ):
        reasons.add("report_inconsistent")
    sources = {
        "reconciliation": reconciliation_rows,
        "approval-race": race_rows,
        "timeline": timeline_rows,
        "joint": joint_rows,
        "skill": skill_rows,
    }
    per_case, joint_status = audit_evidence(outcomes, sources)
    reasons.update(evidence_reasons(status for statuses in per_case.values() for status in statuses))
    reasons.update(evidence_reasons(status for statuses in joint_status.values() for status in statuses))
    matrix: dict[str, str] = {}
    details: dict[str, tuple[str, ...]] = {}
    evidence: dict[str, list[dict]] = {}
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
        statuses = [status for case in requirement.cases for status in per_case.get(case, ())]
        statuses += joint_status.get(requirement.code, [])
        incomplete = [status for status in statuses if status.status != "complete"]
        if matrix[requirement.code] == "passed" and incomplete:
            matrix[requirement.code] = (
                "failed" if any(status.status == "invalid" for status in incomplete) else "no_evidence"
            )
        if matrix[requirement.code] != "passed":
            details[requirement.code] = tuple(
                dict.fromkeys(
                    (
                        *(
                            f"{case.split('::', 1)[-1]}:{state}"
                            for case, state in zip(requirement.cases, states, strict=True)
                            if state != "passed"
                        ),
                        *(
                            f"{status.source}:{status.label}:{problem}"
                            for status in incomplete
                            for problem in status.problems
                        ),
                    )
                )
            )
            if not details[requirement.code]:
                details[requirement.code] = ("recorded_evidence_missing",)
        if incomplete:
            evidence[requirement.code] = [status.as_dict() for status in incomplete]
    if any(state != "passed" for state in matrix.values()):
        reasons.add("jd_matrix_incomplete")
    return {
        "reasons": tuple(sorted(reasons)),
        "matrix": matrix,
        "details": details,
        "evidence": evidence,
        "report_problems": problems,
        "cases": dict(Counter(outcomes.values())),
    }


def evaluate_run(
    verdicts: Iterable[Mapping[str, object]],
    *,
    trees: Iterable[str],
    dirty: bool | None,
    expected_rounds: int | None = None,
) -> Verdict:
    """Combine per-round verdicts; every round must pass on one clean tree.

    A round only ever contributes its own judgement: the worst state of a code
    wins, so a later round cannot fill an earlier round's gap.
    """
    reasons: set[str] = set()
    matrix: dict[str, str] = {}
    details: dict[str, tuple[str, ...]] = {}
    evidence: dict[str, list[dict]] = {}
    verdicts = list(verdicts)
    if not verdicts:
        reasons.add("rounds_missing")
    if expected_rounds is not None and len(verdicts) != expected_rounds:
        reasons.add("rounds_missing")
    rounds = [verdict.get("round") for verdict in verdicts]
    if any(number is not None for number in rounds) and (len(set(rounds)) != len(rounds) or None in rounds):
        reasons.add("rounds_mixed")
    for verdict in verdicts:
        reasons.update(cast("Iterable[str]", verdict["reasons"]))
        for code, state in verdict["matrix"].items():
            current = matrix.get(code)
            if current is None or _SEVERITY[str(state)] > _SEVERITY[current]:
                matrix[code] = str(state)
                details[code] = tuple(verdict["details"].get(code, ()))
                evidence[code] = list(verdict.get("evidence", {}).get(code, ()))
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
        evidence,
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
