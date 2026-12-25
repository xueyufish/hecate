"""Adapt verified frozen Skill scripts to the controlled Sandbox port."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

from hecate_runtime.ports import RuntimePort
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.tools.skill.governance import (
    UNTRUSTED,
    Capability,
    SkillGovernanceError,
    check_rule_of_two,
)
from hecate.tools.skill.package import SkillExecutableLimitsError, parse_skill_package, python_script
from hecate.tools.skill.versioning import SkillVersionService

_TOOL_NAME = "execute_skill_script"


async def prepare_skill_script(
    versions: SkillVersionService,
    *,
    workspace_id: uuid.UUID,
    skill_id: uuid.UUID,
    version: int,
    package_sha256: str,
    script: str,
    gateway_tools: frozenset[str] = frozenset(),
    bundle_factory: Callable[..., Any] | None = None,
) -> Any:
    """Resolve an immutable package and narrow Gateway access to declared tools."""
    record = await versions.get_version_content(skill_id, version)
    if record is None or record.workspace_id != workspace_id:
        raise SkillGovernanceError("Script Skill version is outside this workspace or unavailable")
    if "package_members" not in record.config_snapshot:
        raise SkillGovernanceError("Script execution requires a managed Skill package")
    body = await versions.verify_package_record(record, workspace_id=workspace_id, expected_digest=package_sha256)
    if body is None:
        raise SkillGovernanceError("Frozen script package is unavailable")
    package = parse_skill_package(body)
    path = python_script(package, script)
    try:
        package.validate_executable_limits()
    except SkillExecutableLimitsError as exc:
        raise SkillGovernanceError(str(exc)) from exc
    factory = bundle_factory
    if factory is None:
        try:
            from hecate_sandbox.sandbox.skill import ApprovedSkillBundle
        except ImportError as exc:
            raise SkillGovernanceError("Controlled Skill Sandbox contract is unavailable") from exc
        factory = ApprovedSkillBundle
    version_ref = f"{skill_id}:{version}"
    return factory(
        workspace_id=str(workspace_id),
        version=version_ref,
        archive=body,
        script=path,
        required_dependencies=tuple(package.metadata["environment_dependencies"]),
        gateway_tools=gateway_tools & set(package.metadata.get("allowed_tools", [])),
    )


class SkillScriptExecutor:
    """Bind a frozen Skill to an explicitly available controlled Sandbox."""

    def __init__(
        self,
        db: AsyncSession,
        port: RuntimePort,
        *,
        isolation_available: Callable[[], bool],
        bundle_factory: Callable[..., Any] | None = None,
    ) -> None:
        self._versions = SkillVersionService(db)
        self._port = port
        self._isolation_available = isolation_available
        self._bundle_factory = bundle_factory

    async def execute(
        self,
        *,
        workspace_id: uuid.UUID,
        skill_id: uuid.UUID,
        version: int,
        package_sha256: str,
        script: str,
        argv: list[str],
        task_ref: str,
        run_ref: str,
        action_ref: str,
        effective_capabilities: Capability,
    ) -> Any:
        """Invoke the gated script with verified package bytes and execution identity."""
        if (
            not self._isolation_available()
            or getattr(type(self._port), "tool_execute_sandbox", None) is RuntimePort.tool_execute_sandbox
        ):
            raise SkillGovernanceError("Controlled Skill Sandbox is unavailable")
        if not all((task_ref, run_ref, action_ref, package_sha256)):
            raise SkillGovernanceError("Script execution requires Task, Run, action and package bindings")
        if not isinstance(argv, list) or any(not isinstance(arg, str) for arg in argv):
            raise SkillGovernanceError("Script argv must contain only strings")
        check_rule_of_two(effective_capabilities | UNTRUSTED)
        bundle = await prepare_skill_script(
            self._versions,
            workspace_id=workspace_id,
            skill_id=skill_id,
            version=version,
            package_sha256=package_sha256,
            script=script,
            bundle_factory=self._bundle_factory,
        )
        return await self._port.tool_execute_sandbox(
            _TOOL_NAME,
            {
                "skill_version": bundle.version,
                "package_sha256": package_sha256,
                "script": bundle.script,
                "argv": list(argv),
            },
            {
                "workspace_id": str(workspace_id),
                "task_ref": task_ref,
                "run_ref": run_ref,
                "invocation_id": action_ref,
                "_approved_skill_bundle": bundle,
            },
        )
