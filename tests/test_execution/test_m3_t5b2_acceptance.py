"""Synthetic coverage for the acceptance verdict (RD17–RD28, JD31).

No rehearsal evidence is produced here: every row is built in memory from the
evidence contract itself or through the report writers with ``synthetic=True``
inside a temporary folder. The contract-driven builder below is also the
fixture of the orchestration test: a complete synthetic round must pass, and
every removed or contradicted part must be named.
"""

import json
import os
from dataclasses import replace
from pathlib import Path

import pytest

from scripts.m3_t5b2 import acceptance, integrated
from scripts.m3_t5b2.acceptance import (
    CASE_EVIDENCE,
    EVIDENCE_SOURCES,
    MATRIX,
    RECORDED_CODES,
    Requirement,
    _joint_spec,
    evaluate_round,
    evaluate_run,
)
from scripts.m3_t5b2.evidence_contract import Evidence as EvidenceSpec
from scripts.m3_t5b2.reconciliation import (
    Action,
    ApprovalContract,
    Authorization,
    Dispatch,
    Evidence,
    Finding,
    LedgerState,
    Receipt,
    reconcile,
)
from scripts.m3_t5b2.report import OUTPUT_ENV, case_id, record_joint, record_reconciliation, record_timeline
from scripts.m3_t5b2.run import _first_failure
from scripts.m3_t5b2.timeline import Point, Stamp

ACTION = Action("private-workspace", "private-task", "private-run", "private-action", "private-correlation")
PASSED = {"dispatches": (Dispatch("private-dispatch", Authorization.ALLOWED),), "requests": ("r",), "commits": ("c",)}
_STAMP = "2026-12-31T00:00:00+00:00"


def _check(case: str, result: str = "passed") -> dict:
    return {"case": case, "phase": "call", "result": result}


def _all_checks() -> list[dict]:
    return [_check(case) for requirement in MATRIX for case in requirement.cases]


def _all_cases() -> list[str]:
    return [case for requirement in MATRIX for case in requirement.cases]


# --- contract-driven synthetic evidence -----------------------------------------------------


def _set(row: dict, path: str, value: object) -> None:
    target = row
    *parents, leaf = path.split(".")
    for parent in parents:
        target = target.setdefault(parent, {})
    target[leaf] = value


def _default(path: str, alias: int) -> object:
    leaf = path.rsplit(".", 1)[-1]
    if leaf in {"t0", "t1", "t2", "t3", "t4", "t5", "t6", "wake_last_allowed", "dispatch_last_allowed"}:
        return _STAMP
    if leaf in {"wake_window", "dispatch_window"}:
        return {"milliseconds": 1.0, "error_ms": 0.1, "reason": None}
    if leaf == "metrics":
        return {"execution_visibility": {"milliseconds": 1.0, "error_ms": 0.1, "reason": None}}
    if leaf == "budget":
        return {
            "model_calls": 1,
            "reservations": 1,
            "settled": 1,
            "unknown_hold": 0,
            "released": 0,
            "settled_units": 5.0,
        }
    if leaf == "findings":
        return ["pending_reconciliation"]
    if leaf == "action_alias":
        return f"action-{alias}"
    if leaf == "receipt_status":
        return "absent"
    if leaf in {"takeover_verified", "original_worker_exited", "projection_pending", "late_receipt_rejected"}:
        return True
    return 1


def _satisfy(case: str, spec: EvidenceSpec, alias: int, *, scoped: bool, action_alias: str | None = None) -> dict:
    """One real-looking row that meets every clause of ``spec`` for ``case``."""
    row: dict = {"case": case, "sample_alias": f"sample-{alias}", "synthetic": False}
    for path in spec.required:
        _set(row, path, action_alias if path == "action_alias" and action_alias else _default(path, alias))
    for path, value in spec.equal.items():
        _set(row, path, value)
    for path, bound in spec.minimum.items():
        _set(row, path, bound if isinstance(bound, int) and bound >= 1 else 1)
    for path, legal in spec.one_of.items():
        _set(row, path, legal[0])
    for path in spec.allow_unknown:
        _set(row, path, None)
    if spec.findings_allow is not None:
        row["findings"] = list(spec.findings_allow)
    if scoped:
        row["scope"] = {"round": 1, "group": "test"}
    return row


def complete_evidence(passed: set[str], *, scoped: bool = False) -> dict[str, list[dict]]:
    """Every row the contract demands for the given passed cases, nothing else."""
    rows: dict[str, list[dict]] = {
        name: [] for name in ("reconciliation", "approval-race", "timeline", "joint", "skill")
    }
    alias = 0
    for case, specs in CASE_EVIDENCE.items():
        if case not in passed:
            continue
        action_alias = None
        for spec in specs:
            alias += 1
            row = _satisfy(case, spec, alias, scoped=scoped, action_alias=action_alias)
            if spec.source == "reconciliation":
                action_alias = row["action_alias"]
            rows[spec.source].append(row)
    for requirement in MATRIX:
        if requirement.code not in RECORDED_CODES:
            continue
        running = [case for case in requirement.cases if case in passed]
        if not running:
            continue
        # A code whose cases span two groups records its row in each group that runs one of them.
        for spec in _joint_spec(requirement.code):
            alias += 1
            rows["joint"].append(_satisfy(running[0], spec, alias, scoped=scoped))
    return rows


def _round(checks, evidence=None, **changes):
    """Judge a round with complete evidence unless a test replaces part of it."""
    rows = (
        complete_evidence({row["case"] for row in checks if row["result"] == "passed"})
        if evidence is None
        else evidence
    )
    return evaluate_round(
        exit_code=0,
        reason=None,
        checks=checks,
        reconciliation=rows["reconciliation"],
        approval_races=rows["approval-race"],
        timelines=rows["timeline"],
        skills=rows["skill"],
        joint=rows["joint"],
        required=MATRIX,
        **changes,
    )


def _row(findings=(), **changes) -> dict:
    row = {
        "findings": list(findings),
        "approval_contract": "one_time",
        "approval_check_attempts": 1,
        "approval_consumptions": 1,
        "dispatcher_starts": 2,
        "dispatch_attempts": 1,
        "downstream_requests": 1,
        "downstream_commits": 1,
        "duplicate_dispatch_count": 0,
        "duplicate_effect_count": 0,
        "unauthorized_dispatch_count": 0,
        "duplicate_approval_consumptions": None,
        "unapproved_dispatch_count": None,
        "propagation_dispatches": 0,
        "takeover_verified": True,
        "original_worker_exited": True,
    }
    return {**row, **changes}


@pytest.mark.parametrize(
    ("exit_code", "reason", "expected"),
    [
        (None, "round_timeout", "round_timeout"),
        (-9, "pytest_failed", "process_crashed"),
        (3, "pytest_failed", "pytest_failed"),
        (0, None, "checks_missing"),
    ],
)
def test_rd20_process_outcomes_block_a_passed_round(exit_code, reason, expected):
    """Timeouts, crashes, failures and a silent process never yield a pass."""
    verdict = evaluate_round(exit_code=exit_code, reason=reason, checks=[], reconciliation=[], approval_races=[])
    assert expected in verdict["reasons"]
    assert "no_passed_checks" in verdict["reasons"]


def test_rd21_a_skipped_test_cannot_pass():
    """A skipped case is reported even when every other check passed."""
    verdict = evaluate_round(
        exit_code=0, reason=None, checks=[_check("a"), _check("b", "skipped")], reconciliation=[], approval_races=[]
    )
    assert "skipped_test" in verdict["reasons"]
    failed = evaluate_round(
        exit_code=0, reason=None, checks=[_check("a"), _check("b", "failed")], reconciliation=[], approval_races=[]
    )
    assert "failed_test" in failed["reasons"]
    assert evaluate_run([failed], trees=["t"], dirty=False).status == "incomplete"


def test_rd22_matrix_gap_cannot_pass():
    """Passing checks that do not cover every required case stay incomplete."""
    verdict = evaluate_round(
        exit_code=0, reason=None, checks=[_check("unrelated")], reconciliation=[], approval_races=[], required=MATRIX
    )
    assert "jd_matrix_incomplete" in verdict["reasons"]
    assert set(verdict["matrix"].values()) == {"missing"}
    assert verdict["details"]["JD26"]


def test_expected_failure_is_reported_apart_from_a_skip():
    """A strict xfail waiting on another task is a named gap, never a pass or a plain skip."""
    verdict = evaluate_round(
        exit_code=0, reason=None, checks=[_check("a"), _check("b", "xfail")], reconciliation=[], approval_races=[]
    )
    assert "expected_failure_pending" in verdict["reasons"] and "skipped_test" not in verdict["reasons"]
    assert evaluate_run([verdict], trees=["t"], dirty=False).status == "incomplete"
    required = evaluate_round(
        exit_code=0,
        reason=None,
        checks=[_check("tests/x.py::t[l1-principal]", "xfail")],
        reconciliation=[],
        approval_races=[],
        required=(Requirement("JD26", "x", ("tests/x.py::t[l1-principal]",)),),
        joint=[{"code": "JD26", "passed": True}],
    )
    assert required["matrix"]["JD26"] == "xfail" and "jd_matrix_incomplete" in required["reasons"]


def test_rd23_reconciliation_violations_reach_the_verdict():
    """Confirmed duplicates, conflicts and unauthorized dispatches fail the run."""
    rows = [
        _row(["pending_reconciliation", "duplicate_dispatch"], duplicate_dispatch_count=1),
        _row(["duplicate_approval_consumption"], duplicate_approval_consumptions=1),
        _row(["unapproved_dispatch"], unapproved_dispatch_count=1, approval_consumptions=0),
        _row(["evidence_conflict"]),
        _row(["unauthorized_dispatch"], unauthorized_dispatch_count=1),
        _row(["unverified"]),
        _row(["duplicate_effect"], duplicate_effect_count=2),
    ]
    reasons = acceptance.reconciliation_reasons(rows)
    assert {
        "duplicate_dispatch",
        "duplicate_approval_consumption",
        "unapproved_dispatch",
        "evidence_conflict",
        "unauthorized_dispatch",
        "unverified_reconciliation",
        "duplicate_effect",
    } <= set(reasons)
    evidence = complete_evidence(set(_all_cases()))
    # The violating rows are real observations of this round; the complete rows of the
    # contract do not hide them.
    verdict = _round(_all_checks(), {**evidence, "reconciliation": [*evidence["reconciliation"], *rows]})
    assert "jd_matrix_incomplete" not in verdict["reasons"]
    assert set(reasons) <= set(verdict["reasons"])
    assert evaluate_run([verdict], trees=["t"], dirty=False).status == "incomplete"


@pytest.mark.parametrize(
    "missing", ["approval_consumptions", "approval_check_attempts", "dispatch_attempts", "downstream_commits"]
)
def test_rd24_missing_evidence_never_passes(missing):
    """An unknown required count is neither a zero nor a pass."""
    row = _row(["pending_reconciliation"], **{missing: None})
    assert acceptance.evidence_missing(row)
    assert acceptance.reconciliation_reasons([row]) == ("reconciliation_evidence_missing",)
    legacy = _row(["matched"], approval_contract="unknown", approval_check_attempts=None, approval_consumptions=None)
    assert not acceptance.evidence_missing(legacy)
    takeover = _row(["pending_reconciliation"], takeover_verified=False)
    assert "takeover_unverified" in acceptance.reconciliation_reasons([takeover])
    assert acceptance.approval_race_reasons(
        [{"contenders": 2, "approval_consumptions": 2, "dispatch_attempts": 1}]
    ) == ("duplicate_approval_consumption",)
    assert acceptance.approval_race_reasons(
        [{"contenders": 1, "approval_consumptions": 1, "dispatch_attempts": 1}]
    ) == ("approval_race_violation",)


def test_synthetic_rows_stay_out_of_real_statistics():
    """Negative samples prove detection without polluting the rehearsal totals."""
    rows = [_row(["duplicate_dispatch"], duplicate_dispatch_count=1, synthetic=True), _row(["matched"])]
    assert acceptance.reconciliation_reasons(rows) == ()
    totals = acceptance.count_evidence(acceptance.real_rows(rows), "duplicate_dispatch_count")
    assert totals["duplicate_dispatch_count"] == {"observed_samples": 1, "unknown_samples": 0, "total": 0}


def test_rd18_full_matrix_with_recorded_evidence_passes_only_when_complete():
    """Every case passed plus complete evidence passes; a missing record or case does not."""
    verdict = _round(_all_checks())
    assert verdict["reasons"] == () and set(verdict["matrix"].values()) == {"passed"}, verdict["details"]
    assert evaluate_run([verdict], trees=["t"], dirty=False).status == "passed"
    without_record = _round(_all_checks(), {**complete_evidence(set(_all_cases())), "joint": []})
    assert without_record["matrix"]["JD26"] == "no_evidence" and without_record["matrix"]["JD09"] == "passed"
    assert "evidence_missing" in without_record["reasons"] and "JD26" in without_record["evidence"]
    missing_case = _round([row for row in _all_checks() if "l4-" not in row["case"]])
    assert missing_case["matrix"]["JD19"] == "missing" and "JD19" in missing_case["details"]
    skipped = _round(
        [_check(case, "skipped") if "l1-" in case else _check(case) for case in _all_cases()],
        complete_evidence({case for case in _all_cases() if "l1-" not in case}),
    )
    assert skipped["matrix"]["JD17"] == "skipped"


def test_run_level_guards():
    """Mixed trees, dirty worktrees and missing rounds are reported, never passed."""
    good = {"reasons": (), "matrix": {"JD01": "passed"}, "details": {}}
    assert "git_tree_mixed" in evaluate_run([good, good], trees=["a", "b"], dirty=False).reasons
    assert "dirty_worktree" in evaluate_run([good], trees=["a"], dirty=True).reasons
    assert "rounds_missing" in evaluate_run([], trees=["a"], dirty=False).reasons
    assert "rounds_missing" in evaluate_run([], trees=["a"], dirty=False, expected_rounds=1).reasons
    assert (
        "rounds_mixed" in evaluate_run([{**good, "round": 1}, {**good, "round": 1}], trees=["a"], dirty=False).reasons
    )
    assert "rounds_mixed" in evaluate_run([{**good, "round": 1}, good], trees=["a"], dirty=False).reasons
    assert not evaluate_run(
        [{**good, "round": 1}, {**good, "round": 2}], trees=["a"], dirty=False, expected_rounds=2
    ).reasons
    bad = {"reasons": ("pytest_failed",), "matrix": {"JD01": "failed"}, "details": {"JD01": ("x",)}}
    assert evaluate_run([good, bad], trees=["a"], dirty=False).matrix == {"JD01": "failed"}


def test_matrix_references_existing_cases():
    """Every required case and every evidence-bearing case names an existing file and test."""
    import ast

    root = Path(__file__).resolve().parents[2]
    files = {}

    def defined(file: str) -> set[str]:
        if file not in files:
            files[file] = {
                node.name
                for node in ast.walk(ast.parse((root / file).read_text(encoding="utf-8")))
                if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
            }
        return files[file]

    for case in (*_all_cases(), *CASE_EVIDENCE):
        file, _, test = case.partition("::")
        name = test.split("[", 1)[0]
        assert (root / file).is_file(), case
        # A whole file is required: every test it defines must pass.
        assert not name or name in defined(file), case
    codes = [requirement.code for requirement in MATRIX]
    assert codes == [f"JD{number:02d}" for number in range(1, 33)]
    assert len({case for requirement in MATRIX for case in requirement.cases}) > 50
    # Every matrix case that must leave evidence is registered, and every recorded code is in the matrix.
    assert {case for case in CASE_EVIDENCE if case in _all_cases()} <= set(CASE_EVIDENCE)
    assert set(RECORDED_CODES) <= set(codes)
    assert all(spec.source in EVIDENCE_SOURCES for specs in CASE_EVIDENCE.values() for spec in specs)


def test_matrix_case_ids_match_collected_items():
    """Every parametrized case key equals an id pytest really collects, so the matrix cannot drift."""
    import subprocess
    import sys

    if os.environ.get("HECATE_REFERENCE_MODE"):
        # The reference image cannot import the scenario fixtures (no hecate_runner); this is a host check.
        return
    root = Path(__file__).resolve().parents[2]
    files = sorted({case.split("::", 1)[0] for requirement in MATRIX for case in requirement.cases})
    proc = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", *files],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=900,
        check=False,
    )
    collected = {line.strip() for line in proc.stdout.splitlines() if "::" in line}
    missing = [case for requirement in MATRIX for case in requirement.cases if "::" in case and case not in collected]
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert not missing, missing


def test_rd26_first_failure_is_never_overwritten(tmp_path):
    """The first failing round's diagnostic survives later failures."""
    (tmp_path / "r1").mkdir()
    (tmp_path / "r1" / "first-failure.json").write_text('{"case": "first"}', encoding="utf-8")
    (tmp_path / "r2").mkdir()
    (tmp_path / "r2" / "first-failure.json").write_text('{"case": "second"}', encoding="utf-8")
    _first_failure(tmp_path, tmp_path / "r1", "run", "tree", {"round": 1})
    _first_failure(tmp_path, tmp_path / "r2", "run", "tree", {"round": 2})
    assert '"case": "first"' in (tmp_path / "first-failure.json").read_text(encoding="utf-8")
    assert "round" in (tmp_path / "first-failure.json").read_text(encoding="utf-8")


def test_reports_explain_each_other(tmp_path, monkeypatch):
    """RD28 / JD31: one alias per tenant across files, counts that explain findings, no private values."""
    session_output = os.environ.get(OUTPUT_ENV)
    monkeypatch.setenv(OUTPUT_ENV, str(tmp_path))
    other = replace(ACTION, tenant="other-workspace", action="private-action", correlation="private-correlation")
    pending = Evidence(
        ACTION,
        LedgerState.PENDING,
        Receipt.ABSENT,
        late_receipt_rejected=True,
        approval_checks=1,
        approval_consumptions=1,
        approval_contract=ApprovalContract.ONE_TIME,
        dispatcher_starts=2,
        projection_pending=True,
        **PASSED,
    )
    assert reconcile(pending).findings == (Finding.PENDING,)
    action_alias = record_reconciliation(
        pending,
        original_worker_exited=True,
        takeover_verified=True,
        budget={"model_calls": 1, "settled": 1, "settled_units": 7.0, "secret": "x"},
    )
    record_reconciliation(replace(pending, action=other), original_worker_exited=True, takeover_verified=True)
    record_timeline(
        subject="sponsor",
        load="L1",
        points={Point.COMMITTED: Stamp.local()},
        wake_allowed=None,
        dispatch_allowed=None,
        probe_interval_ms=0,
        action_alias=action_alias,
        tenant=ACTION.tenant,
    )
    record_joint(
        "JD26", tenant=ACTION.tenant, dispatch_attempts=1, downstream_commits=1, state="pending_reconciliation"
    )
    with pytest.raises(ValueError, match="fixed categories"):
        record_joint("JD26", token="eyJhbGciOiJIUzI1NiJ9")
    with pytest.raises(ValueError, match="acceptance code"):
        record_joint("XX99")
    text = "".join(
        (tmp_path / name).read_text(encoding="utf-8")
        for name in ("reconciliation.jsonl", "timeline.jsonl", "joint.jsonl")
    )
    assert "private-" not in text and "workspace" not in text and '"secret"' not in text
    rows = [json.loads(line) for line in (tmp_path / "reconciliation.jsonl").read_text(encoding="utf-8").splitlines()]
    # Aliases are per process: another test may have numbered this tenant already; what must hold is
    # that two tenants never share one alias and that one tenant keeps one alias across files.
    assert rows[0]["tenant_alias"] != rows[1]["tenant_alias"]
    assert all(row["tenant_alias"].startswith("tenant-") for row in rows)
    assert rows[0]["approval_contract"] == "one_time" and "budget" not in rows[1]
    assert rows[0]["budget"] == {
        "model_calls": 1,
        "reservations": None,
        "settled": 1,
        "unknown_hold": None,
        "released": None,
        "settled_units": 7.0,
    }
    timeline = json.loads((tmp_path / "timeline.jsonl").read_text(encoding="utf-8"))
    joint = json.loads((tmp_path / "joint.jsonl").read_text(encoding="utf-8"))
    assert timeline["tenant_alias"] == joint["tenant_alias"] == rows[0]["tenant_alias"]
    assert timeline["sample_alias"] != joint["sample_alias"]
    # Every row names the test that wrote it, so a report can prove which scenario produced it.
    own_case = "tests/test_execution/test_m3_t5b2_acceptance.py::test_reports_explain_each_other"
    assert {row["case"] for row in rows} == {timeline["case"]} == {joint["case"]} == {own_case}
    assert acceptance.reconciliation_reasons(rows) == ()
    tampered = [{**rows[0], "findings": ["pending_reconciliation", "duplicate_dispatch"]}]
    assert acceptance.reconciliation_reasons(tampered) == ("duplicate_dispatch", "report_inconsistent")
    matched_with_violation = [{**rows[0], "findings": ["matched"], "duplicate_dispatch_count": 1}]
    assert "report_inconsistent" in acceptance.reconciliation_reasons(matched_with_violation)
    # The JD31 evidence belongs to the real session directory, not to this test's synthetic folder.
    if session_output:
        monkeypatch.setenv(OUTPUT_ENV, session_output)
    else:
        monkeypatch.delenv(OUTPUT_ENV)
    record_joint(
        "JD31",
        tenant=ACTION.tenant,
        tenants_aliased=len({row["tenant_alias"] for row in rows}),
        findings_explain_counts=True,
        private_values_leaked=0,
        synthetic_rows_excluded=1,
    )


def test_case_ids_refuse_identifiers(tmp_path):
    """Matrix keys keep readable ids but never raw values."""
    root = tmp_path
    file = tmp_path / "tests" / "test_x.py"
    assert case_id(file, root, "test_a[l1-sponsor]") == "tests/test_x.py::test_a[l1-sponsor]"
    assert case_id(file, root, "test_a[True-checkpoint_revoked]") == "tests/test_x.py::test_a[True-checkpoint_revoked]"
    assert case_id(file, root, "test_a[3f2a9c1e-7b1d-4e2f-9a3c-1b2c3d4e5f60]") == "tests/test_x.py::test_a"
    assert case_id(file, root, "test_a[postgres://u:p@h/db]") == "tests/test_x.py::test_a"


def test_environment_report_names_missing_groups(monkeypatch):
    """RD19: the integrated preflight reports exactly what is missing, per group."""
    for name in ("HECATE_STEP6_POSTGRES_URL", "HECATE_M3_T3_POSTGRES_URL", "HECATE_M3_T5B2_JOINT_IMAGE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HECATE_M3_T5B1_POSTGRES_URL", "postgresql+asyncpg://x:y@127.0.0.1/hecate_m3_t5b1_x")
    missing = acceptance.missing_environment({"HECATE_M3_T5B1_POSTGRES_URL": "set"})
    assert missing["tooling"] == () and missing["quota"] == ()
    assert missing["step6"] == ("HECATE_STEP6_POSTGRES_URL",)
    assert missing["reference-d"] == ("HECATE_M3_T5B2_JOINT_IMAGE",)
    assert set(acceptance.TARGETS) == set(acceptance.GROUPS)


def _cases_of(group: str) -> list[str]:
    return [
        case
        for requirement in MATRIX
        for case in requirement.cases
        if case.split("::", 1)[0] in acceptance.TARGETS[group]
    ]


def _fake_group(group: str, directory: Path, *, probe_interval: float, concurrency: float, timeout: float) -> dict:
    """Pretend each group ran: write passing checks and the complete contract evidence for its cases."""
    directory.mkdir(parents=True, exist_ok=True)
    cases = _cases_of(group)
    if group == "reference-d":
        cases += [acceptance.JOINT_REFERENCE + "::test_reference_deployment_runs_rehearsal_tool"]
    rows = [_check(case) for case in cases]
    failures = directory.name == "step6" and "bad" in str(directory)
    if failures:
        rows = [_check(case, "failed") if "jd26" in case else row for case, row in zip(cases, rows, strict=True)]
    evidence = complete_evidence({case for case in cases if not (failures and "jd26" in case)}, scoped=True)
    for row in evidence.values():
        for item in row:
            item["scope"]["group"] = group
    for name, source in (
        ("checks.jsonl", rows),
        ("reconciliation.jsonl", evidence["reconciliation"]),
        ("approval-race.jsonl", evidence["approval-race"]),
        ("timeline.jsonl", evidence["timeline"]),
        ("joint.jsonl", evidence["joint"]),
        ("skill.jsonl", evidence["skill"]),
    ):
        if source:
            (directory / name).write_text("".join(json.dumps(row) + "\n" for row in source), encoding="utf-8")
    return {"exit_code": 1 if failures else 0, "reason": "pytest_failed" if failures else None}


def test_rd18_integrated_orchestration_without_docker(tmp_path, monkeypatch):
    """Group processes are judged per round; only a clean full matrix returns 0."""
    for name in (name for names in acceptance.GROUPS.values() for name in names):
        monkeypatch.setenv(name, "configured")
    monkeypatch.setattr(integrated, "run_group", _fake_group)
    monkeypatch.setattr(integrated, "environment_facts", lambda env: {"docker": "test"})
    monkeypatch.setattr(integrated, "leftover_projects", lambda: [])
    monkeypatch.setattr(integrated, "git_tree", lambda: "tree")
    monkeypatch.setattr(acceptance, "SETTLE_SECONDS", 0)
    summary = {"git_tree": "tree", "test_run_id": "run"}
    for name in ("ok", "bad", "partial", "empty"):
        (tmp_path / name).mkdir()
    code = integrated.execute(
        folder=tmp_path / "ok", rounds=1, deadline=60, probe_interval=0.01, concurrency=1, summary=summary, dirty=False
    )
    assert code == 0 and summary["verification_status"] == "passed", summary
    assert set(summary["matrix"].values()) == {"passed"}
    # The container-timing-sensitive runner group runs first, the reference deployments last.
    order = list(summary["rounds"][0]["processes"])
    assert order.index("tooling") < order.index("runner") < order.index("step6") < order.index("reference-a")
    assert order.index("reference-a") < order.index("reference-d")
    assert (tmp_path / "ok" / "joint-acceptance.md").read_text(encoding="utf-8").count("| JD") == 32
    assert (tmp_path / "ok" / "round-1" / "verdict.json").is_file()
    assert list(summary["groups"].values()) == [[] for _ in acceptance.GROUPS]
    # Every flattened row names the group process that produced it; local aliases never merged.
    flattened = [
        json.loads(line) for line in (tmp_path / "ok" / "timeline.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert {row["scope"]["group"] for row in flattened} == {"step6"}
    assert len({(row["scope"]["group"], row["sample_alias"]) for row in flattened}) == len(flattened)
    failing = {"git_tree": "tree", "test_run_id": "run-2"}
    code = integrated.execute(
        folder=tmp_path / "bad", rounds=2, deadline=60, probe_interval=0.01, concurrency=1, summary=failing, dirty=True
    )
    assert code == 1 and failing["verification_status"] == "incomplete"
    assert "dirty_worktree" in failing["reasons"] and "pytest_failed" in failing["reasons"]
    monkeypatch.delenv("HECATE_STEP6_POSTGRES_URL")
    partial = {"git_tree": "tree", "test_run_id": "run-3"}
    code = integrated.execute(
        folder=tmp_path / "partial",
        rounds=1,
        deadline=60,
        probe_interval=0.01,
        concurrency=1,
        summary=partial,
        dirty=False,
    )
    assert code == 2 and partial["verification_status"] == "incomplete"
    assert "environment_missing" in partial["reasons"] and "step6:HECATE_STEP6_POSTGRES_URL" in partial["reasons"]
    assert not (tmp_path / "partial" / "round-1" / "step6").exists()
    assert (tmp_path / "partial" / "round-1" / "runner").exists()
    # Without any external integration group the acceptance cannot start: the component
    # group still runs, the status is unverified and the code stays 2.
    for name in (name for names in acceptance.GROUPS.values() for name in names):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "unverified").mkdir()
    bare = {"git_tree": "tree", "test_run_id": "run-4"}
    code = integrated.execute(
        folder=tmp_path / "unverified",
        rounds=1,
        deadline=60,
        probe_interval=0.01,
        concurrency=1,
        summary=bare,
        dirty=False,
    )
    assert code == 2 and bare["reason"] == "environment_missing" and bare["verification_status"] == "unverified"
    assert bare["groups"]["tooling"] == [] and "runner:HECATE_TEST_ISOLATED_RUNNER_IMAGE" in bare["reasons"]
    assert [path.name for path in (tmp_path / "unverified" / "round-1").iterdir() if path.is_dir()] == ["tooling"]
    assert len(bare["rounds"]) == 1 and bare["rounds"][0]["cases"]["passed"] > 0
    # Not even the component group can run: nothing is executed and nothing is claimed.
    monkeypatch.setattr(
        acceptance, "missing_environment", lambda env, groups=(): {group: ("X",) for group in acceptance.GROUPS}
    )
    empty = {"git_tree": "tree", "test_run_id": "run-5"}
    code = integrated.execute(
        folder=tmp_path / "empty",
        rounds=1,
        deadline=60,
        probe_interval=0.01,
        concurrency=1,
        summary=empty,
        dirty=False,
    )
    assert code == 2 and empty["reason"] == "environment_missing" and empty["verification_status"] == "unverified"
    assert empty["rounds"] == [] and not (tmp_path / "empty" / "round-1").exists()


def test_requirement_is_immutable_and_render_lists_every_code():
    """The markdown report shows all 32 codes with their status."""
    verdict = evaluate_run([], trees=["t"], dirty=False)
    text = acceptance.render_markdown(verdict, {"test_run_id": "r", "git_tree": "t"}, MATRIX)
    assert text.count("| JD") == 32 and "rounds_missing" in text
    with pytest.raises(AttributeError):
        Requirement("JD01", "x", ()).code = "JD02"  # type: ignore[misc]
