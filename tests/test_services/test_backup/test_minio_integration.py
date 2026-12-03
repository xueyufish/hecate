"""Run the public backup and restore paths against an isolated real MinIO."""

from __future__ import annotations

import io
import json
import os
import uuid
from datetime import UTC, datetime

import pytest
from minio import Minio
from sqlalchemy.ext.asyncio import async_sessionmaker

from hecate.core.config import settings
from hecate.core.storage import LOGICAL_PRIMARY_DATA, create_object_storage
from hecate.models.backup import BackupRecordModel, BackupScope, BackupStatus, BackupType
from hecate.ops.backup.factory import create_backup_storage
from hecate.ops.backup.orchestrator import create_backup
from hecate.ops.backup.restore import restore_backup


@pytest.mark.parametrize("storage_type", ["minio", "s3"])
async def test_minio_legacy_and_new_backup_round_trips(storage_type, db_session, monkeypatch):
    """Restore old data and round-trip current data through both settings paths."""
    if not (endpoint := os.environ.get("HECATE_TEST_MINIO_ENDPOINT")):
        pytest.skip("Set HECATE_TEST_MINIO_ENDPOINT to exercise real MinIO")
    access_key = os.environ["HECATE_TEST_MINIO_ACCESS_KEY"]
    secret_key = os.environ["HECATE_TEST_MINIO_SECRET_KEY"]
    raw = Minio(endpoint, access_key=access_key, secret_key=secret_key, secure=False)

    token = uuid.uuid4().hex
    primary_bucket = f"hecate-primary-{token}"
    backup_bucket = f"hecate-backup-{token}"
    for name, value in {
        "MINIO_URL": endpoint,
        "MINIO_ACCESS_KEY": access_key,
        "MINIO_SECRET_KEY": secret_key,
        "MINIO_BUCKET": primary_bucket,
        "BACKUP_STORAGE_TYPE": storage_type,
        "BACKUP_MINIO_BUCKET": backup_bucket,
        "BACKUP_S3_ENDPOINT": f"http://{endpoint}",
        "BACKUP_S3_ACCESS_KEY": access_key,
        "BACKUP_S3_SECRET_KEY": secret_key,
        "BACKUP_S3_BUCKET": backup_bucket,
        "BACKUP_S3_REGION": "us-east-1",
    }.items():
        monkeypatch.setattr(settings, name, value)

    sessions = async_sessionmaker(db_session.bind, expire_on_commit=False)
    monkeypatch.setattr("hecate.ops.backup.orchestrator.async_session_factory", sessions)
    monkeypatch.setattr("hecate.ops.backup.restore.async_session_factory", sessions)
    primary = create_object_storage(LOGICAL_PRIMARY_DATA)
    backup = create_backup_storage()

    created_buckets = []
    try:
        for bucket in (primary_bucket, backup_bucket):
            raw.make_bucket(bucket)
            created_buckets.append(bucket)

        original = {"documents/old.bin": bytes([0, 127, 255]), "documents/empty": b""}
        timestamp = datetime(2025, 1, 2, 3, 4, 5, tzinfo=UTC)
        old_prefix = "20250102_030405"
        legacy_manifest = b'{"scopes":{"minio":{"size_bytes":3,"file_count":2}}}'
        seed = {
            f"{old_prefix}/manifest.json": legacy_manifest,
            "wal/00000001": b"legacy WAL",
            **{f"{old_prefix}/minio/{key}": data for key, data in original.items()},
        }
        for key, data in seed.items():
            raw.put_object(backup_bucket, key, io.BytesIO(data), len(data))

        old = BackupRecordModel(
            id=uuid.uuid4(),
            backup_type=BackupType.FULL,
            scope=BackupScope.MINIO,
            status=BackupStatus.COMPLETED,
            storage_type=storage_type,
            storage_path=old_prefix,
            started_at=timestamp,
        )
        db_session.add(old)
        await db_session.commit()
        assert await backup.download(f"{old_prefix}/manifest.json") == legacy_manifest
        assert await backup.download("wal/00000001") == b"legacy WAL"
        assert (await restore_backup(old.id, scope=BackupScope.MINIO)).status == "completed"
        assert {item.key: await primary.download(item.key) for item in await primary.list_objects()} == original

        new = await create_backup(scope=BackupScope.MINIO)
        assert new.status == BackupStatus.COMPLETED
        manifest = json.loads(await backup.download(f"{new.storage_path}/manifest.json"))
        assert manifest["scopes"]["minio"] == {"file_count": 2, "size_bytes": 3}
        assert {item.key for item in await backup.list_objects(f"{new.storage_path}/minio/")} == {
            f"{new.storage_path}/minio/{key}" for key in original
        }
        for key in original:
            assert await primary.delete(key)
            assert not await primary.exists(key)
        assert (await restore_backup(new.id, scope=BackupScope.MINIO)).status == "completed"
        assert {item.key: await primary.download(item.key) for item in await primary.list_objects()} == original
    finally:
        for bucket in reversed(created_buckets):
            for item in raw.list_objects(bucket, recursive=True):
                raw.remove_object(bucket, item.object_name)
            raw.remove_bucket(bucket)
