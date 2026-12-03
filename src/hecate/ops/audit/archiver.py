"""Persist audit snapshots in cold storage before deleting their source rows."""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from datetime import datetime

from hecate.core.storage import LOGICAL_AUDIT_ARCHIVE, ObjectStorage, create_object_storage
from hecate.models.audit import AuditLogQuerySchema
from hecate.ops.audit.store import AuditStore

logger = logging.getLogger(__name__)


def archive_object_key(before_date: datetime, content: bytes) -> str:
    """Return a stable key for this snapshot without replacing earlier archives."""
    digest = hashlib.sha256(content).hexdigest()
    return f"audit-{before_date:%Y%m%d}-{digest}.json"


class AuditArchiver:
    """Archive old audit logs to cold object storage."""

    def __init__(self, store: AuditStore, storage: ObjectStorage | None = None) -> None:
        self._store = store
        self._storage = storage

    async def archive_and_upload(self, before_date: datetime) -> int:
        """Persist a snapshot, then delete only the source rows in that snapshot."""
        filters = AuditLogQuerySchema(end_time=before_date, page=1, page_size=100)
        data = await self._store.export("json", filters)
        content = data.encode() if isinstance(data, str) else data
        ids = [uuid.UUID(record["id"]) for record in json.loads(content)]
        if not ids:
            return 0

        storage = self._storage
        if storage is None:
            storage = create_object_storage(LOGICAL_AUDIT_ARCHIVE)
            self._storage = storage
        await storage.upload(archive_object_key(before_date, content), content, content_type="application/json")
        count = await self._store.delete_archived(ids, before_date)
        logger.info("Archived %d audit logs to %s", count, LOGICAL_AUDIT_ARCHIVE)
        return count
