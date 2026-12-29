"""Reference recovery consistency, integrity and fail-closed startup scenarios."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from hecate.core.storage import LOGICAL_BACKUP, LOGICAL_PRIMARY_DATA, LOGICAL_SKILL_PACKAGES, ObjectMetadata
from hecate.ops.backup import reference
from hecate.ops.backup.reference_bundle import Blob, CatalogEntry, Manifest, encode_json, open_bundle, verify_offload
from hecate.ops.backup.reference_db import DatabaseEvidence, ReferenceBackupError
from hecate.ops.preflight import probe_storage

pytestmark = pytest.mark.timeout(180)


@pytest.fixture
def backup_set(tmp_path):
    root = tmp_path / ("a" * 32)
    root.mkdir()
    (root / "objects").mkdir()
    body = b"test object"
    blob = Blob.from_bytes(body)
    payload = root / "objects" / blob.sha256
    payload.write_bytes(body)
    (root / "database.dump").write_bytes(b"test archive")
    entry = CatalogEntry(group=LOGICAL_PRIMARY_DATA, key="test/file", blob=blob, kind="primary")
    catalog = encode_json([entry.model_dump()])
    (root / "catalog.json").write_bytes(catalog)
    manifest = Manifest(
        set_id=root.name,
        source_project="test-source",
        source_cluster="1",
        database=DatabaseEvidence(version_num=160000, revisions=["revision"], counts={}, row_digest="test"),
        dump=Blob.from_bytes(b"test archive"),
        catalog=Blob.from_bytes(catalog),
        aliases={key: key for key in (LOGICAL_PRIMARY_DATA, LOGICAL_SKILL_PACKAGES)},
        object_counts={"primary": 1},
        object_bytes=len(body),
        reference_counts={},
    )
    (root / "manifest.json").write_bytes(encode_json(manifest.model_dump()))
    return root, payload


@pytest.mark.parametrize("fault", ["missing", "changed", "none"])
def test_backup_payload_integrity(backup_set, fault):
    root, payload = backup_set
    if fault == "none":
        assert open_bundle(root).manifest.status == "complete"
        return
    if fault == "missing":
        payload.unlink()
    else:
        payload.write_bytes(b"Test object")
    with pytest.raises(ReferenceBackupError, match="backup_payload_(missing|digest_mismatch)"):
        open_bundle(root)


def test_legacy_manifest_reports_unverifiable(tmp_path):
    (tmp_path / "manifest.json").write_bytes(b'{"scopes":{"pg":{}}}')
    with pytest.raises(ReferenceBackupError, match="legacy_manifest_has_no_consistency_evidence"):
        open_bundle(tmp_path)


def test_aliases_preserve_shared_bucket_and_refuse_recursion(monkeypatch):
    monkeypatch.setattr(
        "hecate.ops.backup.reference_bundle.source_storage_names",
        lambda: (LOGICAL_PRIMARY_DATA, LOGICAL_SKILL_PACKAGES),
    )
    monkeypatch.setattr(
        "hecate.ops.backup.reference_bundle.storage_identity",
        lambda name: ("minio:9000", "backup" if name == LOGICAL_BACKUP else "data"),
    )
    assert reference.aliases_for_storage() == {
        LOGICAL_PRIMARY_DATA: LOGICAL_PRIMARY_DATA,
        LOGICAL_SKILL_PACKAGES: LOGICAL_PRIMARY_DATA,
    }
    monkeypatch.setattr("hecate.ops.backup.reference_bundle.storage_identity", lambda _: ("minio:9000", "data"))
    with pytest.raises(ReferenceBackupError, match="backup_overlaps_source_bucket"):
        reference.aliases_for_storage()


def test_offload_metadata_must_match_bytes_and_scope():
    key = "hecate-offload/workspace/task/run/" + "a" * 32 + ".bin"
    blob = Blob.from_bytes(b"data")
    metadata = {
        "object_ref": key,
        "content_digest": f"sha256:{blob.sha256}",
        "size_bytes": blob.size,
        "offloaded": True,
        "receipt_release": "ordinary/v1",
        "source_scopes": ["example"],
    }
    verify_offload(key, blob, encode_json(metadata))
    for field, wrong_value in (("object_ref", "other"), ("size_bytes", 42), ("source_scopes", {})):
        with pytest.raises(ReferenceBackupError, match="offload_metadata_mismatch"):
            verify_offload(key, blob, encode_json({**metadata, field: wrong_value}))


async def test_reference_probe_removes_its_key_after_read_failure():
    calls = []

    class FailedReadStorage:
        async def upload(self, key, data):
            calls.append(("write", key))
            self.size = len(data)

        async def list_objects(self, key):
            return [SimpleNamespace(key=key, size_bytes=self.size)]

        async def download(self, key):
            raise OSError("synthetic read failure")

        async def delete(self, key):
            calls.append(("delete", key))

    with pytest.raises(OSError, match="synthetic"):
        await probe_storage(FailedReadStorage())
    assert calls[0][0] == "write"
    assert calls[0][1].startswith("_hecate_preflight/")
    assert calls[1] == ("delete", calls[0][1])


async def test_recovery_guard_refuses_missing_release_even_after_verified_report(tmp_path, monkeypatch):
    monkeypatch.setattr(reference, "PROTECTION", tmp_path)
    monkeypatch.setattr(reference, "_deployment", lambda: ("recovery", "hecate-restore-test"))
    (tmp_path / "verified.json").write_text('{"restore_status":"verified"}', encoding="utf-8")
    for _ in range(2):
        with pytest.raises(ReferenceBackupError, match="recovery_dispatch_paused"):
            await reference.verify_dispatch_start()


async def test_restore_refuses_to_reuse_attempt_before_opening_database(backup_set, tmp_path, monkeypatch):
    root, _ = backup_set
    protection = tmp_path / "guard"
    protection.mkdir()
    (protection / "attempt.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(reference, "PROTECTION", protection)
    with pytest.raises(ReferenceBackupError, match="fresh_target_required"):
        await reference._restore("hecate-restore-test", open_bundle(root))


@pytest.mark.parametrize("fault", ["concurrent_change", "destination_failure"])
async def test_copy_failure_does_not_publish_a_complete_set(tmp_path, fault):
    (tmp_path / "objects").mkdir()

    class Source:
        listed = 0

        async def list_objects(self):
            self.listed += 1
            entries = [ObjectMetadata("body", 4, "unchanged")]
            if self.listed == 2 and fault == "concurrent_change":
                entries.append(ObjectMetadata("late", 1, "new"))
            return entries

        async def download(self, key):
            assert key == "body"
            return b"data"

    class Destination:
        async def upload(self, key, data):
            if fault == "destination_failure":
                raise OSError("synthetic destination outage")
            self.data = data

        async def download(self, key):
            return self.data

    with pytest.raises((ReferenceBackupError, OSError), match="inventory_changed|destination outage"):
        await reference._copy_objects(
            tmp_path,
            "reference/tmp",
            {LOGICAL_PRIMARY_DATA: LOGICAL_PRIMARY_DATA, LOGICAL_SKILL_PACKAGES: LOGICAL_SKILL_PACKAGES},
            {LOGICAL_PRIMARY_DATA: Source()},
            Destination(),
        )
    assert not (tmp_path / "manifest.json").exists()


@pytest.mark.skipif(not os.environ.get("HECATE_M3_T5A_TEST_IMAGE"), reason="Requires a built reference Docker image")
@pytest.mark.timeout(900)
def test_reference_rehearsal_in_docker(tmp_path):
    project = Path(__file__).resolve().parents[2]
    result = subprocess.run(  # noqa: S603
        [
            sys.executable,
            str(project / "scripts" / "m3_t5a_recovery.py"),
            "--work-dir",
            str(tmp_path / "rehearsal"),
            "--image",
            os.environ["HECATE_M3_T5A_TEST_IMAGE"],
            "--audit",
            "--release",
            "--accept-unresolved",
            "--cleanup",
        ],
        capture_output=True,
        text=True,
        timeout=800,
        check=False,
    )
    report = json.loads(result.stdout)
    assert result.returncode == 0, report
    assert report["backup_while_dispatch_running"] == "refused"
    assert report["restore_retry_on_same_target"] == "refused"
    assert report["guard_before_restore"] == report["guard_after_restart"] == "process_exit_without_asgi_startup"
    assert report["restore"]["reference_counts"] == {"artifact_objects": 1, "offload_pairs": 1, "skill_packages": 1}
    assert report["backup"]["database_counts"] == report["restore"]["database_counts"]
    counts = report["restore"]["database_counts"]
    assert counts["succeeded_actions"] == counts["pending_reconciliation"] == counts["consumed_approvals"] == 1
    assert counts["active_freezes"] == counts["revoked_approvals"] == 1
    assert (
        counts["run_in_flight"] == counts["run_waiting"] == counts["run_terminal"] == counts["run_reconciliation"] == 1
    )
    categories = {row["category"] for row in report["restore"]["operator_review_records"]}
    assert {"action_pending_reconciliation", "run_waiting_approval", "run_reconciliation_required"} <= categories
    assert report["released_startup"] == "healthy"
    assert report["synthetic_dispatch"]["fresh_dispatch"] == 1
    assert report["synthetic_dispatch"]["duplicate_dispatches"] == 0
    assert report["synthetic_dispatch"]["approval_reconsumed"] is False
