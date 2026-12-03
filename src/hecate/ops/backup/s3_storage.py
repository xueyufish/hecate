"""S3-compatible backup storage — the ``BACKUP_S3_*`` settings entry point.

Supports AWS S3 and any S3-compatible external storage. Thin settings adapter
over :class:`hecate.core.storage.S3ObjectStorage`; the ``minio`` SDK replaces
the previous dynamic ``boto3`` import, so the repository declares every
dependency it actually uses.
"""

from __future__ import annotations

from hecate.core.config import settings
from hecate.core.storage import resolve_s3_endpoint
from hecate.core.storage.s3 import S3ObjectStorage


class S3BackupStorage(S3ObjectStorage):
    """Backup storage backend using S3-compatible external storage."""

    def __init__(self) -> None:
        endpoint, secure = resolve_s3_endpoint(settings.BACKUP_S3_ENDPOINT)
        super().__init__(
            endpoint=endpoint,
            access_key=settings.BACKUP_S3_ACCESS_KEY,
            secret_key=settings.BACKUP_S3_SECRET_KEY,
            bucket=settings.BACKUP_S3_BUCKET,
            secure=secure,
            region=settings.BACKUP_S3_REGION or None,
            ensure_bucket=True,
        )
