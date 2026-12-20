"""Workspace-level routing for the chat engine path (step5d, G3).

Resolution order for a tool-driven request:

1. The existing session's recorded execution path (including direct sessions held for review).
2. The Deep Agents workspace rollout for new tool-driven sessions.
3. The retained controller execution engine.

The historical engine flag and workspace targeting remain readable for
non-tool routing and rollout records; new platform tool calls always use
the shared execution entry.

Session affinity rides on the session row's metadata: the first tool
loop of a session records the resolved path, and continuations
(``session_resume``, follow-up turns) reuse that record instead of
re-resolving, so an in-flight conversation never switches path mid-way.
Every override change is written to the audit log as a rollout record.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from hecate_runtime.errors import ExecutionStoppedError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.core.config import settings

logger = logging.getLogger(__name__)

CHAT_ENGINE_FLAG_KEY = "chat_tool_loop_engine_enabled"
CHAT_ENGINE_ROLLOUT_ACTION = "CHAT_ENGINE_ROLLOUT_CHANGED"
SESSION_PATH_METADATA_KEY = "chat_execution_path"
LEGACY_HISTORY_METADATA_KEY = "chat_legacy_history"
LEGACY_HISTORY_NEEDS_REVIEW = "needs_review"

PATH_ENGINE = "engine"
PATH_DIRECT = "direct"
PATH_HARNESS = "harness"
_SESSION_PATHS = (PATH_ENGINE, PATH_DIRECT, PATH_HARNESS)


async def resolve_chat_engine_path(
    db: AsyncSession,
    workspace_id: uuid.UUID | None,
    *,
    session_path: str | None = None,
    tool_driven: bool = False,
) -> str:
    """Resolve the effective chat execution path for one request.

    ``session_path`` (when recorded on the session) wins: an existing
    conversation keeps its established path regardless of flag changes.
    New tool-driven sessions can opt in to the workspace harness rollout.
    """
    if session_path is not None and session_path in _SESSION_PATHS:
        return session_path
    if tool_driven:
        from hecate.core.composition.harness import resolve_harness_enabled

        if await resolve_harness_enabled(db, workspace_id):
            return PATH_HARNESS
        # G3: the retained controller is the compatibility backend for
        # new tool sessions when the harness migration gate is closed.
        return PATH_ENGINE
    if db is not None and workspace_id is not None:
        override = await _workspace_override(db, workspace_id)
        if override is not None:
            return PATH_ENGINE if override else PATH_DIRECT
    return PATH_ENGINE if settings.CHAT_TOOL_LOOP_ENGINE_ENABLED else PATH_DIRECT


async def _workspace_override(db: AsyncSession, workspace_id: uuid.UUID) -> bool | None:
    """Read the workspace-level override from the feature-flag row.

    Returns ``None`` when no workspace targeting exists, so the caller
    falls through to the global setting.
    """
    from hecate.models.feature_flag import FeatureFlagModel

    row = await db.execute(select(FeatureFlagModel).where(FeatureFlagModel.key == CHAT_ENGINE_FLAG_KEY))
    flag = row.scalar_one_or_none()
    if flag is None or flag.status != "active" or not flag.enabled:
        return None
    rules = flag.targeting_rules or {}
    allowlist = rules.get("tenant_allowlist")
    if allowlist:
        return str(workspace_id) in allowlist
    return True


class SessionPathAccessError(ValueError):
    """A supplied session cannot be used by the resolved chat principal."""


async def read_session_path(
    db: AsyncSession,
    session_id: uuid.UUID | str | None,
    *,
    workspace_id: uuid.UUID | None = None,
    agent_id: uuid.UUID | None = None,
) -> str | None:
    """Read the session's recorded execution path (None when unrecorded)."""
    if db is None or session_id is None:
        return None
    from hecate.models.session import SessionModel

    sid = session_id if isinstance(session_id, uuid.UUID) else uuid.UUID(str(session_id))
    session = await db.get(SessionModel, sid)
    if session is None or (session.deleted and workspace_id is None and agent_id is None):
        return None
    if (
        session.deleted
        or (workspace_id is not None and session.workspace_id != workspace_id)
        or (agent_id is not None and session.agent_id != agent_id)
    ):
        raise SessionPathAccessError("session is unavailable in the resolved workspace and agent")
    metadata = session.metadata_ or {}
    if metadata.get(LEGACY_HISTORY_METADATA_KEY) == LEGACY_HISTORY_NEEDS_REVIEW:
        return PATH_DIRECT
    recorded = metadata.get(SESSION_PATH_METADATA_KEY)
    return recorded if recorded in _SESSION_PATHS else None


async def require_verified_chat_history(
    db: AsyncSession,
    session_id: uuid.UUID,
    *,
    workspace_id: uuid.UUID | None,
    agent_id: uuid.UUID | None,
    registry_session_factory: Any | None = None,
) -> None:
    """Refuse execution of a recorded legacy session without authoritative complete history.

    Legacy action claims only retain hashed, per-invocation keys. Neither
    a supplied transcript nor matching individual receipts establish that all
    previous calls are present. The server-owned session path therefore stays
    an unconditional review barrier. Persist the reason on the same session
    for operators, without changing its historical routing or action claims.
    The entry's registry factory commits this fact before the refusal is
    raised; closing or rolling back the caller's session cannot erase it.
    """
    from hecate.models.session import SessionModel

    candidate = await db.get(SessionModel, session_id)
    if candidate is None or not _requires_legacy_chat_review(candidate.metadata_):
        # New and engine/harness sessions have no review fact to persist;
        # an unavailable registry must not change their fail-open correlation.
        return

    blocked = False
    if registry_session_factory is not None:
        async with registry_session_factory() as session, session.begin():
            blocked = await _mark_legacy_chat_history(session, session_id, workspace_id=workspace_id, agent_id=agent_id)

    # Explicit legacy transaction mode, or a caller-local row not yet visible
    # to the registry. It still blocks execution without committing caller work.
    if not blocked:
        blocked = await _mark_legacy_chat_history(db, session_id, workspace_id=workspace_id, agent_id=agent_id)
    if blocked:
        raise ExecutionStoppedError(
            LEGACY_HISTORY_NEEDS_REVIEW,
            "historical direct session has no verified complete server-side tool history",
        )


def _requires_legacy_chat_review(metadata: dict[str, Any] | None) -> bool:
    values = metadata or {}
    return (
        values.get(SESSION_PATH_METADATA_KEY) == PATH_DIRECT
        or values.get(LEGACY_HISTORY_METADATA_KEY) == LEGACY_HISTORY_NEEDS_REVIEW
    )


async def _mark_legacy_chat_history(
    db: AsyncSession,
    session_id: uuid.UUID,
    *,
    workspace_id: uuid.UUID | None,
    agent_id: uuid.UUID | None,
) -> bool:
    from hecate.models.session import SessionModel

    session = await db.get(SessionModel, session_id)
    if session is None or not _requires_legacy_chat_review(session.metadata_):
        return False

    # Serialize the first review write, then recheck scope on the current row.
    # This lock exists only for a stopped legacy request, never for model work.
    await db.refresh(session, with_for_update=True)
    if session.deleted or workspace_id != session.workspace_id or agent_id != session.agent_id:
        raise SessionPathAccessError("session is unavailable in the resolved workspace and agent")
    metadata = session.metadata_ or {}
    if metadata.get(LEGACY_HISTORY_METADATA_KEY) != LEGACY_HISTORY_NEEDS_REVIEW:
        session.metadata_ = {**metadata, LEGACY_HISTORY_METADATA_KEY: LEGACY_HISTORY_NEEDS_REVIEW}
        await db.flush()
    return True


async def record_session_path(db: AsyncSession, session_id: uuid.UUID | str | None, path: str) -> bool:
    """Record the resolved path on the session (first tool loop only).

    Best-effort: sessions without a row (raw chat requests without a
    session id kept by the client) simply do not record, and the next
    request re-resolves. Never raises.
    """
    if db is None or session_id is None or path not in _SESSION_PATHS:
        return False
    from hecate.models.session import SessionModel

    try:
        sid = session_id if isinstance(session_id, uuid.UUID) else uuid.UUID(str(session_id))
        session = await db.get(SessionModel, sid)
        if session is None or session.deleted:
            return False
        metadata = dict(session.metadata_ or {})
        if (
            metadata.get(SESSION_PATH_METADATA_KEY) in _SESSION_PATHS
            or metadata.get(LEGACY_HISTORY_METADATA_KEY) == LEGACY_HISTORY_NEEDS_REVIEW
        ):
            return False
        metadata[SESSION_PATH_METADATA_KEY] = path
        session.metadata_ = metadata
        await db.flush()
        return True
    except Exception:  # noqa: BLE001 — affinity recording must not break execution
        logger.warning("Session path recording failed for session %s", session_id, exc_info=True)
        return False


async def record_rollout_change(
    db: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    actor_id: uuid.UUID | None,
    old_value: Any,
    new_value: Any,
) -> None:
    """Write the rollout audit record for an override change.

    Best-effort by contract: the flag change itself must not fail
    because the audit write did, but a missing record is logged.
    """
    from hecate.execution.registry_support import registry_audit

    try:
        await registry_audit(
            db,
            workspace_id=workspace_id,
            actor=actor_id,
            action=CHAT_ENGINE_ROLLOUT_ACTION,
            resource_type="feature_flag",
            resource_id=None,
            detail={"old_value": str(old_value), "new_value": str(new_value)},
        )
    except Exception:  # noqa: BLE001
        logger.warning("Rollout record for %s failed (workspace %s)", CHAT_ENGINE_FLAG_KEY, workspace_id, exc_info=True)
