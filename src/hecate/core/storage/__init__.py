"""Shared object storage contract and adapters.

``ObjectStorage`` is the single async interface consumed by backups, knowledge
originals, and audit archives. Implementations: in-memory (explicit
injection), local filesystem, and S3-compatible (MinIO / AWS S3) via the
``minio`` SDK.
"""

from __future__ import annotations

from .base import DEFAULT_CONTENT_TYPE, ObjectMetadata, ObjectNotFoundError, ObjectStorage
from .factory import (
    AWS_S3_ENDPOINT,
    LOGICAL_AUDIT_ARCHIVE,
    LOGICAL_BACKUP,
    LOGICAL_PRIMARY_DATA,
    LOGICAL_SKILL_PACKAGES,
    ResolvedStorageConfig,
    create_object_storage,
    resolve_logical_storage,
    resolve_s3_endpoint,
)
from .local import LocalFileObjectStorage
from .memory import InMemoryObjectStorage
from .s3 import S3ObjectStorage

__all__ = [
    "AWS_S3_ENDPOINT",
    "DEFAULT_CONTENT_TYPE",
    "LOGICAL_AUDIT_ARCHIVE",
    "LOGICAL_BACKUP",
    "LOGICAL_PRIMARY_DATA",
    "LOGICAL_SKILL_PACKAGES",
    "ObjectMetadata",
    "ObjectNotFoundError",
    "ObjectStorage",
    "InMemoryObjectStorage",
    "LocalFileObjectStorage",
    "ResolvedStorageConfig",
    "S3ObjectStorage",
    "create_object_storage",
    "resolve_logical_storage",
    "resolve_s3_endpoint",
]
