"""Backup engine — PostgreSQL / MinIO / S3 / Qdrant / filesystem.

Twelve files: factory + per-backend drivers (pg_backup, fs_backup,
minio_backup, qdrant_backup, minio_storage, s3_storage) +
orchestrator + scheduler + restore + verification + storage.

All storage backends implement the shared ``hecate.core.storage.ObjectStorage``
interface; ``storage.py`` re-exports it under the historical ``BackupStorage``
name.
"""

from __future__ import annotations
