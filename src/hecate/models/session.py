"""Session ORM model and Pydantic schemas.

Defines the persistence layer and API schemas for sessions, which track the
execution state of an agent within a conversation. Sessions support
interrupt/resume workflows via checkpoints and graph-node tracking.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel as PydanticBase
from pydantic import ConfigDict, Field
from sqlalchemy import ForeignKey, Index, String
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import JSON

from hecate.models.base import BaseModel


class SessionModel(BaseModel):
    """ORM model for sessions — tracks execution state within a conversation.

    Key fields:

    - **status** — session lifecycle state: ``"active"`` (currently running),
      ``"interrupted"`` (paused for human input), ``"completed"`` (finished
      normally), or ``"error"`` (terminated due to failure).
    - **current_node** — the graph node identifier where the session is
      currently paused. Used by the interrupt/resume mechanism to restore
      execution at the correct position in the workflow graph.
    - **checkpoint_id** — UUID pointer to the latest checkpoint snapshot
      for the session (checkpoint persistence is handled in-memory by the
      engine; ``SessionStateMaterializer`` may persist to backing store
      but the ORM row was dropped in 13.4a-7).
    - **metadata_** — SQLAlchemy attribute named ``metadata_`` that maps to
      the database column ``metadata``. The trailing underscore avoids a
      conflict with SQLAlchemy's reserved ``metadata`` attribute on
      ``DeclarativeBase``. The corresponding Pydantic read schema uses
      ``validation_alias="metadata_"`` to map back to the Python attribute
      name ``metadata``.
    """

    __tablename__ = "sessions"

    conversation_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    agent_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="active")
    current_node: Mapped[str | None] = mapped_column(String(100), nullable=True)
    checkpoint_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    metadata_: Mapped[dict] = mapped_column("metadata", JSON, default=dict)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id"),
        nullable=False,
        default=lambda: uuid.UUID("00000000-0000-0000-0000-000000000000"),
    )

    # IM channel provenance (multi-channel-feishu-slack)
    source_channel: Mapped[str | None] = mapped_column(String(32), nullable=True)

    __table_args__ = (
        Index("idx_sessions_agent", "agent_id"),
        Index("idx_sessions_conversation", "conversation_id"),
        Index("idx_sessions_workspace", "workspace_id", "deleted"),
        # Restored with the M1-T3 / C baseline: the channel-filtered listing
        # query for multi-channel provenance.
        Index(
            "idx_sessions_workspace_channel",
            "workspace_id",
            "source_channel",
            "deleted",
        ),
    )


class SessionCreateSchema(PydanticBase):
    """Schema for creating a new session."""

    model_config = ConfigDict(extra="forbid")

    agent_id: uuid.UUID
    conversation_id: uuid.UUID | None = None
    workspace_id: uuid.UUID | None = None


class SessionReadSchema(PydanticBase):
    """Schema for reading session data."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    conversation_id: uuid.UUID | None
    agent_id: uuid.UUID
    status: str
    current_node: str | None
    checkpoint_id: uuid.UUID | None
    workspace_id: uuid.UUID
    source_channel: str | None = None
    metadata: dict = Field(validation_alias="metadata_")
    # Fork lineage (1.3.21②): populated from metadata by the API layer;
    # None for sessions that were not created by a fork.
    parent_session_id: str | None = None
    parent_log_version: int | None = None
    created_at: datetime
    updated_at: datetime
