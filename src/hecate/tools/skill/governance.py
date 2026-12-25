"""Server-side effective capability checks for autonomous Skill surfaces."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from enum import IntFlag, StrEnum
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.models.skill import SkillModel
from hecate.models.tool import ToolModel
from hecate.tools.skill.versioning import (
    SkillPackageBindingError,
    SkillPackageDigestError,
    SkillPackageNotBoundError,
    SkillPackageUnavailableError,
    SkillVersionNotFoundError,
    SkillVersionService,
)


class Capability(IntFlag):
    """Independently reachable kinds of authority in an autonomous step."""

    NONE = 0
    UNTRUSTED_INPUT_READER = 1
    CONFIDENTIAL_DATA_READER = 2
    EXTERNAL_STATE_OR_EGRESS = 4


UNTRUSTED = Capability.UNTRUSTED_INPUT_READER
CONFIDENTIAL = Capability.CONFIDENTIAL_DATA_READER
EGRESS = Capability.EXTERNAL_STATE_OR_EGRESS
ALL = UNTRUSTED | CONFIDENTIAL | EGRESS

_BUILTIN_CAPABILITIES = {
    "web_search": UNTRUSTED | EGRESS,
    "load_skill": UNTRUSTED,
    "read_file": CONFIDENTIAL | UNTRUSTED,
    "list_files": CONFIDENTIAL,
    "write_file": EGRESS,
    "recall": CONFIDENTIAL,
    "execute_code": ALL,
    "execute_skill_script": UNTRUSTED,
    "browser_navigate": UNTRUSTED | EGRESS,
    "browser_click": UNTRUSTED | EGRESS,
    "browser_type": EGRESS,
    "browser_extract": UNTRUSTED | CONFIDENTIAL,
    "browser_screenshot": UNTRUSTED | CONFIDENTIAL,
    "browser_fill_form": EGRESS,
    "memory_search": CONFIDENTIAL,
    "memory_add": EGRESS,
    "memory_update": EGRESS,
    "memory_forget": EGRESS,
    "memory_replace": EGRESS,
    "memory_insert": EGRESS,
    "memory_rethink": EGRESS,
    "conversation_search": CONFIDENTIAL,
    "reflection_search": CONFIDENTIAL,
    "work_context_query": CONFIDENTIAL,
    "read_offloaded_result": UNTRUSTED | CONFIDENTIAL,
}

PACKAGE_ERRORS = (
    LookupError,
    SkillVersionNotFoundError,
    SkillPackageBindingError,
    SkillPackageDigestError,
    SkillPackageNotBoundError,
    SkillPackageUnavailableError,
)


class SkillGovernanceError(ValueError):
    """An effective capability set or its evidence cannot be admitted."""


class SkillRisk(StrEnum):
    """Risk class derived from the verified Skill and its reachable tools."""

    GUIDANCE = "read_only_guidance"
    WRITE = "business_write"
    SCRIPT = "executable_script"


@dataclass(frozen=True, slots=True)
class SkillCapabilities:
    """Workspace and version-scoped description of a server-verified Skill."""

    workspace_id: uuid.UUID
    skill_id: uuid.UUID
    skill_version: int | None
    package_sha256: str | None
    risk_class: SkillRisk
    capabilities: Capability
    allowed_tools: tuple[str, ...]
    required_dependencies: tuple[str, ...]
    sandbox_required: bool

    @property
    def untrusted_input_reader(self) -> bool:
        """Whether the Skill can bring untrusted input into the step."""
        return bool(self.capabilities & UNTRUSTED)

    @property
    def confidential_data_reader(self) -> bool:
        """Whether the Skill can read protected data."""
        return bool(self.capabilities & CONFIDENTIAL)

    @property
    def external_state_or_egress(self) -> bool:
        """Whether the Skill can modify state or transmit data."""
        return bool(self.capabilities & EGRESS)


def check_rule_of_two(capabilities: Capability) -> None:
    """Reject autonomous steps with all three capabilities."""
    if capabilities & ALL == ALL:
        raise SkillGovernanceError(
            "Rule of Two blocks untrusted input, confidential data and external state or egress in one step"
        )


def tool_names(tools: list[Any] | None) -> set[str]:
    """Read names from Agent configuration or server-assembled tool definitions."""
    names = set()
    for tool in tools or []:
        name = tool
        if isinstance(tool, dict):
            surface = tool.get("function", tool)
            name = surface.get("name") if isinstance(surface, dict) else None
        if isinstance(name, str):
            names.add(name)
    return names


async def tool_capabilities(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    names: set[str],
    *,
    controlled_rest_tool: str | None = None,
) -> Capability:
    """Use server-owned built-in definitions and conservatively classify external tools."""
    capability = Capability.NONE
    for name in names & _BUILTIN_CAPABILITIES.keys():
        capability |= _BUILTIN_CAPABILITIES[name]
    unresolved = names - _BUILTIN_CAPABILITIES.keys()
    if unresolved:
        from hecate.tools.gateway.connector import is_controlled_connector

        result = await db.execute(
            select(ToolModel.name, ToolModel.source).where(
                ToolModel.workspace_id == workspace_id,
                ToolModel.name.in_(unresolved),
                ToolModel.source.in_(("mcp", "rest")),
                ~ToolModel.deleted,
            )
        )
        for name, source in result:
            if is_controlled_connector(name):
                # Runtime only permits op/destination/parameter-bound T0 reads.
                # The provider response still enters the model-facing surface.
                capability |= UNTRUSTED | CONFIDENTIAL
            elif source == "rest" and name == controlled_rest_tool:
                # The host-bound executor independently checks target, account and fields
                # before each POST. Its response can still carry either kind of input.
                capability |= UNTRUSTED | CONFIDENTIAL
            else:
                capability |= ALL
    return capability


async def describe_skill(
    db: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    skill: SkillModel,
    version: int | None,
    allowed_tools: set[str],
    package_sha256: str | None = None,
    controlled_rest_tool: str | None = None,
    enforce_executable_limits: bool = False,
) -> SkillCapabilities:
    """Resolve the exact version and derive capability from verified server data."""
    if skill.workspace_id not in (workspace_id, uuid.UUID(int=0)):
        raise SkillGovernanceError("Skill does not belong to the workspace")
    declarations = skill.allowed_tools
    dependencies: tuple[str, ...] = ()
    scripts = bool(skill.scripts)
    if version is not None:
        service = SkillVersionService(db)
        record = await service.get_version_content(skill.id, version)
        if record is None or record.workspace_id != skill.workspace_id:
            raise SkillGovernanceError("Frozen Skill version is unavailable")
        try:
            body = await service.verify_package_record(
                record, workspace_id=workspace_id, expected_digest=package_sha256
            )
            if body is not None and "package_members" in record.config_snapshot:
                from hecate.tools.skill.package import parse_skill_package

                package = parse_skill_package(body)
                dependencies = tuple(package.metadata["environment_dependencies"])
        except PACKAGE_ERRORS + (ValueError,) as exc:
            raise SkillGovernanceError("Frozen Skill package could not be verified") from exc
        if enforce_executable_limits and body is not None and "package_members" in record.config_snapshot:
            from hecate.tools.skill.package import SkillExecutableLimitsError

            try:
                package.validate_executable_limits()
            except SkillExecutableLimitsError as exc:
                raise SkillGovernanceError(str(exc)) from exc
        package_sha256 = record.package_sha256
        declarations = record.config_snapshot.get("allowed_tools")
        scripts = bool(record.config_snapshot.get("scripts"))
    if scripts and package_sha256 is None:
        raise SkillGovernanceError("Executable Skill requires a frozen package")
    permitted = tool_names(declarations) & allowed_tools
    capabilities = UNTRUSTED | await tool_capabilities(
        db, workspace_id, permitted, controlled_rest_tool=controlled_rest_tool
    )
    risk = SkillRisk.SCRIPT if scripts else SkillRisk.WRITE if capabilities & EGRESS else SkillRisk.GUIDANCE
    return SkillCapabilities(
        skill.workspace_id,
        skill.id,
        version,
        package_sha256,
        risk,
        capabilities,
        tuple(sorted(permitted)),
        dependencies,
        scripts,
    )


async def check_agent_surface(
    db: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    config: dict[str, Any],
    manifest: list[dict[str, Any]],
    extra: Capability = Capability.NONE,
    controlled_rest_tool: str | None = None,
    enforce_executable_limits: bool = False,
) -> Capability:
    """Verify frozen Skill dependencies and evaluate the reachable Agent surface."""
    names = tool_names(config.get("tools"))
    capabilities = extra | await tool_capabilities(db, workspace_id, names, controlled_rest_tool=controlled_rest_tool)
    if config.get("knowledge_base_ids"):
        capabilities |= CONFIDENTIAL
    for entry in manifest:
        if entry.get("resource_type") != "skill" or entry.get("skill_id") is None:
            continue
        skill = await db.get(SkillModel, uuid.UUID(entry["skill_id"]))
        if skill is None or skill.deleted:
            raise SkillGovernanceError("Frozen Skill resource is unavailable")
        descriptor = await describe_skill(
            db,
            workspace_id=workspace_id,
            skill=skill,
            version=entry.get("version"),
            allowed_tools=names,
            package_sha256=entry.get("package_sha256"),
            controlled_rest_tool=controlled_rest_tool,
            enforce_executable_limits=enforce_executable_limits,
        )
        if "package_sha256" in entry and descriptor.package_sha256 != entry["package_sha256"]:
            raise SkillGovernanceError("Skill package binding changed after the Agent version was frozen")
        capabilities |= descriptor.capabilities
    check_rule_of_two(capabilities)
    return capabilities
