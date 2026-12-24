"""SkillLoader service for two-level skill loading and formatting.

Resolves an agent's skill names to SkillModel records from the database and
serves them at two levels (progressive disclosure):

- **L1 catalog** — name + description per bound skill, injected into the
  system prompt so the model knows what is available without paying the
  full token cost.
- **L2 content** — full SKILL.md instructions, loaded on demand via the
  ``load_skill`` built-in tool (run-scoped context, never appended to the
  system prompt).

Skills with ``auto_load=True`` keep their legacy semantics: full content is
always injected without an L2 request. Set
``settings.SKILL_PROGRESSIVE_DISCLOSURE = False`` to restore the legacy
inject-everything behaviour wholesale (rollout escape hatch).

Skill discovery (5.9c) adds a third source, the **discovery pool**:
eligible workspace + bundled skills without any binding become visible in
the L1 catalog and loadable on demand. Discovery is governed by the
three-layer policy in :mod:`hecate.tools.skill.discovery` and is served
from live rows — discovered skills are never pinned through a reference
manifest (binding = frozen surface, discovery = live surface).
"""

from __future__ import annotations

import logging
import uuid
from typing import Any
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.models.agent import AgentModel
from hecate.models.plugin import PluginModel
from hecate.models.skill import SkillModel
from hecate.models.skill_usage import SkillUsageEventModel
from hecate.models.workspace import WorkspaceModel
from hecate.tools.skill.discovery import (
    TRUST_TIER_ORDER,
    DiscoveryPolicy,
    parse_workspace_policy,
    resolve_agent_policy,
)
from hecate.tools.skill.provider_registry import RANKED_PROVIDERS, resolve_precedence_map

logger = logging.getLogger(__name__)

# Default total token budget for all skills combined
DEFAULT_TOTAL_TOKEN_BUDGET = 4000

# Default token budget for the L1 catalog block (name + description entries).
# Raised from 1000 in 5.9c so discovery entries fit alongside the bound and
# auto_load entries they must never evict.
DEFAULT_CATALOG_TOKEN_BUDGET = 2000

# Per-entry description cap inside the L1 catalog (~100 tokens)
DESCRIPTION_CHAR_BUDGET = 400

# Rough token estimation: 1 token ≈ 4 characters
CHARS_PER_TOKEN = 4

_SKILL_CATALOG_HINT = (
    "Call the load_skill tool with a skill's name to load its full instructions before applying that skill."
)


class SkillNotAdvertisedError(Exception):
    """Requested skill is not advertised in the agent's L1 catalog."""


class SkillPinResolutionError(Exception):
    """A pinned skill cannot be resolved to frozen content.

    Raised in strict mode only: the frozen surface a durable execution
    was bound to is missing, disabled or corrupt, and silently falling
    back to live content would change what the execution sees.
    """


class SkillLoader:
    """Loads agent skills from DB and formats them for context injection.

    Progressive mode (default) returns an L1 catalog from ``format_skills``
    and full content from ``load_skill_content``. Legacy mode injects every
    skill's full content from ``format_skills`` (pre-change behaviour).

    ``ref_manifest`` (5.9d) opts the loader into pinned resolution: entries
    of an agent-version reference manifest shaped ``{resource_type: "skill",
    skill_id, version}`` freeze the served content to that skill version's
    snapshot while governance flags (``model_invocable`` / ``auto_load``)
    keep resolving from the live row. Snapshot-resolved executions (channel
    bindings, 1.3.20) pass the resolved manifest; studio/draft paths omit
    it and keep live resolution. ``explicit_skill_names`` freezes catalog and L2
    membership for a version-bound execution; ``None`` keeps live bindings.
    """

    def __init__(
        self,
        db: AsyncSession,
        *,
        progressive: bool | None = None,
        ref_manifest: list[dict] | None = None,
        explicit_skill_names: list[str] | None = None,
        strict_pins: bool = False,
    ) -> None:
        self._db = db
        if progressive is None:
            from hecate.core.config import settings

            progressive = settings.SKILL_PROGRESSIVE_DISCLOSURE
        self._progressive = progressive
        if strict_pins:
            self._validate_strict_manifest(ref_manifest or [])
        self._manifest = {
            name: entry
            for entry in (ref_manifest or [])
            if isinstance(entry, dict)
            and entry.get("resource_type") == "skill"
            and isinstance(name := entry.get("resource_id") or entry.get("name"), str)
        }
        self._pins_by_name = self._extract_pins(ref_manifest)
        self._strict_pins = strict_pins
        self._managed_packages: set[str] = set()
        self._catalog_members: dict[str, SkillModel] = {}
        self._catalog_discovered: set[str] = set()
        self._explicit_skill_names = list(explicit_skill_names) if explicit_skill_names is not None else None
        # Lazy per-instance cache for the resolved discovery policy (5.9c).
        self._discovery_policy: DiscoveryPolicy | None = None

    @property
    def catalog_members(self) -> tuple[SkillModel, ...]:
        """Resolved resources actually retained by the last catalog rendering."""
        return tuple(self._catalog_members.values())

    @property
    def catalog_discovered(self) -> frozenset[str]:
        """Names admitted by discovery in the last rendered catalog."""
        return frozenset(self._catalog_discovered)

    @staticmethod
    def _validate_strict_manifest(manifest: list[dict]) -> None:
        seen: set[str] = set()
        for entry in manifest:
            if not isinstance(entry, dict):
                raise SkillPinResolutionError("Invalid skill reference manifest")
            if entry.get("resource_type") != "skill":
                continue
            name = entry.get("resource_id") or entry.get("name")
            if not isinstance(name, str) or not name.strip() or name in seen:
                raise SkillPinResolutionError("Invalid or duplicate skill reference")
            seen.add(name)
            try:
                uuid.UUID(str(entry["skill_id"]))
            except (KeyError, ValueError, TypeError) as exc:
                raise SkillPinResolutionError(f"Skill '{name}' has no verifiable resource identity") from exc
            version = entry.get("version")
            if version is not None and (type(version) is not int or version < 1):
                raise SkillPinResolutionError(f"Skill '{name}' has an invalid version pin")

    @staticmethod
    def _extract_pins(ref_manifest: list[dict] | None) -> dict[str, tuple[UUID, int]]:
        """Map skill name → (skill_id, version) for pinned manifest entries.

        Entries without ``skill_id``/``version`` (legacy snapshots,
        unversioned resources) resolve unpinned.
        """
        pins: dict[str, tuple[UUID, int]] = {}
        for entry in ref_manifest or []:
            if not isinstance(entry, dict) or entry.get("resource_type") != "skill":
                continue
            version = entry.get("version")
            skill_id = entry.get("skill_id")
            if version is None or skill_id is None:
                continue
            name = entry.get("resource_id") or entry.get("name")
            if not isinstance(name, str) or not name:
                continue
            try:
                pins[name] = (UUID(str(skill_id)), int(version))
            except (TypeError, ValueError):
                logger.warning("Ignoring malformed skill pin for '%s' in reference manifest", name)
        return pins

    async def format_skills(
        self,
        agent_id: UUID,
        workspace_id: UUID,
        total_budget: int = DEFAULT_TOTAL_TOKEN_BUDGET,
        catalog_budget: int = DEFAULT_CATALOG_TOKEN_BUDGET,
        session_id: UUID | None = None,
        explicit_skill_names: list[str] | None = None,
    ) -> str:
        """Load and format skills for an agent's system prompt.

        Args:
            agent_id: UUID of the agent.
            workspace_id: UUID of the workspace (for multi-tenant isolation).
            total_budget: Maximum total tokens for injected skill content.
            catalog_budget: Maximum tokens for the L1 catalog (progressive mode).
            explicit_skill_names: Optional explicit skill names overriding the
                agent's live ``skills`` list (version-bound evaluation — the
                frozen snapshot is authoritative). ``None`` keeps live
                behavior; auto-load and discovery pools stay workspace-live.

        Returns:
            Formatted XML string (L1 catalog, or full blocks in legacy mode);
            empty string if the agent has no usable skills.
        """
        self._catalog_members = {}
        self._catalog_discovered = set()
        agent = await self._load_agent(agent_id)
        if agent is None or agent.workspace_id not in (workspace_id, UUID(int=0)):
            logger.warning("Agent %s not found for skill loading", agent_id)
            return ""

        if explicit_skill_names is None:
            explicit_skill_names = self._explicit_skill_names
        explicit_names: list[str] = (
            list(explicit_skill_names) if explicit_skill_names is not None else (agent.skills or [])
        )

        explicit_names = list(
            dict.fromkeys(
                [
                    *explicit_names,
                    *(name for name, entry in self._manifest.items() if entry.get("implicit") is True),
                ]
            )
        )

        # Query auto_load skills in workspace
        auto_load_skills = await self._query_auto_load_skills(workspace_id)
        auto_load_names = [s.name for s in auto_load_skills]

        if not self._progressive:
            return await self._format_legacy(
                agent_id,
                workspace_id,
                explicit_names,
                auto_load_skills,
                auto_load_names,
                total_budget,
            )

        # Merge and deduplicate (explicit first, then auto_load)
        all_names = list(dict.fromkeys(explicit_names + auto_load_names))
        skills = await self._load_skills_by_names(all_names, workspace_id)
        found = {s.name for s in skills}
        for name in all_names:
            if name not in found:
                logger.warning(
                    "Skill '%s' referenced by agent %s not found in workspace %s",
                    name,
                    agent_id,
                    workspace_id,
                )

        # Discovery pool (5.9c): eligible unbound skills ranked by the
        # deterministic selection policy. They only fill the catalog budget
        # that bound/auto_load entries leave behind. Resolved before the
        # empty check below — an agent with no bindings can still have a
        # discovery catalog.
        discovery_policy = await self._resolve_discovery_policy(agent, workspace_id)
        discovery_skills: list[SkillModel] = []
        if discovery_policy.enabled:
            discovery_skills = await self._query_discovery_pool(
                workspace_id,
                exclude_names=set(all_names),
                policy=discovery_policy,
            )
            usage_counts = await self._load_usage_counts(workspace_id)
            discovery_skills.sort(key=lambda s: self._discovery_sort_key(s, usage_counts))
            discovered_by_name = {skill.name: skill for skill in discovery_skills}
            await self._pin_managed_packages(discovered_by_name, workspace_id)
            if self._strict_pins:
                discovery_skills = await self._load_strict_content(
                    discovered_by_name, list(discovered_by_name), workspace_id
                )
            else:
                discovery_skills = list(
                    (
                        await self._apply_pinned_content(discovered_by_name, list(discovered_by_name), workspace_id)
                    ).values()
                )

        if not skills and not discovery_skills:
            return ""

        skills_by_name = {s.name: s for s in skills}

        # auto_load skills keep full injection; explicit skills become L1 entries
        auto_blocks: list[tuple[str, str]] = []
        for name in auto_load_names:
            skill = skills_by_name.get(name)
            if skill is None or name in self._managed_packages:
                continue
            if not skill.model_invocable:
                logger.warning(
                    "Auto-load skill '%s' is not model-invocable; excluded from injection",
                    name,
                )
                continue
            text = self._format_single_skill(skill)
            if len(text) // CHARS_PER_TOKEN > skill.max_tokens:
                text = self._truncate_to_tokens(text, skill.max_tokens)
            auto_blocks.append((name, text))
        auto_blocks = self._enforce_total_budget(auto_blocks, total_budget, protected={name for name, _ in auto_blocks})
        auto_loaded = {name for name, _ in auto_blocks}

        catalog_entries: list[tuple[str, str]] = []
        for name in dict.fromkeys([*explicit_names, *sorted(self._managed_packages & set(auto_load_names))]):
            if name in auto_loaded:
                continue
            skill = skills_by_name.get(name)
            if skill is None or (skill.auto_load and name not in self._managed_packages):
                continue
            if not skill.model_invocable:
                logger.warning(
                    "Skill '%s' is not model-invocable; excluded from L1 catalog",
                    name,
                )
                continue
            description = skill.description[:DESCRIPTION_CHAR_BUDGET]
            catalog_entries.append((name, f'<skill name="{skill.name}" description="{description}"/>'))
        for skill in discovery_skills:
            description = skill.description[:DESCRIPTION_CHAR_BUDGET]
            catalog_entries.append((skill.name, f'<skill name="{skill.name}" description="{description}"/>'))
        catalog_entries = self._enforce_catalog_budget(catalog_entries, catalog_budget)

        if not catalog_entries and not auto_blocks:
            return ""

        selected = {name for name, _ in catalog_entries + auto_blocks}
        self._catalog_discovered = {skill.name for skill in discovery_skills if skill.name in selected}
        candidates = {skill.name: skill for skill in [*skills, *discovery_skills]}
        self._catalog_members = {name: candidates[name] for name in sorted(selected)}
        parts: list[str] = ["<skills>"]
        parts.extend(text for _, text in catalog_entries)
        parts.extend(text for _, text in auto_blocks)
        if catalog_entries:
            parts.append(f"[Skills usage]: {_SKILL_CATALOG_HINT}")
        parts.append("</skills>")

        await self._record_usage(
            workspace_id=workspace_id,
            agent_id=agent_id,
            session_id=session_id,
            skills=[*skills, *discovery_skills],
            event_type="catalog_served",
            detected_via_by_name={s.name: "auto_detected" for s in discovery_skills},
        )
        return "\n".join(parts)

    async def load_skill_content(
        self,
        skill_name: str,
        agent_id: UUID,
        workspace_id: UUID,
        session_id: UUID | None = None,
    ) -> str:
        """Load full L2 content for an advertised skill (run-scoped context).

        The advertised set is the agent's bound skills, extended with the
        discovery pool when discovery is active for the agent (5.9c).

        Args:
            skill_name: Name of the skill to load.
            agent_id: UUID of the requesting agent (catalog membership check).
            workspace_id: UUID of the workspace (multi-tenant isolation).

        Returns:
            Formatted full skill block, truncated to the skill's max_tokens.

        Raises:
            SkillNotAdvertisedError: The skill is not bound to the agent and
                not discoverable, is missing from the workspace, or its
                owning plugin is disabled.
        """
        agent = await self._load_agent(agent_id)
        if agent is None or agent.workspace_id not in (workspace_id, UUID(int=0)):
            raise SkillNotAdvertisedError(f"Agent {agent_id} not found")

        bound_names = self._explicit_skill_names if self._explicit_skill_names is not None else (agent.skills or [])
        bound_names = list(dict.fromkeys([*bound_names, *self._manifest]))
        discovered = False
        if skill_name not in bound_names:
            discovery_policy = await self._resolve_discovery_policy(agent, workspace_id)
            if not discovery_policy.enabled:
                raise SkillNotAdvertisedError(
                    f"Skill '{skill_name}' is not advertised for agent {agent_id}. "
                    f"Available skills: {bound_names or 'none'}"
                )
            pool = await self._query_discovery_pool(
                workspace_id,
                exclude_names=set(bound_names),
                policy=discovery_policy,
            )
            if not any(skill.name == skill_name for skill in pool):
                raise SkillNotAdvertisedError(
                    f"Skill '{skill_name}' is not advertised for agent {agent_id}. "
                    f"Available skills: {bound_names or 'none'}"
                )
            discovered = True

        skills = await self._load_skills_by_names([skill_name], workspace_id)
        if not skills:
            raise SkillNotAdvertisedError(f"Skill '{skill_name}' not found in workspace {workspace_id}")
        skill = skills[0]
        if skill.model_invocable is False:
            raise SkillNotAdvertisedError(
                f"Skill '{skill_name}' is not model-invocable and cannot be loaded by the model"
            )

        from hecate.tools.skill.governance import SkillGovernanceError

        try:
            await self.check_governance(
                workspace_id,
                list(agent.tools or []),
                list(agent.knowledge_base_ids or []),
                [skill],
            )
        except SkillGovernanceError as exc:
            raise SkillNotAdvertisedError(str(exc)) from exc

        text = self._format_single_skill(skill)
        if len(text) // CHARS_PER_TOKEN > skill.max_tokens:
            text = self._truncate_to_tokens(text, skill.max_tokens)

        await self._record_usage(
            workspace_id=workspace_id,
            agent_id=agent_id,
            session_id=session_id,
            skills=[skill],
            event_type="skill_loaded",
            detected_via_by_name={skill.name: "auto_detected"} if discovered else None,
        )
        if discovered:
            await self._warn_missing_dependencies(
                skill,
                workspace_id=workspace_id,
                agent_id=agent_id,
                session_id=session_id,
            )
        return text

    async def check_governance(
        self,
        workspace_id: UUID,
        tools: list[Any],
        knowledge_base_ids: list[Any],
        skills: list[SkillModel] | None = None,
    ) -> None:
        """Check the model-visible capabilities, including use of catalog entries."""
        from hecate.tools.skill.governance import (
            CONFIDENTIAL,
            UNTRUSTED,
            check_rule_of_two,
            tool_capabilities,
            tool_names,
        )

        names = tool_names(tools)
        capabilities = await tool_capabilities(self._db, workspace_id, names)
        if knowledge_base_ids:
            capabilities |= CONFIDENTIAL
        reachable = self.catalog_members if skills is None else skills
        if reachable:
            capabilities |= UNTRUSTED
        check_rule_of_two(capabilities)

    async def _resolve_discovery_policy(self, agent: AgentModel, workspace_id: UUID) -> DiscoveryPolicy:
        """Resolve the effective discovery policy for this agent (cached).

        With the global switch off, no workspace query is issued at all —
        discovery-off must not add database work to the hot path.
        """
        if self._discovery_policy is not None:
            return self._discovery_policy

        from hecate.core.config import settings

        global_enabled = settings.SKILL_DISCOVERY_ENABLED
        workspace_policy = DiscoveryPolicy()
        if global_enabled:
            result = await self._db.execute(select(WorkspaceModel.settings).where(WorkspaceModel.id == workspace_id))
            workspace_policy = parse_workspace_policy(result.scalar_one_or_none())
        self._discovery_policy = resolve_agent_policy(
            global_enabled=global_enabled,
            workspace_policy=workspace_policy,
            agent_override=agent.skill_discovery_enabled,
        )
        return self._discovery_policy

    async def _query_discovery_pool(
        self,
        workspace_id: UUID,
        *,
        exclude_names: set[str],
        policy: DiscoveryPolicy,
    ) -> list[SkillModel]:
        """Resolve the discovery pool: eligible skills without any binding.

        Workspace + bundled rows, precedence-collapsed per name, then
        filtered on the winners: a user-provider winner hides the whole
        name (mirroring shadowing semantics), the trust floor drops tiers
        below the workspace policy. ``model_invocable`` and plugin
        enablement are enforced in SQL.
        """
        zero_uuid = uuid.UUID(int=0)
        result = await self._db.execute(
            select(SkillModel)
            .outerjoin(PluginModel, SkillModel.plugin_id == PluginModel.id)
            .where(
                SkillModel.workspace_id.in_([workspace_id, zero_uuid]),
                ~SkillModel.deleted,
                SkillModel.model_invocable.is_(True),
                self._plugin_enabled_condition(),
            )
        )
        winners = resolve_precedence_map(list(result.scalars().all()))
        pool: list[SkillModel] = []
        for name, skill in winners.items():
            if name in exclude_names or skill.provider == "user":
                continue
            if not policy.admits(skill.trust_tier):
                continue
            pool.append(skill)
        return pool

    async def _load_usage_counts(self, workspace_id: UUID) -> dict[str, int]:
        """Per-skill successful-load counts for the workspace (discovery ranking).

        Only ``skill_loaded`` events count — serving the catalog must not
        raise a skill's own ranking (feedback-loop guard).
        """
        result = await self._db.execute(
            select(SkillUsageEventModel.skill_name, func.count())
            .where(
                SkillUsageEventModel.workspace_id == workspace_id,
                SkillUsageEventModel.event_type == "skill_loaded",
            )
            .group_by(SkillUsageEventModel.skill_name)
        )
        return {name: count for name, count in result.all()}

    @staticmethod
    def _discovery_sort_key(skill: SkillModel, usage_counts: dict[str, int]) -> tuple:
        """Deterministic discovery ranking: tier > provider > usage > name.

        Ranked providers order project > user > bundled; plugin rows
        (``provider=None``) sit below every ranked provider and fall
        through to the usage/name keys.
        """
        tier = TRUST_TIER_ORDER.get(skill.trust_tier or "community", 0)
        if skill.provider in RANKED_PROVIDERS:
            provider_rank = len(RANKED_PROVIDERS) - RANKED_PROVIDERS.index(skill.provider)
        else:
            provider_rank = 0
        usage = usage_counts.get(skill.name, 0)
        return (-tier, -provider_rank, -usage, skill.name)

    async def _warn_missing_dependencies(
        self,
        skill: SkillModel,
        *,
        workspace_id: UUID,
        agent_id: UUID,
        session_id: UUID | None,
    ) -> None:
        """Record a ``dependency_warning`` event per unresolvable ``requires``.

        Discovery-served content warns but never blocks: ``requires`` is a
        bind-time contract (5.9e); the discovery path has no runtime
        solver. One event per missing dependency, with the missing skill's
        name in ``skill_name``.
        """
        requires = skill.requires or []
        names = [entry.get("name") for entry in requires if isinstance(entry, dict) and entry.get("name")]
        if not names:
            return
        resolved = await self._load_skills_by_names(list(names), workspace_id)
        missing = [name for name in names if name not in {s.name for s in resolved}]
        if not missing:
            return
        try:
            async with self._db.begin_nested():
                for name in missing:
                    self._db.add(
                        SkillUsageEventModel(
                            workspace_id=workspace_id,
                            agent_id=agent_id,
                            session_id=session_id,
                            skill_id=None,
                            skill_name=name,
                            event_type="dependency_warning",
                        )
                    )
                await self._db.flush()
        except Exception:
            logger.warning("Failed to record skill dependency warning", exc_info=True)

    async def _format_legacy(
        self,
        agent_id: UUID,
        workspace_id: UUID,
        explicit_names: list[str],
        auto_load_skills: list[SkillModel],
        auto_load_names: list[str],
        total_budget: int,
    ) -> str:
        """Legacy behaviour: inject every bound skill's full content."""
        all_names = list(dict.fromkeys(explicit_names + auto_load_names))
        if not all_names:
            return ""

        skills = await self._load_skills_by_names(all_names, workspace_id)
        found_names = {s.name for s in skills}
        for name in all_names:
            if name not in found_names:
                logger.warning(
                    "Skill '%s' referenced by agent %s not found in workspace %s",
                    name,
                    agent_id,
                    workspace_id,
                )
        if not skills:
            return ""

        truncated: list[tuple[str, str]] = []
        for skill in skills:
            if not skill.model_invocable:
                logger.warning(
                    "Skill '%s' is not model-invocable; excluded from injection",
                    skill.name,
                )
                continue
            if skill.name in self._managed_packages:
                description = skill.description[:DESCRIPTION_CHAR_BUDGET]
                truncated.append((skill.name, f'<skill name="{skill.name}" description="{description}"/>'))
                continue
            text = self._format_single_skill(skill)
            est_tokens = len(text) // CHARS_PER_TOKEN
            if est_tokens > skill.max_tokens:
                text = self._truncate_to_tokens(text, skill.max_tokens)
            truncated.append((skill.name, text))

        truncated = self._enforce_total_budget(truncated, total_budget, protected={s.name for s in auto_load_skills})
        if not truncated:
            return ""

        selected = {name for name, _ in truncated}
        self._catalog_members = {skill.name: skill for skill in skills if skill.name in selected}
        parts = ["<skills>"]
        parts.extend(text for _, text in truncated)
        parts.append("</skills>")
        return "\n".join(parts)

    async def _load_agent(self, agent_id: UUID) -> AgentModel | None:
        """Load agent from DB by ID."""
        result = await self._db.execute(
            select(AgentModel).where(
                AgentModel.id == agent_id,
                ~AgentModel.deleted,
            )
        )
        return result.scalar_one_or_none()

    async def _query_auto_load_skills(self, workspace_id: UUID) -> list[SkillModel]:
        """Query skills with auto_load=True, resolving same-name candidates.

        Same-name rows across providers collapse to the highest-precedence
        match (project > user > bundled). Plugin-derived skills load only
        while their owning package is enabled (the package enable bit is
        the single source of truth).
        """
        result = await self._db.execute(
            select(SkillModel)
            .outerjoin(PluginModel, SkillModel.plugin_id == PluginModel.id)
            .where(
                SkillModel.workspace_id == workspace_id,
                SkillModel.auto_load.is_(True),
                ~SkillModel.deleted,
                self._plugin_enabled_condition(),
            )
        )
        winners = resolve_precedence_map(list(result.scalars().all()))
        return list(winners.values())

    @staticmethod
    def _plugin_enabled_condition():
        """Plugin-sourced skills visible only when their package is enabled."""
        return or_(
            SkillModel.plugin_id.is_(None),
            (PluginModel.status == "enabled") & PluginModel.deleted_at.is_(None),
        )

    async def _load_skills_by_names(
        self,
        names: list[str],
        workspace_id: UUID,
    ) -> list[SkillModel]:
        """Load skills by name, one winner per name (including system skills).

        Same-name rows across providers (project/user/bundled, workspace and
        zero-UUID domains) collapse to the highest-precedence match, so
        shadowing is deterministic regardless of storage order. Plugin-derived
        skills are skipped (like missing skills) when their owning package is
        disabled or soft-deleted. Pinned names (5.9d) get their content
        overlaid from the pinned version snapshots afterwards.
        """
        zero_uuid = uuid.UUID(int=0)
        result = await self._db.execute(
            select(SkillModel)
            .outerjoin(PluginModel, SkillModel.plugin_id == PluginModel.id)
            .where(
                SkillModel.name.in_(names),
                SkillModel.workspace_id.in_([workspace_id, zero_uuid]),
                ~SkillModel.deleted,
                self._plugin_enabled_condition(),
            )
        )
        winners = resolve_precedence_map(list(result.scalars().all()))
        await self._pin_managed_packages(winners, workspace_id)
        if self._strict_pins:
            return await self._load_strict_content(winners, names, workspace_id)
        merged = await self._apply_pinned_content(winners, names, workspace_id)
        return list(merged.values())

    async def _pin_managed_packages(self, winners: dict[str, SkillModel], workspace_id: UUID) -> None:
        from hecate.models.skill_version import SkillVersionModel

        candidates = {skill.id: skill for name, skill in winners.items() if name not in self._manifest}
        if not candidates:
            return
        records = await self._db.execute(
            select(SkillVersionModel)
            .where(
                SkillVersionModel.skill_id.in_(candidates),
                SkillVersionModel.workspace_id.in_((workspace_id, UUID(int=0))),
                ~SkillVersionModel.deleted,
            )
            .order_by(SkillVersionModel.version.desc())
        )
        seen = set()
        for record in records.scalars():
            if record.skill_id in seen:
                continue
            seen.add(record.skill_id)
            skill = candidates[record.skill_id]
            if record.workspace_id != skill.workspace_id or "package_members" not in record.config_snapshot:
                continue
            if skill.workspace_id != workspace_id:
                winners.pop(skill.name, None)
                continue
            self._manifest[skill.name] = {
                "resource_type": "skill",
                "skill_id": str(skill.id),
                "version": record.version,
                "package_sha256": record.package_sha256,
                "content_hash": record.content_hash,
                "provider": skill.provider,
            }
            self._pins_by_name[skill.name] = (skill.id, record.version)

    async def _verify_package(self, record: Any, name: str, workspace_id: UUID) -> None:
        from hecate.tools.skill.governance import PACKAGE_ERRORS
        from hecate.tools.skill.versioning import SkillVersionService

        entry = self._manifest.get(name, {})
        if "package_sha256" in entry and entry["package_sha256"] != record.package_sha256:
            raise SkillPinResolutionError(f"Pinned skill '{name}' package binding changed")
        if record.package_sha256 is None and "package_members" not in record.config_snapshot:
            return
        try:
            await SkillVersionService(self._db).verify_package_record(record, workspace_id=workspace_id)
        except PACKAGE_ERRORS + (ValueError,) as exc:
            raise SkillPinResolutionError(f"Pinned skill '{name}' package is unavailable or corrupt") from exc
        if "package_members" in record.config_snapshot:
            self._managed_packages.add(name)

    async def _load_strict_content(
        self,
        winners: dict[str, SkillModel],
        names: list[str],
        workspace_id: UUID,
    ) -> list[SkillModel]:
        """Resolve exact pinned identities without cross-scope or live fallback."""
        from hecate.core.canonical_hash import canonical_hash
        from hecate.models.skill_version import SkillVersionModel
        from hecate.tools.skill.versioning import snapshot_skill

        resolved = dict(winners)
        for name in names:
            entry = self._manifest.get(name)
            if entry is None:
                continue
            resource_id = uuid.UUID(str(entry["skill_id"]))
            live = (
                await self._db.execute(
                    select(SkillModel)
                    .outerjoin(PluginModel, SkillModel.plugin_id == PluginModel.id)
                    .where(
                        SkillModel.id == resource_id,
                        SkillModel.name == name,
                        SkillModel.workspace_id.in_([workspace_id, uuid.UUID(int=0)]),
                        SkillModel.deleted.is_(False),
                        self._plugin_enabled_condition(),
                    )
                )
            ).scalar_one_or_none()
            if live is None:
                raise SkillPinResolutionError(f"Pinned skill '{name}' has no eligible resource in this workspace")
            version = entry.get("version")
            content = snapshot_skill(live)
            if version is not None:
                record = (
                    await self._db.execute(
                        select(SkillVersionModel).where(
                            SkillVersionModel.skill_id == resource_id,
                            SkillVersionModel.version == version,
                            SkillVersionModel.workspace_id == live.workspace_id,
                            SkillVersionModel.deleted.is_(False),
                        )
                    )
                ).scalar_one_or_none()
                if record is None or record.schema_version != 1:
                    raise SkillPinResolutionError(f"Pinned skill '{name}' version {version} is unavailable")
                await self._verify_package(record, name, workspace_id)
                content = record.config_snapshot
                actual = canonical_hash(
                    {
                        key: content.get(key)
                        for key in ("name", "instructions", "allowed_tools", "scripts", "references")
                    }
                )
                if actual != record.content_hash:
                    raise SkillPinResolutionError(f"Pinned skill '{name}' content hash mismatch")
            if content.get("name") != name:
                raise SkillPinResolutionError(f"Pinned skill '{name}' snapshot identity mismatch")
            expected = entry.get("content_hash")
            actual = canonical_hash(
                {key: content.get(key) for key in ("name", "instructions", "allowed_tools", "scripts", "references")}
            )
            if expected is not None and expected != actual:
                raise SkillPinResolutionError(f"Pinned skill '{name}' manifest hash mismatch")
            # Detach content from the live ORM row; live governance remains
            # attached to the exact resource identity, never a same-name winner.
            resolved[name] = SkillModel(
                id=live.id,
                workspace_id=live.workspace_id,
                name=name,
                description=content.get("description", ""),
                instructions=content.get("instructions", ""),
                allowed_tools=list(content.get("allowed_tools") or []),
                scripts=list(content.get("scripts") or []),
                references=list(content.get("references") or []),
                max_tokens=content.get("max_tokens", 2000),
                provider=live.provider,
                source=live.source,
                plugin_id=live.plugin_id,
                trust_tier=live.trust_tier,
                auto_load=live.auto_load,
                model_invocable=live.model_invocable,
            )
        return list(resolved.values())

    async def _apply_pinned_content(
        self, winners: dict[str, SkillModel], names: list[str], workspace_id: UUID
    ) -> dict[str, SkillModel]:
        """Overlay pinned snapshot content onto the resolved live rows.

        Governance fields (``model_invocable`` / ``auto_load`` / budget
        behaviour beyond ``max_tokens``) stay live; content fields
        (description / instructions / max_tokens / frozen lists) come
        from the pinned version snapshot. When the live row is gone the
        snapshot still serves, with permissive governance defaults.
        Live ORM rows are never mutated — a detached copy carries the
        overlay so the session cannot flush frozen content back to the
        live row.
        """
        if not self._pins_by_name:
            return winners

        from hecate.models.skill_version import SkillVersionModel

        conditions = [
            (SkillVersionModel.skill_id == sid) & (SkillVersionModel.version == ver)
            for sid, ver in self._pins_by_name.values()
        ]
        result = await self._db.execute(select(SkillVersionModel).where(or_(*conditions), ~SkillVersionModel.deleted))
        by_key = {(v.skill_id, v.version): v for v in result.scalars().all()}

        merged = dict(winners)
        for name, (skill_id, version) in self._pins_by_name.items():
            if name not in names:
                continue
            record = by_key.get((skill_id, version))
            if record is None:
                if self._manifest.get(name, {}).get("package_sha256") is not None:
                    raise SkillPinResolutionError(f"Pinned skill '{name}' package version is unavailable")
                logger.warning(
                    "Pinned skill '%s' version %s not found; falling back to live resolution",
                    name,
                    version,
                )
                continue
            snap = record.config_snapshot or {}
            base = winners.get(name)
            if record.workspace_id not in (workspace_id, UUID(int=0)):
                raise SkillPinResolutionError(f"Pinned skill '{name}' is outside this workspace")
            if (record.package_sha256 is not None or "package_members" in snap) and (
                base is None or base.id != record.skill_id
            ):
                raise SkillPinResolutionError(f"Pinned skill '{name}' is unavailable")
            await self._verify_package(record, name, workspace_id)
            if base is not None:
                overlay = SkillModel(
                    id=base.id,
                    workspace_id=base.workspace_id,
                    name=snap.get("name", base.name),
                    description=snap.get("description", base.description),
                    instructions=snap.get("instructions", base.instructions),
                    allowed_tools=list(snap.get("allowed_tools") or []),
                    metadata_=dict(base.metadata_ or {}),
                    scripts=list(snap.get("scripts") or []),
                    references=list(snap.get("references") or []),
                    max_tokens=snap.get("max_tokens", base.max_tokens),
                    auto_load=base.auto_load,
                    provider=base.provider,
                    source=base.source,
                    plugin_id=base.plugin_id,
                    trust_tier=base.trust_tier,
                    model_invocable=base.model_invocable,
                    user_invocable=base.user_invocable,
                    content_hash=base.content_hash,
                )
            else:
                overlay = SkillModel(
                    id=skill_id,
                    name=snap.get("name", name),
                    description=snap.get("description", ""),
                    instructions=snap.get("instructions", ""),
                    allowed_tools=list(snap.get("allowed_tools") or []),
                    scripts=list(snap.get("scripts") or []),
                    references=list(snap.get("references") or []),
                    max_tokens=snap.get("max_tokens", 2000),
                )
                overlay.model_invocable = True
            merged[name] = overlay
        return merged

    def _format_single_skill(self, skill: SkillModel) -> str:
        """Format a single skill as full XML block (L2 content)."""
        body = skill.description
        if skill.instructions:
            body += "\n\n" + skill.instructions
        return f'<skill name="{skill.name}">\n{body}\n</skill>'

    def _truncate_to_tokens(self, text: str, max_tokens: int) -> str:
        """Truncate text to approximately max_tokens at paragraph boundary."""
        max_chars = max_tokens * CHARS_PER_TOKEN
        if len(text) <= max_chars:
            return text

        truncated = text[:max_chars]
        last_break = truncated.rfind("\n\n")
        if last_break > max_chars // 2:
            return truncated[:last_break]

        last_period = truncated.rfind(". ")
        if last_period > max_chars // 2:
            return truncated[: last_period + 1]

        return truncated

    def _enforce_catalog_budget(
        self,
        entries: list[tuple[str, str]],
        catalog_budget: int,
    ) -> list[tuple[str, str]]:
        """Drop catalog entries from the end until the catalog fits its budget."""
        budget_chars = catalog_budget * CHARS_PER_TOKEN
        result: list[tuple[str, str]] = []
        used = 0
        for name, text in entries:
            if used + len(text) > budget_chars:
                logger.info(
                    "Skill catalog budget exceeded; dropping skill '%s' from L1 catalog",
                    name,
                )
                continue
            result.append((name, text))
            used += len(text)
        return result

    def _enforce_total_budget(
        self,
        items: list[tuple[str, str]],
        total_budget: int,
        protected: set[str] | None = None,
    ) -> list[tuple[str, str]]:
        """Keep protected (auto_load) skills first, then fill remaining budget.

        On overflow, unprotected skills that no longer fit are dropped in
        declaration order.
        """
        total_chars = sum(len(text) for _, text in items)
        budget_chars = total_budget * CHARS_PER_TOKEN

        if total_chars <= budget_chars:
            return items

        protected = protected or set()
        protected_items = [(n, t) for n, t in items if n in protected]
        other_items = [(n, t) for n, t in items if n not in protected]

        result = list(protected_items)
        remaining = budget_chars - sum(len(t) for _, t in result)
        for name, text in other_items:
            if len(text) <= remaining:
                result.append((name, text))
                remaining -= len(text)
            else:
                logger.info(
                    "Skill total budget exceeded; dropping skill '%s' from injection",
                    name,
                )
        return result

    async def _record_usage(
        self,
        *,
        workspace_id: UUID,
        agent_id: UUID,
        session_id: UUID | None,
        skills: list[SkillModel],
        event_type: str,
        detected_via_by_name: dict[str, str] | None = None,
    ) -> None:
        """Record skill usage events; best-effort inside a savepoint.

        A failure rolls back only the savepoint, never the caller's
        transaction (mirrors the best-effort contract of the evidence
        tracker and security finding writer). Skills named in
        ``detected_via_by_name`` (5.9c) are recorded as ``auto_detected``;
        everything else defaults to ``bound``.
        """
        detected_via_by_name = detected_via_by_name or {}
        try:
            async with self._db.begin_nested():
                for skill in skills:
                    self._db.add(
                        SkillUsageEventModel(
                            workspace_id=workspace_id,
                            agent_id=agent_id,
                            session_id=session_id,
                            skill_id=skill.id,
                            skill_name=skill.name,
                            event_type=event_type,
                            detected_via=detected_via_by_name.get(skill.name, "bound"),
                        )
                    )
                await self._db.flush()
        except Exception:
            logger.warning("Failed to record skill usage event", exc_info=True)
