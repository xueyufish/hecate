"""Shared object storage contract for backups, business originals, and archives.

Callers address objects with a **logical storage name + object key** (see
``hecate.core.storage.factory``). The logical name is resolved from settings to
a concrete bucket or root directory; tenant authorization, resource ownership,
and publishing object references stay the business layer's responsibility.
"""

from __future__ import annotations

import abc
from dataclasses import dataclass

DEFAULT_CONTENT_TYPE = "application/octet-stream"


class ObjectNotFoundError(LookupError):
    """Raised by ``download`` when the requested object key does not exist."""

    def __init__(self, key: str) -> None:
        self.key = key
        super().__init__(f"Object not found: {key}")


@dataclass(frozen=True)
class ObjectMetadata:
    """Listing entry for a stored object."""

    key: str
    size_bytes: int
    last_modified: str  # ISO-8601 timestamp, "" when the backend reports none

    @property
    def path(self) -> str:
        """Return the key under the legacy backup metadata name."""
        return self.key


class ObjectStorage(abc.ABC):
    """Abstract base class for object storage backends.

    Implementations must keep blocking SDK and file I/O off the event loop
    (``asyncio.to_thread``), raise ``ObjectNotFoundError`` from ``download``
    only for missing objects, and return ``False`` from ``exists``/``delete``
    only when the object is confirmed missing — every other failure (auth,
    connection, timeout, configuration) is propagated to the caller.
    """

    @abc.abstractmethod
    async def upload(self, key: str, data: bytes, content_type: str = DEFAULT_CONTENT_TYPE) -> str:
        """Upload ``data`` under ``key`` and return the key.

        Overwrites any existing object with the same key atomically.
        """

    @abc.abstractmethod
    async def download(self, key: str) -> bytes:
        """Return the bytes stored under ``key``.

        Raises:
            ObjectNotFoundError: If the object does not exist.
        """

    @abc.abstractmethod
    async def list_objects(self, prefix: str = "") -> list[ObjectMetadata]:
        """List objects whose key starts with ``prefix``.

        Backends aggregate paginated results, so the returned list is complete.
        """

    @abc.abstractmethod
    async def delete(self, key: str) -> bool:
        """Delete the object under ``key``.

        Returns:
            True if the object existed and was deleted, False if it was
            confirmed absent.
        """

    @abc.abstractmethod
    async def exists(self, key: str) -> bool:
        """Return True if an object exists under ``key``."""
