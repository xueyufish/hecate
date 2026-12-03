"""S3-compatible object storage backed by the ``minio`` SDK.

One implementation serves both configured entry points: a MinIO endpoint
(``MINIO_*`` settings) and S3-compatible external storage (``BACKUP_S3_*``
settings, AWS S3 included via ``s3.amazonaws.com``). The ``minio`` package is
a declared runtime dependency.
"""

from __future__ import annotations

import asyncio
import io
import logging
from threading import Lock

from .base import DEFAULT_CONTENT_TYPE, ObjectMetadata, ObjectNotFoundError, ObjectStorage

logger = logging.getLogger(__name__)

# minio reports absent objects with these S3 error codes; anything else
# (auth, connection, timeout, configuration) propagates to the caller.
MISSING_S3_ERROR_CODES = frozenset({"NoSuchKey"})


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
        self._client_lock = Lock()
        self._bucket_ready = False

    def _get_client(self):
        with self._client_lock:
            if self._client is None:
                from minio import Minio

                if not all((self._endpoint, self._access_key, self._secret_key, self._bucket)):
                    raise ValueError("Object storage endpoint, access key, secret key, and bucket are required")
                self._client = Minio(
                    self._endpoint,
                    access_key=self._access_key,
                    secret_key=self._secret_key,
                    secure=self._secure,
                    region=self._region,
                )
        return self._client

    def _put(self, key: str, data: bytes, content_type: str) -> None:
        client = self._get_client()
        if self._ensure_bucket:
            with self._client_lock:
                if not self._bucket_ready:
                    if not client.bucket_exists(self._bucket):
                        try:
                            client.make_bucket(self._bucket)
                        except Exception as exc:
                            if getattr(exc, "code", None) != "BucketAlreadyOwnedByYou":
                                raise
                    self._bucket_ready = True
        client.put_object(self._bucket, key, io.BytesIO(data), len(data), content_type=content_type)

    async def upload(self, key: str, data: bytes, content_type: str = DEFAULT_CONTENT_TYPE) -> str:
        await asyncio.to_thread(self._put, key, data, content_type)
        logger.info("Uploaded object: %s/%s", self._bucket, key)
        return key

    async def download(self, key: str) -> bytes:
        client = await asyncio.to_thread(self._get_client)

        def _fetch() -> bytes:
            response = client.get_object(self._bucket, key)
            try:
                return response.read()
            finally:
                try:
                    response.close()
                finally:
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

    def _object_exists(self, key: str) -> bool:
        client = self._get_client()
        try:
            client.stat_object(self._bucket, key)
        except Exception as exc:
            if not is_missing_object_error(exc):
                raise
            # A HEAD response may have no XML body. The SDK maps both a
            # missing bucket and a missing object to NoSuchKey in that case.
            if not client.bucket_exists(self._bucket):
                raise ValueError(f"Object storage bucket does not exist: {self._bucket}") from exc
            return False
        return True

    async def delete(self, key: str) -> bool:
        def _delete() -> bool:
            if not self._object_exists(key):
                return False
            self._get_client().remove_object(self._bucket, key)
            return True

        return await asyncio.to_thread(_delete)

    async def exists(self, key: str) -> bool:
        return await asyncio.to_thread(self._object_exists, key)
