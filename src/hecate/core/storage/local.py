"""Local filesystem object storage backed by an explicit root directory.

Keys are slash-separated paths relative to the root. Access is confined to the
root: absolute keys, ``..`` traversal, and reads or writes that resolve through
symlinks outside the root are rejected. Writes go through a temporary file and
an atomic replace, so a failed upload leaves the previous object intact.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path

from .base import DEFAULT_CONTENT_TYPE, ObjectMetadata, ObjectNotFoundError, ObjectStorage


class LocalFileObjectStorage(ObjectStorage):
    """Filesystem-backed object storage under an explicit root directory."""

    def __init__(self, root: str | Path) -> None:
        self._root = Path(root).resolve()

    def _validate_key(self, key: str) -> None:
        """Reject keys that could escape the root directory."""
        if not key:
            raise ValueError("Object key must not be empty")
        if "\x00" in key:
            raise ValueError("Object key must not contain NUL bytes")
        if "\\" in key:
            raise ValueError(f"Object key must use '/' separators: {key!r}")
        if key.startswith("/") or os.path.isabs(key) or Path(key).drive:
            raise ValueError(f"Object key must be relative to the storage root: {key!r}")
        parts = key.split("/")
        if any(part in ("", ".", "..") for part in parts):
            raise ValueError(f"Object key must be a plain relative path: {key!r}")

    def _validate_prefix(self, prefix: str) -> None:
        """Validate a listing prefix; a single trailing '/' is allowed."""
        if prefix.endswith("/"):
            self._validate_key(prefix.rstrip("/"))
        else:
            self._validate_key(prefix)

    def _resolve_within_root(self, key: str) -> Path:
        """Resolve ``key`` and refuse paths that escape the root.

        ``Path.resolve()`` follows symlinks for every existing component, so a
        symlinked file or directory inside the root pointing outside is caught
        here as well.
        """
        self._validate_key(key)
        resolved = (self._root / Path(*key.split("/"))).resolve()
        root_resolved = self._root
        if resolved != root_resolved and root_resolved not in resolved.parents:
            raise ValueError(f"Object key resolves outside the storage root: {key!r}")
        return resolved

    async def upload(self, key: str, data: bytes, content_type: str = DEFAULT_CONTENT_TYPE) -> str:
        target = await asyncio.to_thread(self._resolve_within_root, key)

        def _write() -> None:
            target.parent.mkdir(parents=True, exist_ok=True)
            # Re-check containment after creating directories so a symlinked
            # parent that appeared in between cannot redirect the write.
            resolved_parent = target.parent.resolve()
            if resolved_parent != self._root and self._root not in resolved_parent.parents:
                raise ValueError(f"Object key resolves outside the storage root: {key!r}")
            temp = target.with_name(f"{target.name}.{uuid.uuid4().hex}.tmp")
            try:
                with open(temp, "wb") as handle:
                    handle.write(data)
                os.replace(temp, target)
            except BaseException:
                temp.unlink(missing_ok=True)
                raise

        await asyncio.to_thread(_write)
        return key

    async def download(self, key: str) -> bytes:
        target = await asyncio.to_thread(self._resolve_within_root, key)

        def _read() -> bytes:
            if not target.is_file():
                raise ObjectNotFoundError(key)
            return target.read_bytes()

        return await asyncio.to_thread(_read)

    async def list_objects(self, prefix: str = "") -> list[ObjectMetadata]:
        if prefix:
            self._validate_prefix(prefix)

        def _list() -> list[ObjectMetadata]:
            result: list[ObjectMetadata] = []
            if not self._root.is_dir():
                return result
            for path in sorted(self._root.rglob("*")):
                if not path.is_file():
                    continue
                stat = path.stat()
                key = path.relative_to(self._root).as_posix()
                if not key.startswith(prefix):
                    continue
                mtime = datetime.fromtimestamp(stat.st_mtime, tz=UTC)
                result.append(ObjectMetadata(key=key, size_bytes=stat.st_size, last_modified=mtime.isoformat()))
            return result

        return await asyncio.to_thread(_list)

    async def delete(self, key: str) -> bool:
        target = await asyncio.to_thread(self._resolve_within_root, key)

        def _delete() -> bool:
            if not target.is_file():
                return False
            target.unlink()
            return True

        return await asyncio.to_thread(_delete)

    async def exists(self, key: str) -> bool:
        target = await asyncio.to_thread(self._resolve_within_root, key)
        return await asyncio.to_thread(target.is_file)
