"""Portable, content-verified backup sets for the reference stack."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from hecate.core.storage import LOGICAL_BACKUP, LOGICAL_PRIMARY_DATA, LOGICAL_SKILL_PACKAGES, ObjectStorage
from hecate.ops.preflight import source_storage_names, storage_identity

from .reference_db import DatabaseEvidence, ReferenceBackupError

SCHEMA_VERSION: Literal[1] = 1
OFFLOAD_KEY = re.compile(r"hecate-offload/[^/]+/[^/]+/[^/]+/[a-f0-9]{32}\.bin")
DIGEST = r"^[a-f0-9]{64}$"
ARCHIVE_NAMES = ("database.dump", "catalog.json", "manifest.json")
SET_ID = re.compile(r"[a-f0-9]{32}")


class Blob(BaseModel, extra="forbid"):
    """The identity of one archived payload."""

    sha256: str = Field(pattern=DIGEST)
    size: int = Field(ge=0)

    @classmethod
    def from_bytes(cls, value: bytes) -> Blob:
        """Hash the payload without retaining it in metadata."""
        return cls(sha256=hashlib.sha256(value).hexdigest(), size=len(value))


ObjectKind = Literal["primary", "skill", "offload", "offload_metadata", "audit"]


class CatalogEntry(BaseModel, extra="forbid"):
    """Private routing data for an object in a physical source bucket."""

    group: str
    key: str = Field(min_length=1)
    blob: Blob
    kind: ObjectKind


class Manifest(BaseModel, extra="forbid"):
    """A complete backup's public metadata, with private routing in the catalog."""

    schema_version: Literal[1] = SCHEMA_VERSION
    status: Literal["complete"] = "complete"
    consistency: Literal["reference-exclusive-v1"] = "reference-exclusive-v1"
    set_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    source_project: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]+$")
    source_cluster: str = Field(pattern=r"^\d+$")
    database: DatabaseEvidence
    dump: Blob
    catalog: Blob
    aliases: dict[str, str]
    object_counts: dict[str, int]
    object_bytes: int = Field(ge=0)
    reference_counts: dict[str, int]


@dataclass(frozen=True)
class Bundle:
    """A verified local copy of a backup set."""

    root: Path
    manifest: Manifest
    entries: list[CatalogEntry]

    def read_object(self, blob: Blob) -> bytes:
        """Read one payload and recheck its digest before it leaves the bundle."""
        return read_blob(self.root / "objects" / blob.sha256, blob)


def aliases_for_storage() -> dict[str, str]:
    """Assign one backup group per physical bucket and refuse recursive backups."""
    physical: dict[tuple[str, str], str] = {}
    backup = storage_identity(LOGICAL_BACKUP)
    aliases = {}
    for name in source_storage_names():
        identity = storage_identity(name)
        if identity == backup:
            raise ReferenceBackupError("backup_overlaps_source_bucket")
        aliases[name] = physical.setdefault(identity, name)
    return aliases


def encode_json(value: object) -> bytes:
    """Encode a stable machine-readable record."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def read_blob(path: Path, expected: Blob) -> bytes:
    """Refuse any missing or corrupted backup payload."""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        raise ReferenceBackupError("backup_payload_missing") from None
    if Blob.from_bytes(data) != expected:
        raise ReferenceBackupError("backup_payload_digest_mismatch")
    return data


def open_bundle(root: Path) -> Bundle:
    """Validate a complete backup and identify readable legacy manifest shapes."""
    data = json.loads((root / "manifest.json").read_bytes())
    if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
        if isinstance(data, dict) and "scopes" in data:
            raise ReferenceBackupError("legacy_manifest_has_no_consistency_evidence")
        raise ReferenceBackupError("unknown_manifest_schema")

    manifest = Manifest.model_validate(data)
    if root.name != manifest.set_id:
        raise ReferenceBackupError("backup_identity_mismatch")
    read_blob(root / "database.dump", manifest.dump)
    catalog = json.loads(read_blob(root / "catalog.json", manifest.catalog))
    entries = [CatalogEntry.model_validate(entry) for entry in catalog]
    groups = set(manifest.aliases.values())
    keyed = {(entry.group, entry.key) for entry in entries}
    if (
        LOGICAL_PRIMARY_DATA not in manifest.aliases
        or LOGICAL_SKILL_PACKAGES not in manifest.aliases
        or not groups.issubset(manifest.aliases)
        or LOGICAL_BACKUP in manifest.aliases
        or any(entry.group not in groups for entry in entries)
        or len(keyed) != len(entries)
        or dict(Counter(entry.kind for entry in entries)) != manifest.object_counts
        or sum(entry.blob.size for entry in entries) != manifest.object_bytes
    ):
        raise ReferenceBackupError("invalid_object_catalog")
    bundle = Bundle(root, manifest, entries)
    for blob in {entry.blob.sha256: entry.blob for entry in entries}.values():
        bundle.read_object(blob)
    return bundle


def verify_offload(key: str, body: Blob, metadata: bytes) -> None:
    """Check the platform's trusted Offload metadata/content pair."""
    if OFFLOAD_KEY.fullmatch(key) is None:
        raise ReferenceBackupError("invalid_offload_key")
    doc = json.loads(metadata)
    if (
        not isinstance(doc, dict)
        or doc.get("object_ref") != key
        or doc.get("content_digest") != f"sha256:{body.sha256}"
        or doc.get("size_bytes") != body.size
        or doc.get("offloaded") is not True
        or doc.get("receipt_release") != "ordinary/v1"
        or not isinstance(doc.get("source_scopes"), list)
        or not all(isinstance(scope, str) for scope in doc["source_scopes"])
    ):
        raise ReferenceBackupError("offload_metadata_mismatch")


async def put_verified(storage: ObjectStorage, path: str, data: bytes) -> Blob:
    """Write a new backup payload and verify its destination read-back."""
    expected = Blob.from_bytes(data)
    await storage.upload(path, data)
    if Blob.from_bytes(await storage.download(path)) != expected:
        raise ReferenceBackupError("backup_destination_digest_mismatch")
    return expected


def content_type(entry: CatalogEntry) -> str:
    """Preserve the media types used by the governed package and Offload paths."""
    if entry.kind == "skill":
        return "application/zip"
    if entry.kind in {"offload", "offload_metadata", "audit"}:
        return "application/json"
    return "application/octet-stream"
