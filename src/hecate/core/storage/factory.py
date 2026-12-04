"""Resolve logical storage names to concrete object storage adapters.

A logical storage name maps settings to a real bucket or root directory.
Callers pass the name plus an object key to address an object; tenant
authorization, resource ownership, and publishing object references remain
the business layer's responsibility.
"""

from __future__ import annotations

from dataclasses import dataclass

from hecate.core.config import settings

from .base import ObjectStorage
from .s3 import S3ObjectStorage

# Logical storage names.
LOGICAL_BACKUP = "backup"  # Backup artifacts and manifests (BACKUP_* settings)
LOGICAL_PRIMARY_DATA = "primary-data"  # Business originals (MINIO_BUCKET)
LOGICAL_AUDIT_ARCHIVE = "audit-archive"  # Cold audit log archives (AUDIT_ARCHIVE_BUCKET)
LOGICAL_SKILL_PACKAGES = "skill-packages"  # Published skill-version packages (SKILL_PACKAGES_BUCKET)

AWS_S3_ENDPOINT = "s3.amazonaws.com"


def resolve_s3_endpoint(endpoint: str) -> tuple[str, bool]:
    """Split a ``BACKUP_S3_ENDPOINT``-style value into (host, secure).

    Empty resolves to AWS S3 over HTTPS. A scheme prefix selects the security
    mode; a bare host defaults to HTTPS, matching the previous boto3 behavior
    where ``endpoint_url`` without a scheme used TLS.
    """
    if not endpoint:
        return AWS_S3_ENDPOINT, True
    if endpoint.startswith("https://"):
        return endpoint[len("https://") :], True
    if endpoint.startswith("http://"):
        return endpoint[len("http://") :], False
    return endpoint, True


@dataclass(frozen=True)
class ResolvedStorageConfig:
    """Concrete connection parameters for one logical storage."""

    endpoint: str
    secure: bool
    access_key: str
    secret_key: str
    bucket: str
    region: str | None
    ensure_bucket: bool


def resolve_logical_storage(logical_name: str) -> ResolvedStorageConfig:
    """Map a logical storage name to connection parameters from settings."""
    if logical_name == LOGICAL_BACKUP:
        storage_type = settings.BACKUP_STORAGE_TYPE
        if storage_type == "s3":
            endpoint, secure = resolve_s3_endpoint(settings.BACKUP_S3_ENDPOINT)
            return ResolvedStorageConfig(
                endpoint=endpoint,
                secure=secure,
                access_key=settings.BACKUP_S3_ACCESS_KEY,
                secret_key=settings.BACKUP_S3_SECRET_KEY,
                bucket=settings.BACKUP_S3_BUCKET,
                region=settings.BACKUP_S3_REGION or None,
                ensure_bucket=True,
            )
        if storage_type == "minio":
            return ResolvedStorageConfig(
                endpoint=settings.MINIO_URL,
                secure=False,
                access_key=settings.MINIO_ACCESS_KEY,
                secret_key=settings.MINIO_SECRET_KEY,
                bucket=settings.BACKUP_MINIO_BUCKET,
                region=None,
                ensure_bucket=True,
            )
        raise ValueError(f"Unknown BACKUP_STORAGE_TYPE: {storage_type}")
    if logical_name == LOGICAL_PRIMARY_DATA:
        return ResolvedStorageConfig(
            endpoint=settings.MINIO_URL,
            secure=False,
            access_key=settings.MINIO_ACCESS_KEY,
            secret_key=settings.MINIO_SECRET_KEY,
            bucket=settings.MINIO_BUCKET,
            region=None,
            ensure_bucket=True,
        )
    if logical_name == LOGICAL_AUDIT_ARCHIVE:
        return ResolvedStorageConfig(
            endpoint=settings.MINIO_URL,
            secure=False,
            access_key=settings.MINIO_ACCESS_KEY,
            secret_key=settings.MINIO_SECRET_KEY,
            bucket=settings.AUDIT_ARCHIVE_BUCKET,
            region=None,
            ensure_bucket=True,
        )
    if logical_name == LOGICAL_SKILL_PACKAGES:
        return ResolvedStorageConfig(
            endpoint=settings.MINIO_URL,
            secure=False,
            access_key=settings.MINIO_ACCESS_KEY,
            secret_key=settings.MINIO_SECRET_KEY,
            bucket=settings.SKILL_PACKAGES_BUCKET,
            region=None,
            ensure_bucket=True,
        )
    raise ValueError(f"Unknown logical storage name: {logical_name}")


def create_object_storage(logical_name: str) -> ObjectStorage:
    """Create the object storage adapter for a logical storage name."""
    config = resolve_logical_storage(logical_name)
    return S3ObjectStorage(
        endpoint=config.endpoint,
        access_key=config.access_key,
        secret_key=config.secret_key,
        bucket=config.bucket,
        secure=config.secure,
        region=config.region,
        ensure_bucket=config.ensure_bucket,
    )
