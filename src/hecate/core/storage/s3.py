"""S3-compatible object storage backed by the ``minio`` SDK.

One implementation serves both configured entry points: a MinIO endpoint
(``MINIO_*`` settings) and S3-compatible external storage (``BACKUP_S3_*``
settings, AWS S3 included via ``s3.amazonaws.com``). The ``minio`` package is
declared in the ``rag`` optional dependency group and imported lazily, so this
module stays importable when the SDK is not installed.
"""

from __future__ import annotations

import asyncio
import io
import logging

from .base import DEFAULT_CONTENT_TYPE, ObjectMetadata, ObjectNotFoundError, ObjectStorage

logger = logging.getLogger(__name__)

# minio reports absent objects with these S3 error codes; anything else
# (auth, connection, timeout, configuration) propagates to the caller.
MISSING_S3_ERROR_CODES = frozenset({"NoSuchKey", "NoSuchBucket"})


def is_missing_object_error(exc: Exception) -> bool:
    """Return True when ``exc`` is the backend's "object absent" error.

    Matched by attribute instead of ``isinstance`` so the module works without
    the SDK installed and tests can stand in with stub errors carrying the
    same ``code`` attribute as ``minio.error.S3Error``.
    """
    return getattr(exc, "code", None) in MISSING_S3_ERROR_CODES


class S3ObjectStorage(ObjectStorage):
    """Object storage on an S3-compatible endpoint (MinIO or AWS S3)."""

    def __init__(
        self,
        *,
        endpoint: str,
        access_key: str,
        secret_key: str,
        bucket: str,
        secure: bool = False,
        region: str | None = None,
        ensure_bucket: bool = False,
    ) -> None:
        self._endpoint = endpoint
        self._access_key = access_key
        self._secret_key = secret_key
        self._bucket = bucket
        self._secure = secure
        self._region = region
        self._ensure_bucket = ensure_bucket
        self._client = None  # lazily created minio.Minio

    def _get_client(self):
        if self._client is None:
            from minio import Minio

            self._client = Minio(
                self._endpoint,
                access_key=self._access_key,
                secret_key=self._secret_key,
                secure=self._secure,
                region=self._region,
            )
            if self._ensure_bucket:
                self._ensure_bucket_exists()
        return self._client

    def _ensure_bucket_exists(self) -> None:
        try:
            if not self._client.bucket_exists(self._bucket):
                self._client.make_bucket(self._bucket)
                logger.info("Created object storage bucket: %s", self._bucket)
        except Exception as e:
            logger.warning("Could not ensure bucket %s: %s", self._bucket, e)

    async def upload(self, key: str, data: bytes, content_type: str = DEFAULT_CONTENT_TYPE) -> str:
        client = await asyncio.to_thread(self._get_client)
        await asyncio.to_thread(
            client.put_object,
            self._bucket,
            key,
            io.BytesIO(data),
            len(data),
            content_type=content_type,
        )
        logger.info("Uploaded object: %s/%s", self._bucket, key)
        return key

    async def download(self, key: str) -> bytes:
        client = await asyncio.to_thread(self._get_client)

        def _fetch() -> bytes:
            response = client.get_object(self._bucket, key)
            try:
                return response.read()
            finally:
                response.close()
                response.release_conn()

        try:
            return await asyncio.to_thread(_fetch)
        except Exception as e:
            if is_missing_object_error(e):
                raise ObjectNotFoundError(key) from e
            raise

    async def list_objects(self, prefix: str = "") -> list[ObjectMetadata]:
        client = await asyncio.to_thread(self._get_client)

        def _list() -> list[ObjectMetadata]:
            # list_objects pages internally and yields lazily; materializing
            # the generator aggregates every page before returning.
            return [
                ObjectMetadata(
                    key=obj.object_name,
                    size_bytes=obj.size if obj.size is not None else 0,
                    last_modified=obj.last_modified.isoformat() if obj.last_modified else "",
                )
                for obj in client.list_objects(self._bucket, prefix=prefix, recursive=True)
            ]

        return await asyncio.to_thread(_list)

    async def delete(self, key: str) -> bool:
        client = await asyncio.to_thread(self._get_client)

        def _delete() -> bool:
            try:
                client.stat_object(self._bucket, key)
            except Exception as e:
                if is_missing_object_error(e):
                    return False
                raise
            client.remove_object(self._bucket, key)
            return True

        return await asyncio.to_thread(_delete)

    async def exists(self, key: str) -> bool:
        client = await asyncio.to_thread(self._get_client)

        def _exists() -> bool:
            try:
                client.stat_object(self._bucket, key)
                return True
            except Exception as e:
                if is_missing_object_error(e):
                    return False
                raise

        return await asyncio.to_thread(_exists)
