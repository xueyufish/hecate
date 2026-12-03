"""In-memory object storage for tests and explicit injection.

Every instance owns an isolated store; nothing is shared at module level, so
test instances never observe each other's objects.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime

from .base import DEFAULT_CONTENT_TYPE, ObjectMetadata, ObjectNotFoundError, ObjectStorage


@dataclass
class _StoredObject:
    data: bytes
    content_type: str
    last_modified: str


class InMemoryObjectStorage(ObjectStorage):
    """Dict-backed object storage, injected explicitly (tests, samples)."""

    def __init__(self) -> None:
        self._objects: dict[str, _StoredObject] = {}

    async def upload(self, key: str, data: bytes, content_type: str = DEFAULT_CONTENT_TYPE) -> str:
        await asyncio.sleep(0)
        self._objects[key] = _StoredObject(
            data=data,
            content_type=content_type,
            last_modified=datetime.now(UTC).isoformat(),
        )
        return key

    async def download(self, key: str) -> bytes:
        await asyncio.sleep(0)
        stored = self._objects.get(key)
        if stored is None:
            raise ObjectNotFoundError(key)
        return stored.data

    async def list_objects(self, prefix: str = "") -> list[ObjectMetadata]:
        await asyncio.sleep(0)
        return [
            ObjectMetadata(key=key, size_bytes=len(stored.data), last_modified=stored.last_modified)
            for key, stored in sorted(self._objects.items())
            if key.startswith(prefix)
        ]

    async def delete(self, key: str) -> bool:
        await asyncio.sleep(0)
        if key not in self._objects:
            return False
        del self._objects[key]
        return True

    async def exists(self, key: str) -> bool:
        await asyncio.sleep(0)
        return key in self._objects
