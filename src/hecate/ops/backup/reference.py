"""Reference deployment backup, isolated restore, and dispatch authorization."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import uuid
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.core.config import settings
from hecate.core.database import async_session_factory
from hecate.core.storage import (
    LOGICAL_BACKUP,
    LOGICAL_PRIMARY_DATA,
    LOGICAL_SKILL_PACKAGES,
    ObjectStorage,
    create_object_storage,
)
from hecate.ops.preflight import probe_storage, run_checks, storage_identity

from .reference_bundle import (
    ARCHIVE_NAMES,
    SET_ID,
    Blob,
    Bundle,
    CatalogEntry,
    Manifest,
    ObjectKind,
    aliases_for_storage,
    content_type,
    encode_json,
    open_bundle,
    put_verified,
    verify_offload,
)
from .reference_db import (
    ReferenceBackupError,
    artifact_references,
    cluster_id,
    database_evidence,
    dump_snapshot,
    lock_snapshot,
    offload_references,
    package_references,
    public_tables,
    restore_database,
    unresolved_records,
)

PROTECTION = Path("/protection")
EXCHANGE = Path("/exchange")
TARGET_PREFIX = "hecate-restore-"
MARKER_KEY = "_hecate_reference/target.json"


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise ReferenceBackupError(reason)


def _deployment() -> tuple[str, str]:
    mode, project = os.environ.get("HECATE_REFERENCE_MODE", ""), os.environ.get("HECATE_REFERENCE_PROJECT", "")
    url = make_url(settings.DATABASE_URL)
    _require(
        url.drivername == "postgresql+asyncpg"
        and (url.host, url.port, url.database, url.username) == ("postgres", 5432, "hecate", "hecate")
        and not url.query
        and settings.MINIO_URL == "minio:9000"
        and settings.BACKUP_STORAGE_TYPE == "minio",
        "reference_network_required",
    )
    isolated = project.startswith(TARGET_PREFIX) and SET_ID.fullmatch(project.removeprefix(TARGET_PREFIX)) is not None
    _require(bool(project) and (mode == "recovery" if isolated else mode == "source"), "invalid_reference_identity")
    return mode, project


@contextmanager
def reference_lock(*, exclusive: bool, inherit: bool = False) -> Iterator[None]:
    """Serialize maintenance against the lifespan of reference application processes."""
    import fcntl  # Linux reference containers only.

    descriptor = os.open(PROTECTION, os.O_RDONLY)
    try:
        lock_type = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        try:
            fcntl.flock(descriptor, lock_type | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ReferenceBackupError("reference_deployment_busy") from None
        if inherit:
            os.set_inheritable(descriptor, True)
        yield
    finally:
        os.close(descriptor)


def _write_record(path: Path, data: bytes) -> None:
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    with temporary.open("xb") as file:
        file.write(data)
        file.flush()
        os.fsync(file.fileno())
    temporary.replace(path)
    descriptor = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


async def _assert_ready() -> None:
    results = await run_checks(reference=True)
    failed = [check.name for check in results if not check.passed and check.level == "FAIL"]
    if failed:
        raise ReferenceBackupError("preflight_failed:" + ",".join(failed))


def _set_path(set_id: str) -> Path:
    _require(SET_ID.fullmatch(set_id) is not None, "invalid_backup_set_id")
    return EXCHANGE / set_id


def _stores(aliases: dict[str, str]) -> dict[str, ObjectStorage]:
    return {group: create_object_storage(group) for group in sorted(set(aliases.values()))}


async def _verify_references(
    session: AsyncSession,
    aliases: dict[str, str],
    entries: list[CatalogEntry],
    stores: dict[str, ObjectStorage],
) -> dict[str, int]:
    index = {(entry.group, entry.key): entry.blob for entry in entries}
    packages = 0
    async for name, key, digest in package_references(session):
        group = aliases.get(name)
        blob = index.get((group, key)) if group is not None else None
        _require(blob is not None and blob.sha256 == digest, "skill_package_missing_or_corrupt")
        packages += 1

    artifacts = 0
    async for name, key, digest in artifact_references(session):
        group = aliases.get(name)
        blob = index.get((group, key)) if group is not None else None
        _require(blob is not None and blob.sha256 == digest, "artifact_object_missing_or_corrupt")
        artifacts += 1

    group = aliases[LOGICAL_PRIMARY_DATA]
    names = {entry.key for entry in entries if entry.group == group and entry.key.startswith("hecate-offload/")}
    offloaded = {name for name in names if name.endswith(".bin")}
    _require(
        names == offloaded | {f"{key}.meta.json" for key in offloaded},
        "unpaired_offload_object_or_metadata",
    )
    _require((await offload_references(session)).issubset(offloaded), "referenced_offload_missing")
    for key in offloaded:
        metadata = await stores[group].download(f"{key}.meta.json")
        _require(Blob.from_bytes(metadata) == index[(group, f"{key}.meta.json")], "offload_metadata_changed")
        verify_offload(key, index[(group, key)], metadata)
    return {"skill_packages": packages, "artifact_objects": artifacts, "offload_pairs": len(offloaded)}


def _object_kind(group: str, key: str, aliases: dict[str, str]) -> ObjectKind:
    if group == aliases[LOGICAL_PRIMARY_DATA]:
        if key.startswith("hecate-offload/"):
            return "offload_metadata" if key.endswith(".meta.json") else "offload"
        if group == aliases[LOGICAL_SKILL_PACKAGES] and key.endswith(".zip"):
            return "skill"
        return "primary"
    return "skill" if group == aliases[LOGICAL_SKILL_PACKAGES] else "audit"


async def _copy_objects(
    root: Path,
    prefix: str,
    aliases: dict[str, str],
    stores: dict[str, ObjectStorage],
    destination: ObjectStorage,
) -> list[CatalogEntry]:
    entries = []
    for group, store in stores.items():
        before = sorted(await store.list_objects(), key=lambda item: item.key)
        for item in before:
            data = await store.download(item.key)
            blob = Blob.from_bytes(data)
            _require(blob.size == item.size_bytes, "source_object_size_changed")
            local = root / "objects" / blob.sha256
            if not local.exists():
                local.write_bytes(data)
                await put_verified(destination, f"{prefix}/objects/{blob.sha256}", data)
            entries.append(
                CatalogEntry(group=group, key=item.key, blob=blob, kind=_object_kind(group, item.key, aliases))
            )
        after = sorted(await store.list_objects(), key=lambda item: item.key)
        _require(before == after, "source_object_inventory_changed")
    return entries


async def _verify_objects(entries: list[CatalogEntry], stores: dict[str, ObjectStorage]) -> None:
    for group, store in stores.items():
        expected = {entry.key: entry.blob for entry in entries if entry.group == group}
        actual = {item.key: item.size_bytes for item in await store.list_objects()}
        _require(actual == {key: blob.size for key, blob in expected.items()}, "object_inventory_mismatch")
        for key, blob in expected.items():
            _require(Blob.from_bytes(await store.download(key)) == blob, "object_content_digest_mismatch")


async def _backup(project: str, set_id: str) -> dict:
    await _assert_ready()
    aliases = aliases_for_storage()
    stores = _stores(aliases)
    destination = create_object_storage(LOGICAL_BACKUP)
    prefix = f"reference/v1/{set_id}"
    root = _set_path(set_id)
    _require(not await destination.list_objects(prefix + "/"), "backup_identity_already_used")
    root.mkdir(mode=0o700)
    (root / "objects").mkdir(mode=0o700)
    async with async_session_factory() as session, session.begin():
        snapshot = await lock_snapshot(session)
        source_cluster = await cluster_id(session)
        database = await database_evidence(session)
        dump_path = root / "database.dump"
        await dump_snapshot(snapshot, dump_path)
        dump = await put_verified(destination, f"{prefix}/database.dump", dump_path.read_bytes())
        entries = await _copy_objects(root, prefix, aliases, stores, destination)
        reference_counts = await _verify_references(session, aliases, entries, stores)
        await _verify_objects(entries, stores)

    catalog_bytes = encode_json([entry.model_dump() for entry in entries])
    catalog = await put_verified(destination, f"{prefix}/catalog.json", catalog_bytes)
    (root / "catalog.json").write_bytes(catalog_bytes)
    manifest = Manifest(
        set_id=set_id,
        source_project=project,
        source_cluster=source_cluster,
        database=database,
        dump=dump,
        catalog=catalog,
        aliases=aliases,
        object_counts=dict(Counter(entry.kind for entry in entries)),
        object_bytes=sum(entry.blob.size for entry in entries),
        reference_counts=reference_counts,
    )
    manifest_bytes = encode_json(manifest.model_dump())
    await put_verified(destination, f"{prefix}/manifest.json", manifest_bytes)
    _write_record(root / "manifest.json", manifest_bytes)
    return {
        "backup_status": "complete",
        "set_id": set_id,
        "object_counts": manifest.object_counts,
        "reference_counts": reference_counts,
        "database_counts": database.counts,
    }


async def _verify_restored(bundle: Bundle) -> dict:
    manifest = bundle.manifest
    aliases = aliases_for_storage()
    _require(aliases == manifest.aliases, "target_storage_topology_mismatch")
    stores = _stores(aliases)
    async with async_session_factory() as session:
        actual_database = await database_evidence(session)
        _require(
            actual_database.version_num // 10000 == manifest.database.version_num // 10000,
            "restore_postgres_major_mismatch",
        )
        _require(
            actual_database.model_dump(exclude={"version_num"})
            == manifest.database.model_dump(exclude={"version_num"}),
            "restored_database_evidence_mismatch",
        )
        references = await _verify_references(session, aliases, bundle.entries, stores)
        review_records = await unresolved_records(session)
    _require(references == manifest.reference_counts, "restored_reference_counts_mismatch")
    await _verify_objects(bundle.entries, stores)
    counts = actual_database.counts
    return {
        "set_id": manifest.set_id,
        "restore_status": "verified",
        "readiness": "awaiting_operator",
        "dispatch_protection": "paused",
        "reference_counts": references,
        "database_counts": counts,
        "database_version_num": actual_database.version_num,
        "operator_review_records": review_records,
        "operator_review": {
            name: counts[name]
            for name in (
                "in_flight",
                "waiting",
                "reconciliation",
                "pending_reconciliation",
                "unclassified",
                "run_in_flight",
                "run_waiting",
                "run_reconciliation",
                "run_unclassified",
            )
        },
    }


async def _target_identity(project: str, set_id: str) -> dict:
    async with async_session_factory() as session:
        cluster = await cluster_id(session)
    return {
        "project": project,
        "set_id": set_id,
        "cluster": cluster,
        "backup_bucket": storage_identity(LOGICAL_BACKUP)[1],
    }


async def _restore(project: str, bundle: Bundle) -> dict:
    manifest = bundle.manifest
    previous_attempt = PROTECTION / "attempt.json"
    _require(not previous_attempt.exists() and not (PROTECTION / "released.json").exists(), "fresh_target_required")
    _require(project != manifest.source_project, "restore_target_is_source")
    target = await _target_identity(project, manifest.set_id)
    _require(target["cluster"] != manifest.source_cluster, "restore_cluster_is_source")
    aliases = aliases_for_storage()
    _require(aliases == manifest.aliases, "target_storage_topology_mismatch")
    async with async_session_factory() as session:
        _require(not await public_tables(session), "target_database_not_empty")

    # Record the attempt before preparing storage or restoring rows. The one
    # recovery volume still has no release token if any operation is interrupted.
    _write_record(previous_attempt, encode_json(target))
    stores = _stores(aliases)
    backup = create_object_storage(LOGICAL_BACKUP)
    for store in (*stores.values(), backup):
        _require(await probe_storage(store), "target_storage_probe_failed")
        _require(not await store.list_objects(), "target_bucket_not_empty")
    await put_verified(backup, MARKER_KEY, encode_json(target))
    await restore_database(bundle.root / "database.dump")
    for entry in bundle.entries:
        body = bundle.read_object(entry.blob)
        await stores[entry.group].upload(entry.key, body, content_type(entry))

    report = await _verify_restored(bundle)
    _write_record(PROTECTION / "verified.json", encode_json(report))
    return report


async def verify_dispatch_start() -> None:
    """Fail closed unless this recovery project has an explicit release for its target."""
    mode, project = _deployment()
    if mode == "source":
        _require(not (PROTECTION / "attempt.json").exists(), "recovery_volume_in_source_mode")
        return
    release = PROTECTION / "released.json"
    _require(release.is_file(), "recovery_dispatch_paused")
    token = json.loads(release.read_bytes())
    actual = await _target_identity(project, token["set_id"])
    _require(token == actual, "recovery_release_identity_mismatch")
    _require(
        await create_object_storage(LOGICAL_BACKUP).download(MARKER_KEY) == encode_json(actual),
        "recovery_object_identity_mismatch",
    )


async def _release(project: str, bundle: Bundle, *, accept_unresolved: bool) -> dict:
    _require((PROTECTION / "verified.json").is_file(), "recovery_verification_missing")
    _require(not (PROTECTION / "released.json").exists(), "recovery_already_released")
    identity = await _target_identity(project, bundle.manifest.set_id)
    _require(
        (PROTECTION / "attempt.json").read_bytes() == encode_json(identity)
        and await create_object_storage(LOGICAL_BACKUP).download(MARKER_KEY) == encode_json(identity),
        "recovery_target_identity_mismatch",
    )
    report = await _verify_restored(bundle)
    unresolved = report["operator_review"]
    _require(unresolved["unclassified"] == 0 and unresolved["run_unclassified"] == 0, "unclassified_recovery_state")
    _require(not any(unresolved.values()) or accept_unresolved, "operator_acknowledgment_required")
    await _assert_ready()
    _write_record(PROTECTION / "released.json", encode_json(identity))
    return {**report, "dispatch_protection": "released", "readiness": "operator_released"}


async def _run(operation: str, set_id: str, accept_unresolved: bool) -> dict:
    if operation == "verify":
        bundle = open_bundle(_set_path(set_id))
        return {"backup_status": "verified", "set_id": set_id, "object_counts": bundle.manifest.object_counts}
    mode, project = _deployment()
    with reference_lock(exclusive=True):
        if operation == "backup":
            _require(mode == "source", "source_deployment_required")
            return await _backup(project, set_id)
        _require(mode == "recovery", "isolated_recovery_deployment_required")
        bundle = open_bundle(_set_path(set_id))
        if operation == "restore":
            result = await _restore(project, bundle)
            return {**result, "target_project": project}
        return await _release(project, bundle, accept_unresolved=accept_unresolved)


def main() -> int:
    """Run the reference backup operation and emit a sanitized JSON result."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("backup", "verify", "restore", "release"))
    parser.add_argument("set_id")
    parser.add_argument("--accept-unresolved", action="store_true")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    try:
        result = asyncio.run(_run(args.operation, args.set_id, args.accept_unresolved))
    except Exception as error:
        reason = str(error) if isinstance(error, ReferenceBackupError) else type(error).__name__
        status = "failed"
        if reason in {"legacy_manifest_has_no_consistency_evidence", "reference_deployment_busy"}:
            status = "unverified"
        elif args.operation == "backup" and SET_ID.fullmatch(args.set_id):
            root = _set_path(args.set_id)
            if root.is_dir() and not (root / ARCHIVE_NAMES[2]).exists():
                status = "partial"
        print(json.dumps({"operation": args.operation, "status": status, "reason": reason}), file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
