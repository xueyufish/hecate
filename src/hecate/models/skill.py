"""Skill ORM model and Pydantic schemas.

Defines the persistence layer and API schemas for skills — reusable
instruction sets that extend an agent's capabilities. Each skill stores
the content of a SKILL.md file along with associated tools and metadata.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel as PydanticBase
from pydantic import ConfigDict, Field, field_validator, model_validator
from sqlalchemy import JSON, Boolean, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from hecate.models.base import BaseModel


class SkillModel(BaseModel):
    """ORM model for skills — stores SKILL.md instructions and associated resources.

    Key fields:

    - **source** — origin of the skill: ``"system"`` (built-in, shipped with
      Hecate), ``"user"`` (created by an end-user), or ``"project"``
      (project-level, shared across agents in a workspace).
    - **instructions** — the main skill content, typically the full text of
      a ``SKILL.md`` file that defines the skill's behaviour and prompts.
    - **allowed_tools** — list of tool names this skill is permitted to
      invoke at runtime.
    - **metadata_** — SQLAlchemy attribute ``metadata_`` mapping to column
      ``metadata`` (see :class:`SessionModel` for the alias rationale).
    - **scripts** — associated executable scripts referenced by the skill.
    - **references** — supplementary reference materials (URLs, document
      IDs, etc.).
    - **max_tokens** — token budget for the skill's instructions when
      injected into the agent context.
    - **auto_load** — if ``True``, the skill is automatically injected into
      the agent's system prompt at session start, without requiring
      explicit user selection.
    - **provider** — registry classification for rank precedence:
      ``"bundled"`` / ``"user"`` / ``"project"`` (``"custom"`` reserved);
      ``None`` for plugin-sourced rows, which stay outside rank competition.
    - **trust_tier** — ``"official"`` / ``"trusted"`` / ``"community"``;
      platform-managed, not client-settable on workspace-scoped APIs.
    - **model_invocable** / **user_invocable** — invocation-policy flags:
      ``model_invocable=False`` hides the skill from every model-visible
      surface (L1 catalog, on-demand loads); ``user_invocable=False``
      removes it from user-facing explicit-invocation surfaces.
    - **content_hash** — sha256 over the same content-field set used by
      agent-version reference manifests (name, instructions, allowed
      tools, scripts, references); recomputed on content changes.
    """

    __tablename__ = "skills"

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id"),
        nullable=False,
        default=uuid.UUID("00000000-0000-0000-0000-000000000000"),
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str] = mapped_column(nullable=False)
    source: Mapped[str] = mapped_column(String(20), nullable=False)
    instructions: Mapped[str] = mapped_column(nullable=False)
    allowed_tools: Mapped[list] = mapped_column(JSON, default=list)
    metadata_: Mapped[dict] = mapped_column("metadata", JSON, default=dict)
    scripts: Mapped[list] = mapped_column(JSON, default=list)
    references: Mapped[list] = mapped_column(JSON, default=list)
    max_tokens: Mapped[int] = mapped_column(Integer, default=2000)
    auto_load: Mapped[bool] = mapped_column(Boolean, default=False)
    origin: Mapped[str | None] = mapped_column(String(1024), nullable=True, default=None)
    plugin_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("plugins.id", ondelete="CASCADE"), nullable=True, default=None
    )
    # Provider registry (5.9-enh): classification for rank precedence and
    # governance. NULL for plugin-sourced rows (outside rank competition) —
    # see hecate.tools.skill.provider_registry for the derivation rules.
    provider: Mapped[str | None] = mapped_column(String(20), nullable=True, default=None)
    trust_tier: Mapped[str] = mapped_column(String(20), nullable=False, default="community")
    model_invocable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    user_invocable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    content_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, default=None)
    # Dependency declaration (5.9e): list of {name, provider?} entries pointing
    # to other skills in the same workspace. NULL treated as [] — validated at
    # authoring time (missing dep / cycle / cross-source) and pinned in agent
    # version ref-manifest at bind time.
    requires: Mapped[list | None] = mapped_column(JSON, nullable=True, default=list)
    # Learned-skill provenance (self-evolution loop): populated only when
    # source == "learned" and the skill was published from a reviewed candidate.
    learned_run_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True, default=None)
    failure_category: Mapped[str | None] = mapped_column(String(50), nullable=True, default=None)

    __table_args__ = (
        Index(
            "idx_skills_ws_name_provider",
            "workspace_id",
            "name",
            "provider",
            "deleted",
            "deleted_at",
            unique=True,
        ),
        Index(
            "idx_skills_ws_name_unranked",
            "workspace_id",
            "name",
            "deleted",
            "deleted_at",
            unique=True,
            postgresql_where=text("provider IS NULL"),
            sqlite_where=text("provider IS NULL"),
        ),
    )


class SkillCreateSchema(PydanticBase):
    """Schema for creating a new skill."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=255, pattern=r"^[a-z][a-z0-9-]*$")
    description: str
    source: str = Field(..., pattern="^(system|user|project|plugin)$")
    instructions: str

    @field_validator("source")
    @classmethod
    def _reject_plugin_source(cls, v: str) -> str:
        """``plugin`` is reserved for the ingestion pipeline, not manual creation."""
        if v == "plugin":
            msg = "source 'plugin' is reserved for package ingestion"
            raise ValueError(msg)
        return v

    allowed_tools: list = Field(default_factory=list)
    metadata: dict = Field(default_factory=dict)
    scripts: list = Field(default_factory=list)
    references: list = Field(default_factory=list)
    max_tokens: int = 2000
    auto_load: bool = False
    model_invocable: bool = True
    user_invocable: bool = True
    # Dependency declaration (5.9e): list of {name, provider?} entries.
    # Validated post-construction by dependency_validator.validate_requires
    # (graph check, cycle, cross-source) — the schema here only enforces the
    # shape, not the workspace-existence / cycle semantics.
    requires: list = Field(default_factory=list)

    @model_validator(mode="after")
    def _auto_load_requires_model_visibility(self) -> SkillCreateSchema:
        if self.auto_load and not self.model_invocable:
            msg = "auto_load requires model_invocable=true"
            raise ValueError(msg)
        return self


class SkillUpdateSchema(PydanticBase):
    """Schema for updating an existing skill. All fields are optional."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(None, min_length=1, max_length=255, pattern=r"^[a-z][a-z0-9-]*$")
    description: str | None = None
    instructions: str | None = None
    allowed_tools: list | None = None
    metadata: dict | None = None
    scripts: list | None = None
    references: list | None = None
    max_tokens: int | None = None
    auto_load: bool | None = None
    model_invocable: bool | None = None
    user_invocable: bool | None = None
    # Dependency declaration (5.9e): absent means "do not modify the column"
    # (allows partial updates to leave requires as-is). Validation runs in
    # the API layer when this field is supplied.
    requires: list | None = None

    @model_validator(mode="after")
    def _auto_load_requires_model_visibility(self) -> SkillUpdateSchema:
        if self.auto_load and self.model_invocable is False:
            msg = "auto_load requires model_invocable=true"
            raise ValueError(msg)
        return self


class SkillReadSchema(PydanticBase):
    """Schema for reading skill data."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    workspace_id: uuid.UUID
    name: str
    description: str
    source: str
    instructions: str
    allowed_tools: list
    metadata: dict = Field(validation_alias="metadata_")
    scripts: list
    references: list
    max_tokens: int
    auto_load: bool
    origin: str | None = None
    plugin_id: uuid.UUID | None = None
    provider: str | None = None
    trust_tier: str = "community"
    model_invocable: bool = True
    user_invocable: bool = True
    content_hash: str | None = None
    requires: list = Field(default_factory=list)
    learned_run_id: uuid.UUID | None = None
    failure_category: str | None = None
    created_at: datetime
    updated_at: datetime

    @field_validator("requires", mode="before")
    @classmethod
    def _coerce_requires_none(cls, v: Any) -> Any:
        """Treat ``None`` as the empty list when reading from legacy rows.

        Pre-5.9e rows carry ``requires=NULL``; the new contract is
        ``requires=[]``. Accept either so existing snapshots still
        serialize cleanly.
        """
        return [] if v is None else v

    deleted: bool | None = False
    deleted_at: datetime | None


class ControllerSkillCatalogModel(BaseModel):
    """Frozen skill catalog for one explicitly enabled controller task.

    Written once before the task's first model call; every later dispatch
    of the same task reuses the row verbatim, so a worker restart, an
    action recovery or a human-input wake can never silently swap the
    task's skill surface. The row carries the RENDERED catalog (the exact
    text injected into the harness, post budget), the advertised L2
    membership, the per-skill version pins, full content snapshots for
    resources without an immutable version, and a digest over the frozen
    payload — binding what actually reached the model input, not just the
    five-field version hash.
    """

    __tablename__ = "controller_skill_catalogs"

    task_id: Mapped[uuid.UUID] = mapped_column(nullable=False, unique=True)
    workspace_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    agent_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    agent_version_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    # The exact rendered <skills> block (L1 catalog + auto_load blocks)
    # injected into the harness, after budget enforcement.
    catalog_rendered: Mapped[str] = mapped_column(Text, nullable=False)
    # Names the task may load through load_skill (L1 advertised members
    # including discovery hits); auto_load skills are injected wholesale.
    advertised_names: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    # Pinned resource identity, rendered L2 bytes, content and version digest.
    pins: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # Exact resource identity and rendered content for resources without an
    # explicit version pin; live governance is checked independently.
    unversioned_snapshots: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    budgets: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
