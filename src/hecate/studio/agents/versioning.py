"""Agent versioning service (1.3.20).

Implements the agent-version lifecycle on top of immutable
``agent_versions`` snapshots:

- **commit** — freeze the live agent row into a new version, pinning the
  referenced workflow to a specific workflow version and recording a
  reference manifest (content hashes) for not-yet-versioned resources.
- **publish** — move the ``agents.published_version`` pointer, optionally
  gated by the same evaluation-gate machinery workflows use (7.3a).
- **rollback** — restore a target version's content as a *new* version;
  going live still requires an explicit publish.
- **diff / list / rename / delete** — version management with deletion
  constraints (published versions are undeletable).
- **resolve** — the single seam every invocation path goes through:
  ``version=None`` yields the live draft, a version number yields the
  frozen snapshot with its pinned workflow version.
- **drift** — compare a snapshot's reference manifest against live
  content so "resolved live" resources stay visible when they change.

The immutability promise is deliberately *configuration-level*: unpinned
resources resolve to their current content at execution time, and model
weights may change behind a model id. The manifest makes that drift
visible instead of pretending it cannot happen.
"""

from __future__ import annotations

import copy
import json
import logging
import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.core.auth_context import AuthContext
from hecate.core.canonical_hash import canonical_hash
from hecate.core.composition.principal_identity import require_following_channel_authority
from hecate.core.deps_workspace import WorkspaceRole, ensure_workspace_role
from hecate.models.agent import AgentModel
from hecate.models.agent_version import AgentPublicationModel, AgentPublicationReadSchema, AgentVersionModel
from hecate.models.evaluation import EvaluationRunModel

logger = logging.getLogger(__name__)

#: Bump when the snapshot shape changes; resolvers ignore unknown fields.
SNAPSHOT_SCHEMA_VERSION = 1

#: Bump when the per-tool contract snapshot shape changes; readers ignore
#: unknown fields and treat missing snapshots as unverified, never as
#: consistent.
TOOL_CONTRACT_SNAPSHOT_VERSION = 1

#: The model-visible surface a tool-contract snapshot digests. The legacy
#: manifest ``content_hash`` on tool entries keeps its name-identity meaning;
#: it is NOT a tool-content digest and the diagnostics never present it as one.
TOOL_CONTRACT_DIGEST_SCOPE: tuple[str, ...] = ("name", "description", "parameters")

#: Own-config fields captured in every snapshot (alias keys, matching the
#: API's ``model_config`` spelling for the LLM config dict).
OWN_CONFIG_FIELDS: tuple[str, ...] = (
    "name",
    "persona",
    "model_config",
    "mode",
    "workflow_id",
    "tools",
    "skills",
    "skill_ids",
    "knowledge_base_ids",
    "risk_level",
    "opening_remarks",
    "enable_suggestions",
    "guardrail_config",
)


def _tool_contract_snapshot_error(name: str, snapshot: Any) -> str | None:
    if snapshot is None:
        return "snapshot predates tool contract capture or its entry is missing; no contract baseline"
    if not isinstance(snapshot, dict):
        return "stored tool contract snapshot is malformed"
    version = snapshot.get("snapshot_version")
    if type(version) is not int or version != TOOL_CONTRACT_SNAPSHOT_VERSION:
        return "stored tool contract snapshot version is unsupported"
    if snapshot.get("digest_scope") != list(TOOL_CONTRACT_DIGEST_SCOPE):
        return "stored tool contract digest scope is unsupported"
    contract = snapshot.get("contract")
    if contract is None and snapshot.get("contract_hash") is None:
        return "tool contract was not resolvable at commit; no baseline to verify against"
    if (
        not isinstance(contract, dict)
        or set(contract) != set(TOOL_CONTRACT_DIGEST_SCOPE)
        or contract.get("name") != name
    ):
        return "stored tool contract content is malformed"
    try:
        if canonical_hash(contract) != snapshot.get("contract_hash"):
            return "stored tool contract digest does not match its content"
    except (TypeError, ValueError):
        return "stored tool contract content cannot be hashed"
    source = snapshot.get("resolution")
    if (
        not isinstance(source, dict)
        or source.get("source") not in ("builtin", "workspace_tool")
        or not isinstance(source.get("resource_id"), str)
        or not source["resource_id"]
        or not isinstance(source.get("tool_source"), str)
    ):
        return "stored tool contract resolution identity is incomplete"
    return None


class AgentSkillGovernanceError(ValueError):
    """A frozen Agent definition violates Skill capability governance."""


class AgentPublishEvaluationGateBlockedError(Exception):
    """Raised when a require-mode gate rejects an agent publish (1.3.20).

    Carries the gate verdict and evaluation report so the API layer can
    return them in the 409 body without re-querying.
    """

    def __init__(self, message: str, report: dict, gate_result) -> None:
        super().__init__(message)
        self.report = report
        self.gate_result = gate_result


@dataclass
class ResolvedAgentConfig:
    """Effective agent configuration produced by :meth:`resolve`.

    ``source="live"`` means the editable draft row; ``source="version"``
    means a frozen snapshot. ``workflow_version`` is the pinned workflow
    version for snapshot resolution (``None`` for live — callers load the
    workflow's current behavior, same as pre-versioning).
    """

    agent_id: uuid.UUID
    workspace_id: uuid.UUID
    source: str
    version: int | None
    config: dict[str, Any]
    workflow_version: int | None = None
    pinned_refs: list[dict[str, Any]] = field(default_factory=list)
    ref_manifest: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class AgentVersionExecutionDefinition:
    """Version-faithful execution definition for one agent invocation.

    Built from a version-resolved :class:`ResolvedAgentConfig` and consumed
    by the agent execution adapter through the ``agent_definition`` injection
    path (same duck-typed attribute pattern as ``prompt_override``): every
    field the direct agent loop consumes is taken from the frozen snapshot
    instead of the live row. ``workflow_version`` is the snapshot's pinned
    workflow version for callers that execute the referenced workflow.
    """

    version: int
    prompt_override: str | None
    model_config: dict[str, Any]
    tools: list[str]
    knowledge_base_ids: list[str]
    skills: list[str]
    workflow_version: int | None
    ref_manifest: list[dict[str, Any]] = field(default_factory=list)
    mode: str = "chat"
    workflow_id: uuid.UUID | None = None
    agent_id: uuid.UUID | None = None
    workspace_id: uuid.UUID | None = None
    guardrail_config: dict[str, Any] | None = None


def build_execution_definition(resolved: ResolvedAgentConfig) -> AgentVersionExecutionDefinition:
    """Build the execution definition from a version-resolved config.

    Live resolutions have no frozen identity to execute against — callers
    evaluating the draft simply pass ``agent_definition=None``.
    """
    if resolved.source != "version" or resolved.version is None:
        raise ValueError("execution definition requires a version-resolved config")
    config = copy.deepcopy(resolved.config)
    return AgentVersionExecutionDefinition(
        version=resolved.version,
        prompt_override=config.get("persona"),
        model_config=config.get("model_config") or {},
        tools=list(config.get("tools") or []),
        knowledge_base_ids=list(config.get("knowledge_base_ids") or []),
        skills=list(config.get("skills") or []),
        workflow_version=resolved.workflow_version,
        ref_manifest=copy.deepcopy(resolved.ref_manifest),
        mode=config.get("mode", "chat"),
        workflow_id=uuid.UUID(str(config["workflow_id"])) if config.get("workflow_id") else None,
        agent_id=resolved.agent_id,
        workspace_id=resolved.workspace_id,
        guardrail_config=copy.deepcopy(config.get("guardrail_config")),
    )


# `canonical_hash` lives in `hecate.core.canonical_hash` and is re-exported
# here: stored `AgentVersionModel.content_hash` values were produced by this
# name, and the skill registry hashes the same content-field sets for
# drift/pin comparability (5.9-enh).
__all__ = [
    "AgentVersionExecutionDefinition",
    "AgentVersionService",
    "build_execution_definition",
    "canonical_hash",
    "snapshot_own_config",
]


def snapshot_own_config(agent: AgentModel) -> dict[str, Any]:
    """Extract the agent's own config fields as a snapshot dict."""
    return {
        "name": agent.name,
        "persona": agent.persona,
        "model_config": agent.model_config_db,
        "mode": agent.mode,
        "workflow_id": str(agent.workflow_id) if agent.workflow_id else None,
        "tools": agent.tools or [],
        "skills": agent.skills or [],
        "skill_ids": agent.skill_ids or [],
        "knowledge_base_ids": agent.knowledge_base_ids or [],
        "risk_level": agent.risk_level,
        "opening_remarks": agent.opening_remarks,
        "enable_suggestions": agent.enable_suggestions,
        "guardrail_config": agent.guardrail_config,
    }


class AgentVersionService:
    """Version lifecycle + resolution seam for agents (1.3.20)."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    # --- snapshot construction -------------------------------------------

    async def _build_pinned_refs(self, agent: AgentModel) -> list[dict[str, Any]]:
        """Record the agent's workflow binding for audit at commit time.

        The graph tables are retired (M1-T3 / B) and no longer resolve a
        version to pin: the binding is recorded without one, the frozen
        definition stays readable, and workflow-mode definitions refuse
        at execution with the stable ``graph_workflow_retired`` reason.
        Versions committed before the retirement keep their recorded
        pin; resolution reads only this stored manifest.
        """
        if agent.mode != "workflow" or not agent.workflow_id:
            return []
        return [
            {
                "resource_type": "workflow",
                "resource_id": str(agent.workflow_id),
                "version": None,
            }
        ]

    async def _build_ref_manifest(self, agent: AgentModel) -> list[dict[str, Any]]:
        """Record references at commit time.

        Skills are versioned resources (5.9d): same-name candidates resolve
        through the provider registry (the winner must match what the
        loader serves — storage order decides nothing), and a skill with
        committed versions pins to its latest version
        ``(name, skill_id, provider, version, content_hash)``. Skills
        never committed (and plugin-sourced rows) stay unpinned with a
        live content hash so drift stays detectable. Tool entries are
        hashed as they appear on the agent row. Knowledge bases
        deliberately get no hash — their corpus is mutable data (the
        snapshot references the KB, it does not freeze its documents).

        Skill dependencies (5.9e): after the direct-skill entries are
        recorded, the closure walk resolves transitive ``requires`` and
        adds an entry per implicit node. A failure in the closure walk
        (missing transitive dep, soft-deleted upstream) aborts the
        commit so the whole transaction rolls back.
        """
        manifest: list[dict[str, Any]] = []

        skill_names = [s for s in (agent.skills or []) if isinstance(s, str)]
        if skill_names:
            manifest.extend(await self._skill_manifest_entries(agent, skill_names))

        # 5.9e: transitive closure of `requires` becomes manifest entries.
        # Direct skills are already in the manifest above; we add only the
        # implicit ones (closure minus direct) so the same name does not
        # appear twice.
        if skill_names:
            try:
                implicit_entries = await self._skill_closure_entries(agent, skill_names, manifest)
                manifest.extend(implicit_entries)
            except Exception:
                # Re-raise so the outer commit transaction rolls back.
                # Surfaced to the caller as the standard 422 / 500 mapping
                # in the API layer.
                raise

        tool_names = [tool for tool in agent.tools or [] if isinstance(tool, str)]
        tool_contracts = await self._resolve_tool_contracts(agent, tool_names)
        for tool in agent.tools or []:
            entry: dict[str, Any] = {
                "resource_type": "tool",
                "resource_id": tool if isinstance(tool, str) else canonical_hash(tool)[:16],
                "version": None,
                "content_hash": canonical_hash(tool),
            }
            if isinstance(tool, str):
                # Versioned tool-contract evidence: what the model actually
                # sees for this name at commit time. The legacy content_hash
                # above keeps its name-identity meaning and is never presented
                # as a tool-content digest. An unresolvable name commits with
                # an explicit unresolved snapshot — this diagnostic introduces
                # no new commit or publish blocking.
                entry["tool_contract"] = tool_contracts.get(tool)
            manifest.append(entry)

        for kb_id in agent.knowledge_base_ids or []:
            manifest.append(
                {
                    "resource_type": "knowledge_base",
                    "resource_id": str(kb_id),
                    "version": None,
                    "content_hash": None,
                }
            )

        return manifest

    async def _resolve_tool_contracts(self, agent: AgentModel, tool_names: list[str]) -> dict[str, dict[str, Any]]:
        """Resolve tool names exactly the way execution assembly resolves them.

        ``load_agent_tools`` stays the single precedence rule (builtin wins,
        then the workspace's non-deleted ``ToolModel`` rows) and the single
        formatting pipeline, so the snapshot records the definition the model
        actually sees. Database rows are annotated with their verifiable
        identity (row id, ``updated_at``, declared source) so a same-name
        rebuild is never mistaken for the original binding. Nothing here
        calls an external MCP/REST service: the recorded contract is the
        registered definition, never a live fetch, and no credential,
        implementation code or connector configuration is copied.
        """
        names = [name for name in tool_names if isinstance(name, str)]
        resolved: dict[str, dict[str, Any]] = {}
        if not names:
            return resolved
        from hecate.core.composition.entry_assembly import load_agent_tools_with_sources

        definitions, sources = await load_agent_tools_with_sources(self.db, names, workspace_id=agent.workspace_id)
        formatted = {definition["function"]["name"]: definition["function"] for definition in definitions}
        for name in names:
            fn = formatted.get(name)
            source = sources.get(name)
            contract = copy.deepcopy(fn) if fn is not None else None
            resolved[name] = {
                "snapshot_version": TOOL_CONTRACT_SNAPSHOT_VERSION,
                "digest_scope": list(TOOL_CONTRACT_DIGEST_SCOPE),
                "resolution": copy.deepcopy(source),
                "contract": contract,
                "contract_hash": canonical_hash(contract) if contract is not None else None,
            }
            if contract is None:
                resolved[name]["resolution_note"] = (
                    "unresolved at commit: no builtin definition and no live workspace row"
                )
        return resolved

    async def _tool_contract_diagnostics(self, record: dict[str, Any], agent: AgentModel) -> dict[str, Any]:
        """Per-tool contract drift against the version's frozen tool list.

        The frozen names are the baseline: each is resolved against the
        CURRENT registry exactly the way the commit resolved it, so renaming
        or removing tools on the live draft cannot swap the comparison
        object. Four statuses stay distinct — consistent, changed, missing
        (the frozen name no longer resolves), unverified (no usable snapshot
        or nothing was resolvable at commit) — and an empty changed set
        never claims the unverified ones are consistent. A same-name
        database rebuild surfaces as a binding change even when the
        recorded contract hashes are equal. Historical snapshots without
        contract evidence keep their recorded data untouched and report
        unverified instead of a fabricated baseline.
        """
        manifest = [entry for entry in record.get("ref_manifest") or [] if isinstance(entry, dict)]
        names = (record.get("config_snapshot") or {}).get("tools")
        if not isinstance(names, list):
            names = [entry.get("resource_id") for entry in manifest if entry.get("resource_type") == "tool"]
        frozen = []
        for name in dict.fromkeys(name for name in names if isinstance(name, str)):
            entries = [
                entry for entry in manifest if entry.get("resource_type") == "tool" and entry.get("resource_id") == name
            ]
            # Missing/ambiguous evidence must not erase a declared tool from
            # the report and let the remaining tools imply complete coverage.
            snapshot = entries[0].get("tool_contract") if len(entries) == 1 else None
            frozen.append((name, snapshot))
        resolutions = await self._resolve_tool_contracts(agent, [name for name, _ in frozen])

        tools: list[dict[str, Any]] = []
        for name, snapshot in frozen:
            live = resolutions.get(name)
            item: dict[str, Any] = {
                "name": name,
                "committed_contract_hash": None,
                "live_contract_hash": None,
                "live_resolution": None,
                "binding_changed": None,
                "detail": None,
            }
            reason = _tool_contract_snapshot_error(name, snapshot)
            if reason is not None or not isinstance(snapshot, dict):
                item.update(
                    {
                        "status": "unverified",
                        "detail": reason or "stored tool contract snapshot is malformed",
                        "live_contract_hash": (live or {}).get("contract_hash"),
                        "live_resolution": (live or {}).get("resolution"),
                    }
                )
            elif live is None or not live.get("contract_hash"):
                item.update(
                    {
                        "status": "missing",
                        "detail": "the frozen tool name no longer resolves (removed or soft-deleted)",
                        "committed_contract_hash": snapshot.get("contract_hash"),
                    }
                )
            else:
                committed = snapshot.get("contract_hash")
                live_hash = live["contract_hash"]
                item.update(
                    {
                        "status": "consistent" if live_hash == committed else "changed",
                        "committed_contract_hash": committed,
                        "live_contract_hash": live_hash,
                        "live_resolution": live.get("resolution"),
                    }
                )
                frozen_source = snapshot["resolution"]
                live_source = live.get("resolution") or {}
                if any(
                    frozen_source.get(key) != live_source.get(key) for key in ("source", "resource_id", "tool_source")
                ):
                    item["binding_changed"] = True
                    item["detail"] = "resolved to a different database row or source than the committed binding; " + (
                        "the recorded contract hashes are equal"
                        if committed == live_hash
                        else "the recorded contract hashes differ"
                    )
            tools.append(item)

        return {
            "format_version": TOOL_CONTRACT_SNAPSHOT_VERSION,
            "digest_scope": list(TOOL_CONTRACT_DIGEST_SCOPE),
            "tools": tools,
            "summary": {
                "total": len(tools),
                "consistent": sum(1 for tool in tools if tool["status"] == "consistent"),
                "changed": sum(1 for tool in tools if tool["status"] == "changed"),
                "missing": sum(1 for tool in tools if tool["status"] == "missing"),
                "unverified": sum(1 for tool in tools if tool["status"] == "unverified"),
            },
        }

    async def _skill_manifest_entries(self, agent: AgentModel, skill_names: list[str]) -> list[dict[str, Any]]:
        """Build the skill entries of the reference manifest (5.9d).

        A pinned entry carries ``(resource_type, resource_id=name,
        skill_id, provider, version, content_hash)`` where content_hash
        is the pinned version's own hash; an unpinned entry (version
        ``None``) hashes the live row so post-commit changes stay
        drift-detectable. Missing skills keep the legacy hash-less entry
        shape (drift reports them through the live-manifest comparison).
        """
        from hecate.models.skill import SkillModel
        from hecate.models.skill_version import SkillVersionModel

        zero_uuid = uuid.UUID(int=0)
        result = await self.db.execute(
            select(SkillModel).where(
                SkillModel.name.in_(skill_names),
                SkillModel.workspace_id.in_([agent.workspace_id, zero_uuid]),
                ~SkillModel.deleted,
            )
        )
        # Lazy: cross-domain function-level import (see gate glue below).
        from hecate.tools.skill.provider_registry import resolve_precedence_map

        winners = resolve_precedence_map(list(result.scalars().all()))

        latest_by_skill: dict[uuid.UUID, SkillVersionModel] = {}
        winner_ids = [s.id for s in winners.values()]
        if winner_ids:
            rows = await self.db.execute(
                select(SkillVersionModel)
                .where(
                    SkillVersionModel.skill_id.in_(winner_ids),
                    ~SkillVersionModel.deleted,
                )
                .order_by(SkillVersionModel.version.desc())
            )
            for row in rows.scalars().all():
                latest_by_skill.setdefault(row.skill_id, row)

        entries: list[dict[str, Any]] = []
        for name in skill_names:
            skill = winners.get(name)
            if skill is None:
                entries.append(
                    {
                        "resource_type": "skill",
                        "resource_id": name,
                        "version": None,
                        "content_hash": None,
                    }
                )
                continue
            latest = latest_by_skill.get(skill.id)
            if latest is not None:
                entries.append(
                    {
                        "resource_type": "skill",
                        "resource_id": name,
                        "skill_id": str(skill.id),
                        "provider": skill.provider,
                        "version": latest.version,
                        "content_hash": latest.content_hash,
                        "package_sha256": latest.package_sha256,
                    }
                )
            else:
                entries.append(
                    {
                        "resource_type": "skill",
                        "resource_id": name,
                        "skill_id": str(skill.id),
                        "provider": skill.provider,
                        "version": None,
                        "content_hash": canonical_hash(
                            {
                                "name": skill.name,
                                "instructions": skill.instructions,
                                "allowed_tools": skill.allowed_tools,
                                "scripts": skill.scripts,
                                "references": skill.references,
                            }
                        ),
                    }
                )
        return entries

    async def _skill_closure_entries(
        self,
        agent: AgentModel,
        direct_skill_names: list[str],
        existing_manifest: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Add implicit-skill entries from the transitive ``requires`` closure.

        Skips any node that is already a direct skill (the caller has
        already produced its entry). On closure failure (missing
        transitive dep, soft-deleted upstream) re-raises so the commit
        transaction rolls back.

        The dedupe key is ``(name, provider)`` rather than ``skill_id``
        because the legacy direct-skill entry shape (no committed
        version, no ``skill_id`` field) does not carry one — comparing
        on ``(name, provider)`` matches both the legacy and the
        closure-built entries.
        """
        from hecate.tools.skill.dependency_resolver import (
            ClosureError,
            resolve_closure,
        )

        try:
            closure = await resolve_closure(
                direct_skill_names=direct_skill_names,
                workspace_id=agent.workspace_id,
                db=self.db,
            )
        except ClosureError as exc:
            # Wrap in a ValueError so the API layer's existing handler
            # converts to a 422. The closure error message already lists
            # the missing nodes.
            raise ValueError(str(exc)) from exc

        direct_keys: set[tuple[str, str | None]] = {
            (entry.get("resource_id"), entry.get("provider"))
            for entry in existing_manifest
            if entry.get("resource_type") == "skill"
        }

        implicit_entries: list[dict[str, Any]] = []
        for resolved in closure:
            if (resolved.name, resolved.provider) in direct_keys:
                continue
            implicit_entries.append(
                {
                    "resource_type": "skill",
                    "resource_id": resolved.name,
                    "skill_id": str(resolved.skill_id),
                    "provider": resolved.provider,
                    "version": resolved.version,
                    "content_hash": resolved.content_hash,
                    "package_sha256": resolved.package_sha256,
                    "implicit": True,  # 5.9e: marks closure-only deps
                }
            )
        return implicit_entries

    async def _check_skill_governance(
        self, agent: AgentModel, config: dict[str, Any], manifest: list[dict[str, Any]]
    ) -> None:
        from hecate.tools.skill.governance import SkillGovernanceError, check_agent_surface
        from hecate.tools.skill.versioning import SkillVersionService

        service = SkillVersionService(self.db)
        try:
            for entry in manifest:
                if entry.get("resource_type") != "skill" or entry.get("version") is None:
                    continue
                if "package_sha256" not in entry:
                    record = await service.get_version_content(uuid.UUID(entry["skill_id"]), entry["version"])
                    if record is not None:
                        entry["package_sha256"] = record.package_sha256
            await check_agent_surface(
                self.db,
                workspace_id=agent.workspace_id,
                config=config,
                manifest=manifest,
                enforce_executable_limits=True,
            )
        except SkillGovernanceError as exc:
            raise AgentSkillGovernanceError(str(exc)) from exc

    # --- lifecycle ---------------------------------------------------------

    async def commit_version(
        self,
        agent_id: uuid.UUID,
        *,
        name: str = "",
        change_summary: str = "",
        actor_user_id: uuid.UUID | None = None,
        auth_context: AuthContext | None = None,
    ) -> dict[str, Any]:
        """Freeze the live agent row into a new immutable version.

        Raises:
            ValueError: If the agent does not exist (or is outside the
                caller's workspace).
            WorkspaceRoleRequiredError: If the caller's role is below editor.
        """
        agent = await self._get_agent(agent_id)
        self._ensure_access(agent, auth_context, minimum_role=WorkspaceRole.EDITOR)

        config = snapshot_own_config(agent)
        pinned_refs = await self._build_pinned_refs(agent)
        ref_manifest = await self._build_ref_manifest(agent)
        await self._check_skill_governance(agent, config, ref_manifest)
        publish_warnings = await self._model_publish_warnings(agent)

        latest = await self.db.execute(
            select(func.max(AgentVersionModel.version)).where(
                AgentVersionModel.agent_id == agent.id,
                ~AgentVersionModel.deleted,
            )
        )
        next_version = (latest.scalar_one() or 0) + 1

        version = AgentVersionModel(
            agent_id=agent.id,
            version=next_version,
            name=name,
            change_summary=change_summary,
            config_snapshot=config,
            pinned_refs=pinned_refs,
            ref_manifest=ref_manifest,
            schema_version=SNAPSHOT_SCHEMA_VERSION,
            content_hash=canonical_hash(config),
            created_by=actor_user_id,
            workspace_id=agent.workspace_id,
        )
        self.db.add(version)
        await self.db.flush()
        await self.refresh_version(version)
        logger.info("Committed version %s for agent %s", next_version, agent_id)
        detail = self._version_detail(version, agent.published_version)
        if publish_warnings:
            # Warn, never block (6.47): reference gating hides unpublished
            # models from pickers but does not police existing bindings.
            detail["warnings"] = publish_warnings
        return detail

    async def list_versions(self, agent_id: uuid.UUID, auth_context: AuthContext | None = None) -> list[dict[str, Any]]:
        """List an agent's versions, newest first, with publish flags."""
        agent = await self._get_agent(agent_id)
        self._ensure_access(agent, auth_context, minimum_role=WorkspaceRole.VIEWER)
        result = await self.db.execute(
            select(AgentVersionModel)
            .where(
                AgentVersionModel.agent_id == agent.id,
                ~AgentVersionModel.deleted,
            )
            .order_by(AgentVersionModel.version.desc())
        )
        return [self._version_read(v, agent.published_version) for v in result.scalars().all()]

    async def get_version(
        self,
        agent_id: uuid.UUID,
        version: int,
        *,
        include_snapshot: bool = False,
        auth_context: AuthContext | None = None,
    ) -> dict[str, Any]:
        """Fetch one version; optionally include the full snapshot."""
        agent = await self._get_agent(agent_id)
        self._ensure_access(agent, auth_context, minimum_role=WorkspaceRole.VIEWER)
        record = await self._get_version(agent.id, version)
        if record is None:
            raise ValueError(f"Version {version} not found for agent {agent_id}")
        if include_snapshot:
            return self._version_detail(record, agent.published_version)
        return self._version_read(record, agent.published_version)

    async def update_version(
        self,
        agent_id: uuid.UUID,
        version: int,
        *,
        name: str | None = None,
        change_summary: str | None = None,
        auth_context: AuthContext | None = None,
    ) -> dict[str, Any]:
        """Rename a version / edit its release notes (metadata only).

        The snapshot content columns are never touched.
        """
        agent = await self._get_agent(agent_id)
        self._ensure_access(agent, auth_context, minimum_role=WorkspaceRole.EDITOR)
        record = await self._get_version(agent.id, version)
        if record is None:
            raise ValueError(f"Version {version} not found for agent {agent_id}")
        if name is not None:
            record.name = name
        if change_summary is not None:
            record.change_summary = change_summary
        await self.db.flush()
        await self.refresh_version(record)
        return self._version_detail(record, agent.published_version)

    async def publish_version(
        self,
        agent_id: uuid.UUID,
        version: int,
        *,
        force: bool = False,
        actor_user_id: uuid.UUID | None = None,
        auth_context: AuthContext | None = None,
    ) -> dict[str, Any]:
        """Publish a committed version: move the ``published_version`` pointer.

        With ``evaluation_gate`` in ``mode=require``, a failing enabled
        signal raises :class:`AgentPublishEvaluationGateBlockedError`
        unless ``force`` bypasses it (bypass recorded in the audit log).
        Publish never mutates the snapshot. API callers must supply their
        auth context; omitted contexts are reserved for trusted internal calls.

        Raises:
            ValueError: If agent or version not found (including an agent
                outside the caller's workspace).
            WorkspaceRoleRequiredError: If the caller's role is below editor.
            AgentPublishEvaluationGateBlockedError: On a require-gate
                rejection.
        """
        agent = await self._get_agent(agent_id)
        self._ensure_access(agent, auth_context, minimum_role=WorkspaceRole.EDITOR)
        record = await self._get_version(agent.id, version)
        if record is None:
            raise ValueError(f"Version {version} not found for agent {agent_id}")

        await self._check_skill_governance(agent, record.config_snapshot, copy.deepcopy(record.ref_manifest))

        gate_result = None
        gate_blocking = False
        candidate_id = None
        candidate_hash = None
        baseline_id = None
        baseline_hash = None
        # Freeze the input before evaluation awaits can observe later edits.
        gate_config_snapshot = copy.deepcopy(agent.evaluation_gate)
        gate_config = self._resolve_gate_config(gate_config_snapshot)
        if gate_config.mode != "off":
            # step11: the gate consumes only runs bound to the version being
            # published; unbound or other-version runs never qualify, and a
            # missing match blocks require-mode instead of borrowing evidence.
            candidate_run = await self._latest_completed_run(agent.id, version)
            baseline_run = (
                await self._latest_completed_run(agent.id, agent.published_version)
                if gate_config.block_on_regression and agent.published_version is not None
                else None
            )
            candidate_id = candidate_run.id if candidate_run else None
            candidate_hash = candidate_run.agent_config_hash if candidate_run else None
            baseline_id = baseline_run.id if baseline_run else None
            baseline_hash = baseline_run.agent_config_hash if baseline_run else None
            gate_result = await self._evaluate_gate(gate_config, candidate_run, baseline_run)
            gate_blocking = gate_result.blocking
            if gate_blocking and not force:
                report = self._gate_report(gate_result, bypassed=False)
                if candidate_run is None:
                    # Make the missing-match cause explicit instead of only
                    # the gate's generic no-candidate signal detail.
                    report["missing_matching_evaluation"] = {"version": version}
                raise AgentPublishEvaluationGateBlockedError(
                    "publish rejected by evaluation_gate",
                    report,
                    gate_result,
                )

        await require_following_channel_authority(
            self.db, workspace_id=agent.workspace_id, agent_id=agent.id, actor_id=actor_user_id
        )

        bypassed = gate_blocking and force
        if bypassed:
            if actor_user_id is None:
                raise ValueError("force publish requires an actor for the bypass audit")
            await self._record_gate_bypass(agent, version, actor_user_id, gate_result)

        # step11: write the publication receipt in the same transaction as
        # successful publish, including publishing the current version again.
        # Identities and gate configuration were frozen from the decision inputs
        # before evaluation; later edits must not reinterpret a past publish.
        if gate_config.mode == "off":
            outcome = "gate_off"
        elif bypassed:
            outcome = "force_bypassed"
        elif gate_config.mode == "warn":
            outcome = "warn_passed"
        else:
            outcome = "passed"
        report_snapshot = (
            self._gate_report(gate_result, bypassed=bypassed) if gate_result is not None else {"mode": "off"}
        )
        self.db.add(
            AgentPublicationModel(
                agent_id=agent.id,
                version=version,
                agent_config_hash=record.content_hash,
                candidate_run_id=candidate_id,
                candidate_run_hash=candidate_hash,
                baseline_run_id=baseline_id,
                baseline_run_hash=baseline_hash,
                gate_config=gate_config_snapshot,
                gate_report=copy.deepcopy(report_snapshot),
                outcome=outcome,
                operator_user_id=actor_user_id,
                workspace_id=agent.workspace_id,
            )
        )

        agent.published_version = version
        await self.db.flush()

        logger.info("Published version %s for agent %s", version, agent_id)
        detail = self._version_detail(record, agent.published_version)
        if gate_result is not None:
            detail["evaluation_report"] = self._gate_report(gate_result, bypassed=bypassed)
        return detail

    async def list_publications(
        self,
        agent_id: uuid.UUID,
        *,
        auth_context: AuthContext | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> dict[str, Any]:
        """List append-only publication receipts for an agent, newest first.

        Pure snapshot reads — the gate is never recomputed. The shared
        access boundary applies: cross-workspace agents surface as not
        found, and the caller needs at least viewer role in the agent's
        workspace (only explicit system scope crosses workspaces). Unlike
        legacy lifecycle calls, this query has always required an explicit
        workspace identity; omitted context must keep failing closed.
        """
        if auth_context is None:
            raise ValueError(f"Agent {agent_id} not found")
        agent = await self._get_agent(agent_id)
        self._ensure_access(agent, auth_context, minimum_role=WorkspaceRole.VIEWER)
        if not 1 <= limit <= 100 or offset < 0:
            raise ValueError("Invalid publication pagination")
        base = (
            select(AgentPublicationModel)
            .where(
                AgentPublicationModel.agent_id == agent.id,
                AgentPublicationModel.workspace_id == agent.workspace_id,
                ~AgentPublicationModel.deleted,
            )
            .order_by(AgentPublicationModel.created_at.desc(), AgentPublicationModel.id.desc())
        )
        total_result = await self.db.execute(select(func.count()).select_from(base.subquery()))
        total = int(total_result.scalar_one())
        result = await self.db.execute(base.limit(limit).offset(offset))
        rows = result.scalars().all()
        items = [AgentPublicationReadSchema.model_validate(row) for row in rows]
        return {"items": items, "total": total}

    async def rollback_to_version(
        self,
        agent_id: uuid.UUID,
        target_version: int,
        *,
        actor_user_id: uuid.UUID | None = None,
        auth_context: AuthContext | None = None,
    ) -> dict[str, Any]:
        """Create a new version carrying a target version's frozen content.

        Mirrors workflow rollback: the pointer is untouched — the new
        version must be published to go live.
        """
        agent = await self._get_agent(agent_id)
        self._ensure_access(agent, auth_context, minimum_role=WorkspaceRole.EDITOR)
        target = await self._get_version(agent.id, target_version)
        if target is None:
            raise ValueError(f"Version {target_version} not found for agent {agent_id}")

        manifest = copy.deepcopy(target.ref_manifest)
        await self._check_skill_governance(agent, target.config_snapshot, manifest)

        latest = await self.db.execute(
            select(func.max(AgentVersionModel.version)).where(
                AgentVersionModel.agent_id == agent.id,
                ~AgentVersionModel.deleted,
            )
        )
        new_version_num = (latest.scalar_one() or 0) + 1

        version = AgentVersionModel(
            agent_id=agent.id,
            version=new_version_num,
            name=target.name,
            change_summary=f"Rollback to version {target_version}",
            config_snapshot=target.config_snapshot,
            pinned_refs=target.pinned_refs,
            ref_manifest=manifest,
            schema_version=target.schema_version,
            content_hash=target.content_hash,
            created_by=actor_user_id,
            workspace_id=agent.workspace_id,
        )
        self.db.add(version)
        await self.db.flush()
        await self.refresh_version(version)
        logger.info(
            "Rolled back agent %s to version %s (new version %s)",
            agent_id,
            target_version,
            new_version_num,
        )
        return self._version_detail(version, agent.published_version)

    async def diff_versions(
        self, agent_id: uuid.UUID, v1: int, v2: int, auth_context: AuthContext | None = None
    ) -> dict[str, Any]:
        """Compare two versions' snapshots (own config + reference changes)."""
        agent = await self._get_agent(agent_id)
        self._ensure_access(agent, auth_context, minimum_role=WorkspaceRole.VIEWER)
        ver1 = await self._get_version(agent.id, v1)
        if ver1 is None:
            raise ValueError(f"Version {v1} not found for agent {agent_id}")
        ver2 = await self._get_version(agent.id, v2)
        if ver2 is None:
            raise ValueError(f"Version {v2} not found for agent {agent_id}")

        identical = ver1.content_hash == ver2.content_hash
        ref_changes = self._ref_manifest_diff(ver1, ver2)
        details: dict[str, Any] = {"reference_changes": ref_changes}
        summary: dict[str, Any]
        try:
            from deepdiff import DeepDiff

            diff = DeepDiff(ver1.config_snapshot, ver2.config_snapshot, ignore_order=True)
            identical = identical and not bool(diff)
            details["config_changes"] = json.loads(diff.to_json())
            summary = {
                "values_changed": len(diff.get("values_changed", {})),
                "dictionary_item_added": len(diff.get("dictionary_item_added", {})),
                "dictionary_item_removed": len(diff.get("dictionary_item_removed", {})),
                "type_changes": len(diff.get("type_changes", {})),
                "reference_changes": len(ref_changes),
            }
        except ImportError:
            identical = identical and ver1.config_snapshot == ver2.config_snapshot
            details["config_changes"] = {}
            summary = {"error": "deepdiff not installed", "reference_changes": len(ref_changes)}

        return {"v1": v1, "v2": v2, "identical": identical, "summary": summary, "details": details}

    async def delete_version(self, agent_id: uuid.UUID, version: int, auth_context: AuthContext | None = None) -> None:
        """Soft-delete a version, unless a constraint forbids it.

        Refused: the currently published version, and any version a
        channel pins in ``pinned`` bind mode.
        """
        agent = await self._get_agent(agent_id)
        self._ensure_access(agent, auth_context, minimum_role=WorkspaceRole.EDITOR)
        record = await self._get_version(agent.id, version)
        if record is None:
            raise ValueError(f"Version {version} not found for agent {agent_id}")
        if agent.published_version == version:
            raise ValueError(f"Version {version} is published and cannot be deleted")

        from hecate.models.channels import ChannelModel

        pinned = await self.db.execute(
            select(ChannelModel).where(
                ChannelModel.agent_id == agent.id,
                ChannelModel.bind_mode == "pinned",
                ChannelModel.pinned_version == version,
                ~ChannelModel.deleted,
            )
        )
        channel = pinned.scalar_one_or_none()
        if channel is not None:
            raise ValueError(f"Version {version} is pinned by channel '{channel.name}' and cannot be deleted")

        from datetime import UTC, datetime

        record.deleted = True
        record.deleted_at = datetime.now(UTC)
        await self.db.flush()

    # --- resolution seam ---------------------------------------------------

    async def resolve(self, agent_id: uuid.UUID, version: int | None = None) -> ResolvedAgentConfig:
        """Resolve the effective configuration for an invocation.

        ``version=None`` resolves the live draft (studio semantics —
        editors must be able to test unreleased work). A version number
        resolves the frozen snapshot: own config from the snapshot, the
        workflow at its pinned version, unpinned resources left for live
        resolution by the caller.
        """
        if version is None:
            agent = await self._get_agent(agent_id)
            return ResolvedAgentConfig(
                agent_id=agent.id,
                workspace_id=agent.workspace_id,
                source="live",
                version=None,
                config=snapshot_own_config(agent),
            )

        record = await self._get_version(agent_id, version)
        if record is None:
            raise ValueError(f"Version {version} not found for agent {agent_id}")
        pinned_workflow = next(
            (ref for ref in (record.pinned_refs or []) if ref.get("resource_type") == "workflow"),
            None,
        )
        workflow_version = pinned_workflow.get("version") if pinned_workflow else None
        config = dict(record.config_snapshot)
        if pinned_workflow:
            config["workflow_id"] = pinned_workflow.get("resource_id")
        return ResolvedAgentConfig(
            agent_id=record.agent_id,
            workspace_id=record.workspace_id,
            source="version",
            version=record.version,
            config=config,
            workflow_version=workflow_version,
            pinned_refs=list(record.pinned_refs or []),
            ref_manifest=list(record.ref_manifest or []),
        )

    # --- status / drift ------------------------------------------------------

    async def get_version_status(self, agent_id: uuid.UUID, auth_context: AuthContext | None = None) -> dict[str, Any]:
        """Badge state: latest version, published pointer, dirty flag.

        ``has_uncommitted_changes`` compares the live row's content hash
        against the latest snapshot's — no snapshot means "never
        committed", which counts as uncommitted whenever the agent
        exists.
        """
        agent = await self._get_agent(agent_id)
        self._ensure_access(agent, auth_context, minimum_role=WorkspaceRole.VIEWER)
        latest = await self.db.execute(
            select(func.max(AgentVersionModel.version)).where(
                AgentVersionModel.agent_id == agent.id,
                ~AgentVersionModel.deleted,
            )
        )
        latest_version = latest.scalar_one()
        has_changes = True
        if latest_version is not None:
            record = await self._get_version(agent.id, latest_version)
            has_changes = record is None or record.content_hash != canonical_hash(snapshot_own_config(agent))
        return {
            "agent_id": agent.id,
            "latest_version": latest_version,
            "published_version": agent.published_version,
            "has_uncommitted_changes": has_changes,
        }

    async def version_drift(
        self, agent_id: uuid.UUID, version: int, auth_context: AuthContext | None = None
    ) -> dict[str, Any]:
        """Report manifest entries whose live content differs from the snapshot.

        Knowledge-base entries (``content_hash=None``) are skipped —
        their corpus is mutable data by design. Pinned skill entries
        (``version`` set, 5.9d) are skipped too — a pin freezes its
        content, so there is nothing to drift. Entries without a
        ``version`` field (legacy snapshots) resolve as unpinned.
        """
        record = await self.get_version(agent_id, version, include_snapshot=True, auth_context=auth_context)
        drifted: list[dict[str, Any]] = []
        agent = await self._get_agent(agent_id)
        live_manifest = await self._build_ref_manifest(agent)
        live_by_key = {(entry["resource_type"], str(entry["resource_id"])): entry for entry in live_manifest}
        for entry in record["ref_manifest"]:
            if not isinstance(entry, dict):
                continue
            if entry.get("content_hash") is None:
                continue
            if entry.get("version") is not None:
                continue
            key = (entry["resource_type"], str(entry["resource_id"]))
            live = live_by_key.get(key)
            if (
                live is None
                or live.get("content_hash") != entry.get("content_hash")
                or ("package_sha256" in entry and live.get("package_sha256") != entry["package_sha256"])
            ):
                drifted.append(
                    {
                        "resource_type": entry["resource_type"],
                        "resource_id": entry["resource_id"],
                        "committed_hash": entry.get("content_hash"),
                        "live_hash": (live or {}).get("content_hash"),
                        "missing": live is None,
                    }
                )
        return {
            "agent_id": uuid.UUID(str(record["agent_id"])),
            "version": version,
            "drifted": drifted,
            # Tool-contract diagnostics compare each frozen tool name against
            # the CURRENT registry, not the live draft; see
            # `_tool_contract_diagnostics` for the four-status vocabulary.
            "tool_contracts": await self._tool_contract_diagnostics(record, agent),
        }

    # --- internals -----------------------------------------------------------

    async def _model_publish_warnings(self, agent: AgentModel) -> list[str]:
        """Warn when the committed model exists in the registry but is unpublished (6.47).

        Models absent from the registry (dynamic/gateway-discovered) carry no
        publish state, so they are silently accepted — the warning is only for
        rows the lifecycle explicitly gates.
        """
        model_name = (agent.model_config_db or {}).get("model")
        if not isinstance(model_name, str) or not model_name:
            return []
        from hecate.models.model_provider import ModelRegistryModel

        result = await self.db.execute(
            select(ModelRegistryModel.is_published).where(
                ModelRegistryModel.model_id == model_name,
                ~ModelRegistryModel.deleted,
            )
        )
        states = result.scalars().all()
        if states and not any(states):
            return [f"Model '{model_name}' is not published"]
        return []

    async def _get_agent(self, agent_id: uuid.UUID) -> AgentModel:
        result = await self.db.execute(select(AgentModel).where(AgentModel.id == agent_id, ~AgentModel.deleted))
        agent = result.scalar_one_or_none()
        if agent is None:
            raise ValueError(f"Agent {agent_id} not found")
        return agent

    def _ensure_access(
        self,
        agent: AgentModel,
        auth_context: AuthContext | None,
        *,
        minimum_role: WorkspaceRole,
    ) -> None:
        """Enforce the lifecycle access boundary: workspace ownership, then role.

        A ``None`` context is the trusted-internal path (runtime resolution,
        direct service calls from jobs) and skips both checks — REST callers
        never qualify because the API layer always passes the request's
        ``AuthContext``. Non-system identities outside the agent's workspace
        (or without one) raise the same not-found ``ValueError`` as a missing
        agent, so existence is never disclosed; same-workspace identities
        below ``minimum_role`` raise ``WorkspaceRoleRequiredError`` (the API
        layer maps it to 403). Ownership is checked first so a cross-workspace
        caller sees not-found, not a role denial that would reveal existence.
        """
        if auth_context is None:
            return
        if not auth_context.is_system_scope and (
            auth_context.workspace_id is None or agent.workspace_id != auth_context.workspace_id
        ):
            raise ValueError(f"Agent {agent.id} not found")
        ensure_workspace_role(auth_context, minimum_role)

    async def _get_version(self, agent_id: uuid.UUID, version: int) -> AgentVersionModel | None:
        result = await self.db.execute(
            select(AgentVersionModel).where(
                AgentVersionModel.agent_id == agent_id,
                AgentVersionModel.version == version,
                ~AgentVersionModel.deleted,
            )
        )
        return result.scalar_one_or_none()

    async def refresh_version(self, record: AgentVersionModel) -> None:
        await self.db.refresh(record)

    def _version_read(self, record: AgentVersionModel, published_version: int | None) -> dict[str, Any]:
        return {
            "id": record.id,
            "agent_id": record.agent_id,
            "version": record.version,
            "name": record.name,
            "change_summary": record.change_summary,
            "content_hash": record.content_hash,
            "is_published": published_version == record.version,
            "created_by": record.created_by,
            "workspace_id": record.workspace_id,
            "created_at": record.created_at,
        }

    def _version_detail(self, record: AgentVersionModel, published_version: int | None) -> dict[str, Any]:
        payload = self._version_read(record, published_version)
        payload.update(
            {
                "schema_version": record.schema_version,
                "config_snapshot": record.config_snapshot,
                "pinned_refs": record.pinned_refs or [],
                "ref_manifest": record.ref_manifest or [],
            }
        )
        return payload

    @staticmethod
    def _ref_manifest_diff(v1: AgentVersionModel, v2: AgentVersionModel) -> list[dict[str, Any]]:
        """Manifest deltas between two snapshots (added/removed/content-changed).

        A 5.9d skill entry counts as changed when its pin ``version`` or
        ``content_hash`` moved; entries without the field (legacy shape,
        unversioned resources) compare on hash alone.
        """
        old = {(e.get("resource_type"), str(e.get("resource_id"))): e for e in (v1.ref_manifest or [])}
        new = {(e.get("resource_type"), str(e.get("resource_id"))): e for e in (v2.ref_manifest or [])}
        changes: list[dict[str, Any]] = []
        for key in sorted(set(old) | set(new), key=str):
            o, n = old.get(key), new.get(key)
            if o is not None and n is None:
                changes.append({"change": "removed", "resource_type": key[0], "resource_id": key[1]})
            elif o is None and n is not None:
                changes.append({"change": "added", "resource_type": key[0], "resource_id": key[1]})
            elif any(
                (o or {}).get(field) != (n or {}).get(field) for field in ("content_hash", "version", "package_sha256")
            ):
                changes.append(
                    {
                        "change": "content_changed",
                        "resource_type": key[0],
                        "resource_id": key[1],
                        "v1_hash": (o or {}).get("content_hash"),
                        "v2_hash": (n or {}).get("content_hash"),
                        "v1_version": (o or {}).get("version"),
                        "v2_version": (n or {}).get("version"),
                    }
                )
        return changes

    # Gate glue mirrors the workflow service: lazy imports keep the
    # studio→ops dependency out of module load (test_layering_domain).

    @staticmethod
    def _resolve_gate_config(raw: dict | None):
        from hecate.ops.evaluation.publish_gate import resolve_gate_config as _resolve

        return _resolve(raw)

    async def _evaluate_gate(self, config, candidate_run, baseline_run=None):
        """Evaluate scores and enforce version-bound evidence independently of signals."""
        from hecate.ops.evaluation.publish_gate import GateSignalResult, evaluate_gate, live_dataset_hash

        dataset_hash = (
            await live_dataset_hash(self.db, candidate_run.dataset_id)
            if config.block_on_drift and candidate_run is not None
            else None
        )
        result = await evaluate_gate(self.db, config, candidate_run, baseline_run, dataset_hash)
        if (
            config.block_on_drift
            and candidate_run is not None
            and not (candidate_run.dataset_snapshot or {}).get("hash")
        ):
            for signal in result.signals:
                if signal.name == "block_on_drift":
                    signal.passed = False
                    signal.detail["reason"] = "missing_dataset_snapshot"
        result.signals.append(
            GateSignalResult(
                name="version_binding",
                enabled=True,
                passed=candidate_run is not None,
                detail={
                    "candidate_run_id": str(candidate_run.id) if candidate_run else None,
                    "reason": None if candidate_run else "missing_matching_evaluation",
                },
            )
        )
        from hecate.ops.evaluation.evidence import load_scoped_evidence
        from hecate.ops.evaluation.publish_gate import REGRESSION_DELTA

        evidence = await load_scoped_evidence(self.db, candidate_run)
        result.signals.append(evidence.signal)
        result.has_deterministic_scores = bool(evidence.scores)
        result.deterministic_metric_averages = evidence.averages
        result.deterministic_pass_rate = None
        # Apply the shared scoring rules to exactly the active frozen pairs.
        # Exemptions and out-of-scope rows must not change the quality verdict.
        threshold = (candidate_run.summary or {}).get("threshold") if candidate_run else None
        for signal in result.signals:
            if signal.name == "min_pass_rate":
                if not evidence.scores:
                    signal.passed = False
                    signal.detail = {"reason": "no_deterministic_scores", "min_pass_rate": config.min_pass_rate}
                elif threshold is not None:
                    rate = evidence.pass_rate(float(threshold))
                    result.deterministic_pass_rate = rate
                    signal.passed = rate >= config.min_pass_rate
                    signal.detail = {
                        "min_pass_rate": config.min_pass_rate,
                        "threshold": float(threshold),
                        "deterministic_pass_rate": rate,
                    }
        if config.block_on_regression:
            baseline = await load_scoped_evidence(self.db, baseline_run)
            for signal in result.signals:
                if signal.name != "block_on_regression":
                    continue
                if not evidence.signal.passed:
                    signal.passed = False
                    signal.detail = {"reason": "incomplete_candidate_evidence"}
                elif not baseline.signal.passed:
                    signal.passed = False
                    signal.detail = {
                        "reason": "missing_matching_baseline"
                        if baseline_run is None
                        else "incomplete_baseline_evidence",
                        "coverage": baseline.signal.detail,
                    }
                elif evidence.metrics != baseline.metrics:
                    signal.passed = False
                    signal.detail = {"reason": "incompatible_evaluation_metrics"}
                else:
                    averages = evidence.averages
                    regressions = [
                        {
                            "metric_name": metric,
                            "baseline": value,
                            "candidate": averages[metric],
                            "drop": value - averages[metric],
                        }
                        for metric, value in baseline.averages.items()
                        if averages[metric] < value * (1.0 - REGRESSION_DELTA)
                    ]
                    signal.passed = not regressions
                    signal.detail = {"regressions": regressions}
        return result

    @staticmethod
    def _gate_report(gate_result, bypassed: bool) -> dict:
        from hecate.ops.evaluation.publish_gate import result_to_report_payload as _render

        report = _render(gate_result, bypassed)
        report["passed"] = not bypassed and all(s.passed for s in gate_result.signals)
        return report

    async def _latest_completed_run(
        self,
        agent_id: uuid.UUID,
        version: int | None = None,
    ) -> EvaluationRunModel | None:
        """Read immutable run-owned bindings, never mutable task configuration."""
        agent = await self._get_agent(agent_id)
        conditions: list[Any] = [
            EvaluationRunModel.agent_id == agent_id,
            EvaluationRunModel.agent_version.is_not(None),
            EvaluationRunModel.status == "completed",
            ~EvaluationRunModel.deleted,
            EvaluationRunModel.workspace_id == agent.workspace_id,
            EvaluationRunModel.agent_snapshot.is_not(None),
        ]
        if version is not None:
            record = await self._get_version(agent_id, version)
            if record is None or record.workspace_id != agent.workspace_id:
                return None
            conditions.extend(
                [
                    EvaluationRunModel.agent_version == version,
                    EvaluationRunModel.agent_config_hash == record.content_hash,
                ]
            )
        result = await self.db.execute(
            select(EvaluationRunModel)
            .where(*conditions)
            .order_by(EvaluationRunModel.completed_at.desc(), EvaluationRunModel.id.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def _record_gate_bypass(
        self,
        agent: AgentModel,
        version: int,
        actor_user_id: uuid.UUID,
        gate_result,
    ) -> None:
        """Persist a require-gate bypass to the audit log (1.3.20)."""
        from hecate.models.audit import AuditLogModel

        failing_signals = [s.name for s in gate_result.signals if not s.passed]
        self.db.add(
            AuditLogModel(
                org_id=agent.workspace_id,
                workspace_id=agent.workspace_id,
                user_id=actor_user_id,
                action="AGENT_EVALUATION_GATE_BYPASS",
                resource_type="agent",
                resource_id=agent.id,
                success=True,
                metadata_={
                    "version": version,
                    "failing_signals": failing_signals,
                    "deterministic_pass_rate": gate_result.deterministic_pass_rate,
                    "evaluation_report": self._gate_report(gate_result, bypassed=True),
                },
            )
        )
        await self.db.flush()
