"""Kill switch freeze state and management audit ORM models (M2-T4).

Two tables back the three-level emergency stop:

- ``KillSwitchFreezeModel`` — the CURRENT freeze state of one target. One
  row per (workspace, target) holds the latest activation and, once an
  operator releases it, the release facts. Every admission and action
  boundary reads this table; it is the authoritative state across service
  processes and worker restarts.
- ``KillSwitchAuditModel`` — the append-only receipt of every management
  operation (activate / release), including idempotent replays and no-op
  outcomes. One row per (workspace, operation id); a replayed operation id
  never writes a second receipt.

All writes go through the execution-domain kill switch service; other
domains must not write these tables.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import DateTime, Enum, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from hecate.models.base import BaseModel


class KillSwitchScope(StrEnum):
    """The three freeze granularities, broadest first."""

    WORKSPACE = "workspace"
    AGENT = "agent"
    DEPLOYMENT = "deployment"


class KillSwitchOperation(StrEnum):
    """One management operation kind."""

    ACTIVATE = "activate"
    RELEASE = "release"


class KillSwitchOutcome(StrEnum):
    """What a management operation actually changed."""

    ACTIVATED = "activated"
    ALREADY_ACTIVE = "already_active"
    RELEASED = "released"
    NOT_FROZEN = "not_frozen"


#: Longest operator reason kept on a freeze or audit row.
REASON_MAX_LENGTH = 1024
#: Longest caller-supplied management operation id.
OPERATION_ID_MAX_LENGTH = 128


def freeze_target(scope: KillSwitchScope, *, agent_id: uuid.UUID | None, deployment_id: uuid.UUID | None) -> str:
    """The stable non-null identity of one freeze target inside a workspace.

    A single string column keeps the one-row-per-target uniqueness exact on
    every dialect (nullable columns would not), and encodes the scope so a
    row can never be read as a different granularity than it was written.
    """

    if scope is KillSwitchScope.WORKSPACE:
        return "workspace"
    if scope is KillSwitchScope.AGENT:
        if agent_id is None:
            raise ValueError("agent scope requires agent_id")
        return f"agent:{agent_id}"
    if deployment_id is None:
        raise ValueError("deployment scope requires deployment_id")
    return f"deployment:{deployment_id}"


class KillSwitchFreezeModel(BaseModel):
    """The current freeze state of one (workspace, target) pair.

    Fields:

    - **workspace_id / scope / target** — the tenant and the frozen scope;
      ``target`` is the non-null identity built by :func:`freeze_target`
      and unique inside the workspace.
    - **agent_id / deployment_id** — the typed target ids (null where the
      scope does not need them), kept as columns so scope queries stay
      indexable.
    - **reason / activated_by / activated_at / activation_id** — why, by
      whom, when and under which management operation the freeze took
      effect.
    - **released_at / released_by / release_reason / release_id** — the
      release facts; ``released_at`` null means the freeze is ACTIVE.
    - **activation_count** — how many distinct activations this target has
      had (releases never delete rows, so the history stays inspectable).
    """

    __tablename__ = "kill_switch_freezes"
    __table_args__ = (
        UniqueConstraint("workspace_id", "target", name="uq_kill_switch_freezes_target"),
        Index("ix_kill_switch_freezes_workspace_active", "workspace_id", "released_at"),
        Index("ix_kill_switch_freezes_agent", "agent_id", "released_at"),
        Index("ix_kill_switch_freezes_deployment", "deployment_id", "released_at"),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    scope: Mapped[KillSwitchScope] = mapped_column(
        Enum(KillSwitchScope, name="kill_switch_scope"),
        nullable=False,
    )
    target: Mapped[str] = mapped_column(String(80), nullable=False)
    agent_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    deployment_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    reason: Mapped[str] = mapped_column(String(REASON_MAX_LENGTH), nullable=False)
    activated_by: Mapped[uuid.UUID] = mapped_column(nullable=False)
    activated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    activation_id: Mapped[str] = mapped_column(String(OPERATION_ID_MAX_LENGTH), nullable=False)
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    released_by: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    release_reason: Mapped[str | None] = mapped_column(String(REASON_MAX_LENGTH), nullable=True)
    release_id: Mapped[str | None] = mapped_column(String(OPERATION_ID_MAX_LENGTH), nullable=True)
    activation_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1)


class KillSwitchAuditModel(BaseModel):
    """One management operation receipt (append-only).

    Fields:

    - **workspace_id / operation_id** — the idempotency identity; a replay
      of the same operation id returns this row and never writes another.
    - **operation / scope / target / agent_id / deployment_id** — what was
      asked and at which granularity.
    - **outcome** — what actually changed (``activated`` / ``already_active``
      / ``released`` / ``not_frozen``); a no-op is recorded as such.
    - **actor_id / reason / request_digest / performed_at** — the verified
      human identity, the stated reason, the request digest that binds the
      operation id to one request, and when the operation was performed.
    """

    __tablename__ = "kill_switch_audits"
    __table_args__ = (
        UniqueConstraint("workspace_id", "operation_id", name="uq_kill_switch_audits_operation"),
        Index("ix_kill_switch_audits_workspace_time", "workspace_id", "performed_at"),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    operation_id: Mapped[str] = mapped_column(String(OPERATION_ID_MAX_LENGTH), nullable=False)
    operation: Mapped[KillSwitchOperation] = mapped_column(
        Enum(KillSwitchOperation, name="kill_switch_operation"),
        nullable=False,
    )
    scope: Mapped[KillSwitchScope] = mapped_column(
        Enum(KillSwitchScope, name="kill_switch_scope"),
        nullable=False,
    )
    target: Mapped[str] = mapped_column(String(80), nullable=False)
    agent_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    deployment_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    outcome: Mapped[KillSwitchOutcome] = mapped_column(
        Enum(KillSwitchOutcome, name="kill_switch_outcome"),
        nullable=False,
    )
    actor_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    reason: Mapped[str] = mapped_column(String(REASON_MAX_LENGTH), nullable=False)
    request_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    performed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
