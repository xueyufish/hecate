"""Backup storage compatibility layer.

``BackupStorage`` is now the shared :class:`hecate.core.storage.ObjectStorage`
contract; ``BackupFile`` is kept for existing callers and maps to
:class:`hecate.core.storage.ObjectMetadata`. New code should import from
``hecate.core.storage``.
"""

from __future__ import annotations

from dataclasses import dataclass

from hecate.core.storage import ObjectMetadata, ObjectStorage

BackupStorage = ObjectStorage
"""Type alias: backup call sites accept any ``ObjectStorage`` implementation."""


@dataclass
class BackupFile:
    path: str
    size_bytes: int
    last_modified: str

    @property
    def key(self) -> str:
        """Return the object key for callers using the shared metadata contract."""
        return self.path

    @classmethod
    def from_metadata(cls, metadata: ObjectMetadata) -> BackupFile:
        """Build a BackupFile from a shared ``ObjectMetadata`` listing entry."""
        return cls(path=metadata.key, size_bytes=metadata.size_bytes, last_modified=metadata.last_modified)
