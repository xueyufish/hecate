"""MinIO bucket backup engine — incremental mirror to backup storage.

Reads the primary data bucket through the shared ``ObjectStorage`` interface
(logical name ``primary-data``) and writes into backup storage the same way,
so object copies never bypass the storage contract.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime

from hecate.core.storage import LOGICAL_PRIMARY_DATA, ObjectStorage, create_object_storage

from .factory import build_backup_path

logger = logging.getLogger(__name__)


@dataclass
class MinIOBackupResult:
    file_count: int = 0
    total_size: int = 0
    prefixes_backed_up: list[str] = field(default_factory=list)


async def backup_minio(
    storage: ObjectStorage,
    timestamp: datetime,
    prefix: str = "",
    source: ObjectStorage | None = None,
) -> MinIOBackupResult:
    """Mirror primary data bucket contents to backup storage.

    Args:
        storage: Backup storage destination (usually injected by callers).
        timestamp: Backup timestamp used in object keys.
        prefix: Optional key prefix to limit the mirror.
        source: Primary data bucket storage; resolved from the
            ``primary-data`` logical storage when omitted.

    Returns:
        MinIOBackupResult with counts; per-object failures are logged and
        skipped, mirroring the historical behavior.
    """
    if source is None:
        source = create_object_storage(LOGICAL_PRIMARY_DATA)

    try:
        objects = await source.list_objects(prefix=prefix)
    except ImportError:
        # The minio SDK (declared in the ``rag`` extra) is not installed in
        # this environment — the historical "mock client" dev fallback.
        logger.warning("minio SDK not installed — skipping primary-data backup")
        return MinIOBackupResult()

    result = MinIOBackupResult(prefixes_backed_up=[prefix] if prefix else ["(all)"])

    for obj in objects:
        try:
            data = await source.download(obj.key)

            backup_path = build_backup_path(timestamp, "minio", obj.key)
            await storage.upload(backup_path, data)

            result.file_count += 1
            result.total_size += len(data)
        except Exception as e:
            logger.error("Failed to back up MinIO object %s: %s", obj.key, e)

    logger.info("MinIO backup complete: %d files, %d bytes", result.file_count, result.total_size)
    return result
