"""Required-evidence contract for the joint acceptance.

A passing pytest row proves only that a scenario's own assertions held. The
contract additionally names the rows a scenario must leave behind in each
JSONL source, which fields must be present, which values are legal and which
unknowns the scenario keeps by design. Rows are bound to the test that wrote
them (``case``) and to the process scope that produced them (``scope``), so
an unrelated, reused, synthetic, truncated or cross-round row never satisfies
a requirement. Every problem is a fixed lowercase category; values, identifiers
and exception text never enter a status.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

SOURCES = ("reconciliation", "approval-race", "timeline", "joint", "skill")
OUTCOMES = ("passed", "failed", "skipped", "xfail")
Scope = tuple[Any, ...]


@dataclass(frozen=True)
class Evidence:
    """Rows one scenario must leave in one source.

    ``required`` paths must exist and not be ``None``; ``equal`` fixes exact
    values; ``minimum`` bounds numbers from below; ``one_of`` lists the legal
    categories. ``allow_unknown`` names the paths a scenario deliberately keeps
    unknown (reported, never counted as a gap). ``findings_allow`` restricts the
    reconciliation findings a row may carry.
    """

    source: str
    label: str = ""
    min_rows: int = 1
    required: tuple[str, ...] = ()
    equal: Mapping[str, Any] = field(default_factory=dict)
    minimum: Mapping[str, Any] = field(default_factory=dict)
    one_of: Mapping[str, tuple[Any, ...]] = field(default_factory=dict)
    allow_unknown: tuple[str, ...] = ()
    findings_allow: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        if self.source not in SOURCES:
            raise ValueError(f"unknown evidence source: {self.source}")
        if self.min_rows < 1:
            raise ValueError("min_rows must be positive")


@dataclass(frozen=True)
class EvidenceStatus:
    """Judge result of one evidence specification for one scenario."""

    case: str
    source: str
    label: str
    rows: int
    status: str  # complete | missing | synthetic_only | invalid
    problems: tuple[str, ...]
    unknown: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "case": self.case,
            "source": self.source,
            "label": self.label,
            "rows": self.rows,
            "status": self.status,
            "problems": list(self.problems),
            "unknown": list(self.unknown),
        }


def lookup(row: Mapping[str, Any], path: str) -> Any:
    """Walk a dotted path through nested mappings; a missing path is unknown."""
    value: Any = row
    for part in path.split("."):
        if not isinstance(value, Mapping) or part not in value:
            return None
        value = value[part]
    return value


def scope_of(row: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """Process scope (round, group) a collected row was bound to, if any."""
    scope = row.get("scope")
    return scope if isinstance(scope, Mapping) else None


def scope_key(row: Mapping[str, Any]) -> Scope | None:
    """Hashable identity of the scope: local aliases never cross it."""
    scope = scope_of(row)
    return None if scope is None else (scope.get("round"), scope.get("group"))


def bound(rows: Iterable[Mapping[str, Any]], cases: Iterable[str]) -> list[Mapping[str, Any]]:
    """Select the rows whose own case is one of the given cases (file prefix allowed)."""
    wanted = tuple(cases)
    files = tuple(case for case in wanted if "::" not in case)
    selected = []
    for row in rows:
        case = row.get("case")
        if not isinstance(case, str):
            continue
        if case in wanted or any(case.startswith(f"{file}::") for file in files):
            selected.append(row)
    return selected


def _row_problems(
    row: Mapping[str, Any],
    spec: Evidence,
    passed: set[str],
    scoped: bool,
    actions: set[tuple[Scope | None, Any]] | None,
) -> tuple[list[str], set[str]]:
    """Every way one real row fails the specification; ``None`` where a value is expected stays a gap."""
    problems: list[str] = []
    unknown: set[str] = set()
    if str(row.get("case")) not in passed:
        problems.append("case_not_passed")
    if scoped and scope_of(row) is None:
        problems.append("scope_missing")
    if (
        spec.source == "timeline"
        and actions is not None
        and row.get("action_alias") is not None
        and (
            scope_key(row),
            row["action_alias"],
        )
        not in actions
    ):
        # A bound-action timeline must cite a reconciliation row of its own scope, never another one's.
        problems.append("action_unlinked")
    for path in spec.required:
        if lookup(row, path) is None:
            problems.append(f"field_missing:{path}")
    for path in (*spec.required, *spec.equal):
        value = lookup(row, path)
        if (path.startswith("points.") or path.endswith("_last_allowed")) and isinstance(value, str):
            # A point that is present but unreadable is a damaged observation, not a measurement.
            try:
                datetime.fromisoformat(value)
            except ValueError:
                problems.append(f"invalid_timestamp:{path}")
    for path, expected in spec.equal.items():
        value = lookup(row, path)
        if value is None:
            if expected is not None:
                problems.append(f"field_missing:{path}")
        elif value != expected:
            problems.append(f"value_mismatch:{path}")
    for path, bound_value in spec.minimum.items():
        value = lookup(row, path)
        if value is None:
            problems.append(f"field_missing:{path}")
        elif not isinstance(value, int | float) or isinstance(value, bool) or value < bound_value:
            problems.append(f"below_minimum:{path}")
    for path, legal in spec.one_of.items():
        value = lookup(row, path)
        if value is None:
            problems.append(f"field_missing:{path}")
        elif value not in legal:
            problems.append(f"value_not_allowed:{path}")
    if spec.findings_allow is not None:
        for finding in lookup(row, "findings") or ():
            if finding not in spec.findings_allow:
                problems.append(f"finding_not_allowed:{finding}")
    for path in spec.allow_unknown:
        if lookup(row, path) is None:
            unknown.add(path)
    return problems, unknown


def judge(
    rows: Iterable[Mapping[str, Any]],
    cases: Iterable[str],
    spec: Evidence,
    *,
    passed: Iterable[str] = (),
    scoped: bool | None = None,
    actions: set[tuple[Scope | None, Any]] | None = None,
) -> EvidenceStatus:
    """Judge one specification: at least ``min_rows`` real rows bound to the cases must satisfy it.

    A row with no problem satisfies the specification. When too few do, the
    status names the gap: no real row, only synthetic rows, or the problems of
    the closest row (missing values are a gap, a contradicting value is invalid).
    """
    cases = tuple(cases)
    candidates = bound(rows, cases)
    if scoped is None:
        scoped = any(row.get("scope") is not None for row in candidates)
    real = [row for row in candidates if not row.get("synthetic")]
    label = spec.label or spec.source
    judged = [_row_problems(row, spec, set(passed), scoped, actions) for row in real]
    satisfying = sum(not problems for problems, _ in judged)
    unknown: set[str] = {path for _, paths in judged for path in paths}
    problems: list[str] = []
    status = "complete"
    if satisfying < spec.min_rows:
        if candidates and not real:
            problems, status = ["synthetic_only"], "synthetic_only"
        elif not real:
            problems, status = ["no_rows"], "missing"
        else:
            closest = min((found for found, _ in judged), key=len)
            problems = ["too_few_rows", *closest]
            # An unlinked timeline means the row it cites is absent for this scope: a gap, not a contradiction.
            gap = all(item.startswith("field_missing:") or item == "action_unlinked" for item in closest)
            status = "missing" if gap else "invalid"
    return EvidenceStatus(
        cases[0] if len(cases) == 1 else ",".join(cases),
        spec.source,
        label,
        satisfying,
        status,
        tuple(dict.fromkeys(problems)),
        tuple(sorted(unknown)),
    )


def linkage(timelines: Iterable[Mapping[str, Any]], reconciliation: Iterable[Mapping[str, Any]]) -> tuple[str, ...]:
    """Cross-source correlation must stay inside one process scope and one round."""
    reasons: set[str] = set()
    actions = {(scope_key(row), row.get("action_alias")) for row in reconciliation if not row.get("synthetic")}
    for row in timelines:
        if row.get("synthetic") or row.get("action_alias") is None:
            continue
        if (scope_key(row), row["action_alias"]) not in actions:
            reasons.add("timeline_action_unlinked")
    return tuple(sorted(reasons))


def alias_collisions(rows: Iterable[Iterable[Mapping[str, Any]]]) -> tuple[str, ...]:
    """A sample alias is unique inside one process scope across every source."""
    seen: set[tuple[Scope | None, str]] = set()
    collisions = 0
    for source in rows:
        for row in source:
            if row.get("synthetic") or not isinstance(row.get("sample_alias"), str):
                continue
            key = (scope_key(row), row["sample_alias"])
            if key in seen:
                collisions += 1
            seen.add(key)
    return ("sample_alias_collision",) if collisions else ()
