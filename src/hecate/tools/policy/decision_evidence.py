"""Policy decision evidence and offline re-verification (M2-T3).

Every action evaluation at the platform boundary — the authoritative
pre-approval evaluation at an entry and the dispatch judgment — produces one
:class:`DecisionEvidence` record: the policy version and digest it was judged
under, the final decision and the chain layer that produced it, the stable
identifiers of the rules that decided, a redacted authorization scope basis
(including the identity of the runtime rule set in force), redacted input
attributes with the complete tool facts the policy judged under, and the
Task/Run/Action correlation. Allow, deny and ask judgments all leave the same
shape, so a historical action can be explained and compared against a newer
policy.

Re-verification (:func:`reverify_historical`) judges ONLY the retained
attributes of the record and the caller's original retained facts under the
supplied profile. It never consults the current principal's permissions, the
current revocation or freeze state, the registry or any live store; a policy
that needs an attribute the record did not retain, or facts that do not match
the recorded identities, yields ``historical_input_insufficient`` instead of a
guessed result.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from hecate_governance.action import ActionDecision, tool_arguments_digest
from hecate_governance.policy import PolicyContext, PolicyProfile, policy_digest

EVIDENCE_SCHEMA_VERSION = 2
EVIDENCE_ORIGIN = "platform-boundary"
PREFLIGHT_ORIGIN = "platform-preflight"
RECEIPT_ORIGIN = "platform-receipt-release"
CLAIM_ATTEMPT_ORIGIN = "platform-claim-attempt"
PRECLAIM_DENIAL_ORIGIN = "platform-preclaim-denial"
EVIDENCE_ORIGINS = (EVIDENCE_ORIGIN, PREFLIGHT_ORIGIN, RECEIPT_ORIGIN, CLAIM_ATTEMPT_ORIGIN, PRECLAIM_DENIAL_ORIGIN)

ALLOW = "allow"
DENY = "deny"
REQUIRE_APPROVAL = "require_approval"
INPUT_REQUIRED = "input_required"

TOOL_METADATA_KEYS = (
    "name",
    "source",
    "risk_level",
    "approval_required",
    "sandbox_enabled",
    "available_when",
    "plugin_name",
    "mcp_server",
)
"""The registry facts a policy judgment reads; all of them must be retained."""

ReverificationOutcome = Literal["reproduced", "diverges", "historical_input_insufficient"]

# Floor branches decided by state that is deliberately not retained (who was
# revoked or frozen at the time); a re-verification must never recompute them
# from the current state.
_STATEFUL_LAYERS: frozenset[str] = frozenset(
    {
        "identity_missing",
        "evidence_unwritable",
        "principal_revoked",
        "kill_switch_workspace",
        "kill_switch_agent",
        "kill_switch_deployment",
        "revocation_unverified",
        "budget_exhausted",
    }
)
_PARAMETER_LAYERS: frozenset[str] = frozenset({"parameter_invalid"})


@dataclass(frozen=True)
class DecisionEvidence:
    """One action evaluation's authoritative, redacted evidence."""

    tool_name: str
    decision: str
    layer: str
    reason: str = ""
    policy_version: str = ""
    policy_digest: str = ""
    arguments_hash: str = ""
    violation: str = ""
    policy_decision: str = ""
    rule_ids: tuple[str, ...] = ()
    trace: tuple[dict[str, Any], ...] = ()
    scope_basis: dict[str, Any] = field(default_factory=dict)
    input_attributes: dict[str, Any] = field(default_factory=dict)
    agent_id: str = ""
    workspace_id: str = ""
    session_id: str | None = None
    on_behalf_of_user: str | None = None
    task_ref: str | None = None
    run_ref: str | None = None
    action_ref: str | None = None
    schema_version: int = EVIDENCE_SCHEMA_VERSION
    origin: str = EVIDENCE_ORIGIN

    def as_event(self) -> dict[str, Any]:
        """The ``ToolDecisionModel`` write shape (audit event plus evidence)."""
        return {
            "agent_id": self.agent_id,
            "workspace_id": self.workspace_id,
            "session_id": self.session_id,
            "tool_name": self.tool_name,
            "arguments_hash": self.arguments_hash,
            "decision": self.decision,
            "reason": self.reason,
            "policy_version": self.policy_version,
            "on_behalf_of_user": self.on_behalf_of_user,
            "layer_results": [dict(step) for step in self.trace],
            "decision_layer": self.layer,
            "violation": self.violation,
            "policy_decision": self.policy_decision,
            "rule_id": self.rule_ids[-1] if self.rule_ids else "",
            "rule_ids": list(self.rule_ids),
            "policy_digest": self.policy_digest,
            "scope_basis": dict(self.scope_basis),
            "input_attributes": dict(self.input_attributes),
            "task_ref": self.task_ref,
            "run_ref": self.run_ref,
            "action_ref": self.action_ref,
            "evidence_schema_version": self.schema_version,
            "evidence_origin": self.origin,
        }

    @classmethod
    def from_event(cls, event: Mapping[str, Any]) -> DecisionEvidence:
        """Rebuild the evidence from a stored event/row shape."""
        trace = tuple(dict(step) for step in (event.get("layer_results") or []) if isinstance(step, Mapping))
        rule_ids = tuple(event.get("rule_ids") or ())
        if not rule_ids and event.get("rule_id"):
            rule_ids = (str(event["rule_id"]),)
        return cls(
            tool_name=str(event.get("tool_name") or ""),
            decision=str(event.get("decision") or ""),
            layer=str(event.get("decision_layer") or ""),
            reason=str(event.get("reason") or ""),
            policy_version=str(event.get("policy_version") or ""),
            policy_digest=str(event.get("policy_digest") or ""),
            arguments_hash=str(event.get("arguments_hash") or ""),
            violation=str(event.get("violation") or ""),
            policy_decision=str(event.get("policy_decision") or ""),
            rule_ids=rule_ids,
            trace=trace,
            scope_basis=dict(event.get("scope_basis") or {}),
            input_attributes=dict(event.get("input_attributes") or {}),
            agent_id=str(event.get("agent_id") or ""),
            workspace_id=str(event.get("workspace_id") or ""),
            session_id=event.get("session_id"),
            on_behalf_of_user=event.get("on_behalf_of_user"),
            task_ref=event.get("task_ref"),
            run_ref=event.get("run_ref"),
            action_ref=event.get("action_ref"),
            schema_version=int(event.get("evidence_schema_version") or 0),
            origin=str(event.get("evidence_origin") or ""),
        )


def _fingerprint_reference(fingerprint: str) -> str:
    """A reference to the principal fingerprint that reveals nothing new."""
    return "sha256:" + hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()[:16]


def redact_scope_basis(
    *,
    principal_fingerprint: str,
    agent_principal: str | None,
    on_behalf_of: str | None,
    delegation_id: str | None,
    domains: Sequence[str],
    deployment_id: str | None,
    workspace_id: str | None,
    task_ref: str | None,
    environment: str,
    call_context: Mapping[str, Any],
    task_ceiling: Mapping[str, Any] | None,
    runtime_rules: Sequence[Any] = (),
) -> dict[str, Any]:
    """The redacted authorization scope basis of one evaluation.

    Identity-bearing values are referenced (the principal by a digest of its
    fingerprint, the human by the platform's existing attribution field);
    grants, ceilings, environment tier, tool risk attributes and the
    identity of the effective runtime rule set are kept as the server
    derived them. No argument value is ever copied here.
    """
    basis: dict[str, Any] = {
        "principal": _fingerprint_reference(principal_fingerprint),
        "agent_principal": agent_principal,
        "on_behalf_of": on_behalf_of,
        "delegation_id": delegation_id,
        "data_domains": sorted(domains),
        "deployment_id": deployment_id,
        "workspace_id": str(workspace_id) if workspace_id is not None else None,
        "task_ref": task_ref,
        "risk_level": call_context.get("risk_level"),
        "approval_required": bool(call_context.get("approval_required", False)),
        "sandbox_enabled": bool(call_context.get("sandbox_enabled", False)),
        "tool_side_effect": call_context.get("tool_side_effect"),
        "environment": environment,
        "runtime_rules": {
            "digest": runtime_rules_digest(runtime_rules),
            "rule_ids": [str(getattr(rule, "rule_id", None) or repr(rule)) for rule in runtime_rules],
        },
    }
    metadata = call_context.get("tool_metadata")
    if isinstance(metadata, Mapping):
        for key in ("risk_level", "approval_required", "sandbox_enabled", "source"):
            if key in metadata:
                basis[key] = metadata[key]
    if task_ceiling:
        basis["task_ceiling"] = dict(task_ceiling)
    return {key: value for key, value in basis.items() if value is not None}


def redact_input_attributes(
    *,
    tool_name: str,
    arguments: Mapping[str, Any],
    arguments_digest: str,
    target_resources: Sequence[str],
    tool_metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Input attributes without content: names, types, resource keys, digest and tool facts.

    The effective tool metadata the policy judged under (registry
    attributes, never parameter content) is retained in full so an offline
    re-verification reads the same facts instead of a partial reconstruction.
    """
    attributes: dict[str, Any] = {
        "tool_name": tool_name,
        "arguments_digest": arguments_digest,
        "argument_keys": sorted(arguments),
        "argument_types": {key: type(value).__name__ for key, value in sorted(arguments.items())},
        "target_resource_keys": [resource.split(":", 1)[0] for resource in target_resources],
    }
    if isinstance(tool_metadata, Mapping):
        retained = {key: tool_metadata[key] for key in TOOL_METADATA_KEYS if key in tool_metadata}
        if retained:
            attributes["tool_metadata"] = retained
    return attributes


@dataclass(frozen=True)
class ReverificationResult:
    """Outcome of judging a historical decision under a newer policy."""

    outcome: ReverificationOutcome
    original_decision: str
    new_decision: str = ""
    missing: tuple[str, ...] = ()
    reason: str = ""
    policy_version: str = ""
    layer: str = ""


async def reverify_historical(
    record: Mapping[str, Any] | DecisionEvidence,
    profile: PolicyProfile,
    *,
    retained_arguments: Mapping[str, Any] | None = None,
    retained_tool_metadata: Mapping[str, Any] | None = None,
    runtime_rules: Sequence[Any] | None = None,
) -> ReverificationResult:
    """Judge one historical decision's retained inputs under ``profile``.

    ``retained_arguments``, ``retained_tool_metadata`` and ``runtime_rules``
    are ORIGINAL retained facts (for example the action ledger's recorded
    intent and the rule rows in force at the time), never re-derived or
    live values: the runtime rule set must digest to the identity recorded
    with the decision, and the tool metadata must be the complete set of
    facts the policy judged under. No live revocation view, principal,
    registry or freeze state is consulted — records decided by such state,
    or by parameter/provenance facts, report ``historical_input_insufficient``.
    """
    evidence = record if isinstance(record, DecisionEvidence) else DecisionEvidence.from_event(record)
    original = evidence.decision
    if evidence.layer in _STATEFUL_LAYERS or evidence.violation in _STATEFUL_LAYERS:
        return ReverificationResult(
            "historical_input_insufficient",
            original,
            missing=("state_at_decision",),
            reason="the decision depended on revocation, freeze or budget state that is not recomputed",
            layer=evidence.layer,
        )
    if original == INPUT_REQUIRED or evidence.layer in _PARAMETER_LAYERS or evidence.violation in _PARAMETER_LAYERS:
        return ReverificationResult(
            "historical_input_insufficient",
            original,
            missing=("parameter_facts",),
            reason="the decision depended on parameter or provenance facts that are not policy inputs",
            layer=evidence.layer,
        )
    # A profile can reproduce its own judgment, but cannot replay a later
    # ceiling, sandbox route, approval consumption or a failed evaluation.
    if (
        original not in {ALLOW, DENY, REQUIRE_APPROVAL}
        or evidence.policy_decision != original
        or evidence.violation not in {"", "policy_hard_deny"}
    ):
        return ReverificationResult(
            "historical_input_insufficient",
            original,
            missing=("decision_facts",),
            reason="the retained profile judgment does not establish the final decision",
            layer=evidence.layer,
        )
    if retained_arguments is not None and tool_arguments_digest(dict(retained_arguments)) != evidence.arguments_hash:
        return ReverificationResult(
            "historical_input_insufficient",
            original,
            missing=("arguments",),
            reason="the supplied arguments do not match the recorded digest",
            policy_version=profile.version,
            layer=evidence.layer,
        )
    recorded_metadata = _complete_tool_metadata(evidence.input_attributes.get("tool_metadata"))
    supplied_metadata = _complete_tool_metadata(retained_tool_metadata)
    metadata = recorded_metadata if retained_tool_metadata is None else supplied_metadata
    if metadata is not None and metadata.get("name") != evidence.tool_name:
        metadata = None
    if recorded_metadata is not None and metadata != recorded_metadata:
        metadata = None
    retained: dict[str, Any] = {
        "tool_name": evidence.tool_name or None,
        "arguments_digest": evidence.arguments_hash or None,
        "arguments": retained_arguments,
        # Only the complete tool facts the decision judged under count; a
        # partial reconstruction from risk flags is not a retained fact.
        "tool_metadata": metadata,
        # The rule set in force must be supplied and match the recorded digest.
        "runtime_rules": _retained_rule_set(evidence, runtime_rules),
    }
    missing = tuple(sorted(name for name in profile.reverification_requirements() if retained.get(name) is None))
    if missing:
        return ReverificationResult(
            "historical_input_insufficient",
            original,
            missing=missing,
            reason=f"the record did not retain {', '.join(missing)} required by policy {profile.version}",
            policy_version=profile.version,
            layer=evidence.layer,
        )
    context = PolicyContext(
        principal=None,
        historical=True,
        tool_name=str(retained["tool_name"]),
        arguments=dict(retained["arguments"] or {}),
        arguments_digest=str(retained["arguments_digest"]),
        tool_metadata=dict(retained["tool_metadata"] or {}),
        runtime_rules=retained["runtime_rules"] or (),
    )
    outcome = await profile.evaluate(context)
    new_decision = _policy_decision_value(outcome.decision)
    reproduced = new_decision == original
    return ReverificationResult(
        "reproduced" if reproduced else "diverges",
        original,
        new_decision,
        (),
        outcome.reason,
        outcome.policy_version,
        outcome.layer.value if outcome.layer is not None else "",
    )


def _policy_decision_value(decision: ActionDecision) -> str:
    if decision is ActionDecision.REQUIRE_APPROVAL:
        return REQUIRE_APPROVAL
    if decision is ActionDecision.ALLOW:
        return ALLOW
    return DENY


def _complete_tool_metadata(metadata: Any) -> dict[str, Any] | None:
    """The retained tool facts only when every policy input was retained."""
    if not isinstance(metadata, Mapping):
        return None
    if any(key not in metadata for key in TOOL_METADATA_KEYS):
        return None  # a partial reconstruction (risk flags only) is not a retained fact
    return {key: metadata[key] for key in TOOL_METADATA_KEYS}


def _retained_rule_set(evidence: DecisionEvidence, runtime_rules: Sequence[Any] | None) -> tuple[Any, ...] | None:
    """The supplied runtime rules only when they are the recorded rule set.

    The decision records the digest of the rules in force; the caller must
    supply exactly that set (``()`` for a decision taken under no runtime
    rules). An absent set, or one that does not match, is insufficient
    input — never an empty default.
    """
    if runtime_rules is None:
        return None
    recorded = evidence.scope_basis.get("runtime_rules")
    if not isinstance(recorded, Mapping) or recorded.get("digest") != runtime_rules_digest(runtime_rules):
        return None
    return tuple(runtime_rules)


def runtime_rule_identities(rules: Sequence[Any]) -> list[dict[str, Any]]:
    """The policy identity of the runtime (``ToolRule``) rules in effect.

    Every identity-bearing field participates — action, pattern, priority
    and argument conditions — so two rule sets that differ only in an
    argument condition never share a digest.
    """
    identities: list[dict[str, Any]] = []
    for rule in rules:
        action = getattr(rule, "action", None)
        if hasattr(rule, "pattern") and action is not None:
            identities.append(
                {
                    "action": getattr(action, "value", str(action)),
                    "pattern": rule.pattern,
                    "priority": getattr(rule, "priority", 0),
                    "arg_conditions": dict(getattr(rule, "arg_conditions", None) or {}),
                }
            )
            continue
        identities.append({"rule": repr(rule)})
    return identities


def runtime_rules_digest(rules: Sequence[Any]) -> str:
    """Digest of the effective runtime rule set (the empty set has a fixed digest)."""
    return policy_digest(runtime_rule_identities(rules))


__all__ = [
    "ALLOW",
    "CLAIM_ATTEMPT_ORIGIN",
    "DENY",
    "DecisionEvidence",
    "EVIDENCE_ORIGIN",
    "EVIDENCE_ORIGINS",
    "EVIDENCE_SCHEMA_VERSION",
    "INPUT_REQUIRED",
    "PRECLAIM_DENIAL_ORIGIN",
    "PREFLIGHT_ORIGIN",
    "RECEIPT_ORIGIN",
    "REQUIRE_APPROVAL",
    "ReverificationOutcome",
    "ReverificationResult",
    "TOOL_METADATA_KEYS",
    "redact_input_attributes",
    "redact_scope_basis",
    "reverify_historical",
    "runtime_rule_identities",
    "runtime_rules_digest",
]
