"""MinIO backup storage — the dedicated ``BACKUP_MINIO_BUCKET`` on the
``MINIO_*`` endpoint, physically isolated from the primary data bucket.

Thin settings adapter over :class:`hecate.core.storage.S3ObjectStorage`.
"""

from __future__ import annotations

from hecate.core.config import settings
from hecate.core.storage import S3ObjectStorage


class MinIOBackupStorage(S3ObjectStorage):
    """Backup storage backend using the MinIO dedicated backup bucket."""

    def __init__(self) -> None:
        super().__init__(
            endpoint=settings.MINIO_URL,
            access_key=settings.MINIO_ACCESS_KEY,
            secret_key=settings.MINIO_SECRET_KEY,
            bucket=settings.BACKUP_MINIO_BUCKET,
            secure=False,
            ensure_bucket=True,
        )
