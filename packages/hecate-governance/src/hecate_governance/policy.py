"""Policy profile interface and the non-disableable safety floor.

The profile interface receives *validated parameter content* — not just the
digest. Parameter-conditional rules (dangerous shell flags, forbidden paths
such as ``.env`` writes) evaluate on the actual arguments; the digest exists
only for approval bindings and ledger identity.

The safety floor is applied by :class:`GovernanceService` unconditionally, in
audit, enforced and rollback modes alike: known revocation or policy hard
denial, a policy-required approval without a valid binding, a missing or
unverifiable identity envelope, unwritable evidence and an exhausted metered
budget each stop new protected actions. The floor never widens the approval
requirement — an action the policy explicitly allows without approval does
not trigger the approval branch.

Every authorization runs ONE fixed-order chain (:class:`DecisionLayer`):
hard deny (identity, revocation and kill switch, then the policy judgment's
enterprise hard bans) → environment and task ceiling (budget, the policy's
environment denial, delegation and task ceilings) → parameter and
provenance check → minimal human approval → scoped allow (inside the
sandbox when the policy requires one). A denial short-circuits every later
layer, so no approval is consulted or consumed for an action an earlier
layer refuses, and an enterprise hard ban always decides before budget or
environment rules. The shared :class:`RevocationView.check_action` contract
lets a freeze implementation (workspace, agent or deployment) plug into the
first layer without the governance package knowing how freezes are stored.
"""

from __future__ import annotations

import hashlib
import json
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

from hecate_governance.action import ActionDecision
from hecate_governance.approval import (
    ActionRequest,
    ApprovalGate,
    ApprovalLedger,
    BindingCheck,
    BindingVerdict,
    ConsumeStatus,
)
from hecate_governance.principal import ActionPrincipal


class BudgetSignal(StrEnum):
    """Budget state as observed by the dispatch boundary."""

    OK = "ok"
    EXHAUSTED = "exhausted"
    RESERVATION_FAILED = "reservation_failed"


@dataclass(frozen=True)
class PolicyContext:
    """Everything one policy evaluation may look at.

    ``arguments`` carries the validated parameter content; ``invocation_id``
    identifies the logical call, ``task_ref`` and ``deployment_id`` bind the
    evaluation to the calling task/deployment so two tasks with different
    grants never share a judgment. ``managed_execution`` is trusted adapter
    provenance (defaults to the stricter managed interpretation); an engine
    explicitly marks local runs. ``approval_ref`` identifies the verified
    action binding for profiles that bridge an expired managed lease.
    """

    principal: ActionPrincipal | None
    tool_name: str
    arguments: Mapping[str, Any]
    arguments_digest: str
    invocation_id: str = ""
    target_resources: tuple[str, ...] = ()
    task_ref: str | None = None
    deployment_id: str | None = None
    metered: bool = False
    budget: BudgetSignal = BudgetSignal.OK
    tool_side_effect: str | None = None
    tool_metadata: Mapping[str, Any] | None = None
    workspace_id: str | None = None
    runtime_rules: tuple[Any, ...] = ()
    managed_execution: bool = True
    approval_ref: str | None = None
    historical: bool = False


class DecisionLayer(StrEnum):
    """The fixed-order layers every action evaluation passes through.

    A layer only runs when every earlier layer allowed the action to
    continue; the recorded layer of a decision is therefore the first one
    that stopped it, or :attr:`DISPATCH` for an allowed action.
    """

    HARD_DENY = "hard_deny"
    TASK_CEILING = "task_ceiling"
    PARAMETERS = "parameters"
    APPROVAL = "approval"
    DISPATCH = "dispatch"


class RevocationReason(StrEnum):
    """Verdicts of :meth:`RevocationView.check_action` (shared T3/T4 contract).

    Every member is a hard denial. ``None`` (allowed to continue) is not a
    member on purpose: it is the plain absence of a verdict.
    """

    PRINCIPAL_REVOKED = "principal_revoked"
    KILL_SWITCH_WORKSPACE = "kill_switch_workspace"
    KILL_SWITCH_AGENT = "kill_switch_agent"
    KILL_SWITCH_DEPLOYMENT = "kill_switch_deployment"
    UNVERIFIED = "revocation_unverified"


@dataclass(frozen=True)
class PolicyTraceStep:
    """One policy layer's judgment inside a profile evaluation."""

    layer: str
    decision: str
    reason: str = ""
    rule_id: str = ""
    hard_deny: bool = False
    sandbox: bool = False


@dataclass(frozen=True)
class PolicyOutcome:
    """One profile's judgment.

    ``layer`` classifies a ``DENY`` as an enterprise hard deny or an
    environment/task-ceiling violation (an ``ALLOW`` carries no layer);
    ``rule_ids`` names the stable identifiers of the rules that decided,
    ``policy_digest`` is the digest of the effective policy inputs,
    ``trace`` keeps every layer's verdict for explainability and
    ``sandbox_required`` marks an allowed or approval-gated action that may
    only dispatch inside the sandbox (both constraints apply at once).
    """

    decision: ActionDecision
    policy_version: str
    reason: str = ""
    tool_scope: tuple[str, ...] = ()
    layer: DecisionLayer | None = None
    rule_ids: tuple[str, ...] = ()
    policy_digest: str = ""
    trace: tuple[PolicyTraceStep, ...] = ()
    sandbox_required: bool = False


@dataclass(frozen=True)
class ParameterVerdict:
    """Layer-3 outcome of one action's parameter and provenance check.

    ``allowed`` lets the chain continue. Otherwise ``reason`` explains the
    refusal, ``rule_id`` is its stable identifier, ``decision`` is the
    recorded decision value (``deny`` or a governed wait such as
    ``input_required``) and ``outcome`` is the governed result recorded
    instead of a business dispatch — ``None`` means a hard refusal.
    """

    allowed: bool
    reason: str = ""
    rule_id: str = ""
    decision: str = "deny"
    outcome: Any = None


ParameterCheck = Callable[["PolicyContext"], Awaitable[ParameterVerdict | None]]
"""Layer-3 hook: returns ``None`` or an allowed verdict to continue, else the refusal."""


@dataclass(frozen=True)
class CeilingVerdict:
    """Layer-2 refusal: the action exceeds its environment or task ceiling."""

    reason: str
    rule_id: str = ""


CeilingCheck = Callable[["PolicyContext"], Awaitable[CeilingVerdict | None]]
"""Layer-2 hook: ``None`` when the action stays within every ceiling."""


class PolicyProfile(ABC):
    """A policy implementation (platform pipeline or runner-local profile)."""

    @property
    @abstractmethod
    def version(self) -> str:
        """Version recorded on decisions for reproducibility."""

    @abstractmethod
    async def evaluate(self, context: PolicyContext) -> PolicyOutcome:
        """Judge one action request; raising fails closed upstream."""

    def reverification_requirements(self) -> frozenset[str]:
        """Policy-context attributes an offline re-evaluation must have retained.

        A historical decision that did not retain one of these attributes
        cannot be re-judged by this profile: the re-verification reports
        ``historical_input_insufficient`` instead of guessing.
        """
        return frozenset({"tool_name", "arguments_digest"})


class RevocationView(ABC):
    """Answers whether a principal is currently revoked (known revocations)."""

    @abstractmethod
    async def is_revoked(self, principal: ActionPrincipal) -> bool:
        """Return ``True`` for a known-revoked principal; unknown → ``False``."""

    async def check_action(self, context: PolicyContext) -> str | None:
        """Verify every revocation scope relevant to one action.

        Returns ``None`` when the relevant scopes are verified and the action
        may continue to the next layer, otherwise one of the
        :class:`RevocationReason` values. The compatibility default knows
        only the principal lifecycle and delegates to :meth:`is_revoked`;
        workspace, agent and deployment freezes are supplied by the
        execution-side implementation. Raising fails closed upstream.
        """
        principal = context.principal
        if principal is None or not principal.actor:
            return None
        if await self.is_revoked(principal):
            return RevocationReason.PRINCIPAL_REVOKED
        return None


class FloorViolation(StrEnum):
    """Which safety-floor branch stopped the action."""

    IDENTITY_MISSING = "identity_missing"
    EVIDENCE_UNWRITABLE = "evidence_unwritable"
    PRINCIPAL_REVOKED = "principal_revoked"
    POLICY_HARD_DENY = "policy_hard_deny"
    APPROVAL_BINDING_INVALID = "approval_binding_invalid"
    BUDGET_EXHAUSTED = "budget_exhausted"
    KILL_SWITCH_WORKSPACE = "kill_switch_workspace"
    KILL_SWITCH_AGENT = "kill_switch_agent"
    KILL_SWITCH_DEPLOYMENT = "kill_switch_deployment"
    REVOCATION_UNVERIFIED = "revocation_unverified"
    PARAMETER_INVALID = "parameter_invalid"
    TASK_CEILING_EXCEEDED = "task_ceiling_exceeded"
    SANDBOX_UNAVAILABLE = "sandbox_unavailable"


@dataclass(frozen=True)
class GovernanceDecision:
    """Result of one authorization through the governance service.

    ``layer`` is the chain layer that decided (``dispatch`` when allowed).
    ``awaiting_approval`` marks a judgment that passed every earlier layer
    and only waits for an approval binding; ``parameter`` carries the
    layer-3 refusal when the parameters or provenance stopped the action;
    ``rule_id`` is the stable identifier of the rule that refused at the
    ceiling, parameter or revocation layer.
    """

    allowed: bool
    reason: str = ""
    violation: FloorViolation | None = None
    policy_outcome: PolicyOutcome | None = None
    binding: BindingVerdict | None = None
    layer: DecisionLayer = DecisionLayer.DISPATCH
    awaiting_approval: bool = False
    parameter: ParameterVerdict | None = None
    rule_id: str = ""


class GovernanceService:
    """Applies the safety floor and one policy profile to action requests.

    The floor runs on every call in every mode — callers cannot switch it off;
    mode selection (audit vs enforced) is a composition concern that decides
    whether the *policy differences* are enforced, never whether the floor is.
    """

    def __init__(
        self,
        profile: PolicyProfile,
        *,
        approval_ledger: ApprovalLedger | None = None,
        revocation: RevocationView | None = None,
        ceiling_check: CeilingCheck | None = None,
        parameter_check: ParameterCheck | None = None,
    ) -> None:
        self._profile = profile
        self._approvals = ApprovalGate(approval_ledger) if approval_ledger is not None else None
        self._revocation = revocation
        self._ceiling_check = ceiling_check
        self._parameter_check = parameter_check

    @property
    def profile(self) -> PolicyProfile:
        """The policy profile judging every action."""
        return self._profile

    @property
    def revocation(self) -> RevocationView | None:
        """The revocation authority consulted at the hard-deny layer."""
        return self._revocation

    async def evaluate(
        self,
        context: PolicyContext,
        *,
        now: datetime,
        evidence_writable: bool = True,
        ceiling_check: CeilingCheck | None = None,
        parameter_check: ParameterCheck | None = None,
    ) -> GovernanceDecision:
        """Run the chain up to — never into — the approval layer.

        Layer 1 (hard deny): identity, evidence, revocation and kill switch,
        then the policy judgment's enterprise hard bans. Layer 2 (environment
        and task ceiling): budget, the policy's environment denial and the
        ceiling hook. Layer 3 (parameters and provenance). Each refusal
        short-circuits the rest. A policy that asks for approval returns
        ``awaiting_approval`` with every earlier layer verified, so an
        approval is only ever requested for an action that is otherwise
        dispatchable.
        """
        bound_ceiling = ceiling_check if ceiling_check is not None else self._ceiling_check
        bound_parameters = parameter_check if parameter_check is not None else self._parameter_check
        principal = context.principal
        if principal is None or not principal.actor:
            return GovernanceDecision(
                False,
                "identity envelope missing or unverifiable",
                FloorViolation.IDENTITY_MISSING,
                layer=DecisionLayer.HARD_DENY,
            )
        if not evidence_writable:
            return GovernanceDecision(
                False,
                "local evidence storage is not writable",
                FloorViolation.EVIDENCE_UNWRITABLE,
                layer=DecisionLayer.HARD_DENY,
            )
        if self._revocation is not None:
            verdict = await self._revocation_verdict(self._revocation, context)
            if verdict is not None:
                violation, reason = verdict
                rule_id = (
                    f"revocation:{violation.value}"
                    if violation
                    in (
                        FloorViolation.PRINCIPAL_REVOKED,
                        FloorViolation.KILL_SWITCH_WORKSPACE,
                        FloorViolation.KILL_SWITCH_AGENT,
                        FloorViolation.KILL_SWITCH_DEPLOYMENT,
                        FloorViolation.REVOCATION_UNVERIFIED,
                    )
                    else ""
                )
                return GovernanceDecision(False, reason, violation, layer=DecisionLayer.HARD_DENY, rule_id=rule_id)
        try:
            outcome = await self._profile.evaluate(context)
        except Exception as error:  # noqa: BLE001 - fail-closed by contract
            return GovernanceDecision(
                False,
                f"policy evaluation failed: {error}",
                FloorViolation.POLICY_HARD_DENY,
                layer=DecisionLayer.HARD_DENY,
            )
        if outcome.decision is ActionDecision.DENY:
            # The policy judgment carries the enterprise hard bans: it is
            # judged before any ceiling so a hard ban always decides first.
            return GovernanceDecision(
                False,
                outcome.reason or "policy denied the action",
                FloorViolation.POLICY_HARD_DENY,
                outcome,
                layer=outcome.layer or DecisionLayer.HARD_DENY,
            )
        if context.metered and context.budget is not BudgetSignal.OK:
            return GovernanceDecision(
                False,
                f"metered budget state is {context.budget.value}",
                FloorViolation.BUDGET_EXHAUSTED,
                outcome,
                layer=DecisionLayer.TASK_CEILING,
                rule_id=f"budget:{context.budget.value}",
            )
        if bound_ceiling is not None:
            ceiling = await self._check_ceiling(bound_ceiling, context)
            if ceiling is not None:
                return GovernanceDecision(
                    False,
                    ceiling.reason,
                    FloorViolation.TASK_CEILING_EXCEEDED,
                    outcome,
                    layer=DecisionLayer.TASK_CEILING,
                    rule_id=ceiling.rule_id,
                )
        if bound_parameters is not None:
            parameter = await self._check_parameters(bound_parameters, context)
            if parameter is not None:
                return GovernanceDecision(
                    False,
                    parameter.reason,
                    FloorViolation.PARAMETER_INVALID,
                    outcome,
                    layer=DecisionLayer.PARAMETERS,
                    parameter=parameter,
                    rule_id=parameter.rule_id,
                )
        if outcome.decision is ActionDecision.REQUIRE_APPROVAL:
            return GovernanceDecision(
                False,
                "policy requires approval",
                None,
                outcome,
                layer=DecisionLayer.APPROVAL,
                awaiting_approval=True,
            )
        # Policy explicitly allows without approval: no approval branch runs.
        return GovernanceDecision(True, outcome.reason, None, outcome)

    async def authorize(
        self,
        context: PolicyContext,
        *,
        approval_ref: str | None = None,
        now: datetime,
        evidence_writable: bool = True,
        ceiling_check: CeilingCheck | None = None,
        parameter_check: ParameterCheck | None = None,
    ) -> GovernanceDecision:
        """Authorize one action request through the whole chain; every denial carries its layer."""
        decision = await self.evaluate(
            context,
            now=now,
            evidence_writable=evidence_writable,
            ceiling_check=ceiling_check,
            parameter_check=parameter_check,
        )
        if decision.violation is not None or decision.parameter is not None:
            return decision
        if decision.policy_outcome is not None and decision.policy_outcome.decision is ActionDecision.REQUIRE_APPROVAL:
            binding = await self.check_approval(context, approval_ref, now)
            allowed = binding.check is BindingCheck.OK
            return GovernanceDecision(
                allowed,
                "" if allowed else f"approval binding invalid: {binding.detail}",
                None if allowed else FloorViolation.APPROVAL_BINDING_INVALID,
                decision.policy_outcome,
                binding,
                DecisionLayer.DISPATCH if allowed else DecisionLayer.APPROVAL,
            )
        return decision

    async def check_approval(self, context: PolicyContext, approval_ref: str | None, now: datetime) -> BindingVerdict:
        """Layer 4: validate and consume the approval bound to exactly this action."""
        if self._approvals is None or approval_ref is None:
            return BindingVerdict(BindingCheck.NOT_APPROVED, detail="no approval binding provided")
        principal = context.principal
        if principal is None:
            return BindingVerdict(BindingCheck.NOT_APPROVED, detail="identity envelope missing")
        request = ActionRequest(
            invocation_id=context.invocation_id,
            tool_name=context.tool_name,
            arguments_digest=context.arguments_digest,
            target_resources=context.target_resources,
            principal_fingerprint=principal.fingerprint(),
            deployment_id=context.deployment_id,
            domains=principal.domains,
            task_scope=context.task_ref,
        )
        verdict = await self._approvals.authorize(approval_ref, request, now=now)
        if verdict.check is not BindingCheck.OK:
            return verdict
        consumption = await self._approvals.consume(approval_ref, request, now=now)
        if consumption.status not in (ConsumeStatus.CONSUMED, ConsumeStatus.SAME_ACTION_REBOUND):
            detail = "approval consumed by another action or invalidated"
            if consumption.binding is not None:
                detail += (
                    f" (status={consumption.status.value}, "
                    f"binding_tool={consumption.binding.tool_name!r}, "
                    f"binding_digest={consumption.binding.arguments_digest[:12]})"
                )
            return BindingVerdict(BindingCheck.NOT_APPROVED, detail=detail)
        return verdict

    async def _check_approval(self, context: PolicyContext, approval_ref: str | None, now: datetime) -> BindingVerdict:
        """Backward-compatible alias of :meth:`check_approval`."""
        return await self.check_approval(context, approval_ref, now)

    @staticmethod
    async def _revocation_verdict(view: RevocationView, context: PolicyContext) -> tuple[FloorViolation, str] | None:
        """Layer 1 revocation: any verdict or query failure stops the action.

        An unrecognized verdict is treated as unverifiable — never as a pass.
        """
        try:
            reason = await view.check_action(context)
        except Exception:  # noqa: BLE001 - an unverifiable revocation state fails closed
            reason = RevocationReason.UNVERIFIED
        if reason is None:
            return None
        if reason == RevocationReason.PRINCIPAL_REVOKED:
            return FloorViolation.PRINCIPAL_REVOKED, "principal authorization has been revoked"
        if reason == RevocationReason.KILL_SWITCH_WORKSPACE:
            return FloorViolation.KILL_SWITCH_WORKSPACE, "kill switch active: workspace is frozen"
        if reason == RevocationReason.KILL_SWITCH_AGENT:
            return FloorViolation.KILL_SWITCH_AGENT, "kill switch active: agent is frozen"
        if reason == RevocationReason.KILL_SWITCH_DEPLOYMENT:
            return FloorViolation.KILL_SWITCH_DEPLOYMENT, "kill switch active: deployment is frozen"
        if reason == RevocationReason.UNVERIFIED:
            return FloorViolation.REVOCATION_UNVERIFIED, "revocation state could not be verified"
        return FloorViolation.REVOCATION_UNVERIFIED, "revocation state is unrecognized"

    async def _check_parameters(self, check: ParameterCheck, context: PolicyContext) -> ParameterVerdict | None:
        """Layer 3: a raising check is a refusal, never a pass."""
        try:
            verdict = await check(context)
        except Exception as error:  # noqa: BLE001 - fail-closed by contract
            return ParameterVerdict(False, f"parameter check failed: {type(error).__name__}", "parameter_check_failed")
        if verdict is None or verdict.allowed:
            return None
        return verdict

    @staticmethod
    async def _check_ceiling(check: CeilingCheck, context: PolicyContext) -> CeilingVerdict | None:
        """Layer 2: a raising ceiling check is a refusal, never a pass."""
        try:
            return await check(context)
        except Exception as error:  # noqa: BLE001 - an unverifiable ceiling fails closed
            return CeilingVerdict(
                f"task ceiling could not be verified: {type(error).__name__}", "task_ceiling:unverified"
            )


def policy_digest(payload: Any) -> str:
    """Digest of the effective policy inputs a judgment was taken under."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=repr)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
