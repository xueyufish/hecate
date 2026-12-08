"""Production evidence capture with persisted provenance (M1-T5a S07).

The runtime's ``EvidenceTracker`` keeps tool-execution captures in memory
for one run; nothing persisted them, so cited evidence never reached a
readable store and the per-principal evidence read boundary had no
production consumer. :class:`PersistingEvidenceTracker` wraps the runtime
tracker (same ``capture`` / ``match_existing`` interface, injected into the
execution context exactly like the in-memory one) and persists EVERY
capture as an ``EvidenceModel`` row in the task's workspace with the
admitted authorization snapshot's ``source_scopes`` stamped into
``provenance`` — trusted sources saved at production write time, so the
evidence read boundary can filter per verified calling principal and
revocation hides the content from the next inference.
"""

from __future__ import annotations

import json
import logging
import uuid
from typing import Any

from hecate_governance.secrets import redact_plaintext_secrets

logger = logging.getLogger(__name__)


class PersistingEvidenceTracker:
    """Persist sanitized evidence with the frozen source scopes before returning."""

    def __init__(
        self,
        inner: Any,
        *,
        session_factory: Any,
        session_id: str | uuid.UUID,
        workspace_id: uuid.UUID,
        source_scopes: list[str],
    ) -> None:
        self._inner = inner
        self._session_factory = session_factory
        self._workspace_id = workspace_id
        self._source_scopes = sorted({str(scope) for scope in source_scopes})
        self.session_id = str(session_id)

    @property
    def source_scopes(self) -> tuple[str, ...]:
        """Source scopes frozen for tool results produced by this run."""
        return tuple(self._source_scopes)

    def match_existing(self, tool_name: str, arguments: dict[str, Any] | None) -> Any:
        if self._inner is None:
            return None
        return self._inner.match_existing(tool_name, arguments)

    async def capture(self, **kwargs: Any) -> Any:
        """Capture one tool result and await its persistence."""
        record = self._inner.capture(**kwargs)
        await self._persist(record)
        return record

    @property
    def records(self) -> list[Any]:
        if self._inner is None:
            return []
        return self._inner.records

    def __len__(self) -> int:
        return len(self._inner) if self._inner is not None else 0

    async def _persist(self, record: Any) -> None:
        if record is None or not getattr(record, "evidence_id", ""):
            return
        from hecate.models.evidence import EvidenceModel

        provenance = dict(record.provenance or {})
        existing = provenance.get("source_scopes")
        merged = sorted(
            {str(scope) for scope in (existing if isinstance(existing, list) else [])} | set(self._source_scopes)
        )
        provenance["source_scopes"] = merged
        try:
            raw_content = redact_plaintext_secrets(record.raw_content)[0]
            if not isinstance(raw_content, str):
                raw_content = json.dumps(raw_content)
            async with self._session_factory() as session:
                session.add(
                    EvidenceModel(
                        id=uuid.UUID(record.evidence_id),
                        session_id=uuid.UUID(self.session_id),
                        workspace_id=self._workspace_id,
                        tool_name=record.tool_name,
                        tool_arguments=redact_plaintext_secrets(dict(record.tool_arguments or {}))[0],
                        raw_content=raw_content,
                        normalized_content=redact_plaintext_secrets(dict(record.normalized_content or {}))[0],
                        is_error=bool(record.is_error),
                        importance=float(record.importance),
                        source_type=record.source_type,
                        provenance=redact_plaintext_secrets(provenance)[0],
                    )
                )
                await session.commit()
        except Exception:
            logger.warning(
                "PersistingEvidenceTracker could not persist evidence for tool '%s'", record.tool_name, exc_info=True
            )
