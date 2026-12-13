"""Harness checkpoint persistence over the durable schema (M2-T1b §6.2).

These rows are a recovery authority: the suite pins the write-epoch CAS,
corruption versus unavailability versus absence, parent/namespace scoping,
thread deletion, and the cross-process path (two store instances over one
SQLite file — or the same PostgreSQL database when configured).
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace

import pytest
from hecate_durable.storage import SqlDurableStore
from hecate_durable.storage.harness_checkpoints import (
    attach_harness_checkpoint_store,
    attach_harness_run_record_store,
)
from hecate_durable.storage.lease import task_dispatch_lease_key
from hecate_durable.storage.models import Base, HarnessCheckpointRow
from hecate_runtime.harness_checkpoint import (
    HarnessCheckpointCorruptError,
    HarnessCheckpointRecord,
    HarnessCheckpointUnavailableError,
    StaleHarnessCheckpointWriteError,
)


def _record(
    epoch: int, checkpoint_id: str, *, thread: str = "dar-dur-1", parent: str | None = None
) -> HarnessCheckpointRecord:
    return HarnessCheckpointRecord(
        thread_id=thread,
        checkpoint_ns="",
        checkpoint_id=checkpoint_id,
        parent_checkpoint_id=parent,
        write_epoch=epoch,
        binding_digest="d" * 64,
        body={
            "format_version": 1,
            "checkpoint_type": "json",
            "checkpoint_payload": "e30=",  # base64("{}")
            "metadata_type": "json",
            "metadata_payload": "e30=",
        },
        metadata={"source": "loop", "step": epoch},
    )


def _fresh_file_store(url: str) -> SqlDurableStore:
    store = SqlDurableStore(url)
    Base.metadata.create_all(store.engine)
    return store


def test_run_delivery_journal_redacts_credentials(store):
    records = attach_harness_run_record_store(store)
    records.save_sync(
        run_id="run",
        idempotency_key="idem",
        workspace_id="workspace",
        state="resuming",
        binding_digest="binding",
        config_digest="config",
        request_snapshot={"task_ref": {"issuer_domain": "test", "id": "task"}},
        detail={
            "input_delivery": {
                "delivered": ["rev-1"],
                "last_delivery_result": {"status": "succeeded", "final_text": "Bearer synthetic.test-value"},
            }
        },
    )
    saved = records.load_by_run_id_sync("run")
    assert saved is not None
    progress = saved["detail"]["input_delivery"]
    assert progress["delivered"] == ["rev-1"]
    assert progress["last_delivery_result"]["status"] == "succeeded"
    assert progress["last_delivery_result"]["final_text"]["secret_ref"].startswith("redacted:")


async def test_save_and_load_roundtrip(store):
    saver = attach_harness_checkpoint_store(store)
    await saver.save(_record(1, "ck-1"))
    await saver.save(_record(2, "ck-2", parent="ck-1"))
    loaded = await saver.load("dar-dur-1", "", "ck-2")
    assert loaded is not None
    assert loaded.parent_checkpoint_id == "ck-1"
    assert loaded.write_epoch == 2
    assert loaded.binding_digest == "d" * 64
    assert loaded.body["format_version"] == 1
    assert await saver.load("dar-dur-1", "", "missing") is None
    assert await saver.load("other-thread", "", "ck-1") is None


async def test_load_latest_returns_newest_epoch(store):
    saver = attach_harness_checkpoint_store(store)
    await saver.save(_record(1, "ck-1"))
    await saver.save(_record(2, "ck-2", parent="ck-1"))
    latest = await saver.load_latest("dar-dur-1", "")
    assert latest is not None and latest.checkpoint_id == "ck-2"
    assert await saver.current_epoch("dar-dur-1", "") == 2


async def test_stale_epoch_write_is_refused(store):
    saver = attach_harness_checkpoint_store(store)
    await saver.save(_record(3, "ck-3"))
    with pytest.raises(StaleHarnessCheckpointWriteError):
        await saver.save(_record(2, "ck-2"))
    # Idempotent rewrite of the same checkpoint under its own epoch is fine.
    await saver.save(_record(3, "ck-3"))


async def test_listing_is_newest_first_and_scoped_by_namespace(store):
    saver = attach_harness_checkpoint_store(store)
    await saver.save(_record(1, "ck-1"))
    await saver.save(_record(2, "ck-2"))
    rows = await saver.list("dar-dur-1", "", limit=10)
    assert [row.checkpoint_id for row in rows] == ["ck-2", "ck-1"]
    assert [row.checkpoint_id for row in await saver.list("dar-dur-1", "", limit=1)] == ["ck-2"]


async def test_delete_thread_removes_every_row(store):
    saver = attach_harness_checkpoint_store(store)
    await saver.save(_record(1, "ck-1"))
    await saver.save(_record(2, "ck-2", thread="dar-dur-2"))
    assert await saver.delete_thread("dar-dur-1") == 1
    assert await saver.load("dar-dur-1", "", "ck-1") is None
    assert await saver.load("dar-dur-2", "", "ck-2") is not None


async def test_corrupt_body_is_corruption_never_a_miss(store):
    saver = attach_harness_checkpoint_store(store)
    broken = _record(1, "ck-x")
    object.__setattr__(broken, "body", "not-an-object")
    await saver.save(broken)
    with pytest.raises(HarnessCheckpointCorruptError):
        await saver.load("dar-dur-1", "", "ck-x")
    with pytest.raises(HarnessCheckpointCorruptError):
        await saver.load_latest("dar-dur-1", "")


async def test_transport_failure_is_unavailable_never_a_miss(store, monkeypatch):
    saver = attach_harness_checkpoint_store(store)
    await saver.save(_record(1, "ck-1"))

    def boom(*args, **kwargs):
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(saver, "load_sync", boom)
    with pytest.raises(HarnessCheckpointUnavailableError):
        await saver.load("dar-dur-1", "", "ck-1")


async def test_credentials_in_metadata_are_redacted(store):
    saver = attach_harness_checkpoint_store(store)
    record = HarnessCheckpointRecord(
        thread_id="dar-dur-1",
        checkpoint_ns="",
        checkpoint_id="ck-secret",
        parent_checkpoint_id=None,
        write_epoch=1,
        binding_digest=None,
        body={"format_version": 1, "checkpoint_type": "json", "checkpoint_payload": "e30="},
        metadata={"api_key": "sk-super-secret-value", "step": 1},
    )
    await saver.save(record)
    loaded = await saver.load("dar-dur-1", "", "ck-secret")
    assert loaded is not None
    assert "sk-super-secret-value" not in str(loaded.metadata)
    assert loaded.metadata["step"] == 1


async def test_checkpoint_rewrite_redacts_body_before_storing_its_digest(store):
    saver = attach_harness_checkpoint_store(store)
    record = _record(1, "ck-rewrite")
    await saver.save(record)
    revised = replace(record, body={**record.body, "api_key": "sk-super-secret-value"})
    await saver.save(revised)
    loaded = await saver.load("dar-dur-1", "", "ck-rewrite")
    assert loaded is not None
    assert "sk-super-secret-value" not in str(loaded.body)


async def test_two_store_instances_share_one_durable_file(tmp_path):
    """Cross-process: a fresh instance reads what the first persisted."""
    url = f"sqlite:///{(tmp_path / 'harness_ckpt.db').as_posix()}"
    first = _fresh_file_store(url)
    saver_a = attach_harness_checkpoint_store(first)
    await saver_a.save(_record(1, "ck-1"))
    await saver_a.save(_record(2, "ck-2", parent="ck-1"))
    first.dispose()

    second = SqlDurableStore(url)  # the "new process": same file, fresh objects
    saver_b = attach_harness_checkpoint_store(second)
    latest = await saver_b.load_latest("dar-dur-1", "")
    assert latest is not None and latest.checkpoint_id == "ck-2"
    assert await saver_b.current_epoch("dar-dur-1", "") == 2
    with pytest.raises(StaleHarnessCheckpointWriteError):
        await saver_b.save(_record(1, "ck-1-older"))
    second.dispose()


async def test_schema_bootstrap_creates_the_table(tmp_path):
    """``Base.metadata.create_all`` picks the harness table up with the rest."""
    from sqlalchemy import inspect

    url = f"sqlite:///{(tmp_path / 'bootstrap.db').as_posix()}"
    store = SqlDurableStore(url)
    try:
        Base.metadata.create_all(store.engine)
        with store.engine.connect() as connection:
            names = set(inspect(connection).get_table_names())
        assert "durable_harness_checkpoint" in names
    finally:
        store.dispose()


async def test_write_epoch_is_bound_to_the_worker_lease(tmp_path):
    """P1 rework: a superseded worker cannot persist checkpoint progress.

    Epoch allocation rides the lease generation and every write validates
    the live fence in-transaction — the reviewer's repro (an old saver
    landing the newest epoch after a takeover) must stay refused.
    """
    from hecate_durable.storage.harness_checkpoints import attach_harness_checkpoint_store

    url = f"sqlite:///{(tmp_path / 'lease_epoch.db').as_posix()}"
    store = _fresh_file_store(url)
    lease_key = task_dispatch_lease_key("hecate", "task-lease")
    lease_a = store.leases.acquire(lease_key, holder="worker-a", ttl_seconds=900)
    assert lease_a is not None
    saver_a = attach_harness_checkpoint_store(store)
    record_a = _record(lease_a.fencing_token, "ck-a")
    await saver_a.save(record_a, expected_lease=lease_a)

    # Worker A's lease lapses; worker B takes over (token bumps).
    assert store.leases.release(lease_key, "worker-a")
    lease_b = store.leases.acquire(lease_key, holder="worker-b", ttl_seconds=900)
    assert lease_b is not None and lease_b.fencing_token > lease_a.fencing_token
    saver_b = attach_harness_checkpoint_store(store)
    await saver_b.save(_record(lease_b.fencing_token, "ck-b", parent="ck-a"), expected_lease=lease_b)

    # The stale worker tries to write again with its old fence.
    with pytest.raises(StaleHarnessCheckpointWriteError):
        await saver_a.save(_record(lease_a.fencing_token + 10, "ck-a-stale"), expected_lease=lease_a)
    latest = await saver_b.load_latest("dar-dur-1", "")
    assert latest is not None and latest.checkpoint_id == "ck-b"
    store.dispose()


async def test_concurrent_epoch_races_refuse_the_loser(tmp_path):
    """Two workers racing epochs: the lower write loses, never overwrites."""
    from hecate_durable.storage.harness_checkpoints import attach_harness_checkpoint_store

    url = f"sqlite:///{(tmp_path / 'race.db').as_posix()}"
    store = _fresh_file_store(url)
    saver = attach_harness_checkpoint_store(store)
    await saver.save(_record(1, "ck-1"))
    current = await saver.current_epoch("dar-dur-1", "")
    winner_wrote = False

    async def race(epoch: int, checkpoint_id: str) -> bool:
        try:
            await saver.save(_record(epoch, checkpoint_id))
            return True
        except StaleHarnessCheckpointWriteError:
            return False

    results = await asyncio.gather(race(current + 1, "ck-winner"), race(current + 1, "ck-loser"))
    winner_wrote = sum(results) == 1
    assert winner_wrote, "exactly one racer wins the epoch"
    latest = await saver.load_latest("dar-dur-1", "")
    assert latest is not None and latest.checkpoint_id in ("ck-winner", "ck-loser")
    store.dispose()


async def test_tampered_body_fails_the_integrity_digest(store, monkeypatch):
    """A persisted row whose body was edited outside the store is corrupt."""
    from sqlalchemy import update

    saver = attach_harness_checkpoint_store(store)
    await saver.save(_record(1, "ck-tamper"))

    def tamper(sync_session_factory):
        with sync_session_factory() as session, session.begin():
            session.execute(
                update(HarnessCheckpointRow)
                .where(HarnessCheckpointRow.checkpoint_id == "ck-tamper")
                .values(body={"checkpoint_type": "json", "checkpoint_payload": "e30="})
            )

    await asyncio.to_thread(tamper, store.session_factory)
    with pytest.raises(HarnessCheckpointCorruptError):
        await saver.load("dar-dur-1", "", "ck-tamper")


async def test_pending_write_values_scan_credentials(store):
    """Secret-shaped pending-write and metadata values persist as refs."""
    saver = attach_harness_checkpoint_store(store)
    record = HarnessCheckpointRecord(
        thread_id="dar-dur-1",
        checkpoint_ns="",
        checkpoint_id="ck-cred",
        parent_checkpoint_id=None,
        write_epoch=1,
        binding_digest="d" * 64,
        body={
            "format_version": 1,
            "checkpoint_type": "json",
            "checkpoint_payload": "e30=",
            "metadata_type": "json",
            "metadata_payload": "e30=",
            "pending_writes": [["task-1", "messages", {"api_key": "sk-plaintext-value"}]],
        },
        metadata={"api_key": "sk-plaintext-value", "step": 1},
    )
    await saver.save(record)
    loaded = await saver.load("dar-dur-1", "", "ck-cred")
    assert loaded is not None
    assert "sk-plaintext-value" not in json.dumps(loaded.metadata)
    persisted_pending = json.dumps(loaded.body.get("pending_writes"))
    assert "sk-plaintext-value" not in persisted_pending
