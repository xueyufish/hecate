"""The single fixed-order action chain in ``GovernanceService`` (M2-T3).

Hard deny (identity, revocation, kill switch) → environment/task ceiling →
parameters/provenance → minimal human approval → allow. Every layer only
runs when the previous ones let the action continue, and the shared
``RevocationView.check_action`` contract is what the freeze implementation
plugs into the first layer.
"""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from hecate_governance.action import ActionDecision
from hecate_governance.approval import ApprovalBinding, ApprovalJudgment, MemoryApprovalLedger
from hecate_governance.policy import (
    CeilingVerdict,
    DecisionLayer,
    FloorViolation,
    GovernanceService,
    ParameterVerdict,
    PolicyContext,
    PolicyOutcome,
    PolicyProfile,
    RevocationReason,
    RevocationView,
)
from hecate_governance.principal import ActionPrincipal, PrincipalSource

NOW = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)


def _principal(actor: str = "user-1") -> ActionPrincipal:
    return ActionPrincipal.from_verified_claims(
        {"sub": actor},
        source=PrincipalSource.RUNNER_LOCAL,
        domains=("inventory",),
        deployment_id="dealer-app",
    )


def _context(**overrides: Any) -> PolicyContext:
    base: dict[str, Any] = {
        "principal": _principal(),
        "tool_name": "inventory.write",
        "arguments": {"sku": "42"},
        "arguments_digest": "digest-1",
        "invocation_id": "tool-abc",
        "target_resources": ("sku-42",),
        "task_ref": "task-1",
        "deployment_id": "dealer-app",
    }
    base.update(overrides)
    return PolicyContext(**base)


class StubProfile(PolicyProfile):
    """Scripted policy that records when it was consulted."""

    def __init__(self, outcome: PolicyOutcome, version: str = "stub-1") -> None:
        self._outcome = outcome
        self._version = version
        self.calls = 0

    @property
    def version(self) -> str:
        return self._version

    async def evaluate(self, context: PolicyContext) -> PolicyOutcome:
        self.calls += 1
        return self._outcome


def _allow() -> PolicyOutcome:
    return PolicyOutcome(ActionDecision.ALLOW, "stub-1")


def _ask() -> PolicyOutcome:
    return PolicyOutcome(ActionDecision.REQUIRE_APPROVAL, "stub-1", layer=DecisionLayer.APPROVAL)


def _deny(layer: DecisionLayer = DecisionLayer.HARD_DENY) -> PolicyOutcome:
    return PolicyOutcome(ActionDecision.DENY, "stub-1", "forbidden tool", layer=layer, rule_ids=("rule:deny",))


async def _ledger_with_binding(**overrides: Any) -> tuple[MemoryApprovalLedger, ApprovalBinding]:
    base: dict[str, Any] = {
        "approval_ref": "appr-1",
        "principal_fingerprint": _principal().fingerprint(),
        "tool_name": "inventory.write",
        "arguments_digest": "digest-1",
        "target_resources": ("sku-42",),
        "deployment_id": "dealer-app",
        "domains": ("inventory",),
        "task_scope": "task-1",
        "issued_at": NOW - timedelta(minutes=5),
    }
    base.update(overrides)
    ledger = MemoryApprovalLedger()
    binding = ApprovalBinding(**base)
    await ledger.save(binding)
    await ledger.decide("appr-1", approved=True, reason="ok", decided_by="approver-1")
    return ledger, binding


async def test_lease_exception_checks_but_does_not_consume_until_dispatch() -> None:
    """An expired lease must never cause approval consumption during preflight."""
    from hecate_governance.managed import ManagedLeaseFacts, ManagedLeasePolicyConfig, ManagedLeaseProfile

    ledger, _ = await _ledger_with_binding()
    facts = ManagedLeaseFacts(
        issuer="issuer",
        audience="dealer-app",
        subject="user-1",
        tenant="ws",
        scope=("inventory",),
        policy_version="version",
        issued_at=NOW - timedelta(hours=2),
        expires_at=NOW - timedelta(hours=1),
    )
    profile = ManagedLeaseProfile(
        StubProfile(_allow()),
        ManagedLeasePolicyConfig(expected_policy_version=None),
        facts_provider=lambda: facts,
        anchor_provider=lambda: None,
        approval_ledger=ledger,
    )
    service = GovernanceService(profile, approval_ledger=ledger)
    context = _context(arguments={"domain": "inventory"}, tool_side_effect="idempotent_write", approval_ref="appr-1")
    assert (await service.evaluate(context, now=NOW)).awaiting_approval
    assert (await ledger.get("appr-1")).consumed_by_invocation_id is None
    assert (await service.authorize(context, approval_ref="appr-1", now=NOW)).allowed
    assert (await ledger.get("appr-1")).consumed_by_invocation_id == "tool-abc"


class StubRevocation(RevocationView):
    """The T3 stub of the shared ``check_action`` contract."""

    def __init__(self, verdict: str | None = None, *, raises: Exception | None = None) -> None:
        self.verdict = verdict
        self.raises = raises
        self.contexts: list[PolicyContext] = []

    async def is_revoked(self, principal: ActionPrincipal) -> bool:
        return principal.actor == "revoked-actor"

    async def check_action(self, context: PolicyContext) -> str | None:
        self.contexts.append(context)
        if self.raises is not None:
            raise self.raises
        return self.verdict


async def _approved_service(
    profile: PolicyProfile, *, revocation: RevocationView | None = None
) -> tuple[GovernanceService, MemoryApprovalLedger]:
    ledger, _ = await _ledger_with_binding()
    return GovernanceService(profile, approval_ledger=ledger, revocation=revocation), ledger


class Recorder:
    """Layer hooks that remember the order they ran in."""

    def __init__(self, *, ceiling: CeilingVerdict | None = None, parameter: ParameterVerdict | None = None) -> None:
        self.events: list[str] = []
        self.ceiling = ceiling
        self.parameter = parameter

    async def ceiling_check(self, context: PolicyContext) -> CeilingVerdict | None:
        self.events.append("ceiling")
        return self.ceiling

    async def parameter_check(self, context: PolicyContext) -> ParameterVerdict | None:
        self.events.append("parameters")
        return self.parameter


class TestFixedOrder:
    async def test_allow_runs_every_layer_in_order_and_never_touches_approval(self) -> None:
        recorder = Recorder()
        profile = StubProfile(_allow())
        ledger = MemoryApprovalLedger()
        service = GovernanceService(profile, approval_ledger=ledger)
        decision = await service.authorize(
            _context(), now=NOW, ceiling_check=recorder.ceiling_check, parameter_check=recorder.parameter_check
        )
        assert decision.allowed and decision.layer is DecisionLayer.DISPATCH
        assert profile.calls == 1
        assert recorder.events == ["ceiling", "parameters"]

    async def test_ask_runs_ceiling_and_parameters_before_the_approval_binding(self) -> None:
        recorder = Recorder()
        service, ledger = await _approved_service(StubProfile(_ask()))
        decision = await service.authorize(
            _context(),
            approval_ref="appr-1",
            now=NOW,
            ceiling_check=recorder.ceiling_check,
            parameter_check=recorder.parameter_check,
        )
        assert decision.allowed
        assert recorder.events == ["ceiling", "parameters"]
        binding = await ledger.get("appr-1")
        assert binding is not None and binding.consumed_by_invocation_id == "tool-abc"

    @pytest.mark.parametrize(
        ("layer", "expected_violation", "expected_layer"),
        [
            ("revocation", FloorViolation.KILL_SWITCH_WORKSPACE, DecisionLayer.HARD_DENY),
            ("policy_deny", FloorViolation.POLICY_HARD_DENY, DecisionLayer.HARD_DENY),
            ("ceiling", FloorViolation.TASK_CEILING_EXCEEDED, DecisionLayer.TASK_CEILING),
            ("parameters", FloorViolation.PARAMETER_INVALID, DecisionLayer.PARAMETERS),
        ],
    )
    async def test_each_layer_short_circuits_every_later_layer(
        self, layer: str, expected_violation: FloorViolation, expected_layer: DecisionLayer
    ) -> None:
        recorder = Recorder(
            ceiling=CeilingVerdict("scope exceeds max_grantable_scope", "task_authorization:scope")
            if layer == "ceiling"
            else None,
            parameter=ParameterVerdict(False, "forged field source", "field_provenance:conflict")
            if layer == "parameters"
            else None,
        )
        profile = StubProfile(_ask() if layer != "policy_deny" else _deny())
        revocation = StubRevocation(RevocationReason.KILL_SWITCH_WORKSPACE if layer == "revocation" else None)
        service, ledger = await _approved_service(profile, revocation=revocation)
        decision = await service.authorize(
            _context(),
            approval_ref="appr-1",
            now=NOW,
            ceiling_check=recorder.ceiling_check,
            parameter_check=recorder.parameter_check,
        )
        assert not decision.allowed
        assert decision.violation is expected_violation
        assert decision.layer is expected_layer
        # Later layers never ran; the approved binding was never consumed.
        expected_events = {
            "revocation": [],
            "policy_deny": [],
            "ceiling": ["ceiling"],
            "parameters": ["ceiling", "parameters"],
        }[layer]
        assert recorder.events == expected_events
        binding = await ledger.get("appr-1")
        assert binding is not None and binding.consumed_by_invocation_id is None
        if layer == "revocation":
            assert profile.calls == 0  # the hard deny decided before the policy was even consulted
        elif layer == "policy_deny":
            assert profile.calls == 1

    async def test_a_policy_deny_is_classified_by_the_profile(self) -> None:
        service = GovernanceService(StubProfile(_deny(DecisionLayer.TASK_CEILING)))
        decision = await service.authorize(_context(), now=NOW)
        assert decision.violation is FloorViolation.POLICY_HARD_DENY
        assert decision.layer is DecisionLayer.TASK_CEILING
        assert decision.policy_outcome is not None and decision.policy_outcome.rule_ids == ("rule:deny",)

    async def test_evaluate_stops_before_approval_and_reports_ask(self) -> None:
        recorder = Recorder()
        service, ledger = await _approved_service(StubProfile(_ask()))
        decision = await service.evaluate(
            _context(), now=NOW, ceiling_check=recorder.ceiling_check, parameter_check=recorder.parameter_check
        )
        assert decision.awaiting_approval and not decision.allowed
        assert decision.layer is DecisionLayer.APPROVAL and decision.violation is None
        binding = await ledger.get("appr-1")
        assert binding is not None and binding.consumed_by_invocation_id is None

    async def test_service_level_hooks_run_in_the_same_order(self) -> None:
        recorder = Recorder()
        profile = StubProfile(_allow())
        service = GovernanceService(
            profile, ceiling_check=recorder.ceiling_check, parameter_check=recorder.parameter_check
        )
        assert (await service.authorize(_context(), now=NOW)).allowed
        assert recorder.events == ["ceiling", "parameters"]

    async def test_a_raising_parameter_or_ceiling_check_fails_closed(self) -> None:
        async def _boom(context: PolicyContext) -> Any:
            raise RuntimeError("facts unreadable")

        denied = await GovernanceService(StubProfile(_allow()), parameter_check=_boom).authorize(_context(), now=NOW)
        assert denied.violation is FloorViolation.PARAMETER_INVALID and denied.layer is DecisionLayer.PARAMETERS
        denied = await GovernanceService(StubProfile(_allow()), ceiling_check=_boom).authorize(_context(), now=NOW)
        assert denied.violation is FloorViolation.TASK_CEILING_EXCEEDED
        assert "could not be verified" in denied.reason


class TestApprovalCannotOverrideHardDeny:
    async def test_an_enterprise_hard_deny_is_not_overridable_by_a_valid_approval(self) -> None:
        service, ledger = await _approved_service(StubProfile(_deny()))
        decision = await service.authorize(_context(), approval_ref="appr-1", now=NOW)
        assert not decision.allowed and decision.layer is DecisionLayer.HARD_DENY
        binding = await ledger.get("appr-1")
        assert binding is not None and binding.consumed_by_invocation_id is None

    @pytest.mark.parametrize(
        ("verdict", "violation"),
        [
            (RevocationReason.PRINCIPAL_REVOKED, FloorViolation.PRINCIPAL_REVOKED),
            (RevocationReason.KILL_SWITCH_WORKSPACE, FloorViolation.KILL_SWITCH_WORKSPACE),
            (RevocationReason.KILL_SWITCH_AGENT, FloorViolation.KILL_SWITCH_AGENT),
            (RevocationReason.KILL_SWITCH_DEPLOYMENT, FloorViolation.KILL_SWITCH_DEPLOYMENT),
            (RevocationReason.UNVERIFIED, FloorViolation.REVOCATION_UNVERIFIED),
        ],
    )
    async def test_check_action_verdicts_stop_new_actions_before_anything_else(
        self, verdict: RevocationReason, violation: FloorViolation
    ) -> None:
        profile = StubProfile(_allow())
        revocation = StubRevocation(verdict)
        service, _ = await _approved_service(profile, revocation=revocation)
        decision = await service.authorize(_context(), approval_ref="appr-1", now=NOW)
        assert not decision.allowed
        assert decision.violation is violation and decision.layer is DecisionLayer.HARD_DENY
        assert profile.calls == 0
        assert len(revocation.contexts) == 1 and revocation.contexts[0].tool_name == "inventory.write"

    async def test_an_approved_binding_cannot_override_an_active_kill_switch(self) -> None:
        service, ledger = await _approved_service(
            StubProfile(_ask()), revocation=StubRevocation(RevocationReason.KILL_SWITCH_DEPLOYMENT)
        )
        decision = await service.authorize(_context(), approval_ref="appr-1", now=NOW)
        assert decision.violation is FloorViolation.KILL_SWITCH_DEPLOYMENT
        binding = await ledger.get("appr-1")
        assert binding is not None and binding.judgment is ApprovalJudgment.APPROVED
        assert binding.consumed_by_invocation_id is None

    async def test_an_unverifiable_revocation_state_closes_the_action(self) -> None:
        for revocation in (StubRevocation(raises=RuntimeError("store down")), StubRevocation("not-a-known-verdict")):
            service, _ = await _approved_service(StubProfile(_allow()), revocation=revocation)
            decision = await service.authorize(_context(), now=NOW)
            assert decision.violation is FloorViolation.REVOCATION_UNVERIFIED
            assert decision.layer is DecisionLayer.HARD_DENY


class TestRevocationContract:
    async def test_the_compatibility_default_delegates_to_is_revoked(self) -> None:
        class LifecycleOnly(RevocationView):
            async def is_revoked(self, principal: ActionPrincipal) -> bool:
                return principal.actor == "revoked-actor"

        view = LifecycleOnly()
        assert await view.check_action(_context()) is None
        assert (
            await view.check_action(_context(principal=_principal("revoked-actor")))
            == RevocationReason.PRINCIPAL_REVOKED
        )
        # The legacy entry point still works for existing callers.
        assert await view.is_revoked(_principal("revoked-actor")) is True

    async def test_a_missing_identity_is_left_to_the_identity_floor(self) -> None:
        class LifecycleOnly(RevocationView):
            async def is_revoked(self, principal: ActionPrincipal) -> bool:
                return True

        # The identity floor (which runs first) owns the missing-identity
        # refusal; the compatibility default never invents a verdict.
        assert await LifecycleOnly().check_action(_context(principal=None)) is None

    async def test_is_revoked_only_implementations_keep_working_through_check_action(self) -> None:
        service = GovernanceService(StubProfile(_allow()), revocation=StubRevocation())
        # ``StubRevocation`` overrides ``check_action`` to return ``None``; an
        # ``is_revoked``-only double is covered by ``test_policy_floor``.
        assert (await service.authorize(_context(), now=NOW)).allowed


class TestParameterLayer:
    async def test_a_blocked_parameter_outcome_skips_approval_and_keeps_the_outcome(self) -> None:
        service, ledger = await _approved_service(StubProfile(_ask()))
        blocked = {"status": "input_required", "contract": {"fields": ["order_ref"]}}
        decision = await service.authorize(
            _context(),
            approval_ref="appr-1",
            now=NOW,
            parameter_check=lambda _c: _async(
                ParameterVerdict(False, "unsourced", "field_provenance:input_required", "input_required", blocked)
            ),
        )
        assert not decision.allowed and decision.layer is DecisionLayer.PARAMETERS
        assert decision.parameter is not None and decision.parameter.outcome == blocked
        binding = await ledger.get("appr-1")
        assert binding is not None and binding.consumed_by_invocation_id is None

    async def test_an_allowed_or_absent_parameter_verdict_continues(self) -> None:
        service, _ = await _approved_service(StubProfile(_ask()))
        for verdict in (None, ParameterVerdict(True)):
            decision = await service.authorize(
                _context(), approval_ref="appr-1", now=NOW, parameter_check=lambda _c, v=verdict: _async(v)
            )
            assert decision.allowed


async def _async(value: Any) -> Any:
    return value
