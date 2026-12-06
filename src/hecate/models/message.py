"""Message ORM model.

One row per chat message inside a conversation. The table predates the
module layout — it was created by the original baseline chain's
``000_base`` and is consumed by the workspace backup / restore surface —
and the M1-T3 / C baseline keeps it with the standard :class:`BaseModel`
soft-delete columns.

Note: ``conversation_id`` intentionally carries no database-level foreign
key — the historical chain never declared one, and conversation deletion is
governed by the application layer.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import ForeignKey, Index, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import JSON

from hecate.models.base import BaseModel


class MessageModel(BaseModel):
    """ORM model for chat messages — one row per turn in a conversation.

    Key fields:

    - **conversation_id** — the conversation this message belongs to.
    - **role** — ``user``, ``assistant``, ``system``, or ``tool``.
    - **content** — the message text.
    - **tool_calls** / **tool_call_id** — tool-use bookkeeping for assistant
      tool-call turns.
    """

    __tablename__ = "messages"

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id"),
        server_default=text("'00000000-0000-0000-0000-000000000000'"),
    )
    conversation_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    role: Mapped[str] = mapped_column(String(20), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    tool_calls: Mapped[list | None] = mapped_column(JSON, nullable=True)
    tool_call_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    metadata_: Mapped[dict[str, Any] | None] = mapped_column("metadata", JSON, server_default=text("'{}'"))
    source_channel: Mapped[str | None] = mapped_column(String(32))

    __table_args__ = (
        Index("idx_messages_conversation", "conversation_id", "created_at"),
        Index("idx_messages_workspace", "workspace_id", "deleted"),
        Index("idx_messages_source_channel", "workspace_id", "source_channel", "deleted"),
    )
