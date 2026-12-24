"""Run a network-isolated Runtime workload with task-bound Skill capabilities."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from hecate_runtime.ports import RuntimePort
    from hecate_sandbox.sandbox.executor import SandboxResult
    from hecate_sandbox.sandbox.skill import ApprovedSkillBundle


@dataclass(frozen=True, slots=True)
class RuntimeSkillInvocation:
    """A Skill invocation resolved and approved by the server before Runtime starts."""

    bundle: ApprovedSkillBundle
    package_sha256: str
    argv: tuple[str, ...]
    invocation_id: str


async def run_isolated_runtime(
    port: RuntimePort,
    *,
    source: str,
    skill_invocations: dict[str, RuntimeSkillInvocation],
    context: dict[str, Any] | None = None,
) -> SandboxResult:
    """Run a Runtime worker in a no-network container with a fixed Skill dispatch surface.

    The worker calls `hecate_gateway.call("execute_skill_script", {"slot": name})`.
    The host resolves the slot, arguments, bundle and action identity. The worker
    never receives a host port, downstream credentials or filesystem mount.
    """
    from hecate_sandbox.sandbox.controlled import execute_controlled_python

    slots = dict(skill_invocations)
    host_context = dict(context or {})
    if host_context.get("ledger_owned"):
        raise PermissionError("Isolated Runtime requires a separate authoritative Skill action")

    async def dispatch(name: str, arguments: dict[str, Any]) -> Any:
        slot = arguments.get("slot")
        if (
            name != "execute_skill_script"
            or set(arguments) != {"slot"}
            or not isinstance(slot, str)
            or slot not in slots
        ):
            raise PermissionError("Runtime request is outside the approved Skill surface")
        invocation = slots[slot]
        return await port.tool_execute_sandbox(
            name,
            {
                "skill_version": invocation.bundle.version,
                "package_sha256": invocation.package_sha256,
                "script": invocation.bundle.script,
                "argv": list(invocation.argv),
            },
            {**host_context, "invocation_id": invocation.invocation_id, "_approved_skill_bundle": invocation.bundle},
        )

    return await execute_controlled_python(source, gateway=dispatch)
