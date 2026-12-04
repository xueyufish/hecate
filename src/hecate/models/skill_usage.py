"""Skill usage event ORM model.

One skill usage observation (L1 catalog served / L2 content loaded),
written best-effort by the SkillLoader. This is the retained Skill
domain's fact table: it powers the effect-feedback statistics (trigger
counts, per-skill session quality comparison) and the 5.9c
discovery-provenance split (bound vs auto_detected loads).

Migrated out of the retired evolution module (M1-T3 / B) without any
schema change — the table name ``skill_usage_events`` and the event
behavior are unchanged, so existing rows and readers keep working.
"""

from __future__ import annotations

import uuid

from sqlalchemy import Index, String
from sqlalchemy.orm import Mapped, mapped_column

from hecate.models.base import BaseModel


class SkillUsageEventModel(BaseModel):
    """One skill usage observation (L1 catalog served / L2 content loaded).

    Written best-effort by the SkillLoader; powers the effect-feedback
    statistics (trigger counts, per-skill session quality comparison) and
    the 5.9c discovery-provenance split (bound vs auto_detected loads).
    """

    __tablename__ = "skill_usage_events"

    workspace_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    agent_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True, default=None)
    session_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True, default=None)
    skill_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True, default=None)
    skill_name: Mapped[str] = mapped_column(String(255), nullable=False)
    event_type: Mapped[str] = mapped_column(String(20), nullable=False)
    # 5.9c: "bound" (explicit binding or auto_load path) / "auto_detected"
    # (discovered pool). NULL on pre-5.9c rows is read as "bound".
    detected_via: Mapped[str | None] = mapped_column(String(20), nullable=True, default=None)

    __table_args__ = (Index("idx_skill_usage_workspace_skill", "workspace_id", "skill_name", "created_at"),)
