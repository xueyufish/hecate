"""Concrete policy layer implementations for the tool policy pipeline.

Five layers in evaluation order:
0. PluginAvailabilityLayer — check plugin/MCP server is enabled
1. ProfileLayer — per-agent/workspace declarative rules (glob + arg conditions)
2. VisibilityLayer — available_when expression evaluation (wraps ToolGateEvaluator)
3. SecurityLayer — wraps existing ToolAccessPolicy (5-layer security evaluation)
4. ModeLayer — PermissionMode override (DEFAULT/RESTRICTED/AUDIT)

Every layer explains its judgment (:meth:`judge`): the reason, the stable
rule identifier and whether a denial is an enterprise hard ban. A hard ban
is bypass-immune — later layers and permission modes can only narrow, never
widen, what the earlier layers allowed — and the pipeline judges the
hard-ban-capable layer (Security) before the environment layers so an
enterprise hard ban is never reported as a mere environment refusal.
"""

from __future__ import annotations

import fnmatch
import logging
from typing import Any

from hecate_runtime.tool_access import AccessDecision, ToolAccessPolicy
from hecate_runtime.tool_gate import ToolGateEvaluator

from hecate.tools.policy.policy_pipeline import (
    LayerVerdict,
    PermissionMode,
    PolicyContext,
    PolicyDecision,
    PolicyLayer,
    ToolInfo,
)

logger = logging.getLogger(__name__)


class PluginAvailabilityLayer(PolicyLayer):
    """Layer 0: Check plugin/MCP server availability.

    Args:
        plugin_status_fn: Callable that returns True if a plugin is enabled.
        mcp_server_fn: Callable that returns True if an MCP server is registered.
    """

    def __init__(
        self,
        plugin_status_fn: Any = None,
        mcp_server_fn: Any = None,
    ) -> None:
        self._plugin_status_fn = plugin_status_fn
        self._mcp_server_fn = mcp_server_fn

    @property
    def name(self) -> str:
        return "plugin_availability"

    @property
    def uses_availability_provider(self) -> bool:
        """Whether evaluating may consult live plugin or server availability."""
        return self._plugin_status_fn is not None or self._mcp_server_fn is not None

    def evaluate(self, tool: ToolInfo, context: PolicyContext) -> PolicyDecision:
        return self.judge(tool, context).decision

    def judge(self, tool: ToolInfo, context: PolicyContext) -> LayerVerdict:
        if tool.source == "builtin":
            return LayerVerdict(PolicyDecision.ALLOW, "builtin tool")

        if tool.source == "mcp" and tool.mcp_server:
            if self._mcp_server_fn and not self._mcp_server_fn(tool.mcp_server):
                logger.debug("PluginAvailability: MCP server '%s' not registered", tool.mcp_server)
                return LayerVerdict(
                    PolicyDecision.DENY,
                    f"MCP server '{tool.mcp_server}' is not registered",
                    f"plugin_availability:mcp_server:{tool.mcp_server}",
                )
            return LayerVerdict(PolicyDecision.ALLOW, "MCP server registered")

        if tool.plugin_name and self._plugin_status_fn and not self._plugin_status_fn(tool.plugin_name):
            logger.debug("PluginAvailability: plugin '%s' disabled", tool.plugin_name)
            return LayerVerdict(
                PolicyDecision.DENY,
                f"plugin '{tool.plugin_name}' is disabled",
                f"plugin_availability:plugin:{tool.plugin_name}",
            )

        return LayerVerdict(PolicyDecision.ALLOW, "no availability constraint")


class ProfileLayer(PolicyLayer):
    """Layer 1: Per-agent/workspace declarative rules.

    Args:
        rules: List of rule dicts with keys: action, tool_pattern, priority, arg_conditions.
    """

    def __init__(self, rules: list[dict[str, Any]] | None = None) -> None:
        self._rules = rules or []

    @property
    def name(self) -> str:
        return "profile"

    def set_rules(self, rules: list[dict[str, Any]]) -> None:
        self._rules = rules

    def evaluate(self, tool: ToolInfo, context: PolicyContext) -> PolicyDecision:
        return self.judge(tool, context).decision

    def judge(self, tool: ToolInfo, context: PolicyContext) -> LayerVerdict:
        if not self._rules:
            return LayerVerdict(PolicyDecision.PASSTHROUGH, "no declarative rules")

        for action in ("deny", "ask", "allow"):
            tier = [r for r in self._rules if r.get("action") == action]
            tier.sort(key=lambda r: r.get("priority", 0), reverse=True)
            for rule in tier:
                pattern = rule.get("tool_pattern", "")
                if not fnmatch.fnmatch(tool.name, pattern):
                    continue
                conditions = rule.get("arg_conditions")
                if conditions and not self._match_conditions(context.arguments, conditions):
                    continue
                rule_id = f"profile:{action}:{pattern}:{rule.get('priority', 0)}"
                if action == "deny":
                    return LayerVerdict(PolicyDecision.DENY, f"declarative rule denies '{pattern}'", rule_id)
                if action == "ask":
                    return LayerVerdict(
                        PolicyDecision.REQUIRE_APPROVAL, f"declarative rule asks for '{pattern}'", rule_id
                    )
                return LayerVerdict(PolicyDecision.ALLOW, f"declarative rule allows '{pattern}'", rule_id)

        return LayerVerdict(PolicyDecision.PASSTHROUGH, "no declarative rule matched")

    def _match_conditions(
        self,
        arguments: dict[str, Any],
        conditions: dict[str, str],
    ) -> bool:
        for key, pattern in conditions.items():
            value = arguments.get(key)
            if value is None:
                return False
            if not fnmatch.fnmatch(str(value), pattern):
                return False
        return True


class VisibilityLayer(PolicyLayer):
    """Layer 2: available_when expression evaluation.

    Wraps the existing ToolGateEvaluator. Returns HIDE if the expression
    evaluates to falsy (during visibility filtering) or ALLOW otherwise.

    Args:
        evaluator: ToolGateEvaluator instance.
    """

    def __init__(self, evaluator: ToolGateEvaluator | None = None) -> None:
        self._evaluator = evaluator or ToolGateEvaluator()

    @property
    def name(self) -> str:
        return "visibility"

    def evaluate(self, tool: ToolInfo, context: PolicyContext) -> PolicyDecision:
        return self.judge(tool, context).decision

    def judge(self, tool: ToolInfo, context: PolicyContext) -> LayerVerdict:
        if tool.available_when is None:
            return LayerVerdict(PolicyDecision.ALLOW, "no availability constraint")

        eval_context: dict[str, Any] = {}
        eval_context.update(context.execution_context)
        eval_context.update(context.channel_snapshot)

        if not self._evaluator.evaluate(tool.available_when, eval_context):
            return LayerVerdict(
                PolicyDecision.HIDE,
                f"available_when '{tool.available_when}' is not satisfied",
                f"visibility:{tool.name}:{tool.available_when}",
            )

        return LayerVerdict(PolicyDecision.ALLOW, "available_when satisfied")


class SecurityLayer(PolicyLayer):
    """Layer 3: Wraps existing ToolAccessPolicy.

    Maps AccessDecision to PolicyDecision. Internal ToolAccessPolicy logic
    is unchanged — this layer only adapts the interface and surfaces the
    access policy's explanation (which sub-layer decided, whether it is
    a bypass-immune dangerous-pattern ban, and whether a non-deny verdict
    must dispatch in the sandbox). As the only layer that issues enterprise
    hard bans it judges before every other layer.

    Args:
        policy: ToolAccessPolicy instance.
    """

    hard_deny_capable = True

    def __init__(self, policy: ToolAccessPolicy | None = None) -> None:
        self._policy = policy or ToolAccessPolicy()

    @property
    def name(self) -> str:
        return "security"

    def evaluate(self, tool: ToolInfo, context: PolicyContext) -> PolicyDecision:
        return self.judge(tool, context).decision

    def judge(self, tool: ToolInfo, context: PolicyContext) -> LayerVerdict:
        tool_meta: dict[str, Any] = {
            "name": tool.name,
            "risk_level": tool.risk_level,
            "approval_required": tool.approval_required,
            "sandbox_enabled": tool.sandbox_enabled,
        }
        eval_context: dict[str, Any] = {"tool_name": tool.name}
        if context.workspace_root:
            eval_context["workspace_root"] = context.workspace_root

        access = self._policy.explain(
            tool_meta=tool_meta,
            rules=context.rules,
            context=eval_context,
            arguments=context.arguments,
        )

        mapping = {
            AccessDecision.EXECUTE: PolicyDecision.ALLOW,
            AccessDecision.EXECUTE_SANDBOX: PolicyDecision.EXECUTE_SANDBOX,
            AccessDecision.REQUIRE_APPROVAL: PolicyDecision.REQUIRE_APPROVAL,
            AccessDecision.DENY: PolicyDecision.DENY,
        }
        decision = mapping.get(access.decision, PolicyDecision.ALLOW)
        return LayerVerdict(
            decision,
            access.reason,
            f"security:{access.sub_layer}:{access.rule_id}" if access.rule_id else f"security:{access.sub_layer}",
            access.hard_deny,
            access.sandbox,
        )


class ModeLayer(PolicyLayer):
    """Layer 4: PermissionMode override.

    The mode can only narrow: RESTRICTED denies tools outside its allowlist.
    No mode widens a denial an earlier layer issued, and no mode is consulted
    once a hard ban decided.

    Args:
        mode: Current PermissionMode.
        allowlist: Set of tool names allowed in RESTRICTED mode.
    """

    def __init__(
        self,
        mode: PermissionMode = PermissionMode.DEFAULT,
        allowlist: list[str] | None = None,
    ) -> None:
        self._mode = mode
        self._allowlist = set(allowlist or [])

    @property
    def name(self) -> str:
        return "mode"

    def set_mode(self, mode: PermissionMode, allowlist: list[str] | None = None) -> None:
        self._mode = mode
        if allowlist is not None:
            self._allowlist = set(allowlist)

    def evaluate(self, tool: ToolInfo, context: PolicyContext) -> PolicyDecision:
        return self.judge(tool, context).decision

    def judge(self, tool: ToolInfo, context: PolicyContext) -> LayerVerdict:
        if self._mode == PermissionMode.RESTRICTED and tool.name not in self._allowlist:
            logger.debug("ModeLayer RESTRICTED: tool '%s' not in allowlist", tool.name)
            return LayerVerdict(
                PolicyDecision.DENY,
                f"permission mode 'restricted' does not allow '{tool.name}'",
                "mode:restricted_allowlist",
            )

        return LayerVerdict(PolicyDecision.PASSTHROUGH, f"permission mode '{self._mode.value}'")
