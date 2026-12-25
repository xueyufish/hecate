"""Platform governance assembly (step7 local slice; M2-T3 single action chain).

Wires the shared ``GovernanceService`` to platform policy machinery:

- profile: the existing ``ToolPolicyPipeline`` via ``PipelinePolicyProfile``
- revocation: the agent principal lifecycle plus the shared
  ``RevocationView.check_action`` contract (principal revocation and the
  workspace/agent/deployment kill switch stop new actions first)
- layer 2: the environment/task ceiling — delegation, compensation pairs
  and the run's frozen task authorization limits
- layer 3: parameters and provenance — REST write account guard, JSON
  schema and the controller field provenance guard (write-once included)
- mode: ``GOVERNANCE_MODE`` setting — ``audit`` (default) logs every judgment
  and leaves policy differences to the legacy path, ``enforced`` makes the
  governance decision authoritative, ``off`` is the rollback switch.

The safety floor inside ``GovernanceService`` runs in every mode; the mode
only decides how policy *differences* are treated, never whether the floor
applies. Judgment is per call — no result caching across tasks.

Every platform entry (controller executor, Deep Agents gateway, fixed
process handlers, REST tasks, chat sync/SSE, schedules, events, child runs
and the MCP/REST gateway) dispatches through :meth:`PlatformGovernance.execute_tool`
— the one authoritative boundary. ``ToolCallExecutor`` and the harness
gateway run the SAME authoritative chain (:meth:`PlatformGovernance.preflight`
— hard deny, ceiling, parameters, sandbox feasibility, with trusted
registry metadata) before any approval callback or gate, so a human is only
ever asked to approve an action every earlier layer admitted, and a refusal
at an entry leaves zero asks, zero consumption and zero dispatch.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from inspect import iscoroutinefunction
from typing import TYPE_CHECKING, Any

from hecate_governance.action import target_resources_for, tool_arguments_digest
from hecate_governance.approval import BindingCheck
from hecate_governance.claims import (
    ActionClaimLedger,
    ClaimOutcome,
    ClaimRecord,
    ClaimStatus,
)
from hecate_governance.delegation import DelegationLink, effective_delegation_domains
from hecate_governance.facts import ToolCandidate, ToolFacts
from hecate_governance.invocation import INVOCATION_NAMESPACE_MODEL, new_invocation_id
from hecate_governance.policy import (
    BudgetSignal,
    CeilingVerdict,
    DecisionLayer,
    FloorViolation,
    GovernanceDecision,
    GovernanceService,
    ParameterVerdict,
    PolicyContext,
    PolicyOutcome,
    PolicyProfile,
    policy_digest,
)
from hecate_governance.principal import ActionPrincipal, PrincipalSource
from hecate_governance.usage import BudgetGate, ReservationStatus, UsageRecord, UsageStatus
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from hecate.execution.governance_revocation import PrincipalLifecycleRevocation
from hecate.execution.rest_write import REST_WRITE_REFUSED, RestWriteRefusedError
from hecate.tools.policy.decision_evidence import (
    ALLOW,
    CLAIM_ATTEMPT_ORIGIN,
    DENY,
    EVIDENCE_ORIGIN,
    INPUT_REQUIRED,
    PRECLAIM_DENIAL_ORIGIN,
    PREFLIGHT_ORIGIN,
    RECEIPT_ORIGIN,
    REQUIRE_APPROVAL,
    DecisionEvidence,
    redact_input_attributes,
    redact_scope_basis,
    runtime_rule_identities,
)
from hecate.tools.policy.environment import SERVER_ENVIRONMENT, EnvironmentCeiling, EnvironmentTier
from hecate.tools.policy.governance_adapter import PipelinePolicyProfile

if TYPE_CHECKING:
    from hecate.contracts.execution.request import TaskAuthorizationSnapshot
    from hecate.execution.field_provenance import ControllerFieldProvenanceGuard
    from hecate.execution.rest_write import RestWriteExecutor
    from hecate.execution.task_authorization import TaskAuthorizationSurface

logger = logging.getLogger(__name__)


class GovernanceMode(StrEnum):
    """How policy differences are treated at dispatch."""

    AUDIT = "audit"
    ENFORCED = "enforced"
    OFF = "off"


class BudgetRefusedError(RuntimeError):
    """A metered call was refused by the budget reservation."""

    terminal_execution = True


class GovernanceDeniedError(PermissionError):
    """A protected tool call was denied by the governance judgment."""

    def __init__(
        self, reason: str, *, violation: FloorViolation | None = None, layer: DecisionLayer | None = None
    ) -> None:
        self.reason = reason
        self.violation = violation
        self.layer = layer
        super().__init__(reason)


class DecisionEvidenceWriter:
    """Reliable, write-ahead persistence of one decision evidence record.

    A controlled action's authoritative evidence must survive the process:
    implementations commit the record before the caller dispatches and raise
    on failure — the boundary then refuses the action instead of running it
    without evidence.
    """

    async def persist_required(self, event: dict[str, Any]) -> None:  # pragma: no cover - interface
        raise NotImplementedError


MetadataLookup = Callable[[str], Awaitable[Mapping[str, Any]]]
"""Trusted registry metadata of one tool (``ToolRegistry.describe`` shaped)."""


@dataclass(frozen=True)
class PreflightVerdict:
    """Authoritative pre-approval evaluation of one proposed action (layers 1–3).

    ``allowed`` lets the action proceed to approval (``requires_approval``)
    or dispatch. A refusal carries its chain ``layer``, the floor
    ``violation`` and ``reason``; ``governed_outcome`` is a layer-3 governed
    result (input request, provenance refusal) that replaces dispatch without
    any approval. ``evidence`` is the recorded judgment.
    """

    allowed: bool
    requires_approval: bool = False
    sandbox_required: bool = False
    reason: str = ""
    violation: FloorViolation | None = None
    layer: DecisionLayer | None = None
    governed_outcome: Any = None
    evidence: DecisionEvidence | None = None


@dataclass(frozen=True)
class _Prepared:
    """The verified inputs of one chain evaluation."""

    name: str
    arguments: dict[str, Any]
    call_context: dict[str, Any]
    call_identity: dict[str, Any]
    principal: ActionPrincipal
    gov_context: PolicyContext
    policy_version: str
    policy_digest: str


class PlatformGovernance:
    """Composition-owned facade over ``GovernanceService``.

    Builds the verified envelope for platform tool calls (the executing agent
    principal is the server-side identity of the engine path; human
    attribution arrives through the entry identity when provided), evaluates
    per call through the fixed-order chain, records the decision evidence
    and records the judgment with the active mode.
    """

    def __init__(
        self,
        service: GovernanceService,
        mode: GovernanceMode = GovernanceMode.AUDIT,
        *,
        facts_sink: Any = None,
        compensations: Any = None,
        action_claims: ActionClaimLedger | None = None,
        model_budget: BudgetGate | None = None,
        identity: dict[str, Any] | None = None,
        workspace_id: Any = None,
        field_guard: ControllerFieldProvenanceGuard | None = None,
        rest_write_guard: RestWriteExecutor | None = None,
        task_authorization: tuple[TaskAuthorizationSnapshot, TaskAuthorizationSurface] | None = None,
        evidence_writer: DecisionEvidenceWriter | None = None,
        require_durable_evidence: bool = False,
        metadata_lookup: MetadataLookup | None = None,
        sandbox_route: Callable[[str], bool] | None = None,
        environment: EnvironmentCeiling = SERVER_ENVIRONMENT,
    ) -> None:
        self._environment = environment
        self._identity = dict(identity or {})
        self._workspace_id = workspace_id
        self._service = service
        self.mode = mode
        # Observable tool facts go to an injectable sink (tests collect; the
        # default emits a structured log for step10 to export).
        self._facts_sink = facts_sink
        self._compensations = compensations
        self._facts: dict[str, ToolFacts] = {}
        # Claim/receipt authority for ledger-less paths (chat, gateway direct).
        # Ledger-backed paths keep their own ledger as exclusive claim owner.
        self._claims = action_claims
        # step7 4.4: budget gate for metered model calls (call-level ids).
        self._model_budget = model_budget
        # Trusted field provenance of one protected controller Run; absent
        # everywhere else, so every other path keeps its exact behavior.
        self._field_guard = field_guard
        # REST write account constraint of one declared controller Run;
        # absent everywhere else, so every other path keeps its exact
        # behavior (no REST executor, no account checks).
        self._rest_write_guard = rest_write_guard
        # The run's frozen task authorization limits (M1-T5a S01); absent
        # for runs admitted without a snapshot.
        self._task_authorization = task_authorization
        # Write-ahead evidence store for controlled actions; absent in stub
        # assemblies without a database (best-effort audit only, unless
        # ``require_durable_evidence`` makes the evidence mandatory).
        self._evidence_writer = evidence_writer
        self._require_durable_evidence = require_durable_evidence
        # Trusted registry metadata for the parameter layer and the policy's
        # tool facts; the production port binds its registry's ``describe``.
        # Without it (stub assemblies) the caller's context metadata is used.
        self._metadata_lookup = metadata_lookup
        # Whether this facade's dispatches can enter the sandbox: the
        # production port routes through the kernel's sandbox port when the
        # pre-approval evaluation requires it.
        self._sandbox_route = sandbox_route
        self._resource_receipt_check: Callable[[PlatformGovernance, str, str, dict, dict], Awaitable[bool]] | None = (
            None
        )
        self.last_evidence: DecisionEvidence | None = None

    def with_identity(self, identity: dict[str, Any], workspace_id: Any = None) -> PlatformGovernance:
        """Bind a verified entry without mutating a facade shared by callers."""
        from copy import copy

        bound = copy(self)
        bound._identity = dict(identity)
        if workspace_id is not None:
            bound._workspace_id = workspace_id
        return bound

    def with_metadata_lookup(self, lookup: MetadataLookup) -> PlatformGovernance:
        """Bind the trusted registry metadata source without mutating a shared facade."""
        from copy import copy

        bound = copy(self)
        bound._metadata_lookup = lookup
        return bound

    def with_sandbox_route(self, available: Callable[[str], bool]) -> PlatformGovernance:
        """Declare whether this facade's dispatches can enter the sandbox."""
        from copy import copy

        bound = copy(self)
        bound._sandbox_route = available
        return bound

    def with_resource_receipt_check(
        self, check: Callable[[PlatformGovernance, str, str, dict, dict], Awaitable[bool]]
    ) -> PlatformGovernance:
        """Bind release checks for locally claimed results to the production port."""
        from copy import copy

        bound = copy(self)
        bound._resource_receipt_check = check
        return bound

    def with_field_guard(self, guard: ControllerFieldProvenanceGuard) -> PlatformGovernance:
        """Bind one Run's field provenance guard without mutating a shared facade."""
        from copy import copy

        bound = copy(self)
        bound._field_guard = guard
        return bound

    def with_rest_write_guard(self, guard: RestWriteExecutor) -> PlatformGovernance:
        """Bind one Run's REST write account guard without mutating a shared facade."""
        from copy import copy

        bound = copy(self)
        bound._rest_write_guard = guard
        return bound

    def with_task_authorization(
        self,
        snapshot: TaskAuthorizationSnapshot,
        surface: TaskAuthorizationSurface,
    ) -> PlatformGovernance:
        """Bind one run's frozen task authorization ceiling without mutating a shared facade."""
        from copy import copy

        bound = copy(self)
        bound._task_authorization = (snapshot, surface)
        return bound

    @property
    def evidence_writer(self) -> DecisionEvidenceWriter | None:
        """The write-ahead evidence store, when one is configured."""
        return self._evidence_writer

    @property
    def metadata_lookup(self) -> MetadataLookup | None:
        """The trusted registry metadata source, when one is bound."""
        return self._metadata_lookup

    # -- the authoritative chain ------------------------------------------------

    async def _prepare(
        self,
        *,
        name: str,
        arguments: dict[str, Any],
        context: dict[str, Any] | None,
        identity: dict[str, Any] | None,
        invocation_id: str | None,
        metadata_lookup: MetadataLookup | None = None,
    ) -> _Prepared:
        """Verify the inputs of one evaluation: identity and trusted tool facts first.

        The registry metadata is read before any layer judges, so the policy
        sees the tool's real risk facts and the parameter layer can validate
        the schema. An unresolvable tool is remembered and refused at the
        parameter layer (the policy may still deny it earlier by name).
        """
        call_context = dict(context or {})
        call_context["environment"] = self._environment.tier.value
        call_identity = dict(self._identity if identity is None else identity)
        principal = self.build_principal(call_context, call_identity)
        lookup = metadata_lookup or self._metadata_lookup
        if lookup is not None:
            try:
                call_context["tool_metadata"] = dict(await lookup(name))
            except Exception as error:  # noqa: BLE001 - an unverifiable tool fails closed at layer 3
                call_context["tool_metadata"] = None
                call_context["metadata_error"] = type(error).__name__
        gov_context = self._policy_context(
            name=name,
            arguments=arguments,
            call_context=call_context,
            call_identity=call_identity,
            principal=principal,
            invocation_id=invocation_id,
        )
        profile = self._service.profile
        return _Prepared(
            name=name,
            arguments=arguments,
            call_context=call_context,
            call_identity=call_identity,
            principal=principal,
            gov_context=gov_context,
            policy_version=profile.version,
            policy_digest=policy_digest(
                {"version": profile.version, "runtime_rules": runtime_rule_identities(gov_context.runtime_rules)}
            ),
        )

    async def _evaluate(
        self,
        prepared: _Prepared,
        *,
        registry: Any = None,
        origin: str = EVIDENCE_ORIGIN,
        sandbox_only: bool = False,
        receipt_only: bool = False,
    ) -> GovernanceDecision:
        """Evaluate layers 1–3 and sandbox feasibility without consuming an approval."""
        call_context = prepared.call_context

        async def _ceiling_check(_context: PolicyContext) -> CeilingVerdict | None:
            return self._ceiling_verdict(
                prepared.name, prepared.arguments, prepared.call_identity, prepared.principal, call_context
            )

        async def _parameter_check(_context: PolicyContext) -> ParameterVerdict | None:
            if receipt_only:
                return None
            return await self._parameter_verdict(prepared.name, prepared.arguments, call_context)

        require_evidence = self._require_durable_evidence or origin == RECEIPT_ORIGIN
        evidence_writable = self._evidence_writer is not None or not require_evidence
        # Evaluate revocation against the original server-owned run. Approval
        # bindings keep the scope they were minted with (including legacy sessions).
        decision = await self._service.evaluate(
            self._revocation_context(prepared),
            now=datetime.now(UTC),
            evidence_writable=evidence_writable,
            ceiling_check=_ceiling_check,
            parameter_check=_parameter_check,
        )
        if receipt_only and decision.violation is None:
            if origin != RECEIPT_ORIGIN:
                return decision
            # An ask governs the original effect. A settled receipt needs
            # current release authorization, never another approval consumption.
            decision = GovernanceDecision(
                True, "settled receipt release allowed", policy_outcome=decision.policy_outcome
            )
        elif decision.violation is None and decision.parameter is None:
            unavailable = self._sandbox_unavailable(
                decision.policy_outcome, prepared.name, registry, sandbox_only=sandbox_only
            )
            if unavailable is not None:
                decision = unavailable
        return decision

    async def _authorize_dispatch(
        self,
        prepared: _Prepared,
        decision: GovernanceDecision,
        *,
        approval_ref: str | None = None,
    ) -> GovernanceDecision:
        """Consume the execution owner's approval and persist its final judgment."""
        if decision.awaiting_approval:
            ref = approval_ref if approval_ref is not None else prepared.call_context.get("approval_ref")
            binding = await self._service.check_approval(prepared.gov_context, ref, datetime.now(UTC))
            allowed = binding.check is BindingCheck.OK
            decision = GovernanceDecision(
                allowed,
                "" if allowed else f"approval binding invalid: {binding.detail}",
                None if allowed else FloorViolation.APPROVAL_BINDING_INVALID,
                decision.policy_outcome,
                binding,
                DecisionLayer.DISPATCH if allowed else DecisionLayer.APPROVAL,
            )
        return await self._audit(prepared, decision, EVIDENCE_ORIGIN)

    async def _audit(self, prepared: _Prepared, decision: GovernanceDecision, origin: str) -> GovernanceDecision:
        """Persist a judgment without advancing the action or spending an approval."""
        decision = await self._record_evidence(decision, prepared, origin)
        self._log_decision(prepared.name, prepared.principal, decision)
        return decision

    @staticmethod
    def _revocation_context(prepared: _Prepared) -> PolicyContext:
        context = prepared.gov_context
        return replace(
            context,
            task_ref=_first_text(prepared.call_identity.get("task_ref"), context.task_ref),
            deployment_id=_first_text(prepared.call_identity.get("run_deployment_id"), context.deployment_id),
        )

    def _sandbox_unavailable(
        self, outcome: PolicyOutcome | None, name: str, registry: Any, *, sandbox_only: bool
    ) -> GovernanceDecision | None:
        """Refuse a sandbox-bound action without a concrete sandbox outlet."""
        if not sandbox_only and (outcome is None or not outcome.sandbox_required):
            return None
        if registry is not None:
            feasible = supports_sandbox_dispatch(registry, name)
        else:
            feasible = self._sandbox_route is not None and self._sandbox_route(name)
        if feasible:
            return None
        return GovernanceDecision(
            False,
            "sandbox execution is required but no sandbox dispatcher is available",
            FloorViolation.SANDBOX_UNAVAILABLE,
            outcome,
            layer=DecisionLayer.DISPATCH,
            rule_id="sandbox:unavailable",
        )

    async def authorize_tool_call(
        self,
        *,
        name: str,
        arguments: dict[str, Any],
        context: dict[str, Any] | None = None,
        identity: dict[str, Any] | None = None,
        invocation_id: str | None = None,
        approval_ref: str | None = None,
    ) -> GovernanceDecision:
        """Judge one platform tool call through the whole chain (per call).

        Hard deny (identity, revocation/kill switch, enterprise hard bans) →
        environment and task ceiling → parameters and provenance → sandbox
        feasibility → approval binding. The decision evidence is recorded
        before the caller may dispatch.
        """
        prepared = await self._prepare(
            name=name, arguments=arguments, context=context, identity=identity, invocation_id=invocation_id
        )
        # An omitted explicit reference defers to the call context's
        # ``approval_ref`` (the executor passes the approved binding there).
        decision = await self._evaluate(prepared)
        return await self._authorize_dispatch(prepared, decision, approval_ref=approval_ref)

    async def preflight(
        self,
        name: str,
        arguments: dict[str, Any],
        context: dict[str, Any] | None = None,
        *,
        receipt_only: bool = False,
    ) -> PreflightVerdict:
        """The authoritative pre-approval evaluation: layers 1–3 plus sandbox feasibility.

        Executors and harness gateways run this BEFORE consulting a human:
        the same chain, the same trusted tool facts and the same evidence
        path as the dispatch boundary, stopping short of the approval
        binding. A refusal here means zero asks, zero consumption and zero
        dispatch; an allowed verdict only authorizes asking. A receipt-only
        check verifies current authorization without judging a past write's
        parameters again or testing whether a new dispatch is feasible.
        """
        prepared = await self._prepare(
            name=name, arguments=arguments, context=context, identity=None, invocation_id=None
        )
        decision = await self._evaluate(prepared, origin=PREFLIGHT_ORIGIN, receipt_only=receipt_only)
        if not receipt_only or decision.violation is not None:
            decision = await self._audit(prepared, decision, PREFLIGHT_ORIGIN)
        parameter = decision.parameter
        governed = parameter.outcome if parameter is not None else None
        return PreflightVerdict(
            allowed=decision.violation is None and parameter is None,
            requires_approval=decision.awaiting_approval,
            sandbox_required=bool(
                decision.policy_outcome is not None
                and decision.policy_outcome.sandbox_required
                and decision.violation is None
            ),
            reason=decision.reason,
            violation=decision.violation,
            layer=decision.layer if not decision.allowed else None,
            governed_outcome=governed,
            evidence=self.last_evidence,
        )

    async def pre_approval_check(
        self, name: str, arguments: dict[str, Any], context: dict[str, Any] | None = None
    ) -> Any:
        """Kernel-facing adapter of :meth:`preflight` for executor and gateway pre-filters.

        Returns the governed outcome that replaces dispatch (settled by the
        authoritative boundary), or ``None`` when the action may proceed to
        approval; raises :class:`GovernanceDeniedError` for every refusal.
        When the policy bounds the action to the sandbox, the server-built
        hook context is marked so the kernel routes the dispatch through its
        sandbox port.
        """
        verdict = await self.preflight(name, arguments, context)
        if verdict.allowed:
            if context is not None:
                context["governance_requires_approval"] = verdict.requires_approval
                if verdict.sandbox_required:
                    context["sandbox_required"] = True
            return None
        if verdict.governed_outcome is not None:
            return verdict.governed_outcome
        raise GovernanceDeniedError(verdict.reason, violation=verdict.violation, layer=verdict.layer)

    def _log_decision(self, name: str, principal: ActionPrincipal, decision: GovernanceDecision) -> None:
        actor = principal.actor
        if self.mode is GovernanceMode.ENFORCED:
            logger.info(
                "governance[enforced] tool=%s actor=%s allowed=%s violation=%s",
                name,
                actor,
                decision.allowed,
                decision.violation.value if decision.violation else None,
            )
        else:
            # Audit (and rollback): every judgment is logged; the floor inside
            # the service already blocked what must not run.
            logger.info(
                "governance[%s] tool=%s actor=%s allowed=%s violation=%s reason=%s",
                self.mode.value,
                name,
                actor,
                decision.allowed,
                decision.violation.value if decision.violation else None,
                decision.reason,
            )

    def _policy_context(
        self,
        *,
        name: str,
        arguments: dict[str, Any],
        call_context: dict[str, Any],
        call_identity: dict[str, Any],
        principal: ActionPrincipal,
        invocation_id: str | None,
    ) -> PolicyContext:
        metered = bool(call_context.get("metered", False))
        return PolicyContext(
            principal=principal,
            tool_name=name,
            arguments=arguments,
            arguments_digest=tool_arguments_digest(arguments),
            invocation_id=invocation_id or call_context.get("invocation_id") or "",
            target_resources=target_resources_for(arguments),
            task_ref=(
                str(call_identity["task_scope"])
                if call_identity.get("task_scope")
                else str(call_context.get("log_session_id"))
                if call_context.get("log_session_id")
                else str(call_context.get("session_id"))
                if call_context.get("session_id")
                else None
            ),
            deployment_id=call_identity.get("deployment_id"),
            workspace_id=str(self._workspace_id) if self._workspace_id else None,
            tool_metadata=call_context.get("tool_metadata"),
            runtime_rules=tuple(call_context.get("tool_policy_rules") or ()),
            metered=metered,
            budget=BudgetSignal.EXHAUSTED if call_context.get("budget_exhausted") else BudgetSignal.OK,
            tool_side_effect=call_context.get("tool_side_effect"),
        )

    @staticmethod
    def build_principal(call_context: dict[str, Any], call_identity: dict[str, Any]) -> ActionPrincipal:
        """Derive the verified envelope for one call (shared by judge+claim)."""
        actor = call_identity.get("actor") or _default_actor(call_context)
        if not actor:
            return ActionPrincipal(actor="", source=PrincipalSource.PLATFORM_ENTRY)
        return ActionPrincipal.from_verified_claims(
            {"sub": actor},
            source=PrincipalSource.PLATFORM_ENTRY,
            domains=tuple(call_identity.get("data_domains") or ()),
            agent_principal=call_identity.get("agent_principal"),
            on_behalf_of=call_identity.get("on_behalf_of"),
            delegation_id=call_identity.get("delegation_id"),
            deployment_id=call_identity.get("deployment_id"),
        )

    def claim_principal(self, context: dict[str, Any] | None = None) -> ActionPrincipal:
        """The envelope for the claim record (same derivation as judgment)."""
        return self.build_principal(dict(context or {}), self._identity)

    @staticmethod
    def invocation_key(tool_name: str, arguments: dict[str, Any], context: dict | None = None) -> str:
        """Use a caller's stable logical invocation, or allocate a fresh action."""
        import uuid

        return str((context or {}).get("invocation_id") or f"tool:{uuid.uuid4()}")

    def _claim_key(self, name: str, arguments: dict, context: dict) -> str:
        import hashlib

        key = self.invocation_key(name, arguments, context)
        if context.get("ledger_owned"):
            return key
        principal = self.claim_principal(context)
        namespace = f"{self._workspace_id}:{principal.fingerprint()}:{context.get('session_id')}:{key}"
        return f"tool:{hashlib.sha256(namespace.encode()).hexdigest()}"

    # -- layer 2: environment and task ceiling -----------------------------------

    def _ceiling_verdict(
        self,
        name: str,
        arguments: dict[str, Any],
        call_identity: dict[str, Any],
        principal: ActionPrincipal,
        call_context: dict[str, Any],
    ) -> CeilingVerdict | None:
        """Every ceiling the action must stay within; the first violation wins."""
        if not self._environment.permits(
            name, workspace_id=str(self._workspace_id) if self._workspace_id else None, actor=principal.actor
        ):
            return CeilingVerdict(
                "tool exceeds the execution environment ceiling", f"environment:{self._environment.tier.value}:denied"
            )
        if call_context.get("proposal_policy_refused") is True:
            return CeilingVerdict("proposal refused by the task access policy", "proposal:policy_denied")
        delegation_reason = self._delegation_check(call_identity, principal)
        if delegation_reason is not None:
            return CeilingVerdict(delegation_reason, "delegation:denied")
        compensation_reason = self._compensation_check(name, call_context)
        if compensation_reason is not None:
            return CeilingVerdict(compensation_reason, "compensation:undeclared")
        if self._task_authorization is not None:
            from hecate.execution.task_authorization import check_task_action_authorization

            snapshot, surface = self._task_authorization
            denial = check_task_action_authorization(snapshot, surface, name, arguments)
            if denial is not None:
                return CeilingVerdict(
                    f"task_authorization: {denial.code}: {denial.reason}", f"task_authorization:{denial.code}"
                )
        return None

    def task_ceiling_basis(self) -> dict[str, Any] | None:
        """The frozen task authorization limits in effect, for decision evidence."""
        if self._task_authorization is None:
            return None
        snapshot, surface = self._task_authorization
        return {
            "max_grantable_scope": list(snapshot.max_grantable_scope),
            "source_scopes": list(snapshot.source_scopes),
            "egress_policy": dict(snapshot.egress_policy or {}),
            "scope_tool_patterns": {scope: list(patterns) for scope, patterns in surface.scope_tool_patterns.items()},
        }

    # -- layer 3: parameters and provenance --------------------------------------

    async def _parameter_verdict(
        self, name: str, arguments: dict[str, Any], call_context: dict[str, Any]
    ) -> ParameterVerdict | None:
        """Schema, REST write account and field provenance (write-once included).

        A refusal never reaches a human approver or the business call. The
        REST write guard runs before the schema so a known no-effect refusal
        is recognized even for an invalid input shape. The schema is the
        trusted registry's, read before any layer judged; a tool whose
        trusted facts cannot be resolved is refused outright.
        """
        blocked = (
            self._rest_write_guard.check_arguments(name, arguments) if self._rest_write_guard is not None else None
        )
        if blocked is not None:
            reason = str((blocked or {}).get("reason") or "rest_write_refused")
            return ParameterVerdict(False, f"rest write refused: {reason}", f"rest_write:{reason}", DENY, blocked)
        if call_context.get("proposal_schema_refused") is True:
            return ParameterVerdict(False, "input violates the frozen tool schema", "schema:frozen", DENY, None)
        metadata_error = call_context.get("metadata_error")
        if metadata_error:
            return ParameterVerdict(
                False, f"tool metadata unavailable: {metadata_error}", "metadata:unavailable", DENY, None
            )
        metadata = call_context.get("tool_metadata") or {}
        schema = metadata.get("parameters") if isinstance(metadata, dict) else None
        if schema:
            errors = _validator_errors(schema, arguments)
            if errors:
                return ParameterVerdict(
                    False, f"input schema invalid: {errors[0].validator}", "schema:invalid", DENY, None
                )
        if self._field_guard is not None:
            return _provenance_verdict(await self._field_guard.check(name, arguments, call_context))
        return None

    async def _release_receipt(self, key: str, name: str, arguments: dict, context: dict, result: Any) -> Any:
        """Authorize and audit external release under the already normalized claim key."""
        if self._resource_receipt_check is not None and not await self._resource_receipt_check(
            self, key, name, arguments, context
        ):
            raise GovernanceDeniedError(
                "Original action is settled. Original receipt withheld by current resource authorization."
            )
        if self._environment.tier is EnvironmentTier.SERVER:
            return result
        prepared = await self._prepare(
            name=name,
            arguments=arguments,
            context={**context, "invocation_id": key},
            identity=None,
            invocation_id=key,
        )
        decision = await self._evaluate(prepared, origin=RECEIPT_ORIGIN, receipt_only=True)
        decision = await self._audit(prepared, decision, RECEIPT_ORIGIN)
        if not decision.allowed:
            raise GovernanceDeniedError(decision.reason, violation=decision.violation, layer=decision.layer)
        return result

    @staticmethod
    def _resource_basis_key(action_key: str) -> str:
        import hashlib

        return f"resource-basis:{hashlib.sha256(action_key.encode()).hexdigest()}"

    async def bind_resource_receipt(self, action_key: str, name: str, arguments: dict, basis: dict) -> None:
        """Persist the original resource binding before the business request is sent."""
        if self._claims is None:
            raise GovernanceDeniedError("resource receipt requires a durable authority")
        key = self._resource_basis_key(action_key)
        claim = await self.begin_claim(
            key, tool_name=name, arguments=arguments, principal=self.claim_principal(), side_effect_class="read"
        )
        if claim.status is not ClaimStatus.CLAIMED:
            raise GovernanceDeniedError("resource receipt binding already exists")
        await self.finish_claim(key, succeeded=True, result=basis)

    async def resource_receipt(self, action_key: str) -> ClaimRecord | None:
        """Resolve the resource evidence for an action without dispatching it."""
        if self._claims is None:
            return None
        return await self._claims.resolve(self._resource_basis_key(action_key))

    def registry_receipt_basis(self, route: str) -> dict[str, Any]:
        """Scope a verified registry execution route to the current workspace."""
        return {"registry_route": route, "workspace": str(self._workspace_id)}

    def rest_write_refusal_basis(self) -> dict[str, Any] | None:
        """Identify a server-generated REST write refusal with no downstream effect."""
        if self._rest_write_guard is None:
            return None
        return {"rest_write_refusal": self._rest_write_guard.receipt_binding(), "workspace": str(self._workspace_id)}

    async def _bind_rest_write_refusal(self, key: str, name: str, arguments: dict) -> None:
        basis = self.rest_write_refusal_basis()
        if self._claims is not None and basis is not None:
            await self.bind_resource_receipt(key, name, arguments, basis)

    async def completed_result(self, name: str, arguments: dict, context: dict) -> tuple[bool, Any]:
        """Read a decided receipt before applying authorization for new effects."""
        from hecate_governance.claims import OutcomeUnknownError

        if self._claims is None or context.get("ledger_owned"):
            return False, None
        if not context.get("invocation_id"):
            raise GovernanceDeniedError("replay requires an invocation_id when action claims are configured")
        key = self._claim_key(name, arguments, context)
        existing = await self._claims.resolve(key)
        if existing is None:
            return False, None
        if (
            existing.tool_name != name
            or existing.arguments_digest != tool_arguments_digest(arguments)
            or existing.principal_fingerprint != self.claim_principal(context).fingerprint()
        ):
            raise GovernanceDeniedError("invocation identity or arguments conflict")
        if existing.completed and existing.succeeded:
            return True, await self._release_receipt(key, name, arguments, context, existing.result)
        if not existing.completed:
            raise OutcomeUnknownError("invocation already claimed; reconciliation required before retry")
        return False, None

    async def execute_tool(
        self,
        registry: Any,
        name: str,
        arguments: dict | str,
        context: dict | None = None,
        *,
        sandbox_only: bool = False,
    ) -> Any:
        """Authorize, claim, dispatch and persist one logical tool action.

        Evaluate the hard limits before taking the claim. Only the claim
        owner can consume an approval or record a new business decision.
        An external ledger already owns its action when it enters here.
        """
        import json as _json

        from hecate_governance.claims import OutcomeUnknownError

        if isinstance(arguments, str):
            # Model-emitted arguments arrive as a raw JSON string; normalize
            # BEFORE the digest so the approval binding's arguments_digest
            # (saved from the parsed dict at approval time) matches.
            try:
                arguments = _json.loads(arguments)
            except _json.JSONDecodeError as exc:
                raise GovernanceDeniedError("tool arguments are not valid JSON") from exc
        if not isinstance(arguments, dict):
            raise GovernanceDeniedError("tool arguments must be a JSON object")
        call_context = dict(context or {})
        call_context.setdefault("invocation_id", self.invocation_key(name, arguments, call_context))
        replayed, result = await self.completed_result(name, arguments, call_context)
        if replayed:
            return result
        key = self._claim_key(name, arguments, call_context)
        principal = self.claim_principal(call_context)
        call_context["invocation_id"] = key
        local_claim = self._claims is not None and not call_context.get("ledger_owned")
        describe = getattr(registry, "describe", None)
        prepared = await self._prepare(
            name=name,
            arguments=arguments,
            context=call_context,
            identity=None,
            invocation_id=key,
            metadata_lookup=describe if callable(describe) else None,
        )
        call_context = prepared.call_context
        decision = await self._evaluate(prepared, registry=registry, sandbox_only=sandbox_only)
        governed_result = decision.parameter.outcome if decision.parameter is not None else None
        if not decision.allowed and not decision.awaiting_approval and governed_result is None:
            origin = PRECLAIM_DENIAL_ORIGIN if local_claim else EVIDENCE_ORIGIN
            decision = await self._audit(prepared, decision, origin)
            raise GovernanceDeniedError(decision.reason, violation=decision.violation, layer=decision.layer)
        if local_claim:
            claim = await self.begin_claim(key, tool_name=name, arguments=arguments, principal=principal)
            if claim.status is not ClaimStatus.CLAIMED:
                attempt = await self._audit(prepared, decision, CLAIM_ATTEMPT_ORIGIN)
                if claim.status is ClaimStatus.DUPLICATE_IN_FLIGHT:
                    raise OutcomeUnknownError(claim.detail or "invocation already claimed")
                if attempt.violation is FloorViolation.EVIDENCE_UNWRITABLE:
                    raise GovernanceDeniedError(attempt.reason, violation=attempt.violation, layer=attempt.layer)
                if claim.status is ClaimStatus.COMPLETED_REPLAY and claim.record is not None:
                    return await self._release_receipt(key, name, arguments, call_context, claim.record.result)
                raise GovernanceDeniedError(claim.detail or "invocation conflict")
        try:
            # Claim acquisition can wait on another transaction. Recheck
            # revocation before spending a binding, then again before dispatch.
            if local_claim and decision.awaiting_approval:
                denied = await self._service.check_revocation(self._revocation_context(prepared))
                if denied is not None:
                    decision = denied
            decision = await self._authorize_dispatch(prepared, decision)
            if not decision.allowed and (decision.parameter is None or decision.parameter.outcome is None):
                raise GovernanceDeniedError(decision.reason, violation=decision.violation, layer=decision.layer)
            if decision.allowed:
                denied = await self._service.check_revocation(self._revocation_context(prepared))
                if denied is not None:
                    denied = await self._audit(prepared, denied, EVIDENCE_ORIGIN)
                    raise GovernanceDeniedError(denied.reason, violation=denied.violation, layer=denied.layer)
        except (Exception, asyncio.CancelledError):
            # Before crossing the business boundary a failed owner is safe
            # to retry. Never clear another request's or an unknown claim.
            if local_claim:
                await self.finish_claim(key, succeeded=False)
            raise
        if governed_result is not None:
            return await self._settle_blocked(key, name, arguments, governed_result, local_claim, call_context)
        metadata = call_context.get("tool_metadata") or {}
        sandbox_required = sandbox_only or bool(decision.policy_outcome and decision.policy_outcome.sandbox_required)

        # Exceptions after entering the executor do not establish absence of effects.
        async def bind_registry_route(route: str) -> None:
            await self.bind_resource_receipt(key, name, arguments, self.registry_receipt_basis(route))

        registry_dispatch = getattr(registry, "execute_with_receipt_binding", None)
        try:
            if not sandbox_required and self._claims is not None and iscoroutinefunction(registry_dispatch):
                result = await registry_dispatch(name, arguments, call_context, bind_registry_route)
            else:
                result = await self._dispatch(registry, name, arguments, call_context, sandbox_required)
        except RestWriteRefusedError as exc:
            try:
                await self._bind_rest_write_refusal(key, name, arguments)
            except Exception as binding_error:
                raise OutcomeUnknownError("receipt write failed after a REST refusal") from binding_error
            result = exc.verdict
        except Exception as exc:
            raise OutcomeUnknownError(f"tool dispatch did not establish an outcome: {exc}") from exc
        else:
            output_schema = metadata.get("returns")
            if output_schema and list(_validator_errors(output_schema, result)):
                raise OutcomeUnknownError("tool result violates output schema; reconcile the claimed action")
            if self._field_guard is not None:
                result = self._field_guard.prepare_business_result(result)
        if local_claim:
            try:
                await self.finish_claim(key, succeeded=True, result=result)
            except Exception as exc:
                raise OutcomeUnknownError("receipt write failed after successful execution") from exc
        self.record_tool_facts(
            invocation_id=key,
            candidates=[],
            actual={"tool_name": name, "arguments_digest": tool_arguments_digest(arguments)},
            context=call_context,
        )
        return result

    @staticmethod
    async def _dispatch(
        registry: Any, name: str, arguments: dict[str, Any], call_context: dict[str, Any], sandbox_required: bool
    ) -> Any:
        """Dispatch through the outlet the policy authorizes.

        A sandbox-bound action always invokes the sandbox dispatcher.
        """
        if not sandbox_required:
            return await registry.execute(name, arguments, call_context)
        sandbox = getattr(registry, "execute_sandbox", None)
        if callable(sandbox):
            return await sandbox(name, arguments, call_context)
        raise GovernanceDeniedError(
            "sandbox execution is required but the dispatch did not enter through the sandbox",
            violation=FloorViolation.SANDBOX_UNAVAILABLE,
            layer=DecisionLayer.DISPATCH,
        )

    async def _settle_blocked(
        self,
        key: str,
        name: str,
        arguments: dict[str, Any],
        outcome: Any,
        owns_claim: bool,
        call_context: dict[str, Any],
    ) -> Any:
        """Record a layer-3 governed outcome as the action's result (zero business effect)."""
        from hecate_governance.claims import OutcomeUnknownError

        try:
            if isinstance(outcome, dict) and outcome.get("status") == REST_WRITE_REFUSED:
                await self._bind_rest_write_refusal(key, name, arguments)
            if owns_claim:
                await self.finish_claim(key, succeeded=True, result=outcome)
        except Exception as exc:
            raise OutcomeUnknownError("receipt write failed after a pre-dispatch refusal") from exc
        self.record_tool_facts(
            invocation_id=key,
            candidates=[],
            actual={"tool_name": name, "arguments_digest": tool_arguments_digest(arguments)},
            context=call_context,
        )
        return outcome

    # -- decision evidence ---------------------------------------------------------

    async def _record_evidence(
        self, decision: GovernanceDecision, prepared: _Prepared, origin: str
    ) -> GovernanceDecision:
        """Record the redacted evidence of one judgment before any dispatch.

        The record goes to the write-ahead store when configured, or to
        the best-effort audit emitter otherwise. A failed mandatory
        write refuses the action — a controlled action never dispatches
        without its authoritative evidence. Every record carries the
        identity of the effective policy (also for refusals that decided
        before the policy was evaluated), the runtime rule set in force and
        the complete tool facts the judgment read.
        """
        outcome = decision.policy_outcome
        parameter = decision.parameter
        gov_context = prepared.gov_context
        call_context = prepared.call_context
        call_identity = prepared.call_identity
        principal = prepared.principal
        policy_decision = outcome.decision.value if outcome is not None else ""
        final = ALLOW if decision.allowed else DENY
        if parameter is not None and parameter.decision == INPUT_REQUIRED:
            final = INPUT_REQUIRED
        elif decision.awaiting_approval:
            final = REQUIRE_APPROVAL
        layer = decision.layer
        violation = decision.violation.value if decision.violation is not None else ""
        trace = tuple(
            {
                "layer": step.layer,
                "decision": step.decision,
                "reason": step.reason,
                "rule_id": step.rule_id,
                "hard_deny": step.hard_deny,
                "sandbox": step.sandbox,
            }
            for step in (outcome.trace if outcome else ())
        )
        if decision.rule_id:
            rule_ids: tuple[str, ...] = (decision.rule_id,)
        elif parameter is not None and parameter.rule_id:
            rule_ids = (parameter.rule_id,)
        else:
            rule_ids = outcome.rule_ids if outcome else ()
        if not rule_ids and violation:
            rule_ids = (f"floor:{violation}",)
        reason = decision.reason or (outcome.reason if outcome is not None else "")
        if decision.violation is FloorViolation.POLICY_HARD_DENY and outcome is None:
            reason = "policy evaluation failed"
        elif decision.violation is FloorViolation.APPROVAL_BINDING_INVALID:
            reason = "approval binding invalid"
        evidence = DecisionEvidence(
            tool_name=gov_context.tool_name,
            decision=final,
            layer=layer.value,
            reason=reason,
            # Refusals that decided before the policy ran still name the
            # policy that was in force.
            policy_version=(outcome.policy_version if outcome else "") or prepared.policy_version,
            policy_digest=(outcome.policy_digest if outcome else "") or prepared.policy_digest,
            arguments_hash=gov_context.arguments_digest,
            violation=violation,
            policy_decision=policy_decision,
            rule_ids=tuple(rule_ids),
            trace=trace,
            scope_basis=redact_scope_basis(
                principal_fingerprint=principal.fingerprint(),
                agent_principal=principal.agent_principal,
                on_behalf_of=principal.on_behalf_of,
                delegation_id=principal.delegation_id,
                domains=principal.domains,
                deployment_id=_first_text(call_identity.get("run_deployment_id"), gov_context.deployment_id),
                workspace_id=gov_context.workspace_id,
                task_ref=_first_text(call_identity.get("task_ref"), gov_context.task_ref),
                environment=self._environment.tier.value,
                call_context=call_context,
                task_ceiling=self.task_ceiling_basis(),
                runtime_rules=gov_context.runtime_rules,
            ),
            input_attributes=redact_input_attributes(
                tool_name=gov_context.tool_name,
                arguments=gov_context.arguments,
                arguments_digest=gov_context.arguments_digest,
                target_resources=gov_context.target_resources,
                tool_metadata=call_context.get("tool_metadata"),
            ),
            agent_id=str(call_identity.get("agent_principal") or call_context.get("agent_id") or ""),
            workspace_id=str(gov_context.workspace_id or call_context.get("workspace_id") or ""),
            session_id=call_context.get("session_id") if call_context.get("session_id") is not None else None,
            on_behalf_of_user=call_context.get("on_behalf_of_user"),
            # Durable entry identity takes precedence over call metadata.
            task_ref=_first_text(call_identity.get("task_ref"), call_context.get("task_id"), gov_context.task_ref),
            run_ref=_first_text(call_identity.get("run_ref"), call_context.get("run_id")),
            action_ref=gov_context.invocation_id or None,
            origin=origin,
        )
        self.last_evidence = evidence
        event = evidence.as_event()
        if self._evidence_writer is None:
            from hecate_runtime.decision_sink import decision_emitter

            decision_emitter.emit(event)
        else:
            try:
                await self._evidence_writer.persist_required(event)
            except Exception as error:  # noqa: BLE001 - unwritten evidence stops the action
                logger.warning("decision evidence write failed; refusing dispatch (%s)", type(error).__name__)
                return GovernanceDecision(
                    False,
                    f"decision evidence could not be persisted: {type(error).__name__}",
                    FloorViolation.EVIDENCE_UNWRITABLE,
                    outcome,
                    layer=DecisionLayer.HARD_DENY,
                )
        return decision

    async def begin_claim(
        self,
        key: str,
        *,
        tool_name: str,
        arguments: dict[str, Any],
        principal: ActionPrincipal,
        side_effect_class: str = "unknown",
    ) -> ClaimOutcome:
        """Claim the invocation for execution (at-most-once dispatch)."""
        if self._claims is None:
            return ClaimOutcome(ClaimStatus.CLAIMED, None, "no claim ledger configured")
        return await self._claims.claim(
            key,
            tool_name=tool_name,
            arguments_digest=tool_arguments_digest(arguments),
            principal_fingerprint=principal.fingerprint(),
            side_effect_class=side_effect_class,
        )

    async def finish_claim(
        self,
        key: str,
        *,
        succeeded: bool,
        result: Any = None,
    ) -> None:
        """Attach the terminal receipt; a store failure leaves it unresolved."""
        if self._claims is None:
            return
        import hashlib
        import json as _json

        try:
            result_digest = (
                hashlib.sha256(
                    _json.dumps(result, sort_keys=True, separators=(",", ":"), default=repr).encode("utf-8")
                ).hexdigest()
                if result is not None
                else None
            )
        except Exception:  # noqa: BLE001 — digesting exotic results must not fail the receipt
            result_digest = None
        await self._claims.complete(key, succeeded=succeeded, result=result, result_digest=result_digest)

    async def begin_model_call(self, *, estimated_units: int = 1) -> str | None:
        """Reserve budget for one metered model call; returns its invocation id.

        ``None`` when no model budget gate is wired (unmetered posture). A
        refused reservation raises :class:`BudgetExhaustedError` semantics via
        ``None``-plus-refusal — callers treat a non-reserved outcome as a
        stop, never a silent skip.
        """
        if self._model_budget is None:
            return None
        invocation_id = new_invocation_id(INVOCATION_NAMESPACE_MODEL)
        outcome = await self._model_budget.ensure_budget(invocation_id, estimated_units)
        if outcome.status is not ReservationStatus.RESERVED:
            raise BudgetRefusedError(f"metered model call refused: budget state {outcome.status.value}")
        return invocation_id

    async def settle_model_call(self, invocation_id: str, *, units: int, status: str = "actual") -> None:
        """Settle one model call's usage (idempotent per invocation id)."""
        if self._model_budget is None:
            return
        from hecate_governance.usage import SettleStatus

        outcome = await self._model_budget.settle(UsageRecord(invocation_id, units, UsageStatus(status)))
        if outcome.status is SettleStatus.CONFLICT:
            await self.hold_model_call_unknown(invocation_id)
            raise BudgetRefusedError("model usage settlement failed; reservation held for reconciliation")

    async def hold_model_call_unknown(self, invocation_id: str) -> None:
        """Record an explicit unknown account for an interrupted model call."""
        if self._model_budget is None:
            return
        await self._model_budget.settle(
            UsageRecord(invocation_id, 0, UsageStatus.UNKNOWN, detail="outcome not established")
        )
        await self._model_budget._ledger.hold_for_reconciliation(invocation_id)  # noqa: SLF001

    def record_tool_facts(
        self,
        *,
        invocation_id: str,
        candidates: list[dict[str, str]],
        actual: dict[str, str] | None = None,
        context: dict[str, Any] | None = None,
    ) -> ToolFacts:
        """Record model-proposed candidates and/or the dispatched actual call.

        Candidates arrive from the model's tool-call proposal (one decision
        point); the actual call is recorded at the dispatch boundary with the
        same ``invocation_id`` so the pair stays correlated.
        """
        call_context = dict(context or {})
        key = invocation_id or f"unattributed:{len(self._facts)}"
        facts = self._facts.get(key) or ToolFacts(invocation_id=key)
        updated = facts.model_copy(
            update={
                "candidates": tuple(ToolCandidate(**c) for c in candidates) if candidates else facts.candidates,
                "actual": ToolCandidate(**actual) if actual else facts.actual,
                "agent_principal": call_context.get("agent_principal") or facts.agent_principal,
                "session_ref": str(call_context.get("session_id"))
                if call_context.get("session_id") is not None
                else facts.session_ref,
            }
        )
        self._facts[key] = updated
        payload = updated.model_dump(mode="json")
        if self._facts_sink is not None:
            self._facts_sink(payload)
        else:
            logger.info("governance.tool_facts %s", payload)
        return updated

    def _delegation_check(self, identity: dict[str, Any], principal: ActionPrincipal) -> str | None:
        """Intersect the delegation chain with the request; deny by default.

        The grant domains ride the verified identity (server-side derivation),
        never the request body. A denial carries the full chain for tracing.
        """
        delegation_id = identity.get("delegation_id")
        if not delegation_id:
            return None
        grant_domains = tuple(identity.get("delegation_domains") or ())
        link = DelegationLink(
            delegation_id=str(delegation_id),
            grantor=str(identity.get("delegation_grantor") or "unknown"),
            grantee=principal.actor,
            domains=grant_domains,
        )
        requested = principal.domains or tuple(identity.get("requested_domains") or ())
        decision = effective_delegation_domains((link,), requested, now=datetime.now(UTC))
        if not decision.allowed:
            return f"delegation denied: {decision.reason}"
        return None

    def _compensation_check(self, name: str, call_context: dict[str, Any]) -> str | None:
        """Only declared and approved compensation pairs may compensate."""
        compensates = call_context.get("compensates_action_id")
        if compensates is None:
            return None
        compensates_tool = str(call_context.get("compensates_tool") or "")
        if self._compensations is not None:
            declaration = self._compensations.approved_declaration(name, compensates_tool)
            if declaration is not None:
                return None
        return (
            f"tool {name!r} is not a declared, approved compensation for "
            f"{compensates_tool!r}; compensation operations must be explicitly declared"
        )


class GovernedToolRegistry:
    """Route a direct tool loop through the same authority as RuntimePort."""

    def __init__(self, registry: Any, governance: PlatformGovernance) -> None:
        self._registry = registry
        self._governance = governance

    async def completed_result(self, name: str, args: dict, context: dict) -> tuple[bool, Any]:
        """Expose receipt recovery to a direct loop before its legacy guards."""
        return await self._governance.completed_result(name, args, context)

    async def execute(self, name: str, args: dict, context: dict | None = None) -> Any:
        """Execute one governed action through the underlying registry."""
        return await self._governance.execute_tool(self._registry, name, args, context)


class GovernedModelService:
    """Meter direct chat model calls using the shared budget authority."""

    def __init__(self, service: Any, governance: PlatformGovernance) -> None:
        self._service = service
        self._governance = governance

    async def chat(self, **kwargs: Any) -> Any:
        """Reserve and settle one non-streaming provider call."""
        from hecate.core.composition.runtime_port_adapter import _estimate_usage

        messages = kwargs.get("messages") or []
        key = await self._governance.begin_model_call(
            estimated_units=_estimate_usage(messages, "")["total_tokens"] + int(kwargs.get("max_tokens") or 4096)
        )
        try:
            result = await self._service.chat(**kwargs)
            if key:
                usage = result.usage or _estimate_usage(messages, result.content or "")
                await self._governance.settle_model_call(
                    key,
                    units=int(
                        usage.get("total_tokens") or (usage.get("prompt_tokens", 0) + usage.get("completion_tokens", 0))
                    ),
                    status="estimated" if usage.get("estimated") else "actual",
                )
            return result
        except BaseException:
            if key:
                await self._governance.hold_model_call_unknown(key)
            raise

    async def chat_stream(self, **kwargs: Any):
        """Keep an interrupted stream's reservation until usage is reconciled."""
        from hecate.core.composition.runtime_port_adapter import _estimate_usage

        messages = kwargs.get("messages") or []
        key = await self._governance.begin_model_call(
            estimated_units=_estimate_usage(messages, "")["total_tokens"] + int(kwargs.get("max_tokens") or 4096)
        )
        parts = []
        usage = None
        try:
            async for chunk in self._service.chat_stream(**kwargs):
                if chunk.get("usage"):
                    usage = chunk["usage"]
                parts.append(chunk.get("content") or "")
                yield chunk
            if key:
                resolved = usage or _estimate_usage(messages, "".join(parts))
                await self._governance.settle_model_call(
                    key,
                    units=int(
                        resolved.get("total_tokens")
                        or (resolved.get("prompt_tokens", 0) + resolved.get("completion_tokens", 0))
                    ),
                    status="estimated" if resolved.get("estimated") else "actual",
                )
        except BaseException:
            if key:
                await self._governance.hold_model_call_unknown(key)
            raise


def build_platform_governance(
    db: AsyncSession | None,
    *,
    agent_id: Any = None,
    profile: PolicyProfile | None = None,
    mode: GovernanceMode | None = None,
    rules: list[dict[str, Any]] | None = None,
    identity: dict[str, Any] | None = None,
    workspace_id: Any = None,
    model_budget: BudgetGate | None = None,
    override_model_budget: bool = False,
    revocation: Any = None,
    task_authorization: tuple[TaskAuthorizationSnapshot, TaskAuthorizationSurface] | None = None,
    evidence_writer: DecisionEvidenceWriter | None = None,
    metadata_lookup: MetadataLookup | None = None,
    environment: EnvironmentCeiling = SERVER_ENVIRONMENT,
) -> PlatformGovernance:
    """Assemble a server execution facade. External adapters must bind their release ceiling.

    ``override_model_budget`` with an explicit ``model_budget`` replaces the
    default workspace-quota gate for one dispatch (the durable Agent child
    slice gate); without the override the wiring stays exactly as before.
    ``revocation`` replaces the default principal-lifecycle view (the
    execution side supplies the kill-switch implementation through the same
    ``RevocationView.check_action`` contract). ``metadata_lookup`` is the
    trusted registry metadata source; the production port binds its own.
    """
    from hecate.core.config import settings

    resolved_mode = mode or GovernanceMode(settings.GOVERNANCE_MODE)
    if identity is None and agent_id is not None:
        identity = {"actor": f"agent:{agent_id}", "agent_principal": str(agent_id)}
    # Persistent authority: approval bindings and claims ride the platform
    # database when a session is available (tests without a db fall back to
    # in-memory injection by the caller).
    approval_ledger = None
    action_claims = None
    factory = None
    if db is not None and getattr(db, "bind", None) is not None:
        # Stub/test sessions without a bound engine cannot host the SQL
        # authority; composition callers inject in-memory ledgers instead.
        from hecate.enterprise.governance_ledgers import (
            SqlActionClaimLedger,
            SqlApprovalLedger,
        )
        from hecate.ops.tool_decisions import SqlDecisionEvidenceWriter

        factory = async_sessionmaker(db.bind, expire_on_commit=False)
        approval_ledger = SqlApprovalLedger(db, session_factory=factory)
        action_claims = SqlActionClaimLedger(db, session_factory=factory)
        if evidence_writer is None:
            evidence_writer = SqlDecisionEvidenceWriter(session_factory=factory)
    service = GovernanceService(
        profile or PipelinePolicyProfile(rules=rules),
        approval_ledger=approval_ledger,
        revocation=revocation if revocation is not None else PrincipalLifecycleRevocation(db, agent_id),
    )
    # An explicit override passes the caller's gate through unchanged;
    # without it the default workspace-quota wiring applies exactly as before.
    if not override_model_budget:
        model_budget = None
        if db is not None and workspace_id is not None and settings.QUOTA_ENABLED:
            from hecate.ops.budget_reservations import MODEL_TOKEN_UNIT_SCALE, QuotaBudgetLedger

            model_budget = BudgetGate(
                QuotaBudgetLedger(
                    db, workspace_id=workspace_id, session_factory=factory, unit_scale=MODEL_TOKEN_UNIT_SCALE
                )
            )
    return PlatformGovernance(
        service,
        resolved_mode,
        action_claims=action_claims,
        model_budget=model_budget,
        identity=identity,
        workspace_id=workspace_id,
        task_authorization=task_authorization,
        evidence_writer=evidence_writer,
        metadata_lookup=metadata_lookup,
        environment=environment,
    )


def supports_sandbox_dispatch(registry: Any, name: str) -> bool:
    """Whether the trusted registry can sandbox this specific tool."""
    can_execute = getattr(registry, "can_execute_sandbox", None)
    return callable(getattr(registry, "execute_sandbox", None)) and (
        not callable(can_execute) or bool(can_execute(name))
    )


def _default_actor(call_context: dict[str, Any]) -> str:
    agent_id = call_context.get("agent_id")
    if agent_id:
        return f"agent:{agent_id}"
    return ""


def _first_text(*values: Any) -> str | None:
    """The first non-empty textual value, or ``None``."""
    for value in values:
        if value is None or value == "":
            continue
        return str(value)
    return None


def _validator_errors(schema: Any, instance: Any) -> list[Any]:
    from jsonschema import Draft202012Validator

    return list(Draft202012Validator(schema).iter_errors(instance))


def _provenance_verdict(verdict: Any) -> ParameterVerdict | None:
    """Classify the field provenance guard's verdict for the chain."""
    if verdict is None:
        return None
    if isinstance(verdict, dict) and verdict.get("status") == "input_required":
        return ParameterVerdict(
            False,
            "field provenance requires a trusted input before this write can be approved or dispatched",
            "field_provenance:input_required",
            INPUT_REQUIRED,
            verdict,
        )
    reason = str((verdict.get("reason") if isinstance(verdict, dict) else None) or "refused")
    return ParameterVerdict(False, f"field provenance refused: {reason}", f"field_provenance:{reason}", DENY, verdict)
