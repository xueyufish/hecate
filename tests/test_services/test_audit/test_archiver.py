"""Tests for the audit log archiver's shared-storage integration.

Covers the upload-before-delete ordering: a persisted archive always covers
the records that get deleted, upload failures keep the source records, and
same-day retries overwrite the same object key with readable content.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from hecate.core.storage import InMemoryObjectStorage, ObjectNotFoundError
from hecate.ops.audit.archiver import AuditArchiver, archive_object_key


class RecordingStorage(InMemoryObjectStorage):
    """In-memory storage that records ``upload`` into a shared call log."""

    def __init__(self, calls: list[str]) -> None:
        super().__init__()
        self._calls = calls

    async def upload(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> str:
        self._calls.append("upload")
        return await super().upload(key, data, content_type)


class StubAuditStore:
    """Audit store stand-in recording the call order of export and archive."""

    def __init__(self, calls: list[str], export_data: str = '[{"id": 1}]') -> None:
        self.calls = calls
        self.export_data = export_data
        self.archived_count = 7

    async def export(self, fmt: str, filters: Any) -> str:
        self.calls.append("export")
        return self.export_data

    async def archive(self, before_date: datetime) -> int:
        self.calls.append("archive")
        return self.archived_count


class PagedAuditStore:
    """Store stand-in that pages through ``total`` records like the real one."""

    def __init__(self, calls: list[str], total: int) -> None:
        self.calls = calls
        self.total = total

    async def export(self, fmt: str, filters: Any) -> str:
        self.calls.append("export")
        start = (filters.page - 1) * filters.page_size
        chunk = [{"id": index} for index in range(start, min(start + filters.page_size, self.total))]
        return json.dumps(chunk)

    async def archive(self, before_date: datetime) -> int:
        self.calls.append("archive")
        return self.total


async def test_archiver_uploads_before_deleting_source_records():
    """The persisted upload completes before archive() removes records."""
    calls: list[str] = []
    store = StubAuditStore(calls)
    archiver = AuditArchiver(store, RecordingStorage(calls))

    count = await archiver.archive_and_upload(datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC))

    assert count == 7
    assert calls == ["export", "upload", "archive"]


async def test_archiver_persists_readable_archive():
    """The exported JSON array is readable back under the date object key."""
    calls: list[str] = []
    store = StubAuditStore(calls, export_data='[{"id": 1}, {"id": 2}]')
    storage = InMemoryObjectStorage()
    archiver = AuditArchiver(store, storage)

    await archiver.archive_and_upload(datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC))

    key = archive_object_key(datetime(2026, 12, 1, tzinfo=UTC))
    assert key == "audit-20261201.json"
    expected = json.dumps([{"id": 1}, {"id": 2}]).encode()
    assert await storage.download(key) == expected


async def test_archiver_upload_failure_keeps_source_records():
    """An upload failure propagates and archive() is never called."""
    calls: list[str] = []

    class FailingStorage(InMemoryObjectStorage):
        async def upload(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> str:
            raise ConnectionError("object storage unreachable")

    store = StubAuditStore(calls)
    archiver = AuditArchiver(store, FailingStorage())

    with pytest.raises(ConnectionError):
        await archiver.archive_and_upload(datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC))

    assert calls == ["export"]
    assert "archive" not in calls


async def test_archiver_same_date_retry_stays_readable():
    """Retrying the same cutoff date overwrites the key with fresh content."""
    calls: list[str] = []
    store = StubAuditStore(calls)
    storage = InMemoryObjectStorage()
    archiver = AuditArchiver(store, storage)
    before_date = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)

    await archiver.archive_and_upload(before_date)
    store.export_data = '[{"id": "updated"}]'
    await archiver.archive_and_upload(before_date)

    key = archive_object_key(before_date)
    assert await storage.download(key) == json.dumps([{"id": "updated"}]).encode()
    keys = [meta.key for meta in await storage.list_objects()]
    assert keys == [key]


async def test_archiver_pages_through_records_above_page_size():
    """The archive covers the complete range when paging is required."""
    from hecate.ops.audit.archiver import PAGE_SIZE

    calls: list[str] = []
    store = PagedAuditStore(calls, total=PAGE_SIZE * 2 + 50)
    storage = InMemoryObjectStorage()
    archiver = AuditArchiver(store, storage)

    count = await archiver.archive_and_upload(datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC))

    assert count == PAGE_SIZE * 2 + 50
    assert calls.count("export") == 3
    assert calls == ["export", "export", "export", "archive"]
    key = archive_object_key(datetime(2026, 12, 1, tzinfo=UTC))
    uploaded = json.loads(await storage.download(key))
    assert len(uploaded) == PAGE_SIZE * 2 + 50
    assert uploaded[0] == {"id": 0}
    assert uploaded[-1] == {"id": PAGE_SIZE * 2 + 49}


async def test_archiver_without_storage_uses_audit_archive_logical_name(monkeypatch) -> None:  # noqa: ANN001
    """The default destination resolves from the audit-archive logical name."""
    created: list[str] = []

    def fake_create_object_storage(logical_name: str):  # noqa: ANN001, ANN202
        created.append(logical_name)
        return InMemoryObjectStorage()

    monkeypatch.setattr("hecate.ops.audit.archiver.create_object_storage", fake_create_object_storage)

    store = StubAuditStore([])
    archiver = AuditArchiver(store)
    await archiver.archive_and_upload(datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC))

    assert created == ["audit-archive"]


async def test_archiver_archive_only_touches_its_own_key():
    """After a successful run, only the date key exists; unrelated keys are absent."""
    store = StubAuditStore([])
    storage = InMemoryObjectStorage()
    archiver = AuditArchiver(store, storage)
    before_date = datetime(2026, 12, 2, 0, 0, 0, tzinfo=UTC)

    await archiver.archive_and_upload(before_date)

    with pytest.raises(ObjectNotFoundError):
        await storage.download("audit-20991231.json")
    assert await storage.exists(archive_object_key(before_date)) is True
