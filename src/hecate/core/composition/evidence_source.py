"""Evidence-source wiring for the runtime context chain (M1-T5a S07).

Registers the platform adapter the runtime ``EvidencePrefetchProcessor``
consults for cited-evidence injection: persisted ``EvidenceModel`` rows of
the workspace, filtered FAIL-CLOSED by the caller's currently granted
source scopes (classified rows require every source scope to be granted;
unclassified rows are withheld).
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

logger = logging.getLogger(__name__)


def workspace_evidence_source(session_factory: Any) -> Any:
    """Build the workspace evidence source bound to one session factory.

    The composition root binds the global async session factory; tests bind
    their hermetic harness factory. Rows are filtered FAIL-CLOSED by the
    caller's currently granted source scopes (classified rows require every
    source scope to be granted; unclassified rows have no shareable source scope).
    """

    async def source(
        workspace_id: str, _session_id: str, allowed_source_scopes: list[str] | None
    ) -> list[dict[str, str]]:
        from sqlalchemy import select

        from hecate.models.evidence import EvidenceModel

        granted = {str(scope) for scope in allowed_source_scopes or ()}
        stmt = (
            select(EvidenceModel)
            .where(
                EvidenceModel.workspace_id == uuid.UUID(str(workspace_id)),
                ~EvidenceModel.deleted,
            )
            .order_by(EvidenceModel.created_at.desc())
            .limit(20)
        )
        async with session_factory() as session:
            rows = (await session.scalars(stmt)).all()

        entries: list[dict[str, str]] = []
        for row in rows:
            provenance = row.provenance if isinstance(row.provenance, dict) else {}
            item_scopes = provenance.get("source_scopes")
            if (
                not isinstance(item_scopes, list)
                or not item_scopes
                or any(not isinstance(scope, str) or scope not in granted for scope in item_scopes)
            ):
                continue
            content = (row.normalized_content or {}).get("text") or row.raw_content or ""
            if content:
                entries.append({"tool_name": row.tool_name, "content": content[:600]})
        return entries

    return source


def register_runtime_evidence_source() -> None:
    """Wire the workspace evidence source into the runtime context chain."""
    from hecate_runtime.evidence_source import register_evidence_source

    from hecate.core.database import async_session_factory

    register_evidence_source(workspace_evidence_source(async_session_factory))
    logger.info("Runtime evidence source registered (M1-T5a)")
