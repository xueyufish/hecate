"""Tests for the MinIO backup engine and object restore path.

Both directions must run through the shared ``ObjectStorage`` interface: the
primary data bucket is mirrored into backup storage with the historical
``<timestamp>/minio/<key>`` layout, and restores write knowledge originals
back through the primary-data storage.
"""

from __future__ import annotations

from datetime import UTC, datetime

from hecate.core.storage import InMemoryObjectStorage
from hecate.ops.backup.factory import build_manifest_path
from hecate.ops.backup.minio_backup import backup_minio
from hecate.ops.backup.restore import _restore_full

TS = datetime(2026, 12, 1, 2, 0, 0, tzinfo=UTC)
TS_PREFIX = "20261201_020000"


class ImportErrorSource(InMemoryObjectStorage):
    """Storage stand-in whose first call raises ImportError (no minio SDK)."""

    async def list_objects(self, prefix: str = ""):
        raise ImportError("minio not installed")


async def test_backup_minio_mirrors_primary_to_backup_layout():
    """Objects land under <timestamp>/minio/<key> with identical bytes."""
    primary = InMemoryObjectStorage()
    await primary.upload("workspaces/ws-1/report.txt", b"report bytes")
    await primary.upload("workspaces/ws-2/data.bin", bytes([1, 2, 255]))
    backup = InMemoryObjectStorage()

    result = await backup_minio(backup, TS, source=primary)

    assert result.file_count == 2
    assert result.total_size == len(b"report bytes") + 3
    assert await backup.download(f"{TS_PREFIX}/minio/workspaces/ws-1/report.txt") == b"report bytes"
    assert await backup.download(f"{TS_PREFIX}/minio/workspaces/ws-2/data.bin") == bytes([1, 2, 255])


async def test_backup_minio_prefix_limits_mirror():
    """A prefix mirrors only the matching subtree."""
    primary = InMemoryObjectStorage()
    await primary.upload("keep/a.txt", b"a")
    await primary.upload("skip/b.txt", b"b")
    backup = InMemoryObjectStorage()

    result = await backup_minio(backup, TS, prefix="keep/", source=primary)

    assert result.file_count == 1
    keys = [meta.key for meta in await backup.list_objects()]
    assert keys == [f"{TS_PREFIX}/minio/keep/a.txt"]


async def test_backup_minio_missing_sdk_returns_empty_result():
    """Without the minio SDK the backup degrades to an empty result."""
    backup = InMemoryObjectStorage()

    result = await backup_minio(backup, TS, source=ImportErrorSource())

    assert result.file_count == 0
    assert result.total_size == 0


async def test_backup_minio_survives_per_object_failures():
    """An object that fails to copy is logged and skipped, like before."""
    primary = InMemoryObjectStorage()
    await primary.upload("ok.txt", b"fine")

    class BrokenDownloadStorage(InMemoryObjectStorage):
        async def download(self, key: str) -> bytes:
            raise ConnectionError("read failed")

    backup = InMemoryObjectStorage()
    result = await backup_minio(backup, TS, source=BrokenDownloadStorage())

    assert result.file_count == 0
    assert result.total_size == 0
    assert await backup.list_objects() == []


async def test_restore_minio_reads_old_layout_through_shared_storage():
    """Old-layout objects (<ts>/minio/<key>) restore into the primary bucket."""
    backup = InMemoryObjectStorage()
    # Seed the backup bucket with the pre-migration layout, including a
    # manifest, as an older Hecate version would have written it.
    await backup.upload(f"{TS_PREFIX}/minio/docs/old.txt", b"old bytes")
    await backup.upload(f"{TS_PREFIX}/minio/nested/deep.bin", bytes([9, 8]))
    await backup.upload(build_manifest_path(TS), b"{}")

    primary = InMemoryObjectStorage()
    result = type("R", (), {})()  # restore only logs on this object

    await _restore_full(backup, TS, "minio", result, primary)

    assert await primary.download("docs/old.txt") == b"old bytes"
    assert await primary.download("nested/deep.bin") == bytes([9, 8])


async def test_backup_restore_round_trip_preserves_keys_and_bytes():
    """A fresh backup restores byte-identical objects under the same keys."""
    primary = InMemoryObjectStorage()
    original = {"docs/a.txt": b"alpha", "docs/b/c.bin": bytes([0, 127, 255])}
    for key, data in original.items():
        await primary.upload(key, data)

    backup = InMemoryObjectStorage()
    await backup_minio(backup, TS, source=primary)

    # Simulate data loss, then restore through the shared interface.
    wiped = InMemoryObjectStorage()
    await _restore_full(backup, TS, "minio", type("R", (), {})(), wiped)

    for key, data in original.items():
        assert await wiped.download(key) == data
