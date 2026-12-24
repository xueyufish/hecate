"""M2-T3: the platform's single deterministic action chain (P01–P08).

``PlatformGovernance.execute_tool`` is the authoritative boundary every
platform entry dispatches through. These tests pin its fixed order —
hard deny → environment/task ceiling → parameters/provenance → minimal
human approval → scoped allow — the zero-approval/zero-dispatch guarantees
of every refusal, the explainable evidence each judgment leaves and the
offline re-verification of historical decisions.
"""

from __future__ import annotations

import contextlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from hecate_governance.action import ActionDecision, target_resources_for, tool_arguments_digest
from hecate_governance.approval import ApprovalBinding, ApprovalJudgment, ConsumeStatus, MemoryApprovalLedger
from hecate_governance.claims import MemoryActionClaimLedger
from hecate_governance.policy import (
    DecisionLayer,
    FloorViolation,
    GovernanceService,
    PolicyContext,
    PolicyOutcome,
    PolicyProfile,
    RevocationView,
)
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from hecate.contracts.execution.request import TaskAuthorizationSnapshot
from hecate.core.composition.governance import (
    GovernanceDeniedError,
    GovernanceMode,
    PlatformGovernance,
    build_platform_governance,
)
from hecate.core.composition.runtime_port_adapter import _ProductionRuntimePort
from hecate.execution.task_authorization import TaskAuthorizationSurface
from hecate.models.tool_decision import ToolDecisionModel, ToolDecisionQuerySchema
from hecate.ops.tool_decisions import SqlDecisionEvidenceWriter, ToolDecisionService
from hecate.tools.policy import ToolPolicyPipeline
from hecate.tools.policy.decision_evidence import DecisionEvidence, reverify_historical
from hecate.tools.policy.environment import SERVER_ENVIRONMENT, EnvironmentCeiling, EnvironmentTier
from hecate.tools.policy.governance_adapter import PipelinePolicyProfile
from hecate.tools.policy.policy_layers import (
    ModeLayer,
    PermissionMode,
    PluginAvailabilityLayer,
    ProfileLayer,
    SecurityLayer,
)

NOW = datetime.now(UTC)
WRITE = "inventory.write"
CEILING_RULE: dict[str, Any] = {"action": "deny", "tool_pattern": "inventory.*", "priority": 10}
ASK_RULE: dict[str, Any] = {"action": "ask", "tool_pattern": "inventory.write", "priority": 5}
ALLOW_RULE: dict[str, Any] = {"action": "allow", "tool_pattern": "inventory.*", "priority": 1}
IDENTITY = {"actor": "agent:7"}


class _Registry:
    def __init__(self, result: Any = None, *, parameters: dict[str, Any] | None = None) -> None:
        self.calls: list[tuple[str, dict]] = []
        self._result = {"status": "ok"} if result is None else result
        self._parameters = parameters

    async def describe(self, name: str) -> dict[str, Any]:
        return {"name": name, **({"parameters": self._parameters} if self._parameters else {})}

    async def execute(self, name: str, args: dict, context: dict | None = None) -> Any:
        self.calls.append((name, dict(args)))
        return self._result


class _Guard:
    """Field provenance guard stub: ``verdict`` replaces the business call."""

    def __init__(self, verdict: Any) -> None:
        self.verdict = verdict
        self.checked: list[tuple[str, dict]] = []

    async def check(self, name: str, arguments: dict, context: dict) -> Any:
        self.checked.append((name, dict(arguments)))
        return self.verdict

    def prepare_business_result(self, result: Any) -> Any:
        return result


class _RecordingWriter:
    def __init__(self, *, fail: bool = False) -> None:
        self.events: list[dict[str, Any]] = []
        self.fail = fail

    async def persist_required(self, event: dict[str, Any]) -> None:
        if self.fail:
            raise RuntimeError("evidence store unavailable")
        self.events.append(dict(event))


class StubKillSwitch(RevocationView):
    """T3's stub of the T4 freeze service (shared ``check_action`` contract)."""

    def __init__(self, verdict: str | None = None, *, raises: Exception | None = None) -> None:
        self.verdict = verdict
        self.raises = raises
        self.calls = 0

    async def is_revoked(self, principal: Any) -> bool:
        return False

    async def check_action(self, context: PolicyContext) -> str | None:
        self.calls += 1
        if self.raises is not None:
            raise self.raises
        return self.verdict


class _AllowProfile(PolicyProfile):
    @property
    def version(self) -> str:
        return "allow-1"

    async def evaluate(self, context: PolicyContext) -> PolicyOutcome:
        return PolicyOutcome(ActionDecision.ALLOW, self.version)


def _governance(
    rules: list[dict[str, Any]] | None = None,
    *,
    ledger: MemoryApprovalLedger | None = None,
    revocation: RevocationView | None = None,
    claims: MemoryActionClaimLedger | None = None,
    writer: _RecordingWriter | None = None,
) -> PlatformGovernance:
    return PlatformGovernance(
        GovernanceService(PipelinePolicyProfile(rules=rules), approval_ledger=ledger, revocation=revocation),
        GovernanceMode.ENFORCED,
        action_claims=claims,
        identity=dict(IDENTITY),
        evidence_writer=writer,
    )


async def _approved_binding(
    ledger: MemoryApprovalLedger,
    *,
    arguments: dict[str, Any],
    invocation: str = "inv-1",
    actor: str = "agent:7",
    ref: str = "appr-1",
    tool_name: str = WRITE,
) -> ApprovalBinding:
    principal = PlatformGovernance.build_principal({}, {"actor": actor})
    binding = ApprovalBinding(
        approval_ref=ref,
        principal_fingerprint=principal.fingerprint(),
        tool_name=tool_name,
        arguments_digest=tool_arguments_digest(arguments),
        target_resources=target_resources_for(arguments),
        issued_at=NOW - timedelta(minutes=1),
        judgment=ApprovalJudgment.PENDING,
    )
    await ledger.save(binding)
    await ledger.decide(ref, approved=True, reason="ok", decided_by="approver")
    return binding


def _dispatch(**context: Any) -> dict[str, Any]:
    return {"ledger_owned": True, "invocation_id": "inv-1", **context}


# -- P01: fixed order and short-circuit ----------------------------------------


class TestFixedOrder:
    async def test_an_allowed_action_dispatches_exactly_once(self) -> None:
        registry = _Registry()
        result = await _governance().execute_tool(registry, WRITE, {"sku": "42"}, {"agent_id": "7"})
        assert result == {"status": "ok"} and registry.calls == [(WRITE, {"sku": "42"})]

    async def test_a_policy_deny_stops_before_the_field_guard_and_the_registry(self) -> None:
        registry, guard = _Registry(), _Guard({"status": "forged"})
        with pytest.raises(GovernanceDeniedError) as denied:
            await (
                _governance([CEILING_RULE])
                .with_field_guard(guard)
                .execute_tool(registry, WRITE, {"sku": "42"}, {"agent_id": "7"})
            )
        assert denied.value.violation is FloorViolation.POLICY_HARD_DENY
        assert denied.value.layer is DecisionLayer.TASK_CEILING
        assert guard.checked == [] and registry.calls == []

    async def test_a_parameter_refusal_runs_before_the_approval_is_consumed(self) -> None:
        ledger = MemoryApprovalLedger()
        await _approved_binding(ledger, arguments={"sku": "42"})
        registry, guard = _Registry(), _Guard({"status": "field_provenance_refused", "reason": "conflict"})
        result = (
            await _governance([ASK_RULE], ledger=ledger)
            .with_field_guard(guard)
            .execute_tool(registry, WRITE, {"sku": "42"}, _dispatch(approval_ref="appr-1"))
        )
        assert result["status"] == "field_provenance_refused"
        assert registry.calls == [] and len(guard.checked) == 1
        binding = await ledger.get("appr-1")
        assert binding is not None and binding.consumed_by_invocation_id is None

    async def test_the_schema_is_validated_after_the_policy_judgment(self) -> None:
        # A hard-denied tool with invalid arguments is refused by the policy
        # (layer 1/2), never reported as a mere schema error.
        parameters = {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}
        registry = _Registry(parameters=parameters)
        with pytest.raises(GovernanceDeniedError, match="declarative rule denies"):
            await _governance([CEILING_RULE]).execute_tool(registry, WRITE, {"wrong": 1}, {"agent_id": "7"})
        assert registry.calls == []


# -- P02: hard bans are not overridable -------------------------------------------


class TestHardDenyNotOverridable:
    @pytest.mark.parametrize("mode", [PermissionMode.DEFAULT, PermissionMode.AUDIT, PermissionMode.RESTRICTED])
    async def test_a_dangerous_pattern_survives_an_allow_rule_a_permission_mode_and_an_approval(
        self, mode: PermissionMode
    ) -> None:
        ledger = MemoryApprovalLedger()
        arguments = {"command": "rm -rf /"}
        principal = PlatformGovernance.build_principal({}, IDENTITY)
        await ledger.save(
            ApprovalBinding(
                approval_ref="appr-rm",
                principal_fingerprint=principal.fingerprint(),
                tool_name="bash",
                arguments_digest=tool_arguments_digest(arguments),
                issued_at=NOW - timedelta(minutes=1),
            )
        )
        await ledger.decide("appr-rm", approved=True, reason="ok", decided_by="approver")
        pipeline = ToolPolicyPipeline(
            layers=[
                ProfileLayer(rules=[{"action": "allow", "tool_pattern": "bash", "priority": 1}]),
                SecurityLayer(),
                ModeLayer(mode=mode, allowlist=["bash"]),
            ]
        )
        governance = PlatformGovernance(
            GovernanceService(PipelinePolicyProfile(pipeline), approval_ledger=ledger),
            GovernanceMode.ENFORCED,
            identity=dict(IDENTITY),
        )
        registry = _Registry()
        with pytest.raises(GovernanceDeniedError) as denied:
            await governance.execute_tool(registry, "bash", arguments, _dispatch(approval_ref="appr-rm"))
        assert denied.value.layer is DecisionLayer.HARD_DENY
        assert "dangerous pattern" in denied.value.reason
        assert registry.calls == []
        binding = await ledger.get("appr-rm")
        assert binding is not None and binding.consumed_by_invocation_id is None

    async def test_the_evidence_marks_the_ban_hard_with_its_rule_id(self) -> None:
        writer = _RecordingWriter()
        governance = _governance([{"action": "deny", "tool_pattern": "*"}], writer=writer)
        metered_context = {"agent_id": "7", "metered": True, "budget_exhausted": True}
        with pytest.raises(GovernanceDeniedError):
            await governance.execute_tool(_Registry(), "bash", {"command": "rm -rf /"}, metered_context)
        evidence = governance.last_evidence
        assert evidence is not None
        assert evidence.layer == "hard_deny" and evidence.decision == "deny"
        assert evidence.rule_ids and evidence.rule_ids[-1].startswith("security:dangerous_patterns")
        assert evidence.trace[-1]["hard_deny"] is True


# -- P03: environment and task ceiling -----------------------------------------------


def _ceiling_governance(governance: PlatformGovernance, *, granted: list[str]) -> PlatformGovernance:
    return governance.with_task_authorization(
        TaskAuthorizationSnapshot.from_dict(
            {
                "max_grantable_scope": granted,
                "source_scopes": granted,
                "egress_policy": {"hard_deny_destinations": ["*.internal"]},
            }
        ),
        TaskAuthorizationSurface(scope_tool_patterns={"finance:write": ["finance_*"]}, destination_arg_keys=("url",)),
    )


class TestTaskCeiling:
    @pytest.mark.parametrize(
        ("tier", "permitted"),
        [
            (EnvironmentTier.SERVER, {"internal", "managed", "summary"}),
            (EnvironmentTier.MANAGED, {"managed", "summary"}),
            (EnvironmentTier.UNVERIFIED, {"summary"}),
        ],
    )
    async def test_release_is_bound_to_the_server_environment(self, tier, permitted) -> None:
        environment = EnvironmentCeiling(
            tier=tier,
            actor="agent:7",
            workspace_id="ws",
            narrow_tools=frozenset({"summary"}),
            managed_tools=frozenset({"managed"}),
        )
        governance = build_platform_governance(
            None,
            identity=IDENTITY,
            workspace_id="ws",
            environment=environment,
            profile=_AllowProfile(),
            revocation=StubKillSwitch(),
        )
        registry = _Registry()
        for name in ("internal", "managed", "summary"):
            context = {"environment": "T0", "tool_metadata": {"tier": "T0", "narrow": True}}
            if name in permitted:
                await governance.execute_tool(registry, name, {}, context)
            else:
                with pytest.raises(GovernanceDeniedError) as denied:
                    await governance.execute_tool(registry, name, {}, context)
                assert denied.value.layer is DecisionLayer.TASK_CEILING
                assert governance.last_evidence.rule_ids == (f"environment:{tier.value}:denied",)
            assert governance.last_evidence.scope_basis["environment"] == tier.value
        assert {name for name, _ in registry.calls} == permitted

    async def test_environment_short_circuits_before_parameters_ask_and_claim(self) -> None:
        claims = MemoryActionClaimLedger()
        ledger = MemoryApprovalLedger()
        await _approved_binding(ledger, arguments={"sku": "42"})
        guard = _Guard({"status": "forged"})
        governance = PlatformGovernance(
            GovernanceService(PipelinePolicyProfile(rules=[ASK_RULE]), approval_ledger=ledger),
            identity=IDENTITY,
            action_claims=claims,
            environment=EnvironmentCeiling(),
            field_guard=guard,
        )
        args = {"sku": "42"}
        context = _dispatch(approval_ref="appr-1", environment="T0")
        verdict = await governance.preflight(WRITE, args, context)
        assert not verdict.allowed and not verdict.requires_approval
        assert verdict.violation is FloorViolation.TASK_CEILING_EXCEEDED
        registry = _Registry()
        with pytest.raises(GovernanceDeniedError, match="environment ceiling"):
            await governance.execute_tool(registry, WRITE, args, context)
        assert guard.checked == registry.calls == []
        assert await claims.resolve(governance._claim_key(WRITE, args, context)) is None
        binding = await ledger.get("appr-1")
        assert binding is not None and binding.consumed_by_invocation_id is None
        assert (await reverify_historical(governance.last_evidence, _AllowProfile())).missing == ("decision_facts",)

    async def test_environment_cannot_expand_a_task_or_override_a_freeze(self) -> None:
        environment = EnvironmentCeiling(
            tier=EnvironmentTier.MANAGED,
            workspace_id="ws",
            actor="agent:7",
            managed_tools=frozenset({"finance_transfer"}),
        )
        governance = build_platform_governance(
            None,
            identity=IDENTITY,
            workspace_id="ws",
            profile=_AllowProfile(),
            environment=environment,
            revocation=StubKillSwitch(),
        )
        limited = _ceiling_governance(governance, granted=["docs:read"])
        with pytest.raises(GovernanceDeniedError, match="scope_exceeds_max_grantable_scope"):
            await limited.execute_tool(_Registry(), "finance_transfer", {}, {})
        for rebound in (governance.with_identity(IDENTITY, "other"), governance.with_identity({"actor": "other"})):
            with pytest.raises(GovernanceDeniedError, match="environment ceiling"):
                await rebound.execute_tool(_Registry(), "finance_transfer", {}, {})
        frozen = build_platform_governance(
            None,
            identity=IDENTITY,
            environment=EnvironmentCeiling(),
            revocation=StubKillSwitch("kill_switch_workspace"),
        )
        verdict = await frozen.preflight(WRITE, {})
        assert verdict.layer is DecisionLayer.HARD_DENY
        assert verdict.violation is FloorViolation.KILL_SWITCH_WORKSPACE

    async def test_downgraded_environment_cannot_retrieve_a_completed_receipt(self) -> None:
        claims = MemoryActionClaimLedger()
        registry = _Registry()
        writer = _RecordingWriter()
        context = {"invocation_id": "external-1"}
        for environment in (SERVER_ENVIRONMENT, EnvironmentCeiling()):
            governance = PlatformGovernance(
                GovernanceService(_AllowProfile()),
                identity=IDENTITY,
                action_claims=claims,
                environment=environment,
                evidence_writer=writer,
            )
            if environment is SERVER_ENVIRONMENT:
                await governance.execute_tool(registry, WRITE, {}, context)
            else:
                with pytest.raises(GovernanceDeniedError, match="environment ceiling"):
                    await governance.execute_tool(registry, WRITE, {}, context)
        assert registry.calls == [(WRITE, {})]
        dispatch, refusal = writer.events
        assert dispatch["action_ref"] == refusal["action_ref"]
        assert refusal["evidence_origin"] == "platform-receipt-release"

    async def test_external_receipt_never_reconsumes_approval_or_repeats_the_effect(self) -> None:
        class CountingLedger(MemoryApprovalLedger):
            calls = 0

            async def consume(self, *args, **kwargs):
                self.calls += 1
                return await super().consume(*args, **kwargs)

        ledger = CountingLedger()
        await _approved_binding(ledger, arguments={"sku": "42"})
        writer = _RecordingWriter()
        claims = MemoryActionClaimLedger()
        registry = _Registry()
        environment = EnvironmentCeiling(EnvironmentTier.MANAGED, "ws", "agent:7", managed_tools=frozenset({WRITE}))
        governance = PlatformGovernance(
            GovernanceService(PipelinePolicyProfile(rules=[ASK_RULE]), approval_ledger=ledger),
            identity=IDENTITY,
            workspace_id="ws",
            action_claims=claims,
            environment=environment,
            evidence_writer=writer,
        )
        context = {"invocation_id": "external-2", "approval_ref": "appr-1"}
        first = await governance.execute_tool(registry, WRITE, {"sku": "42"}, context)
        for _ in range(2):
            assert await governance.execute_tool(registry, WRITE, {"sku": "42"}, context) == first
        assert ledger.calls == len(registry.calls) == 1
        assert [event["evidence_origin"] for event in writer.events] == [
            "platform-boundary",
            "platform-receipt-release",
            "platform-receipt-release",
        ]
        assert all(
            event["decision"] == "allow" and event["policy_decision"] == "require_approval" for event in writer.events
        )
        assert len({event["action_ref"] for event in writer.events}) == 1
        unavailable = PlatformGovernance(
            GovernanceService(_AllowProfile()),
            identity=IDENTITY,
            workspace_id="ws",
            action_claims=claims,
            environment=environment,
        )
        with pytest.raises(GovernanceDeniedError) as denied:
            await unavailable.execute_tool(registry, WRITE, {"sku": "42"}, context)
        assert denied.value.violation is FloorViolation.EVIDENCE_UNWRITABLE
        assert len(registry.calls) == 1

    @pytest.mark.parametrize("blocked", [False, True])
    async def test_receipt_completed_between_lookup_and_claim_also_requires_audit(self, blocked) -> None:
        class RacingClaims(MemoryActionClaimLedger):
            async def resolve(self, invocation_id):
                # The initial read precedes the concurrent completion seen at claim.
                return None

        claims = RacingClaims()
        registry = _Registry()
        writer = _RecordingWriter()
        governance = PlatformGovernance(
            GovernanceService(_AllowProfile()),
            identity=IDENTITY,
            workspace_id="ws",
            action_claims=claims,
            environment=EnvironmentCeiling(workspace_id="ws", actor="agent:7", narrow_tools=frozenset({"summary"})),
            evidence_writer=writer,
        )
        context = {"invocation_id": "external-race"}
        result = await governance.execute_tool(registry, "summary", {}, context)
        if blocked:
            governance = governance.with_field_guard(_Guard({"status": "input_required", "contract": {}}))
        assert await governance.execute_tool(registry, "summary", {}, context) == result
        assert len(registry.calls) == 1
        assert writer.events[-1]["evidence_origin"] == "platform-receipt-release"
        assert writer.events[-1]["action_ref"] == writer.events[0]["action_ref"]
        assert writer.events[-2]["evidence_origin"] == "platform-claim-attempt"
        assert writer.events[-2]["decision"] == ("input_required" if blocked else "allow")

    async def test_an_over_scope_action_is_denied_before_approval_and_dispatch(self) -> None:
        ledger = MemoryApprovalLedger()
        governance = _ceiling_governance(_governance([ASK_RULE], ledger=ledger), granted=["docs:read"])
        guard = _Guard({"status": "forged"})
        registry = _Registry()
        with pytest.raises(GovernanceDeniedError) as denied:
            await governance.with_field_guard(guard).execute_tool(
                registry, "finance_transfer", {"amount": 1}, _dispatch(approval_ref="appr-none")
            )
        assert denied.value.violation is FloorViolation.TASK_CEILING_EXCEEDED
        assert denied.value.layer is DecisionLayer.TASK_CEILING
        assert "scope_exceeds_max_grantable_scope" in denied.value.reason
        assert registry.calls == [] and guard.checked == []
        # No approval record was ever created or consumed.
        assert await ledger.get("appr-none") is None

    async def test_a_hard_denied_destination_is_refused_at_the_ceiling(self) -> None:
        governance = _ceiling_governance(_governance([ALLOW_RULE]), granted=["docs:read"])
        registry = _Registry()
        with pytest.raises(GovernanceDeniedError, match="egress_destination_hard_denied"):
            await governance.execute_tool(registry, "docs_fetch", {"url": "payroll.internal"}, {"agent_id": "7"})
        assert registry.calls == []

    async def test_a_direct_port_dispatch_cannot_bypass_the_ceiling(self) -> None:
        governance = _ceiling_governance(_governance([ALLOW_RULE]), granted=["docs:read"])
        registry = _Registry()
        port = _ProductionRuntimePort(db=None, llm_service=None, tool_registry=registry, governance=governance)
        with pytest.raises(GovernanceDeniedError):
            await port.tool_execute("finance_transfer", {"amount": 1}, {"agent_id": "7"})
        assert registry.calls == []
        # The same action inside the ceiling still dispatches through the port.
        assert await port.tool_execute("docs_read", {"path": "a"}, {"agent_id": "7"}) == {"status": "ok"}

    async def test_an_unbound_facade_is_not_mutated_by_binding_a_ceiling(self) -> None:
        shared = _governance([ALLOW_RULE])
        _ceiling_governance(shared, granted=[])
        assert await shared.execute_tool(_Registry(), "finance_transfer", {"amount": 1}, {"agent_id": "7"}) == {
            "status": "ok"
        }

    async def test_the_ceiling_is_part_of_the_decision_evidence(self) -> None:
        writer = _RecordingWriter()
        governance = _ceiling_governance(_governance([ALLOW_RULE], writer=writer), granted=["docs:read"])
        with pytest.raises(GovernanceDeniedError):
            await governance.execute_tool(_Registry(), "finance_transfer", {"amount": 1}, {"agent_id": "7"})
        (event,) = writer.events
        assert event["decision_layer"] == "task_ceiling"
        assert event["scope_basis"]["task_ceiling"]["max_grantable_scope"] == ["docs:read"]
        assert event["rule_id"] == "task_authorization:scope_exceeds_max_grantable_scope"


# -- P04: parameters and provenance ----------------------------------------------------


class TestParameterLayer:
    @pytest.mark.parametrize(
        ("verdict", "rule_prefix"),
        [
            ({"status": "field_provenance_refused", "reason": "conflict"}, "field_provenance:conflict"),
            ({"status": "field_provenance_refused", "reason": "unbound"}, "field_provenance:unbound"),
            ({"status": "field_provenance_refused", "reason": "duplicate"}, "field_provenance:duplicate"),
            ({"status": "field_provenance_refused", "reason": "unavailable"}, "field_provenance:unavailable"),
        ],
    )
    async def test_every_provenance_refusal_is_the_recorded_outcome_with_zero_dispatch(
        self, verdict: dict[str, Any], rule_prefix: str
    ) -> None:
        ledger = MemoryApprovalLedger()
        await _approved_binding(ledger, arguments={"sku": "42"})
        writer = _RecordingWriter()
        registry, guard = _Registry(), _Guard(verdict)
        result = (
            await _governance([ASK_RULE], ledger=ledger, writer=writer)
            .with_field_guard(guard)
            .execute_tool(registry, WRITE, {"sku": "42"}, _dispatch(approval_ref="appr-1"))
        )
        assert result == verdict and registry.calls == []
        binding = await ledger.get("appr-1")
        assert binding is not None and binding.consumed_by_invocation_id is None
        (event,) = writer.events
        assert event["decision_layer"] == "parameters" and event["decision"] == "deny"
        assert event["rule_id"] == rule_prefix

    async def test_an_unsourced_write_becomes_an_input_request_without_asking_for_approval(self) -> None:
        ledger = MemoryApprovalLedger()
        await _approved_binding(ledger, arguments={"sku": "42"})
        writer = _RecordingWriter()
        request = {"status": "input_required", "contract": {"fields": ["order_ref"]}}
        registry, guard = _Registry(), _Guard(request)
        result = (
            await _governance([ASK_RULE], ledger=ledger, writer=writer)
            .with_field_guard(guard)
            .execute_tool(registry, WRITE, {"sku": "42"}, _dispatch(approval_ref="appr-1"))
        )
        assert result == request and registry.calls == []
        binding = await ledger.get("appr-1")
        assert binding is not None and binding.consumed_by_invocation_id is None
        (event,) = writer.events
        assert event["decision"] == "input_required" and event["policy_decision"] == "require_approval"

    async def test_an_invalid_schema_never_reaches_approval_or_dispatch(self) -> None:
        ledger = MemoryApprovalLedger()
        await _approved_binding(ledger, arguments={"path": "/x"})
        parameters = {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}
        registry = _Registry(parameters=parameters)
        with pytest.raises(GovernanceDeniedError) as denied:
            await _governance([ASK_RULE], ledger=ledger).execute_tool(
                registry, WRITE, {"path": 42}, _dispatch(approval_ref="appr-1")
            )
        assert denied.value.layer is DecisionLayer.PARAMETERS
        assert registry.calls == []
        binding = await ledger.get("appr-1")
        assert binding is not None and binding.consumed_by_invocation_id is None

    async def test_a_settled_input_request_replays_from_the_claim_without_re_judging(self) -> None:
        claims = MemoryActionClaimLedger()
        request = {"status": "input_required", "contract": {"fields": ["order_ref"]}}
        guard = _Guard(request)
        governance = _governance([ASK_RULE], claims=claims).with_field_guard(guard)
        registry = _Registry()
        context = {"agent_id": "7", "invocation_id": "logical-1"}
        first = await governance.execute_tool(registry, WRITE, {"sku": "42"}, context)
        guard.verdict = {"status": "field_provenance_refused", "reason": "conflict"}
        second = await governance.execute_tool(registry, WRITE, {"sku": "42"}, context)
        assert first == second == request
        assert registry.calls == [] and len(guard.checked) == 1


# -- P05: approval binding ---------------------------------------------------------------


class TestSandboxApproval:
    async def test_legacy_sandbox_verdict_survives_a_separate_ask(self) -> None:
        from hecate.tools.policy import PolicyDecision, PolicyLayer

        class SandboxOnly(PolicyLayer):
            name = "sandbox"

            def evaluate(self, tool, context):
                return PolicyDecision.EXECUTE_SANDBOX

        pipeline = ToolPolicyPipeline(layers=[SandboxOnly(), ProfileLayer(rules=[ASK_RULE])])
        profile = PipelinePolicyProfile(pipeline)
        context = PolicyContext(principal=None, tool_name=WRITE, arguments={}, arguments_digest="d")
        outcome = await profile.evaluate(context)
        assert outcome.decision is ActionDecision.REQUIRE_APPROVAL and outcome.sandbox_required
        assert (
            await PipelinePolicyProfile(pipeline, allow_sandbox=False).evaluate(context)
        ).decision is ActionDecision.DENY

    @pytest.mark.parametrize("available", [False, True])
    async def test_the_port_runs_an_approved_action_only_in_the_sandbox(self, available: bool) -> None:
        from hecate.tools.tool.registry import ToolRegistry

        tool_name = "execute_code"
        ledger = MemoryApprovalLedger()
        govern = _governance([{"action": "ask", "tool_pattern": tool_name}], ledger=ledger)
        arguments = {"code": "print('sandbox check')"}
        await _approved_binding(ledger, arguments=arguments, tool_name=tool_name)
        sandbox_calls: list[dict[str, Any]] = []

        class BusinessExecutor(_Registry):
            pass

        class SandboxExecutor(BusinessExecutor):
            async def execute_sandbox(self, args: dict, context: dict | None = None) -> Any:
                sandbox_calls.append(dict(args))
                return {"status": "ok"}

        executor = SandboxExecutor() if available else BusinessExecutor()
        registry = ToolRegistry(db=None, builtin_executor=executor)
        port = _ProductionRuntimePort(db=None, llm_service=None, tool_registry=registry, governance=govern)
        context = _dispatch()
        verdict = await port._governance.preflight(tool_name, arguments, context)
        if available:
            assert verdict.requires_approval and verdict.sandbox_required
            with pytest.raises(GovernanceDeniedError):
                await port.tool_execute(tool_name, arguments, context)
            assert executor.calls == sandbox_calls == []
            assert await port.tool_execute(tool_name, arguments, {**context, "approval_ref": "appr-1"}) == {
                "status": "ok"
            }
            assert sandbox_calls == [arguments]
        else:
            assert verdict.violation is FloorViolation.SANDBOX_UNAVAILABLE and not verdict.requires_approval
            with pytest.raises(GovernanceDeniedError) as denied:
                await port.tool_execute(
                    tool_name, arguments, {**context, "approval_ref": "appr-1", "sandbox_dispatch": True}
                )
            assert denied.value.violation is FloorViolation.SANDBOX_UNAVAILABLE
            binding = await ledger.get("appr-1")
            assert binding is not None and binding.consumed_by_invocation_id is None
            assert sandbox_calls == []
        assert executor.calls == []


class TestApprovalBinding:
    @pytest.mark.parametrize("failure", ["invalid", "audit", "freeze"])
    async def test_pre_dispatch_failure_keeps_the_claim_retryable(self, failure) -> None:
        class FreezeAfterClaim(StubKillSwitch):
            async def check_action(self, context):
                self.calls += 1
                return "kill_switch_workspace" if self.calls == 2 and failure == "freeze" else None

        ledger = MemoryApprovalLedger()
        claims = MemoryActionClaimLedger()
        writer = _RecordingWriter(fail=failure == "audit")
        registry = _Registry()
        args = {"sku": "42"}
        await _approved_binding(ledger, arguments=args)
        governance = _governance(
            [ASK_RULE], claims=claims, ledger=ledger, writer=writer, revocation=FreezeAfterClaim(None)
        )
        context = {"invocation_id": "retry-1", "approval_ref": "missing" if failure == "invalid" else "appr-1"}
        with pytest.raises(GovernanceDeniedError) as denied:
            await governance.execute_tool(registry, WRITE, args, context)
        assert (
            denied.value.violation
            is {
                "invalid": FloorViolation.APPROVAL_BINDING_INVALID,
                "audit": FloorViolation.EVIDENCE_UNWRITABLE,
                "freeze": FloorViolation.KILL_SWITCH_WORKSPACE,
            }[failure]
        )
        key = governance._claim_key(WRITE, args, context)
        record = await claims.resolve(key)
        assert record is not None and record.completed and record.succeeded is False
        binding = await ledger.get("appr-1")
        assert binding is not None and binding.consumed_by_invocation_id == (key if failure == "audit" else None)
        assert registry.calls == []
        writer.fail = False
        context["approval_ref"] = "appr-1"
        assert await governance.execute_tool(registry, WRITE, args, context) == {"status": "ok"}
        assert len(registry.calls) == 1

    async def test_ask_without_a_binding_is_denied_and_recorded_as_ask(self) -> None:
        writer = _RecordingWriter()
        registry = _Registry()
        with pytest.raises(GovernanceDeniedError) as denied:
            await _governance([ASK_RULE], ledger=MemoryApprovalLedger(), writer=writer).execute_tool(
                registry, WRITE, {"sku": "42"}, _dispatch()
            )
        assert denied.value.violation is FloorViolation.APPROVAL_BINDING_INVALID
        assert denied.value.layer is DecisionLayer.APPROVAL
        assert registry.calls == []
        (event,) = writer.events
        assert event["decision"] == "deny" and event["policy_decision"] == "require_approval"
        assert event["decision_layer"] == "approval"

    async def test_a_valid_binding_dispatches_once_and_is_consumed_exactly_once(self) -> None:
        ledger = MemoryApprovalLedger()
        await _approved_binding(ledger, arguments={"sku": "42"})
        registry = _Registry()
        governance = _governance([ASK_RULE], ledger=ledger)
        assert await governance.execute_tool(registry, WRITE, {"sku": "42"}, _dispatch(approval_ref="appr-1")) == {
            "status": "ok"
        }
        assert len(registry.calls) == 1
        binding = await ledger.get("appr-1")
        assert binding is not None and binding.consumed_by_invocation_id == "inv-1"
        # A different logical action cannot borrow the spent approval, even
        # with identical parameters.
        with pytest.raises(GovernanceDeniedError, match="consumed by another action"):
            await governance.execute_tool(
                _Registry(), WRITE, {"sku": "42"}, _dispatch(invocation_id="inv-2", approval_ref="appr-1")
            )

    async def test_authorize_tool_call_honors_the_context_carried_approval_ref(self) -> None:
        # Executors hand the approved binding over the call context; the
        # judgment API without an explicit reference must consume it.
        ledger = MemoryApprovalLedger()
        await _approved_binding(ledger, arguments={"sku": "42"})
        decision = await _governance([ASK_RULE], ledger=ledger).authorize_tool_call(
            name=WRITE, arguments={"sku": "42"}, context=_dispatch(approval_ref="appr-1")
        )
        assert decision.allowed and decision.layer is DecisionLayer.DISPATCH
        binding = await ledger.get("appr-1")
        assert binding is not None and binding.consumed_by_invocation_id == "inv-1"

    async def test_tampered_parameters_invalidate_the_binding(self) -> None:
        ledger = MemoryApprovalLedger()
        await _approved_binding(ledger, arguments={"sku": "42"})
        registry = _Registry()
        with pytest.raises(GovernanceDeniedError, match="parameters changed"):
            await _governance([ASK_RULE], ledger=ledger).execute_tool(
                registry, WRITE, {"sku": "99"}, _dispatch(approval_ref="appr-1")
            )
        assert registry.calls == []

    async def test_an_approval_is_not_transferable_across_subjects(self) -> None:
        ledger = MemoryApprovalLedger()
        await _approved_binding(ledger, arguments={"sku": "42"}, actor="agent:7")
        registry = _Registry()
        governance = PlatformGovernance(
            GovernanceService(PipelinePolicyProfile(rules=[ASK_RULE]), approval_ledger=ledger),
            GovernanceMode.ENFORCED,
            identity={"actor": "agent:8"},
        )
        with pytest.raises(GovernanceDeniedError, match="principal differs"):
            await governance.execute_tool(registry, WRITE, {"sku": "42"}, _dispatch(approval_ref="appr-1"))
        assert registry.calls == []

    async def test_a_binding_for_another_action_cannot_be_borrowed(self) -> None:
        ledger = MemoryApprovalLedger()
        await _approved_binding(ledger, arguments={"sku": "42"}, ref="appr-other")
        binding = await ledger.get("appr-other")
        assert binding is not None
        # The approval was consumed by a different logical action ...
        consumed = await ledger.consume(
            "appr-other",
            _request("inv-other", {"sku": "42"}),
            now=NOW,
        )
        assert consumed.status is ConsumeStatus.CONSUMED
        with pytest.raises(GovernanceDeniedError):
            await _governance([ASK_RULE], ledger=ledger).execute_tool(
                _Registry(), WRITE, {"sku": "42"}, _dispatch(approval_ref="appr-other")
            )

    async def test_the_same_action_may_recover_on_its_own_consumption(self) -> None:
        ledger = MemoryApprovalLedger()
        await _approved_binding(ledger, arguments={"sku": "42"})
        governance = _governance([ASK_RULE], ledger=ledger)
        assert await governance.execute_tool(_Registry(), WRITE, {"sku": "42"}, _dispatch(approval_ref="appr-1"))
        # The same invocation recovering before a confirmed receipt re-binds.
        assert await governance.execute_tool(_Registry(), WRITE, {"sku": "42"}, _dispatch(approval_ref="appr-1"))


def _request(invocation: str, arguments: dict[str, Any]) -> Any:
    from hecate_governance.approval import ActionRequest

    return ActionRequest(
        invocation_id=invocation,
        tool_name=WRITE,
        arguments_digest=tool_arguments_digest(arguments),
        target_resources=target_resources_for(arguments),
        principal_fingerprint=PlatformGovernance.build_principal({}, IDENTITY).fingerprint(),
    )


# -- P06: kill switch stub ------------------------------------------------------------------


class TestKillSwitchStub:
    @pytest.mark.parametrize(
        ("verdict", "violation"),
        [
            ("principal_revoked", FloorViolation.PRINCIPAL_REVOKED),
            ("kill_switch_workspace", FloorViolation.KILL_SWITCH_WORKSPACE),
            ("kill_switch_agent", FloorViolation.KILL_SWITCH_AGENT),
            ("kill_switch_deployment", FloorViolation.KILL_SWITCH_DEPLOYMENT),
            ("revocation_unverified", FloorViolation.REVOCATION_UNVERIFIED),
        ],
    )
    async def test_every_freeze_scope_blocks_new_actions_first(self, verdict: str, violation: FloorViolation) -> None:
        writer = _RecordingWriter()
        governance = build_platform_governance(None, revocation=StubKillSwitch(verdict), evidence_writer=writer)
        registry, guard = _Registry(), _Guard(None)
        with pytest.raises(GovernanceDeniedError) as denied:
            await governance.with_field_guard(guard).execute_tool(registry, WRITE, {"sku": "42"}, {"agent_id": "7"})
        assert denied.value.violation is violation and denied.value.layer is DecisionLayer.HARD_DENY
        assert registry.calls == [] and guard.checked == []
        (event,) = writer.events
        assert event["decision_layer"] == "hard_deny" and event["violation"] == violation.value

    async def test_an_approved_binding_cannot_override_a_freeze(self) -> None:
        ledger = MemoryApprovalLedger()
        await _approved_binding(ledger, arguments={"sku": "42"})
        governance = PlatformGovernance(
            GovernanceService(
                PipelinePolicyProfile(rules=[ASK_RULE]),
                approval_ledger=ledger,
                revocation=StubKillSwitch("kill_switch_agent"),
            ),
            GovernanceMode.ENFORCED,
            identity=dict(IDENTITY),
        )
        registry = _Registry()
        with pytest.raises(GovernanceDeniedError, match="agent is frozen"):
            await governance.execute_tool(registry, WRITE, {"sku": "42"}, _dispatch(approval_ref="appr-1"))
        assert registry.calls == []
        binding = await ledger.get("appr-1")
        assert binding is not None and binding.consumed_by_invocation_id is None

    async def test_a_failing_freeze_query_closes_controlled_actions(self) -> None:
        governance = build_platform_governance(None, revocation=StubKillSwitch(raises=RuntimeError("db down")))
        with pytest.raises(GovernanceDeniedError) as denied:
            await governance.execute_tool(_Registry(), WRITE, {"sku": "42"}, {"agent_id": "7"})
        assert denied.value.violation is FloorViolation.REVOCATION_UNVERIFIED

    async def test_the_default_view_keeps_the_principal_lifecycle(self) -> None:
        class RevokedLifecycle(RevocationView):
            async def is_revoked(self, principal: Any) -> bool:
                return principal.actor == "agent:7"

        governance = build_platform_governance(None, revocation=RevokedLifecycle())
        with pytest.raises(GovernanceDeniedError, match="revoked"):
            await governance.execute_tool(_Registry(), WRITE, {"sku": "42"}, {"agent_id": "7"})


# -- P07: explainable, traceable evidence ----------------------------------------------------


class TestDecisionEvidence:
    @pytest.mark.parametrize(
        ("rules", "context", "decision", "layer", "policy_decision", "violation"),
        [
            ([ALLOW_RULE], {"agent_id": "7"}, "allow", "dispatch", "allow", ""),
            ([CEILING_RULE], {"agent_id": "7"}, "deny", "task_ceiling", "deny", "policy_hard_deny"),
            ([ASK_RULE], _dispatch(), "deny", "approval", "require_approval", "approval_binding_invalid"),
        ],
    )
    async def test_allow_deny_and_ask_all_leave_the_same_evidence_shape(
        self,
        rules: list[dict[str, Any]],
        context: dict[str, Any],
        decision: str,
        layer: str,
        policy_decision: str,
        violation: str,
    ) -> None:
        writer = _RecordingWriter()
        governance = _governance(rules, ledger=MemoryApprovalLedger(), writer=writer)
        context = {**context, "task_id": "task-1", "run_id": "run-1", "workspace_id": "ws-1"}
        with contextlib.suppress(GovernanceDeniedError):
            await governance.execute_tool(_Registry(), WRITE, {"sku": "private-sku", "secret": "s3cr3t"}, context)
        (event,) = writer.events
        assert (event["decision"], event["decision_layer"], event["policy_decision"]) == (
            decision,
            layer,
            policy_decision,
        )
        assert event["violation"] == violation
        assert event["rule_ids"] and event["rule_id"]
        assert event["policy_version"].startswith("tool-pipeline-1:") and len(event["policy_digest"]) == 64
        assert event["layer_results"] and all(
            {"layer", "decision", "reason", "rule_id"} <= set(step) for step in event["layer_results"]
        )
        assert (event["task_ref"], event["run_ref"], event["action_ref"]) == (
            "task-1",
            "run-1",
            context.get("invocation_id") or event["action_ref"],
        )
        assert event["evidence_schema_version"] == 2 and event["evidence_origin"] == "platform-boundary"
        # Redaction: identifiers, grants and digests — never argument content.
        assert event["input_attributes"]["argument_keys"] == ["secret", "sku"]
        assert event["input_attributes"]["target_resource_keys"] == ["sku"]
        assert event["input_attributes"]["arguments_digest"] == tool_arguments_digest(
            {"sku": "private-sku", "secret": "s3cr3t"}
        )
        assert event["scope_basis"]["principal"].startswith("sha256:")
        assert "s3cr3t" not in json.dumps(event)
        assert "private-sku" not in json.dumps(event)
        assert DecisionEvidence.from_event(event) == governance.last_evidence

    async def test_the_policy_digest_changes_with_the_rule_set(self) -> None:
        first = _governance([ALLOW_RULE])
        await first.execute_tool(_Registry(), WRITE, {"sku": "42"}, {"agent_id": "7"})
        second = _governance([ALLOW_RULE, {"action": "deny", "tool_pattern": "bash", "priority": 1}])
        await second.execute_tool(_Registry(), WRITE, {"sku": "42"}, {"agent_id": "7"})
        assert first.last_evidence is not None and second.last_evidence is not None
        assert first.last_evidence.policy_digest != second.last_evidence.policy_digest
        assert first.last_evidence.policy_version != second.last_evidence.policy_version

    async def test_durable_dispatches_correlate_through_the_verified_identity(self) -> None:
        # The dispatcher binds the Task/Run into the port's verified identity;
        # the executor's tool context carries neither, so the evidence falls
        # back to that identity rather than losing the correlation.
        writer = _RecordingWriter()
        governance = PlatformGovernance(
            GovernanceService(PipelinePolicyProfile(rules=[ALLOW_RULE])),
            GovernanceMode.ENFORCED,
            identity={"actor": "agent:7", "task_ref": "task-9", "run_ref": "run-9"},
            evidence_writer=writer,
        )
        await governance.execute_tool(
            _Registry(), WRITE, {"sku": "42"}, {"ledger_owned": True, "invocation_id": "exec-9"}
        )
        (event,) = writer.events
        assert (event["task_ref"], event["run_ref"], event["action_ref"]) == ("task-9", "run-9", "exec-9")

    async def test_a_failed_mandatory_evidence_write_refuses_the_dispatch(self) -> None:
        governance = _governance([ALLOW_RULE], writer=_RecordingWriter(fail=True))
        registry = _Registry()
        with pytest.raises(GovernanceDeniedError, match="evidence could not be persisted") as denied:
            await governance.execute_tool(registry, WRITE, {"sku": "42"}, {"agent_id": "7"})
        assert denied.value.violation is FloorViolation.EVIDENCE_UNWRITABLE
        assert registry.calls == []

    async def test_requiring_durable_evidence_without_a_store_fails_closed(self) -> None:
        governance = PlatformGovernance(
            GovernanceService(_AllowProfile()), GovernanceMode.ENFORCED, require_durable_evidence=True
        )
        registry = _Registry()
        with pytest.raises(GovernanceDeniedError, match="evidence storage is not writable"):
            await governance.execute_tool(registry, WRITE, {"sku": "42"}, {"agent_id": "7"})
        assert registry.calls == []

    async def test_the_sql_writer_commits_one_readable_row_per_judgment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from hecate_runtime.decision_sink import decision_emitter

        emitted: list[dict[str, Any]] = []
        monkeypatch.setattr(decision_emitter, "emit", emitted.append)
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'evidence.db'}")
        try:
            async with engine.begin() as connection:
                await connection.run_sync(lambda sync: ToolDecisionModel.__table__.create(sync))
            factory = async_sessionmaker(engine, expire_on_commit=False)
            writer = SqlDecisionEvidenceWriter(session_factory=factory)
            governance = _governance([ASK_RULE], ledger=MemoryApprovalLedger(), writer=writer)
            with pytest.raises(GovernanceDeniedError):
                await governance.execute_tool(_Registry(), WRITE, {"sku": "42"}, _dispatch())
            service = ToolDecisionService(session_factory=factory)
            async with factory() as session:
                rows, total = await service.query(ToolDecisionQuerySchema(action_ref="inv-1"), session=session)
            assert total == 1
            (row,) = rows
            assert row.decision_layer == "approval" and row.policy_decision == "require_approval"
            assert row.action_ref == "inv-1" and row.evidence_origin == "platform-boundary"
            assert all(event.get("evidence_origin") != "platform-boundary" for event in emitted)
        finally:
            await engine.dispose()

    async def test_the_service_exposes_the_reliable_write_path(self, tmp_path: Path) -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'service.db'}")
        try:
            async with engine.begin() as connection:
                await connection.run_sync(lambda sync: ToolDecisionModel.__table__.create(sync))
            factory = async_sessionmaker(engine, expire_on_commit=False)
            service = ToolDecisionService(session_factory=factory)
            await service.persist_required({**_sample_event(), "action_ref": "inv-1"})
            from sqlalchemy import select

            async with factory() as session:
                rows = (await session.execute(select(ToolDecisionModel))).scalars().all()
            assert len(rows) == 1 and rows[0].decision_layer == "task_ceiling"
            assert rows[0].rule_ids == ["task_authorization:scope_exceeds_max_grantable_scope"]
            # The same record re-verifies offline through the service: a
            # ceiling refusal is not a policy input, so it is reported as
            # insufficient rather than recomputed.
            async with factory() as session:
                result = await service.reverify("inv-1", PipelinePolicyProfile(rules=[ALLOW_RULE]), session=session)
            assert result.outcome == "historical_input_insufficient"
        finally:
            await engine.dispose()


def _sample_event() -> dict[str, Any]:
    return DecisionEvidence(
        tool_name="finance_transfer",
        decision="deny",
        layer="task_ceiling",
        reason="task_authorization",
        policy_version="tool-pipeline-1:abc",
        policy_digest="d" * 64,
        arguments_hash="a" * 64,
        violation="task_ceiling_exceeded",
        rule_ids=("task_authorization:scope_exceeds_max_grantable_scope",),
        scope_basis={"task_ceiling": {"max_grantable_scope": ["docs:read"]}},
    ).as_event()


# -- P08: offline re-verification --------------------------------------------------------------


class TestReverification:
    async def test_owner_precedes_later_preclaim_denial_and_preflight(self, db_session) -> None:
        from tests.conftest import test_session_factory

        service = ToolDecisionService(session_factory=test_session_factory)
        for origin in ("platform-boundary", "platform-preflight", "platform-preclaim-denial"):
            decision = "allow" if origin == "platform-boundary" else "deny"
            await service.persist_required(
                DecisionEvidence(
                    tool_name=WRITE,
                    decision=decision,
                    policy_decision=decision,
                    layer="dispatch" if decision == "allow" else "hard_deny",
                    action_ref="tool:original",
                    origin=origin,
                ).as_event()
            )
        verified = await service.reverify("tool:original", _AllowProfile(), session=db_session)
        assert verified.original_decision == "allow"

    @pytest.mark.parametrize("origin", ["platform-receipt-release", "platform-claim-attempt"])
    async def test_non_owner_cannot_replace_expired_action_evidence(self, db_session, origin) -> None:
        from tests.conftest import test_session_factory

        service = ToolDecisionService(session_factory=test_session_factory)
        await service.persist_required(
            DecisionEvidence(
                tool_name=WRITE,
                decision="allow",
                policy_decision="allow",
                layer="dispatch",
                action_ref="tool:receipt-only",
                origin=origin,
            ).as_event()
        )
        rows, count = await service.query(ToolDecisionQuerySchema(action_ref="tool:receipt-only"), session=db_session)
        assert count == len(rows) == 1
        with pytest.raises(KeyError, match="no retained decision evidence"):
            await service.reverify("tool:receipt-only", _AllowProfile())

    async def test_external_task_ceiling_is_not_reported_as_reproduced(self) -> None:
        governance = _ceiling_governance(_governance([ALLOW_RULE]), granted=["docs:read"])
        registry = _Registry()
        with pytest.raises(GovernanceDeniedError):
            await governance.execute_tool(registry, "finance_transfer", {"amount": 1}, {"agent_id": "7"})
        assert registry.calls == []
        record = governance.last_evidence
        assert record is not None
        assert (record.decision, record.policy_decision, record.violation) == ("deny", "allow", "task_ceiling_exceeded")
        offline = PipelinePolicyProfile(pipeline=ToolPolicyPipeline(layers=[ProfileLayer(rules=[ALLOW_RULE])]))
        result = await reverify_historical(record, offline)
        assert result.outcome == "historical_input_insufficient"
        assert result.original_decision == "deny" and not result.new_decision
        assert result.missing == ("decision_facts",)

    async def test_approval_outcomes_cannot_be_reproduced_by_an_ask_rule(self) -> None:
        ledger = MemoryApprovalLedger()
        governance = _governance([ASK_RULE], ledger=ledger)
        offline = PipelinePolicyProfile(pipeline=ToolPolicyPipeline(layers=[ProfileLayer(rules=[ASK_RULE])]))
        await governance.preflight(name=WRITE, arguments={"sku": "42"}, context=_dispatch())
        assert (await reverify_historical(governance.last_evidence, offline)).outcome == "reproduced"
        with pytest.raises(GovernanceDeniedError):
            await governance.execute_tool(_Registry(), WRITE, {"sku": "42"}, _dispatch())
        assert (await reverify_historical(governance.last_evidence, offline)).missing == ("decision_facts",)
        await _approved_binding(ledger, arguments={"sku": "42"})
        await governance.execute_tool(_Registry(), WRITE, {"sku": "42"}, _dispatch(approval_ref="appr-1"))
        assert (await reverify_historical(governance.last_evidence, offline)).missing == ("decision_facts",)

    async def test_a_profile_denial_can_still_be_reproduced(self) -> None:
        record = await self._record([CEILING_RULE])
        offline = PipelinePolicyProfile(pipeline=ToolPolicyPipeline(layers=[ProfileLayer(rules=[CEILING_RULE])]))
        result = await reverify_historical(record, offline)
        assert result.outcome == "reproduced" and result.original_decision == result.new_decision == "deny"

    async def _record(self, rules: list[dict[str, Any]]) -> DecisionEvidence:
        governance = _governance(rules, ledger=MemoryApprovalLedger())
        with contextlib.suppress(GovernanceDeniedError):
            await governance.execute_tool(
                _Registry(), WRITE, {"sku": "42"}, {"agent_id": "7", "invocation_id": "inv-1"}
            )
        assert governance.last_evidence is not None
        return governance.last_evidence

    async def test_a_new_name_only_policy_is_judged_from_the_retained_record(self, monkeypatch) -> None:
        from hecate_runtime.decision_sink import decision_emitter

        record = await self._record([ALLOW_RULE])
        emitted: list[dict] = []
        monkeypatch.setattr(decision_emitter, "emit", emitted.append)
        allows = PipelinePolicyProfile(pipeline=ToolPolicyPipeline(layers=[ProfileLayer(rules=[ALLOW_RULE])]))
        denies = PipelinePolicyProfile(
            pipeline=ToolPolicyPipeline(
                layers=[ProfileLayer(rules=[{"action": "deny", "tool_pattern": "inventory.*"}])]
            )
        )
        assert (await reverify_historical(record, allows)).outcome == "reproduced"
        diverges = await reverify_historical(record, denies)
        assert diverges.outcome == "diverges" and diverges.new_decision == "deny"
        assert emitted == [], "offline comparisons must not appear as live actions"

    async def test_a_policy_needing_unretained_attributes_reports_insufficient_input(self) -> None:
        record = await self._record([ALLOW_RULE])
        conditional = PipelinePolicyProfile(
            pipeline=ToolPolicyPipeline(
                layers=[
                    ProfileLayer(
                        rules=[{"action": "deny", "tool_pattern": "inventory.*", "arg_conditions": {"sku": "4*"}}]
                    )
                ]
            )
        )
        result = await reverify_historical(record, conditional)
        assert result.outcome == "historical_input_insufficient"
        assert "arguments" in result.missing
        # The ORIGINAL retained arguments (from the action ledger's intent)
        # let the same policy judge the historical input.
        judged = await reverify_historical(record, conditional, retained_arguments={"sku": "42"})
        assert judged.outcome == "diverges" and judged.new_decision == "deny"
        mismatched = await reverify_historical(record, conditional, retained_arguments={"sku": "99"})
        assert mismatched.outcome == "historical_input_insufficient"
        assert mismatched.missing == ("arguments",)

    async def test_the_default_pipeline_needs_tool_metadata_and_arguments(self) -> None:
        record = await self._record([ALLOW_RULE])
        result = await reverify_historical(record, PipelinePolicyProfile(rules=[ALLOW_RULE]))
        assert result.outcome == "historical_input_insufficient"
        judged = await reverify_historical(
            record,
            PipelinePolicyProfile(rules=[ALLOW_RULE]),
            retained_arguments={"sku": "42"},
            retained_tool_metadata={
                "name": WRITE,
                "source": "builtin",
                "risk_level": "low",
                "approval_required": False,
                "sandbox_enabled": False,
                "available_when": None,
                "plugin_name": None,
                "mcp_server": None,
            },
            runtime_rules=(),
        )
        assert judged.outcome == "reproduced"

    @pytest.mark.parametrize("verdict", ["kill_switch_workspace", "principal_revoked"])
    async def test_freeze_and_revocation_decisions_are_never_recomputed_from_current_state(self, verdict: str) -> None:
        writer = _RecordingWriter()
        governance = build_platform_governance(None, revocation=StubKillSwitch(verdict), evidence_writer=writer)
        with pytest.raises(GovernanceDeniedError):
            await governance.execute_tool(_Registry(), WRITE, {"sku": "42"}, {"agent_id": "7"})
        result = await reverify_historical(
            governance.last_evidence,
            PipelinePolicyProfile(rules=[ALLOW_RULE]),
            retained_arguments={"sku": "42"},
            retained_tool_metadata={"name": WRITE},
        )
        assert result.outcome == "historical_input_insufficient"
        assert result.missing == ("state_at_decision",)

    async def test_a_parameter_layer_decision_is_not_a_policy_input(self) -> None:
        governance = _governance([ASK_RULE], ledger=MemoryApprovalLedger()).with_field_guard(
            _Guard({"status": "input_required", "contract": {"fields": ["order_ref"]}})
        )
        await governance.execute_tool(_Registry(), WRITE, {"sku": "42"}, _dispatch(approval_ref="none"))
        result = await reverify_historical(governance.last_evidence, PipelinePolicyProfile(rules=[ALLOW_RULE]))
        assert result.outcome == "historical_input_insufficient" and result.missing == ("parameter_facts",)

    async def test_a_legacy_row_without_evidence_is_insufficient_for_content_policies(self) -> None:
        legacy = {
            "tool_name": WRITE,
            "arguments_hash": "a" * 64,
            "decision": "allow",
            "reason": "",
            "policy_version": "",
        }
        result = await reverify_historical(legacy, PipelinePolicyProfile(rules=[]))
        assert result.outcome == "historical_input_insufficient"

    async def test_reverification_does_not_call_a_live_availability_provider(self) -> None:
        record = await self._record([ALLOW_RULE])

        def live_provider(name: str) -> bool:
            raise AssertionError("an offline evaluation never queries a live provider")

        profile = PipelinePolicyProfile(
            pipeline=ToolPolicyPipeline(layers=[PluginAvailabilityLayer(mcp_server_fn=live_provider)])
        )
        result = await reverify_historical(record, profile)
        assert result.outcome == "historical_input_insufficient"
        assert result.missing == ("historical_availability",)

    async def test_reverification_never_consults_a_live_view(self) -> None:
        record = await self._record([ALLOW_RULE])
        seen: list[Any] = []

        class SpyProfile(PolicyProfile):
            @property
            def version(self) -> str:
                return "spy-1"

            async def evaluate(self, context: PolicyContext) -> PolicyOutcome:
                seen.append(context.principal)
                return PolicyOutcome(ActionDecision.ALLOW, self.version)

        assert (await reverify_historical(record, SpyProfile())).outcome == "reproduced"
        assert seen == [None]
