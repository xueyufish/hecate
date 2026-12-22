"""Tool execution security — access policy, risk levels, and approval callback.

Implements five-layer tool execution security:
1. Dangerous patterns — built-in deny rules (bypass-immune)
2. Rule engine — allow/deny/ask pattern matching with argument conditions
3. Workspace boundary — auto-allow inside workspace, ask outside
4. Risk-level policy — default enforcement per LOW/MEDIUM/HIGH/CRITICAL
5. Sandbox routing — integration with DockerSandboxExecutor

Design decisions:
- D24-D30: See openspec/changes/execution-security/design.md
- D31-D35: See openspec/changes/granular-tool-security/design.md
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import logging
import os.path
from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from hecate_runtime.decision_sink import decision_emitter

logger = logging.getLogger(__name__)

ACCESS_POLICY_VERSION = "tool-access-1"


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


class RiskLevel(StrEnum):
    """Qualitative risk classification for tool execution enforcement."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class AccessDecision(StrEnum):
    """Outcome of ToolAccessPolicy.evaluate() — what to do with a tool call."""

    EXECUTE = "execute"
    EXECUTE_SANDBOX = "execute_sandbox"
    REQUIRE_APPROVAL = "require_approval"
    DENY = "deny"


class ApprovalScope(StrEnum):
    """How long an approval decision remains valid."""

    ONCE = "once"
    SESSION = "session"
    PROJECT = "project"
    GLOBAL = "global"


class RuleAction(StrEnum):
    """Rule engine actions for per-tool pattern matching."""

    ALLOW = "allow"
    DENY = "deny"
    ASK = "ask"


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


@dataclass
class ApprovalDecision:
    """Result of an approval request.

    Attributes:
        approved: Whether the tool call is approved for execution.
        reason: Human-readable explanation of the decision.
        scope: How long this approval remains valid.
    """

    approved: bool
    reason: str = ""
    scope: ApprovalScope = ApprovalScope.ONCE
    approval_ref: str | None = None


@dataclass
class DangerousPattern:
    """A built-in dangerous pattern that cannot be overridden by user rules.

    Attributes:
        tool_pattern: Glob pattern for tool name (e.g. ``"*"`` for all tools).
        arg_key: Argument key to inspect (e.g. ``"command"``, ``"path"``).
        arg_pattern: Glob pattern for argument value.
        description: Human-readable reason for blocking.
    """

    tool_pattern: str
    arg_key: str
    arg_pattern: str
    description: str


@dataclass
class ToolRule:
    """A single rule in the tool access rule engine.

    Attributes:
        action: What to do when the pattern matches (ALLOW/DENY/ASK).
        pattern: Glob pattern for tool name matching (e.g. ``"terminal(git:*)"``).
        priority: Sort order within the same action (higher = checked first).
        arg_conditions: Optional dict mapping argument keys to glob patterns.
            When set, the rule matches only if the tool name matches AND all
            argument conditions match their corresponding argument values.
    """

    action: RuleAction
    pattern: str
    priority: int = 0
    arg_conditions: dict[str, str] | None = None

    @property
    def rule_id(self) -> str:
        """Stable identifier of this rule for decision evidence."""
        return f"rule:{self.action.value}:{self.pattern}:{self.priority}"


@dataclass(frozen=True)
class AccessExplanation:
    """Why the access policy reached its decision.

    ``sub_layer`` names the internal layer that decided (``dangerous_patterns``,
    ``rules``, ``workspace_boundary``, ``risk_level`` or ``default``),
    ``rule_id`` the stable identifier of the deciding rule (empty when the
    layer has no rule) and ``hard_deny`` marks a bypass-immune built-in ban.
    ``sandbox`` marks a non-deny decision of a sandbox-enabled tool: the
    dispatch must run in the sandbox, also when approval is required.
    """

    decision: AccessDecision
    sub_layer: str
    reason: str = ""
    rule_id: str = ""
    hard_deny: bool = False
    sandbox: bool = False


# ---------------------------------------------------------------------------
# Built-in dangerous patterns (D32)
# ---------------------------------------------------------------------------

DANGEROUS_PATTERNS: list[DangerousPattern] = [
    # Shell commands — destructive operations
    DangerousPattern("bash", "command", "rm -rf /", "recursive root delete"),
    DangerousPattern("bash", "command", "mkfs*", "filesystem format"),
    DangerousPattern("bash", "command", "dd if=*of=/dev/", "disk overwrite"),
    DangerousPattern("bash", "command", "*curl*|*sh", "remote code execution"),
    DangerousPattern("bash", "command", ":()*{*}*", "fork bomb"),
    DangerousPattern("bash", "command", "rm -rf /*", "recursive root delete"),
    # Code execution — dangerous builtins
    DangerousPattern("execute_code", "code", "*os.system*", "OS system call"),
    DangerousPattern("execute_code", "code", "*subprocess*", "subprocess invocation"),
    DangerousPattern("execute_code", "code", "*eval(*", "eval execution"),
    DangerousPattern("execute_code", "code", "*exec(*", "exec execution"),
    DangerousPattern("execute_code", "code", "*__import__*", "dynamic import"),
    # Sensitive file writes
    DangerousPattern("write_file", "path", "*/.ssh/*", "SSH key write"),
    DangerousPattern("write_file", "path", "*/.env*", "env file write"),
    DangerousPattern("write_file", "path", "*/.bashrc", "shell config write"),
    DangerousPattern("write_file", "path", "/etc/*", "system config write"),
    DangerousPattern("write_file", "path", "*/.git/config", "git config write"),
    # Sensitive file reads
    DangerousPattern("read_file", "path", "/etc/passwd", "password file read"),
    DangerousPattern("read_file", "path", "*/.ssh/id_*", "SSH key read"),
    DangerousPattern("read_file", "path", "/etc/shadow", "shadow file read"),
    # SQL dangerous operations (wildcard tool match)
    DangerousPattern("*", "code", "*DROP TABLE*", "SQL table drop"),
    DangerousPattern("*", "code", "*DELETE FROM*", "SQL delete"),
    DangerousPattern("*", "code", "*TRUNCATE*", "SQL truncate"),
]

# Known path argument keys used by built-in tools (for workspace boundary check)
_PATH_ARG_KEYS: frozenset[str] = frozenset(
    {
        "path",
        "file_path",
        "directory",
        "directory_path",
    }
)


# ---------------------------------------------------------------------------
# ABCs
# ---------------------------------------------------------------------------


class ApprovalCallback(ABC):
    """Abstract interface for blocking tool approval requests.

    Implementations (in services layer) persist approval records, push
    notifications, and await external decisions with a configurable timeout.
    Timeout or missing callback → deny (fail-closed).
    """

    @abstractmethod
    async def request_approval(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        risk_level: str,
        context: dict[str, Any],
    ) -> ApprovalDecision:
        """Request approval for a tool call, blocking until a decision arrives.

        Args:
            tool_name: Name of the tool requesting approval.
            arguments: Tool call arguments that need approval.
            risk_level: Risk level of the tool (low/medium/high/critical).
            context: Runtime context (session_id, user_id, etc.).

        Returns:
            ApprovalDecision with approved=True/False and scope.
        """
        ...


# ---------------------------------------------------------------------------
# WorkspaceBoundaryPolicy (D33)
# ---------------------------------------------------------------------------


class WorkspaceBoundaryPolicy:
    """Checks if file-path arguments resolve within a workspace root.

    Used as a policy layer between user rules and risk-level fallback.
    Paths inside the workspace are auto-allowed; paths outside require
    approval.
    """

    def check(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        workspace_root: str,
    ) -> AccessDecision | None:
        """Check if tool operates on files within workspace boundary.

        Args:
            tool_name: Name of the tool being called (unused, reserved).
            arguments: Tool call arguments to inspect.
            workspace_root: Absolute path of the workspace directory.

        Returns:
            ``EXECUTE`` if path is inside workspace,
            ``REQUIRE_APPROVAL`` if outside,
            ``None`` if tool has no path argument.
        """
        path_value = self._extract_path(arguments)
        if path_value is None:
            return None

        normalized = self._normalize_path(path_value, workspace_root)
        # Normalize the root on the same side of the comparison: on Windows,
        # ``os.path.normpath`` rewrites forward slashes to backslashes, so
        # comparing the normalized candidate against the raw root string
        # would mismatch on platform separator. Also add ``os.sep`` to avoid
        # the prefix-overlap false positive (e.g. ``/workspace`` vs ``/workspacex``).
        root_norm = os.path.normpath(workspace_root)
        if normalized == root_norm or normalized.startswith(root_norm + os.sep):
            return AccessDecision.EXECUTE
        return AccessDecision.REQUIRE_APPROVAL

    def _extract_path(self, arguments: dict[str, Any]) -> str | None:
        """Extract the first path-like argument value."""
        for key in _PATH_ARG_KEYS:
            value = arguments.get(key)
            if isinstance(value, str) and value:
                return value
        return None

    def _normalize_path(self, path_value: str, workspace_root: str) -> str:
        """Normalize a path, resolving relative paths against workspace root."""
        if os.path.isabs(path_value):
            return os.path.normpath(path_value)
        return os.path.normpath(os.path.join(workspace_root, path_value))


# ---------------------------------------------------------------------------
# ToolAccessPolicy (extended with D31-D35)
# ---------------------------------------------------------------------------


class ToolAccessPolicy:
    """Five-layer tool execution security evaluator.

    Layer 0 — Dangerous Patterns: built-in DENY rules (bypass-immune).
    Layer 1 — Rule Engine: deny/ask/allow rules with arg_conditions matching.
    Layer 2 — Workspace Boundary: auto-allow inside workspace root.
    Layer 3 — Risk Level: default enforcement per LOW/MEDIUM/HIGH/CRITICAL.
    Layer 4 — Sandbox Routing: sandbox_enabled tools route to sandbox executor.

    This class is a pure evaluator — it does not query the database or call
    services. Rule data is passed in by the caller (ToolWorker).
    """

    def __init__(self) -> None:
        self._workspace_policy = WorkspaceBoundaryPolicy()

    def evaluate(
        self,
        tool_meta: dict[str, Any],
        rules: list[ToolRule],
        context: dict[str, Any],
        arguments: dict[str, Any] | None = None,
    ) -> AccessDecision:
        """Evaluate tool access policy and return an access decision.

        Wraps the internal evaluation with structured audit emission.

        Args:
            tool_meta: Tool metadata dict with keys: risk_level (str),
                approval_required (bool), sandbox_enabled (bool).
            rules: Ordered list of ToolRule instances from workspace and
                agent-level configurations.
            context: Runtime context dict. May contain ``tool_name`` and
                ``workspace_root``.
            arguments: Parsed tool call arguments. When provided, argument
                conditions on rules and dangerous patterns are checked.
                When ``None``, the method behaves as before (backward
                compatible).

        Returns:
            AccessDecision indicating what to do with the tool call.
        """
        explanation = self.explain(tool_meta, rules, context, arguments)
        decision = explanation.decision

        tool_name = context.get("tool_name", "") or tool_meta.get("name", "")
        args_hash = ""
        if arguments:
            args_hash = hashlib.sha256(
                json.dumps(arguments, sort_keys=True, default=str).encode(),
            ).hexdigest()

        decision_emitter.emit(
            decision_emitter.build_event(
                agent_id=context.get("agent_id"),
                workspace_id=context.get("workspace_id"),
                tool_name=tool_name,
                decision=decision.value,
                reason=f"ToolAccessPolicy: {decision.value}",
                arguments_hash=args_hash,
                policy_version=ACCESS_POLICY_VERSION,
                session_id=context.get("session_id"),
                on_behalf_of_user=context.get("on_behalf_of_user"),
                layer_results=[
                    {
                        "layer": explanation.sub_layer,
                        "decision": decision.value,
                        "reason": explanation.reason,
                        "rule_id": explanation.rule_id,
                        "hard_deny": explanation.hard_deny,
                    }
                ],
            )
        )

        return decision

    def explain(
        self,
        tool_meta: dict[str, Any],
        rules: list[ToolRule],
        context: dict[str, Any],
        arguments: dict[str, Any] | None = None,
    ) -> AccessExplanation:
        """Evaluate and explain which internal layer decided the access.

        Same judgment as :meth:`evaluate` without the audit emission; the
        explanation feeds the policy pipeline's decision trace.
        """
        return self._explain_impl(tool_meta, rules, context, arguments)

    def _evaluate_impl(
        self,
        tool_meta: dict[str, Any],
        rules: list[ToolRule],
        context: dict[str, Any],
        arguments: dict[str, Any] | None = None,
    ) -> AccessDecision:
        """The bare decision of :meth:`explain` (kept for internal callers)."""
        return self._explain_impl(tool_meta, rules, context, arguments).decision

    def _explain_impl(
        self,
        tool_meta: dict[str, Any],
        rules: list[ToolRule],
        context: dict[str, Any],
        arguments: dict[str, Any] | None = None,
    ) -> AccessExplanation:
        """Internal evaluation logic (see :meth:`evaluate`)."""
        tool_name = context.get("tool_name", "") or tool_meta.get("name", "")

        # Layer 0: Dangerous patterns (bypass-immune, cannot be overridden)
        if arguments:
            pattern = self._match_dangerous_patterns(tool_name, arguments)
            if pattern is not None:
                logger.warning("Dangerous pattern matched for tool '%s'", tool_name)
                return AccessExplanation(
                    AccessDecision.DENY,
                    "dangerous_patterns",
                    f"built-in dangerous pattern: {pattern.description}",
                    f"dangerous_pattern:{pattern.tool_pattern}:{pattern.arg_key}:{pattern.arg_pattern}",
                    hard_deny=True,
                )

        # Every non-deny outcome of a sandbox-enabled tool must dispatch in
        # the sandbox: the sandbox constraint and an approval requirement
        # apply at the same time and neither relaxes the other.
        sandbox_enabled = bool(tool_meta.get("sandbox_enabled", False))

        # Layer 1: User rules (DENY → ASK → ALLOW with arg_conditions)
        matched = self._match_rules(tool_name, rules, arguments)
        if matched is not None:
            rule_action, rule = matched
            if rule_action == RuleAction.DENY:
                return AccessExplanation(
                    AccessDecision.DENY, "rules", f"access rule denies '{rule.pattern}'", rule.rule_id
                )
            if rule_action == RuleAction.ASK:
                return AccessExplanation(
                    AccessDecision.REQUIRE_APPROVAL,
                    "rules",
                    f"access rule asks for '{rule.pattern}'",
                    rule.rule_id,
                    sandbox=sandbox_enabled,
                )
            return AccessExplanation(
                AccessDecision.EXECUTE_SANDBOX if sandbox_enabled else AccessDecision.EXECUTE,
                "rules",
                f"access rule allows '{rule.pattern}'",
                rule.rule_id,
                sandbox=sandbox_enabled,
            )

        # Layer 2: Workspace boundary (if workspace_root in context)
        if arguments:
            workspace_root = context.get("workspace_root")
            if workspace_root:
                boundary = self._workspace_policy.check(tool_name, arguments, workspace_root)
                if boundary is not None:
                    if boundary == AccessDecision.EXECUTE:
                        return AccessExplanation(
                            boundary, "workspace_boundary", "path inside the workspace root", sandbox=sandbox_enabled
                        )
                    return AccessExplanation(
                        boundary,
                        "workspace_boundary",
                        "path outside the workspace root",
                        "workspace_boundary:outside",
                        sandbox=sandbox_enabled,
                    )

        # Layer 3: Risk level fallback
        if tool_meta.get("approval_required", False):
            return AccessExplanation(
                AccessDecision.REQUIRE_APPROVAL,
                "risk_level",
                "tool declares approval_required",
                "risk_level:approval_required",
                sandbox=sandbox_enabled,
            )

        risk_fallback = self._risk_level_fallback(tool_meta, sandbox_enabled)
        return AccessExplanation(
            risk_fallback,
            "risk_level",
            f"risk level '{str(tool_meta.get('risk_level', 'low')).lower()}' default",
            f"risk_level:{str(tool_meta.get('risk_level', 'low')).lower()}",
            sandbox=sandbox_enabled,
        )

    def _match_dangerous_patterns(
        self,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> DangerousPattern | None:
        """Return the first built-in dangerous pattern that matches, if any.

        Args:
            tool_name: Name of the tool being called.
            arguments: Parsed tool call arguments.

        Returns:
            The matching pattern, or ``None``.
        """
        # T3.2 (guardrail-upgrade-trio): shell-class tools first attempt the
        # content-aware decomposition. If shell_analysis flags a segment, the
        # call is denied. Otherwise we fall back to the legacy fnmatch glob
        # match against the original argument value.
        for pattern in DANGEROUS_PATTERNS:
            if not fnmatch.fnmatch(tool_name, pattern.tool_pattern):
                continue
            arg_value = arguments.get(pattern.arg_key)
            if arg_value is None:
                continue
            # Always run the legacy glob matcher first — preserved behavior.
            if fnmatch.fnmatch(str(arg_value), pattern.arg_pattern):
                return pattern
            # Content-aware check (T3.2): only for shell-class tools.
            from hecate_runtime.sandbox_router import is_shell_tool
            from hecate_runtime.shell_analysis import analyze_command

            if is_shell_tool(tool_name) and isinstance(arg_value, str):
                # Extract single-token markers from the pattern (e.g. ``rm``
                # from ``rm -rf /``). The legacy matcher_fn semantics check
                # the literal arg_value as a single string; the analyzer
                # tokenizes per segment so each token can be compared
                # independently.
                tokens_in_pattern = [tok for tok in pattern.arg_pattern.replace("|", " ").split() if tok]

                def matcher(toks, _tokens=tokens_in_pattern):
                    return any(t in _tokens for t in toks)

                analysis = analyze_command(arg_value, matcher_fn=matcher)
                if analysis["matched"]:
                    return pattern
        return None

    def _match_rules(
        self,
        tool_name: str,
        rules: list[ToolRule],
        arguments: dict[str, Any] | None = None,
    ) -> tuple[RuleAction, ToolRule] | None:
        """Match tool name against rules, returning the winning rule.

        Evaluation order: DENY first, then ASK, then ALLOW.
        Within each tier, higher priority rules are checked first.
        If a rule has ``arg_conditions``, all conditions must also match.

        Args:
            tool_name: Tool name to match.
            rules: List of ToolRule instances.
            arguments: Parsed tool call arguments (optional).

        Returns:
            The winning action and its rule, or None if no rule matched.
        """
        for action in (RuleAction.DENY, RuleAction.ASK, RuleAction.ALLOW):
            tier = [r for r in rules if r.action == action]
            tier.sort(key=lambda r: r.priority, reverse=True)
            for rule in tier:
                if not fnmatch.fnmatch(tool_name, rule.pattern):
                    continue
                # Name matches — check arg_conditions if present
                if rule.arg_conditions:
                    if arguments is None:
                        # No arguments available — treat as name-only match
                        # (backward compatible with 9.4 behavior)
                        return action, rule
                    if self._match_arg_conditions(arguments, rule.arg_conditions):
                        return action, rule
                    # arg_conditions present but don't match — skip rule
                    continue
                # No arg_conditions — name-only match
                return action, rule
        return None

    def _match_arg_conditions(
        self,
        arguments: dict[str, Any],
        conditions: dict[str, str],
    ) -> bool:
        """Check if all argument conditions match.

        Args:
            arguments: Tool call arguments dict.
            conditions: Dict of argument key → glob pattern.

        Returns:
            True if ALL conditions match their argument values.
        """
        for key, pattern in conditions.items():
            value = arguments.get(key)
            if value is None:
                return False
            if not fnmatch.fnmatch(str(value), pattern):
                return False
        return True

    def _risk_level_fallback(
        self,
        tool_meta: dict[str, Any],
        sandbox_enabled: bool,
    ) -> AccessDecision:
        """Determine access decision based on risk level when no rule matched.

        Args:
            tool_meta: Tool metadata dict.
            sandbox_enabled: Whether the tool has sandbox execution enabled.

        Returns:
            AccessDecision based on risk level semantics.
        """
        risk_level = str(tool_meta.get("risk_level", "low")).lower()

        if risk_level == RiskLevel.CRITICAL.value:
            return AccessDecision.REQUIRE_APPROVAL

        if risk_level == RiskLevel.HIGH.value:
            if sandbox_enabled:
                return AccessDecision.EXECUTE_SANDBOX
            return AccessDecision.REQUIRE_APPROVAL

        if risk_level in (RiskLevel.LOW.value, RiskLevel.MEDIUM.value):
            if sandbox_enabled:
                return AccessDecision.EXECUTE_SANDBOX
            return AccessDecision.EXECUTE

        return AccessDecision.EXECUTE_SANDBOX if sandbox_enabled else AccessDecision.EXECUTE
