"""Shared tool authorization for durable Agent Child Runs."""

from __future__ import annotations

from typing import Any

from hecate_runtime.tool_access import AccessDecision, ToolAccessPolicy

from hecate.contracts.execution.request import TaskAuthorizationSnapshot
from hecate.execution.task_authorization import TaskAuthorizationSurface, check_task_action_authorization
from hecate.tools.skill.governance import ALL, UNTRUSTED, Capability, tool_names


def task_scope_tool_names(names: set[str], snapshot: dict[str, Any]) -> set[str]:
    """Remove tools that always exceed the admitted task's scope ceiling."""
    authorization = snapshot.get("authorization_snapshot")
    surface = snapshot.get("authorization_surface")
    if authorization is None and surface is None:
        return names
    grant = TaskAuthorizationSnapshot.from_dict(authorization)
    binding = TaskAuthorizationSurface.from_dict(surface)
    return {name for name in names if check_task_action_authorization(grant, binding, name, None) is None}


def child_tool_names(
    frozen_tools: list[Any] | None,
    delegation: dict[str, Any],
    snapshot: dict[str, Any],
) -> set[str]:
    """Intersect the frozen version, exact delegated names and the task scope."""
    names = tool_names(frozen_tools)
    for key in ("allowed_tools", "authorized_tools"):
        if key not in delegation:
            continue
        allowed = delegation[key]
        if not isinstance(allowed, list) or any(not isinstance(name, str) or not name for name in allowed):
            raise ValueError(f"agent child {key} evidence is malformed")
        names &= set(allowed)
    return task_scope_tool_names(names, snapshot)


def verify_child_version(delegation: dict[str, Any], deployment_id: Any, version_id: Any) -> None:
    """Check new version pins while allowing older tasks to use their frozen Run."""
    if not {"deployment_id", "agent_version_id", "authorized_tools"}.intersection(delegation):
        return
    if delegation.get("deployment_id") != str(deployment_id) or delegation.get("agent_version_id") != str(version_id):
        raise ValueError("agent child deployment or version differs from its authorization")


def child_input_capabilities(delegation: dict[str, Any] | None) -> Capability:
    """Combine untrusted delegated input with the verified parent surface."""
    if delegation is None:
        return Capability.NONE
    raw = delegation.get("parent_capabilities", 0)
    if type(raw) is not int or not 0 <= raw <= int(ALL):
        raise ValueError("agent child parent capability evidence is malformed")
    return UNTRUSTED | Capability(raw)


def remove_policy_denied_tools(names: set[str], rules: list[Any]) -> set[str]:
    """Remove name-only policy denials while preserving per-action authorization."""
    engine = ToolAccessPolicy()
    return {
        name
        for name in names
        if engine._evaluate_impl(
            {"name": name, "approval_required": False, "sandbox_enabled": False},
            rules,
            {"tool_name": name},
            None,
        )
        is not AccessDecision.DENY
    }


def child_tool_definitions(definitions: list[dict[str, Any]], names: set[str] | None) -> list[dict[str, Any]]:
    """Intersect the assembled platform definitions with the child grant."""
    if names is None:
        return definitions
    return [definition for definition in definitions if tool_names([definition]) & names]


def restrict_child_access_policy(inner: Any, names: set[str] | None) -> Any:
    """Add an exact tool allowlist when assembling a child run's access policy."""
    return ChildToolAccessPolicy(inner, names) if names is not None else inner


class ChildToolAccessPolicy:
    """Enforce the assembled child allowlist before approval or action dispatch."""

    def __init__(self, inner: Any, names: set[str]) -> None:
        self._inner = inner if inner is not None else ToolAccessPolicy()
        self._names = frozenset(names)

    def evaluate(
        self,
        tool_meta: dict[str, Any],
        rules: list[Any],
        context: dict[str, Any],
        arguments: dict[str, Any] | None = None,
    ) -> AccessDecision:
        """Refuse excluded names and delegate other decisions to existing policy."""
        if tool_meta["name"] not in self._names:
            return AccessDecision.DENY
        return self._inner.evaluate(tool_meta, rules, context, arguments=arguments)


class ChildToolRegistry:
    """Guard the actual registry outlets with the same assembled child grant."""

    def __init__(self, registry: Any, names: set[str]) -> None:
        self._registry = registry
        self._names = frozenset(names)

    def _require_name(self, name: str) -> None:
        if name not in self._names:
            raise PermissionError(f"Tool {name!r} is outside the agent child grant")

    async def describe(self, name: str) -> dict[str, Any]:
        """Return trusted metadata only for admitted tools."""
        self._require_name(name)
        return await self._registry.describe(name)

    def can_execute_sandbox(self, name: str) -> bool:
        """Respect both the child grant and the registry's Sandbox feasibility."""
        return name in self._names and self._registry.can_execute_sandbox(name)

    async def execute(self, name: str, args: dict[str, Any], context: dict[str, Any] | None = None) -> Any:
        """Dispatch an admitted tool through the existing governed registry."""
        self._require_name(name)
        return await self._registry.execute(name, args, context)

    async def execute_sandbox(self, name: str, args: dict[str, Any], context: dict[str, Any] | None = None) -> Any:
        """Dispatch an admitted Sandbox tool through the existing governed registry."""
        self._require_name(name)
        return await self._registry.execute_sandbox(name, args, context)
