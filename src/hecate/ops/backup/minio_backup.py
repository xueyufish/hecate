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
        Counts for the successfully copied scope.

    Raises:
        Exception: When the source cannot be read or the destination cannot be written.
    """
    if source is None:
        source = create_object_storage(LOGICAL_PRIMARY_DATA)

    result = MinIOBackupResult(prefixes_backed_up=[prefix] if prefix else ["(all)"])
    for obj in await source.list_objects(prefix=prefix):
        data = await source.download(obj.key)
        await storage.upload(build_backup_path(timestamp, "minio", obj.key), data)
        result.file_count += 1
        result.total_size += len(data)

    logger.info("MinIO backup complete: %d files, %d bytes", result.file_count, result.total_size)
    return result
