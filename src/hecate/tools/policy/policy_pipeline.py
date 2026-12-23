"""Composable tool policy pipeline.

Provides the core pipeline abstraction for evaluating tool access through
ordered, pluggable policy layers. Each layer receives ``(tool, context)``
and returns a :class:`PolicyDecision`. DENY short-circuits the pipeline.

Design decisions (see openspec/changes/tool-permission-control/design.md):
- 5 layers in fixed order: PluginAvailability → Profile → Visibility → Security → Mode
- DENY short-circuits; HIDE only affects visibility filtering
- Two interception points: visibility (LLM context) and execution-time
- Existing ToolAccessPolicy and ToolGateEvaluator are wrapped as layers (zero rewrite)

Every execution judgment is explainable: each layer reports its decision,
reason and stable rule identifier through :meth:`PolicyLayer.judge`, the
pipeline keeps them as the decision trace and a ``policy_version``/digest
identifies the exact rule set the judgment was taken under (M2-T3).
"""

from __future__ import annotations

import hashlib
import json
import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from hecate_runtime.decision_sink import decision_emitter

logger = logging.getLogger(__name__)

PIPELINE_VERSION = "tool-pipeline-1"


class PolicyDecision(StrEnum):
    """Pipeline decision for a tool call."""

    ALLOW = "allow"
    DENY = "deny"
    HIDE = "hide"
    REQUIRE_APPROVAL = "require_approval"
    EXECUTE_SANDBOX = "execute_sandbox"
    PASSTHROUGH = "passthrough"


class PermissionMode(StrEnum):
    """Global permission mode per agent."""

    DEFAULT = "default"
    RESTRICTED = "restricted"
    AUDIT = "audit"


@dataclass
class ToolInfo:
    """Information about a tool being evaluated."""

    name: str
    source: str = "builtin"
    risk_level: str = "low"
    approval_required: bool = False
    sandbox_enabled: bool = False
    available_when: str | None = None
    plugin_name: str | None = None
    mcp_server: str | None = None
    tool_def: dict[str, Any] = field(default_factory=dict)


@dataclass
class PolicyContext:
    """Runtime context for policy evaluation.

    The step7 governance fields (``actor`` … ``budget_exhausted``) carry the
    server-verified identity envelope and budget state as pure data: they are
    derived by the calling adapter from verified credentials or trusted host
    stamps, never from request-asserted values. ``arguments`` keeps the
    validated parameter content — parameter-conditional rules evaluate on it;
    digests are for approval bindings and ledgers, not policy evaluation.
    """

    agent_id: str | None = None
    workspace_id: str | None = None
    arguments: dict[str, Any] = field(default_factory=dict)
    channel_snapshot: dict[str, Any] = field(default_factory=dict)
    execution_context: dict[str, Any] = field(default_factory=dict)
    rules: list[Any] = field(default_factory=list)
    workspace_root: str | None = None
    actor: str | None = None
    agent_principal: str | None = None
    on_behalf_of: str | None = None
    delegation_id: str | None = None
    data_domains: tuple[str, ...] = ()
    deployment_id: str | None = None
    invocation_id: str | None = None
    task_ref: str | None = None
    metered: bool = False
    budget_exhausted: bool = False


@dataclass
class LayerVerdict:
    """One layer's judgment with the reason it was reached.

    ``rule_id`` is the stable identifier of the rule that decided (empty for
    layers without rules); ``hard_deny`` marks an enterprise hard ban that
    no later layer, permission mode or human approval may override;
    ``sandbox`` marks a non-deny verdict that must dispatch inside the
    sandbox, also when the same layer asks for approval.
    """

    decision: PolicyDecision
    reason: str = ""
    rule_id: str = ""
    hard_deny: bool = False
    sandbox: bool = False

    def as_dict(self) -> dict[str, Any]:
        """The audit shape of this verdict."""
        return {
            "decision": self.decision.value,
            "reason": self.reason,
            "rule_id": self.rule_id,
            "hard_deny": self.hard_deny,
            "sandbox": self.sandbox,
        }


@dataclass
class LayerResult:
    """Result of a single layer evaluation."""

    layer_name: str
    decision: PolicyDecision
    reason: str = ""
    rule_id: str = ""
    hard_deny: bool = False
    sandbox: bool = False

    def as_dict(self) -> dict[str, Any]:
        """The audit shape of this result (layer name included)."""
        verdict = LayerVerdict(self.decision, self.reason, self.rule_id, self.hard_deny, self.sandbox)
        return {"layer": self.layer_name, **verdict.as_dict()}


class PolicyLayer(ABC):
    """Abstract base class for composable policy layers."""

    hard_deny_capable: bool = False
    """Whether this layer can issue an enterprise hard ban; such layers judge first."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Layer name for logging and audit."""

    @abstractmethod
    def evaluate(
        self,
        tool: ToolInfo,
        context: PolicyContext,
    ) -> PolicyDecision:
        """Evaluate this layer for the given tool and context.

        Args:
            tool: Tool being evaluated.
            context: Runtime context.

        Returns:
            PolicyDecision for this layer.
        """

    def judge(self, tool: ToolInfo, context: PolicyContext) -> LayerVerdict:
        """Explain this layer's judgment; layers without details wrap ``evaluate``."""
        return LayerVerdict(self.evaluate(tool, context))


class ToolPolicyPipeline:
    """Pipeline that evaluates tool access through ordered layers.

    Args:
        layers: Ordered list of PolicyLayer instances.
    """

    def __init__(self, layers: list[PolicyLayer] | None = None) -> None:
        self._layers = layers or []

    @property
    def layers(self) -> list[PolicyLayer]:
        """Configured pipeline layers."""
        return self._layers

    @property
    def version(self) -> str:
        """The pipeline schema version every judgment records."""
        return PIPELINE_VERSION

    def digest(self) -> str:
        """Digest of the effective rule set (layer kinds plus declared rules).

        Two evaluations under the same digest saw the same rule inputs; a
        changed rule changes the digest, so a historical decision names the
        policy it was taken under.
        """
        payload: list[Any] = []
        for layer in self._layers:
            entry: dict[str, Any] = {"layer": layer.name}
            rules = getattr(layer, "_rules", None)
            if isinstance(rules, list):
                entry["rules"] = rules
            mode = getattr(layer, "_mode", None)
            if isinstance(mode, PermissionMode):
                entry["mode"] = mode.value
            allowlist = getattr(layer, "_allowlist", None)
            if isinstance(allowlist, set):
                entry["allowlist"] = sorted(allowlist)
            payload.append(entry)
        return hashlib.sha256(json.dumps(payload, sort_keys=True, default=repr).encode("utf-8")).hexdigest()

    def policy_version(self) -> str:
        """``<schema version>:<rule set digest prefix>`` for audit records."""
        return f"{PIPELINE_VERSION}:{self.digest()[:16]}"

    def evaluate_visibility(
        self,
        tools: list[dict[str, Any]],
        context: PolicyContext,
    ) -> list[dict[str, Any]]:
        """Filter tool list for LLM visibility.

        Runs layers that can produce HIDE decisions (PluginAvailability,
        Profile, Visibility). Tools that get HIDE or DENY are removed.

        Args:
            tools: List of tool definition dicts.
            context: Runtime context.

        Returns:
            Filtered tool list.
        """
        visible: list[dict[str, Any]] = []
        for tool_def in tools:
            tool = _tool_def_to_info(tool_def)
            hidden = False
            for layer in self._layers:
                verdict = _judge(layer, tool, context)
                if verdict.decision in (PolicyDecision.HIDE, PolicyDecision.DENY):
                    logger.debug(
                        "Visibility: layer '%s' hid/denied tool '%s'",
                        layer.name,
                        tool.name,
                    )
                    decision_emitter.emit(
                        decision_emitter.build_event(
                            agent_id=context.agent_id,
                            workspace_id=context.workspace_id,
                            tool_name=tool.name,
                            decision=verdict.decision.value,
                            reason=f"Hidden by layer '{layer.name}' during visibility evaluation",
                            policy_version=self.policy_version(),
                            layer_results=[{"layer": layer.name, **verdict.as_dict()}],
                        )
                    )
                    hidden = True
                    break
            if not hidden:
                visible.append(tool_def)
        return visible

    def evaluate_execution(
        self,
        tool: ToolInfo,
        context: PolicyContext,
        *,
        emit_event: bool = True,
    ) -> tuple[PolicyDecision, list[LayerResult]]:
        """Evaluate all layers for execution-time access decision.

        Layers that can issue an enterprise hard ban are judged first, so a
        hard ban always decides before an environment rule refuses the same
        action. A ``DENY`` stops evaluation. Approval and sandbox verdicts
        are tracked separately: the returned decision is the strongest
        single constraint (``REQUIRE_APPROVAL`` over ``EXECUTE_SANDBOX``)
        and :meth:`sandbox_required` reads the sandbox constraint from the
        results — one never overwrites the other.

        Args:
            tool: Tool being evaluated.
            context: Runtime context.

        Returns:
            Tuple of (final decision, per-layer results in evaluation order).
        """
        results: list[LayerResult] = []
        final_decision = PolicyDecision.ALLOW
        sandbox = False

        for layer in self.evaluation_order():
            verdict = _judge(layer, tool, context)
            results.append(
                LayerResult(
                    layer.name, verdict.decision, verdict.reason, verdict.rule_id, verdict.hard_deny, verdict.sandbox
                )
            )

            if verdict.decision == PolicyDecision.DENY:
                final_decision = PolicyDecision.DENY
                break
            sandbox = sandbox or verdict.sandbox or verdict.decision == PolicyDecision.EXECUTE_SANDBOX
            if verdict.decision == PolicyDecision.REQUIRE_APPROVAL:
                final_decision = PolicyDecision.REQUIRE_APPROVAL
            elif (
                verdict.decision == PolicyDecision.EXECUTE_SANDBOX and final_decision != PolicyDecision.REQUIRE_APPROVAL
            ):
                final_decision = PolicyDecision.EXECUTE_SANDBOX

        if not emit_event:
            return final_decision, results

        logger.debug(
            "Pipeline evaluated tool '%s': final=%s sandbox=%s layers=%s",
            tool.name,
            final_decision,
            sandbox,
            [(r.layer_name, r.decision.value) for r in results],
        )

        decision_emitter.emit(
            decision_emitter.build_event(
                agent_id=context.agent_id,
                workspace_id=context.workspace_id,
                tool_name=tool.name,
                decision=final_decision.value,
                reason=f"Pipeline evaluation: {final_decision.value}"
                + (" (sandbox required)" if sandbox and final_decision != PolicyDecision.DENY else ""),
                policy_version=self.policy_version(),
                layer_results=[result.as_dict() for result in results],
            )
        )

        return final_decision, results

    def evaluation_order(self) -> list[PolicyLayer]:
        """The layers in judgment order: hard-ban layers first, then configuration order."""
        hard = [layer for layer in self._layers if getattr(layer, "hard_deny_capable", False)]
        return hard + [layer for layer in self._layers if layer not in hard]

    @staticmethod
    def sandbox_required(results: list[LayerResult]) -> bool:
        """Whether a non-denied judgment must dispatch inside the sandbox."""
        if any(result.decision == PolicyDecision.DENY for result in results):
            return False
        return any(result.sandbox or result.decision == PolicyDecision.EXECUTE_SANDBOX for result in results)


def _judge(layer: PolicyLayer, tool: ToolInfo, context: PolicyContext) -> LayerVerdict:
    """Explain one layer's judgment, accepting legacy ``evaluate``-only layers."""
    judge = getattr(layer, "judge", None)
    if callable(judge):
        return judge(tool, context)
    return LayerVerdict(layer.evaluate(tool, context))


def _tool_def_to_info(tool_def: dict[str, Any]) -> ToolInfo:
    """Convert a tool definition dict to ToolInfo."""
    return ToolInfo(
        name=tool_def.get("name", ""),
        source=tool_def.get("source", "builtin"),
        risk_level=tool_def.get("risk_level", "low"),
        approval_required=tool_def.get("approval_required", False),
        sandbox_enabled=tool_def.get("sandbox_enabled", False),
        available_when=tool_def.get("available_when"),
        plugin_name=tool_def.get("plugin_name"),
        mcp_server=tool_def.get("mcp_server"),
        tool_def=tool_def,
    )
