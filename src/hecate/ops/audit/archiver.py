"""Audit log archiver for cold storage (MinIO/S3).

Exports audit logs older than a threshold to JSON and uploads them to the
shared object storage (logical name ``audit-archive``). The upload completes
before source records are deleted, so a failed upload keeps the source
records and the failure propagates to the caller.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any

from hecate.core.storage import (
    LOGICAL_AUDIT_ARCHIVE,
    ObjectStorage,
    create_object_storage,
)
from hecate.ops.audit.store import AuditStore

logger = logging.getLogger(__name__)


PAGE_SIZE = 100  # AuditLogQuerySchema caps page_size for API callers; the
# archiver pages through the whole range itself.


def archive_object_key(before_date: datetime) -> str:
    """Object key for the archive exported at ``before_date``.

    Same-day retries overwrite the same key, so the stored archive always
    covers the records about to be deleted.
    """
    return f"audit-{before_date.strftime('%Y%m%d')}.json"


class AuditArchiver:
    """Archive old audit logs to cold object storage.

    Args:
        store: The audit store to read logs from.
        storage: Destination object storage; resolved from the
            ``audit-archive`` logical storage when omitted.
    """

    def __init__(self, store: AuditStore, storage: ObjectStorage | None = None) -> None:
        self._store = store
        self._storage = storage

    async def archive_and_upload(self, before_date: datetime) -> int:
        """Export old logs, upload the archive, then delete the source records.

        Args:
            before_date: Archive logs older than this date.

        Returns:
            Number of logs archived (deleted after a successful upload).

        Raises:
            Exception: If the upload fails; source records are kept in that
                case so no data is lost.
        """
        from hecate.models.audit import AuditLogQuerySchema

        # Export the complete range page by page (the query schema caps
        # page_size) so the persisted archive covers every record this call
        # deletes.
        records: list[Any] = []
        page = 1
        while True:
            filters = AuditLogQuerySchema(
                end_time=before_date,
                page=page,
                page_size=PAGE_SIZE,
            )
            data = await self._store.export("json", filters)
            chunk = json.loads(data) if isinstance(data, str) else json.loads(data.decode())
            records.extend(chunk)
            if len(chunk) < PAGE_SIZE:
                break
            page += 1

        content = json.dumps(records).encode()

        # Upload first: the persisted archive must cover every record this
        # call is about to delete.
        storage = self._get_storage()
        await storage.upload(archive_object_key(before_date), content, content_type="application/json")

        count = await self._store.archive(before_date)
        logger.info("Archived %d audit logs to %s", count, LOGICAL_AUDIT_ARCHIVE)
        return count

    def _get_storage(self) -> ObjectStorage:
        if self._storage is None:
            self._storage = create_object_storage(LOGICAL_AUDIT_ARCHIVE)
        return self._storage
