"""Audit archives preserve the exact snapshots of deleted source records."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from hecate.core.storage import InMemoryObjectStorage
from hecate.models.audit import AuditLogModel
from hecate.ops.audit.service import AuditService

CUTOFF = datetime(2026, 12, 1, 12, tzinfo=UTC)


def _audit_log(when: datetime) -> AuditLogModel:
    return AuditLogModel(
        id=uuid.uuid4(),
        org_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        action="read",
        success=True,
        created_at=when,
    )


async def test_archive_persists_only_the_deleted_snapshot(db_session, monkeypatch):
    """The real store retains backdated arrivals until a later archived snapshot."""
    old_logs = [_audit_log(CUTOFF - timedelta(days=1)) for _ in range(150)]
    late = _audit_log(CUTOFF - timedelta(days=2))
    recent = _audit_log(CUTOFF + timedelta(days=1))
    db_session.add_all([*old_logs, recent])
    await db_session.commit()

    class RecordingStorage(InMemoryObjectStorage):
        async def upload(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> str:
            if not await self.list_objects():
                db_session.add(late)
                await db_session.commit()
            return await super().upload(key, data, content_type)

    storage = RecordingStorage()
    monkeypatch.setattr("hecate.ops.audit.archiver.create_object_storage", lambda _: storage)
    monkeypatch.setattr("hecate.ops.audit.store.async_session_factory", async_sessionmaker(db_session.bind))
    service = AuditService()

    assert await service.archive(CUTOFF) == len(old_logs)
    (first,) = await storage.list_objects()
    assert first.key.startswith("audit-20261201-")
    assert {row["id"] for row in json.loads(await storage.download(first.key))} == {str(log.id) for log in old_logs}
    assert set(await db_session.scalars(select(AuditLogModel.id))) == {late.id, recent.id}

    assert await service.archive(CUTOFF) == 1
    assert await service.archive(CUTOFF) == 0
    assert set(await db_session.scalars(select(AuditLogModel.id))) == {recent.id}
    objects = await storage.list_objects()
    assert len(objects) == 2
    (second,) = [entry for entry in objects if entry.key != first.key]
    assert {row["id"] for row in json.loads(await storage.download(second.key))} == {str(late.id)}
    assert {row["id"] for row in json.loads(await storage.download(first.key))} == {str(log.id) for log in old_logs}


async def test_archive_upload_failure_keeps_database_rows(db_session, monkeypatch):
    """An object upload error reaches the caller and leaves the original row."""
    log = _audit_log(CUTOFF - timedelta(days=1))
    db_session.add(log)
    await db_session.commit()

    class FailingStorage(InMemoryObjectStorage):
        async def upload(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> str:
            raise ConnectionError("object storage unreachable")

    monkeypatch.setattr("hecate.ops.audit.archiver.create_object_storage", lambda _: FailingStorage())
    monkeypatch.setattr("hecate.ops.audit.store.async_session_factory", async_sessionmaker(db_session.bind))
    with pytest.raises(ConnectionError, match="storage unreachable"):
        await AuditService().archive(CUTOFF)

    assert list(await db_session.scalars(select(AuditLogModel.id))) == [log.id]
