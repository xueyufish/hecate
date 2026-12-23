"""Tool decision audit event ORM model and Pydantic schemas.

Stores structured tool policy decision events emitted by ToolPolicyPipeline,
ToolAccessPolicy, and SandboxEnforcementRouter. Each event captures the
full decision context: tool name, arguments hash, decision, reason,
policy version, per-layer breakdown, and actor attribution.

The async batch writer (ToolDecisionService) flushes events to this
table every AGENT_ENV_DECISION_BATCH_SIZE events or AGENT_ENV_DECISION_FLUSH_INTERVAL
seconds, whichever comes first.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel as PydanticBase
from pydantic import ConfigDict, Field
from sqlalchemy import DateTime, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import JSON

from hecate.models.base import BaseModel


class ToolDecisionModel(BaseModel):
    """ORM table for structured tool policy decision events.

    Records every policy evaluation in the tool execution pipeline.
    Designed for compliance auditing and the SIEM export pipeline.
    Uses async batch writing to amortize I/O cost.

    The evidence columns (M2-T3) carry the authoritative boundary judgment:
    the chain layer that decided, the floor violation, the policy's own
    decision, the stable rule identifiers, the policy digest, the redacted
    authorization scope basis and input attributes, and the Task/Run/Action
    correlation. Rows written before the evidence schema have empty values
    and ``evidence_schema_version = 0``.
    """

    __tablename__ = "tool_decisions"
    __table_args__ = (
        Index("ix_tool_decision_agent_ts", "agent_id", "timestamp"),
        Index("ix_tool_decision_workspace_ts", "workspace_id", "timestamp"),
        Index("ix_tool_decision_decision_ts", "decision", "timestamp"),
        Index("ix_tool_decision_action_ref", "action_ref"),
    )

    agent_id: Mapped[str] = mapped_column(String(255), nullable=False)
    workspace_id: Mapped[str] = mapped_column(String(255), nullable=False)
    session_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    tool_name: Mapped[str] = mapped_column(String(255), nullable=False)
    arguments_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    decision: Mapped[str] = mapped_column(String(50), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    policy_version: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    on_behalf_of_user: Mapped[str | None] = mapped_column(String(255), nullable=True)
    layer_results: Mapped[list[dict]] = mapped_column(JSON, nullable=False, default=list)
    # Override the timestamp from BaseModel's created_at to use our own
    # indexed field for time-range queries. Time-zone aware: PostgreSQL
    # rejects aware datetimes for ``timestamp without time zone`` columns,
    # and the retention/query bounds are aware UTC values.
    timestamp: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )
    # -- decision evidence (M2-T3) -------------------------------------------
    decision_layer: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    violation: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    policy_decision: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    rule_id: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    rule_ids: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    policy_digest: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    scope_basis: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    input_attributes: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    task_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    run_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    action_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    evidence_schema_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    evidence_origin: Mapped[str] = mapped_column(String(32), nullable=False, default="")

    def __repr__(self) -> str:
        return (
            f"ToolDecisionModel(id={self.id}, agent_id={self.agent_id}, "
            f"tool={self.tool_name}, decision={self.decision})"
        )


# ---------------------------------------------------------------------------
# Pydantic Schemas
# ---------------------------------------------------------------------------


class ToolDecisionReadSchema(PydanticBase):
    """Schema for reading a tool decision event."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    agent_id: str
    workspace_id: str
    session_id: str | None = None
    tool_name: str
    arguments_hash: str
    decision: str
    reason: str
    policy_version: str
    on_behalf_of_user: str | None = None
    layer_results: list[dict] = Field(default_factory=list)
    timestamp: datetime
    decision_layer: str = ""
    violation: str = ""
    policy_decision: str = ""
    rule_id: str = ""
    rule_ids: list[str] = Field(default_factory=list)
    policy_digest: str = ""
    scope_basis: dict[str, Any] | None = None
    input_attributes: dict[str, Any] | None = None
    task_ref: str | None = None
    run_ref: str | None = None
    action_ref: str | None = None
    evidence_schema_version: int = 0
    evidence_origin: str = ""


class ToolDecisionQuerySchema(PydanticBase):
    """Query parameters for filtering tool decision events."""

    agent_id: str | None = None
    workspace_id: str | None = None
    session_id: str | None = None
    decision: str | None = None
    tool_name: str | None = None
    task_ref: str | None = None
    run_ref: str | None = None
    action_ref: str | None = None
    decision_layer: str | None = None
    start: datetime | None = None
    end: datetime | None = None
    limit: int = Field(default=50, ge=1, le=500)
    offset: int = Field(default=0, ge=0)
