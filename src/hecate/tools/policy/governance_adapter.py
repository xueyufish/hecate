"""Adapter from the governance ``PolicyProfile`` seam to the tool pipeline.

The platform keeps ``ToolPolicyPipeline`` as its policy engine; this adapter
exposes it through the governance ``PolicyProfile`` interface so
``GovernanceService`` (shared with the standalone runner) judges platform tool
calls with the same rules, and both entry paths speak one decision language.

The outcome carries the pipeline's decision trace: which layer decided, the
stable rule identifiers, and whether a denial is a bypass-immune enterprise
hard ban or an environment/task-ceiling violation.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from hecate_governance.action import ActionDecision
from hecate_governance.policy import DecisionLayer, PolicyOutcome, PolicyProfile, PolicyTraceStep, policy_digest
from hecate_governance.policy import PolicyContext as GovernanceContext

from hecate.tools.policy import PolicyContext, PolicyDecision, ToolPolicyPipeline
from hecate.tools.policy.decision_evidence import runtime_rule_identities
from hecate.tools.policy.policy_layers import (
    PluginAvailabilityLayer,
    ProfileLayer,
    SecurityLayer,
    VisibilityLayer,
)

PROFILE_VERSION = "tool-pipeline-1"

# Policy-context attributes an offline re-evaluation reads from a retained
# decision. Argument CONTENT is only required by parameter-conditional rules
# and the security layer's dangerous-pattern scan; the tool's risk metadata
# only by the security layer.
_BASE_REQUIREMENTS: frozenset[str] = frozenset({"tool_name", "arguments_digest"})


def default_platform_pipeline(rules: list[dict[str, Any]] | None = None) -> ToolPolicyPipeline:
    """The standard platform pipeline used for governance evaluation."""
    return ToolPolicyPipeline(
        layers=[
            PluginAvailabilityLayer(),
            ProfileLayer(rules=rules),
            VisibilityLayer(),
            SecurityLayer(),
        ]
    )


class PipelinePolicyProfile(PolicyProfile):
    """Evaluate governance requests through the tool policy pipeline.

    ``tool_meta_lookup`` (optional) supplies registry metadata (risk level,
    approval flags) for the evaluated tool; without it a minimal ToolInfo is
    used so unconditional rules still evaluate.
    """

    def __init__(
        self,
        pipeline: ToolPolicyPipeline | None = None,
        *,
        tool_meta_lookup: Callable[[str], dict[str, Any]] | None = None,
        rules: list[dict[str, Any]] | None = None,
        allow_sandbox: bool = True,
    ) -> None:
        self._allow_sandbox = allow_sandbox
        self._pipeline = pipeline or default_platform_pipeline(rules)
        self._tool_meta_lookup = tool_meta_lookup

    @property
    def version(self) -> str:
        digest = policy_digest({"pipeline": self._pipeline.digest(), "allow_sandbox": self._allow_sandbox})
        return f"{PROFILE_VERSION}:{digest[:16]}"

    @property
    def pipeline(self) -> ToolPolicyPipeline:
        """The wrapped pipeline (composition may reconfigure rules on it)."""
        return self._pipeline

    def reverification_requirements(self) -> frozenset[str]:
        """Retained attributes an offline re-evaluation under this profile needs.

        A pipeline whose layers read argument content (declarative rules with
        argument conditions, or the security layer's dangerous-pattern scan)
        cannot judge a decision that retained only the argument digest; the
        security layer additionally needs the complete tool facts and the
        runtime rule set that was in force.
        """
        requirements = set(_BASE_REQUIREMENTS)
        for layer in self._pipeline.layers:
            if isinstance(layer, PluginAvailabilityLayer) and layer.uses_availability_provider:
                requirements.add("historical_availability")
            if isinstance(layer, VisibilityLayer):
                requirements.add("tool_metadata")
            if isinstance(layer, SecurityLayer):
                requirements.update(("arguments", "tool_metadata", "runtime_rules"))
            conditions = getattr(layer, "_rules", None)
            if isinstance(conditions, list) and any(rule.get("arg_conditions") for rule in conditions):
                requirements.add("arguments")
        return frozenset(requirements)

    async def evaluate(self, context: GovernanceContext) -> PolicyOutcome:
        meta = (
            dict(context.tool_metadata)
            if context.tool_metadata is not None
            else (
                dict(self._tool_meta_lookup(context.tool_name))
                if self._tool_meta_lookup
                else {"name": context.tool_name}
            )
        )
        meta.setdefault("name", context.tool_name)
        tool_info = meta
        platform_context = self._to_platform_context(context)
        decision, results = self._pipeline.evaluate_execution(
            _info_from(tool_info), platform_context, emit_event=not context.historical
        )
        decisive = results[-1] if results else None
        layer: DecisionLayer | None = None
        sandbox_required = self._pipeline.sandbox_required(results)
        if decision is PolicyDecision.DENY:
            # A DENY short-circuits the pipeline, so the last result is the
            # deciding layer; only the built-in dangerous patterns are hard.
            layer = (
                DecisionLayer.HARD_DENY if decisive is not None and decisive.hard_deny else DecisionLayer.TASK_CEILING
            )
        elif decision is PolicyDecision.REQUIRE_APPROVAL:
            layer = DecisionLayer.APPROVAL
        rule_ids = tuple(result.rule_id for result in results if result.rule_id and result.decision == decision)
        # A path that cannot provide the sandbox refuses a sandbox-bound
        # action outright — approval never substitutes for the sandbox.
        sandbox_refused = sandbox_required and not self._allow_sandbox
        mapped = ActionDecision.DENY if sandbox_refused else _map_decision(decision)
        return PolicyOutcome(
            decision=mapped,
            policy_version=self.version,
            reason="sandbox execution is not available on this path"
            if sandbox_refused
            else self._reason(decision, results),
            layer=(DecisionLayer.TASK_CEILING if layer is None else layer) if sandbox_refused else layer,
            rule_ids=rule_ids,
            policy_digest=policy_digest(
                {"version": self.version, "runtime_rules": runtime_rule_identities(context.runtime_rules)}
            ),
            trace=tuple(
                PolicyTraceStep(
                    result.layer_name,
                    result.decision.value,
                    result.reason,
                    result.rule_id,
                    result.hard_deny,
                    result.sandbox,
                )
                for result in results
            ),
            sandbox_required=sandbox_required and not sandbox_refused,
        )

    @staticmethod
    def _reason(decision: PolicyDecision, results: list[Any]) -> str:
        decisive = next((result for result in reversed(results) if result.decision == decision), None)
        if decisive is None:
            return decision.value
        return f"{decision.value}: {decisive.layer_name}: {decisive.reason}" if decisive.reason else decision.value

    @staticmethod
    def _to_platform_context(context: GovernanceContext) -> PolicyContext:
        return PolicyContext(
            agent_id=context.principal.agent_principal if context.principal else None,
            workspace_id=context.workspace_id,
            rules=list(context.runtime_rules),
            arguments=dict(context.arguments),
            actor=context.principal.actor if context.principal else None,
            agent_principal=context.principal.agent_principal if context.principal else None,
            on_behalf_of=context.principal.on_behalf_of if context.principal else None,
            delegation_id=context.principal.delegation_id if context.principal else None,
            data_domains=context.principal.domains if context.principal else (),
            deployment_id=context.deployment_id,
            invocation_id=context.invocation_id,
            task_ref=context.task_ref,
            metered=context.metered,
            budget_exhausted=context.budget is not None and context.budget.value != "ok",
        )


def _info_from(tool: dict[str, Any]) -> Any:
    from hecate.tools.policy import ToolInfo

    return ToolInfo(
        name=tool.get("name", ""),
        source=tool.get("source", "builtin"),
        risk_level=str(tool.get("risk_level", "low")).lower(),
        approval_required=bool(tool.get("approval_required", False)),
        sandbox_enabled=bool(tool.get("sandbox_enabled", False)),
        available_when=tool.get("available_when"),
        plugin_name=tool.get("plugin_name"),
        mcp_server=tool.get("mcp_server"),
        tool_def=tool,
    )


def _map_decision(decision: PolicyDecision) -> ActionDecision:
    if decision in (PolicyDecision.ALLOW, PolicyDecision.PASSTHROUGH, PolicyDecision.EXECUTE_SANDBOX):
        return ActionDecision.ALLOW
    if decision is PolicyDecision.REQUIRE_APPROVAL:
        return ActionDecision.REQUIRE_APPROVAL
    # DENY and HIDE both stop execution; sandbox routing is an execution
    # detail the governance decision layer does not model.
    return ActionDecision.DENY
