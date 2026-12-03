"""Contract tests for the shared object storage adapters.

The same assertions run against the in-memory, local-file, and S3-compatible
adapters (the latter with a stub ``minio`` client, so no SDK or server is
needed). Plus adapter-specific tests: local path boundaries, memory instance
isolation, and logical-storage-name resolution.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from hecate.core.storage import (
    LOGICAL_AUDIT_ARCHIVE,
    LOGICAL_BACKUP,
    LOGICAL_PRIMARY_DATA,
    InMemoryObjectStorage,
    LocalFileObjectStorage,
    ObjectMetadata,
    ObjectNotFoundError,
    ObjectStorage,
    S3ObjectStorage,
    resolve_logical_storage,
    resolve_s3_endpoint,
)
from hecate.core.storage.factory import create_object_storage


class StubS3Error(Exception):
    """Stand-in carrying the ``code`` attribute of ``minio.error.S3Error``."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class StubS3Object:
    """Stand-in for entries yielded by ``Minio.list_objects``."""

    def __init__(self, object_name: str, size: int, last_modified=None) -> None:
        self.object_name = object_name
        self.size = size
        self.last_modified = last_modified


class StubS3Response:
    """Stand-in for the get_object response stream (urllib3 response)."""

    def __init__(self, data: bytes) -> None:
        self._data = data
        self.closed = False
        self.conn_released = False

    def read(self) -> bytes:
        return self._data

    def close(self) -> None:
        self.closed = True

    def release_conn(self) -> None:
        self.conn_released = True


class StubMinioClient:
    """In-memory Minio client stand-in exercising the adapter logic.

    ``page_size`` forces list_objects to yield in several chunks so the
    adapter's pagination aggregation is covered.
    """

    def __init__(self, page_size: int = 2) -> None:
        self.objects: dict[str, bytes] = {}
        self.page_size = page_size
        self.buckets: set[str] = set()
        self.last_response: StubS3Response | None = None

    def bucket_exists(self, bucket_name: str) -> bool:
        return bucket_name in self.buckets

    def make_bucket(self, bucket_name: str) -> None:
        self.buckets.add(bucket_name)

    def put_object(self, bucket_name, object_name, data, length, content_type=None):  # noqa: ANN001
        self.objects[object_name] = data.read(length)

    def get_object(self, bucket_name: str, object_name: str) -> StubS3Response:
        if object_name not in self.objects:
            raise StubS3Error("NoSuchKey")
        self.last_response = StubS3Response(self.objects[object_name])
        return self.last_response

    def stat_object(self, bucket_name: str, object_name: str) -> StubS3Object:
        if object_name not in self.objects:
            raise StubS3Error("NoSuchKey")
        return StubS3Object(object_name, len(self.objects[object_name]))

    def remove_object(self, bucket_name: str, object_name: str) -> None:
        del self.objects[object_name]

    def list_objects(self, bucket_name: str, prefix: str = "", recursive: bool = True):  # noqa: ANN001
        keys = sorted(k for k in self.objects if k.startswith(prefix))
        for start in range(0, len(keys), self.page_size):
            for key in keys[start : start + self.page_size]:
                yield StubS3Object(key, len(self.objects[key]))


StorageFactory = Callable[[], ObjectStorage]


def _make_memory_storage() -> ObjectStorage:
    return InMemoryObjectStorage()


def _make_local_storage(tmp_path) -> ObjectStorage:  # noqa: ANN001
    return LocalFileObjectStorage(tmp_path / "objects")


def _make_s3_storage() -> ObjectStorage:
    storage = S3ObjectStorage(
        endpoint="localhost:9000",
        access_key="test",
        secret_key="test-secret",
        bucket="test-bucket",
        ensure_bucket=True,
    )
    storage._client = StubMinioClient()
    return storage


STORAGE_FACTORIES: list[StorageFactory] = [_make_memory_storage, _make_s3_storage]


# ---------------------------------------------------------------------------
# Shared contract — identical assertions for every adapter
# ---------------------------------------------------------------------------


async def _run_contract(storage: ObjectStorage) -> None:
    # Round-trip: empty file, binary payload, and text.
    await storage.upload("docs/empty.bin", b"")
    await storage.upload("docs/binary.bin", bytes([0, 255, 1, 254]))
    await storage.upload("docs/text.txt", b"hello storage")

    assert await storage.download("docs/empty.bin") == b""
    assert await storage.download("docs/binary.bin") == bytes([0, 255, 1, 254])
    assert await storage.download("docs/text.txt") == b"hello storage"

    # Overwrite returns the latest bytes.
    await storage.upload("docs/text.txt", b"replaced")
    assert await storage.download("docs/text.txt") == b"replaced"

    # exists / delete only report False for confirmed-absent keys.
    assert await storage.exists("docs/text.txt") is True
    assert await storage.exists("docs/missing.txt") is False
    assert await storage.delete("docs/text.txt") is True
    assert await storage.exists("docs/text.txt") is False
    assert await storage.delete("docs/text.txt") is False

    # download of a missing object is identifiable.
    with pytest.raises(ObjectNotFoundError):
        await storage.download("docs/missing.txt")

    # Listing: prefix filter, metadata, pagination aggregation.
    for i in range(5):
        await storage.upload(f"page/item-{i}", b"x" * (i + 1))
    await storage.upload("other/item-0", b"z")

    listed = await storage.list_objects(prefix="page/")
    assert [meta.key for meta in listed] == [f"page/item-{i}" for i in range(5)]
    sizes = {meta.key: meta.size_bytes for meta in listed}
    assert sizes["page/item-0"] == 1
    assert sizes["page/item-4"] == 5
    assert all(isinstance(meta, ObjectMetadata) for meta in listed)

    full = await storage.list_objects()
    assert len(full) == len({meta.key for meta in full})  # aggregation, no duplicates
    assert any(meta.key == "other/item-0" for meta in full)

    # Prefix isolation.
    await storage.upload("tenant-a/doc", b"a")
    await storage.upload("tenant-b/doc", b"b")
    assert await storage.download("tenant-a/doc") == b"a"
    assert await storage.download("tenant-b/doc") == b"b"


@pytest.mark.parametrize("factory", STORAGE_FACTORIES, ids=["memory", "s3-stub"])
async def test_storage_contract(factory: StorageFactory) -> None:
    await _run_contract(factory())


async def test_storage_contract_local(tmp_path) -> None:  # noqa: ANN001
    await _run_contract(_make_local_storage(tmp_path))


# ---------------------------------------------------------------------------
# S3 adapter specifics
# ---------------------------------------------------------------------------


async def test_s3_download_closes_response_and_releases_conn():
    """get_object responses are closed and their connection released."""
    storage = S3ObjectStorage(endpoint="e", access_key="k", secret_key="s", bucket="b")
    client = StubMinioClient()
    client.objects["a"] = b"data"
    storage._client = client

    assert await storage.download("a") == b"data"
    assert client.last_response is not None
    assert client.last_response.closed is True
    assert client.last_response.conn_released is True


async def test_s3_upload_propagates_connection_errors():
    """Non-missing backend errors surface to the caller."""
    storage = S3ObjectStorage(endpoint="e", access_key="k", secret_key="s", bucket="b")

    class BrokenClient:
        def put_object(self, *args, **kwargs):  # noqa: ANN002, ANN003
            raise ConnectionError("connection refused")

    storage._client = BrokenClient()
    with pytest.raises(ConnectionError):
        await storage.upload("k", b"d")


async def test_missing_bucket_is_not_a_missing_key():
    """HEAD may report NoSuchKey for both failure cases."""
    storage = S3ObjectStorage(endpoint="e", access_key="k", secret_key="s", bucket="missing")
    storage._client = StubMinioClient()
    with pytest.raises(ValueError, match="bucket does not exist"):
        await storage.exists("key")
    with pytest.raises(ValueError, match="bucket does not exist"):
        await storage.delete("key")


def test_s3_missing_error_detection():
    """is_missing_object_error matches the S3 codes, nothing else."""
    from hecate.core.storage.s3 import is_missing_object_error

    assert is_missing_object_error(StubS3Error("NoSuchKey")) is True
    assert is_missing_object_error(StubS3Error("NoSuchBucket")) is False
    assert is_missing_object_error(StubS3Error("AccessDenied")) is False
    assert is_missing_object_error(ConnectionError("down")) is False


# ---------------------------------------------------------------------------
# Local adapter path boundaries
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_key",
    [
        "../escape.txt",
        "a/../b",
        "/absolute.txt",
        "C:/drive.txt",
        "back\\slash.txt",
        "",
        "double//slash",
        "./dot",
        "trailing/",
        "nul\x00byte",
    ],
)
async def test_local_rejects_unsafe_keys(tmp_path, bad_key: str) -> None:  # noqa: ANN001
    storage = _make_local_storage(tmp_path)
    with pytest.raises(ValueError):
        await storage.upload(bad_key, b"data")
    with pytest.raises(ValueError):
        await storage.download(bad_key)


async def test_local_write_failure_keeps_old_content(tmp_path) -> None:  # noqa: ANN001
    """A failed write leaves the target holding its previous bytes."""
    root = tmp_path / "objects"

    # Replace the target with a directory after the first write: os.replace
    # onto a directory fails and the old (directory) layout must stay intact.
    storage = LocalFileObjectStorage(root)
    await storage.upload("doc/report.txt", b"v1")
    assert await storage.download("doc/report.txt") == b"v1"

    (root / "doc" / "report.txt").unlink()
    (root / "doc" / "report.txt").mkdir()
    with pytest.raises(OSError):
        await storage.upload("doc/report.txt", b"v2")
    assert (root / "doc" / "report.txt").is_dir()
    assert list((root / "doc").iterdir()) == [root / "doc" / "report.txt"]


async def test_local_rejects_symlink_escape(tmp_path) -> None:  # noqa: ANN001
    """A symlink inside the root pointing outside cannot be read or written."""
    outside = tmp_path / "outside.txt"
    outside.write_text("secret")

    root = tmp_path / "objects"
    root.mkdir()
    link = root / "leak.txt"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation not permitted on this host")

    storage = LocalFileObjectStorage(root)
    with pytest.raises(ValueError):
        await storage.download("leak.txt")
    with pytest.raises(ValueError):
        await storage.upload("leak.txt", b"overwrite")
    assert await storage.list_objects() == []


async def test_local_lists_only_within_root(tmp_path) -> None:  # noqa: ANN001
    """Files outside the root never appear in listings."""
    (tmp_path / "outside.txt").write_text("secret")
    storage = _make_local_storage(tmp_path)
    await storage.upload("inside.txt", b"ok")

    keys = [meta.key for meta in await storage.list_objects()]
    assert keys == ["inside.txt"]


# ---------------------------------------------------------------------------
# Memory adapter isolation
# ---------------------------------------------------------------------------


async def test_memory_instances_are_isolated():
    """Each explicitly injected instance owns its own objects."""
    first = InMemoryObjectStorage()
    second = InMemoryObjectStorage()
    await first.upload("k", b"one")

    assert await first.exists("k") is True
    assert await second.exists("k") is False
    with pytest.raises(ObjectNotFoundError):
        await second.download("k")


# ---------------------------------------------------------------------------
# Logical storage name resolution
# ---------------------------------------------------------------------------


def test_resolve_logical_storage_backup_minio(monkeypatch) -> None:  # noqa: ANN001
    """The ``backup`` name follows BACKUP_STORAGE_TYPE=minio settings."""
    monkeypatch.setattr("hecate.core.storage.factory.settings.BACKUP_STORAGE_TYPE", "minio")
    monkeypatch.setattr("hecate.core.storage.factory.settings.MINIO_URL", "minio.local:9000")
    monkeypatch.setattr("hecate.core.storage.factory.settings.MINIO_ACCESS_KEY", "ak")
    monkeypatch.setattr("hecate.core.storage.factory.settings.MINIO_SECRET_KEY", "sk")
    monkeypatch.setattr("hecate.core.storage.factory.settings.BACKUP_MINIO_BUCKET", "hecate-backups")

    config = create_object_storage(LOGICAL_BACKUP)
    assert isinstance(config, S3ObjectStorage)
    assert config._bucket == "hecate-backups"


def test_resolve_logical_storage_backup_s3(monkeypatch) -> None:  # noqa: ANN001
    """The ``backup`` name follows BACKUP_STORAGE_TYPE=s3 settings."""
    monkeypatch.setattr("hecate.core.storage.factory.settings.BACKUP_STORAGE_TYPE", "s3")
    monkeypatch.setattr("hecate.core.storage.factory.settings.BACKUP_S3_ENDPOINT", "http://s3.local:9000")
    monkeypatch.setattr("hecate.core.storage.factory.settings.BACKUP_S3_BUCKET", "ext-backups")
    monkeypatch.setattr("hecate.core.storage.factory.settings.BACKUP_S3_ACCESS_KEY", "ak")
    monkeypatch.setattr("hecate.core.storage.factory.settings.BACKUP_S3_SECRET_KEY", "sk")
    monkeypatch.setattr("hecate.core.storage.factory.settings.BACKUP_S3_REGION", "us-west-2")

    config = create_object_storage(LOGICAL_BACKUP)
    assert isinstance(config, S3ObjectStorage)
    assert config._bucket == "ext-backups"
    assert config._endpoint == "s3.local:9000"
    assert config._secure is False
    assert config._region == "us-west-2"


def test_resolve_logical_storage_rejects_unknown_name() -> None:
    with pytest.raises(ValueError, match="Unknown logical storage name"):
        create_object_storage("does-not-exist")


def test_resolve_logical_storage_config_boundaries(monkeypatch) -> None:  # noqa: ANN001
    """Backup, business originals, and audit archives resolve to distinct buckets."""
    monkeypatch.setattr("hecate.core.storage.factory.settings.BACKUP_STORAGE_TYPE", "minio")
    monkeypatch.setattr("hecate.core.storage.factory.settings.MINIO_BUCKET", "hecate")
    monkeypatch.setattr("hecate.core.storage.factory.settings.BACKUP_MINIO_BUCKET", "hecate-backups")
    monkeypatch.setattr("hecate.core.storage.factory.settings.AUDIT_ARCHIVE_BUCKET", "hecate-audit-archive")

    buckets = {
        name: resolve_logical_storage(name).bucket
        for name in (LOGICAL_BACKUP, LOGICAL_PRIMARY_DATA, LOGICAL_AUDIT_ARCHIVE)
    }
    assert len(set(buckets.values())) == 3


def test_resolve_s3_endpoint_variants() -> None:
    assert resolve_s3_endpoint("") == ("s3.amazonaws.com", True)
