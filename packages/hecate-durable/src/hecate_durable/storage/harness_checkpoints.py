"""SQL persistence for governed harness reasoning checkpoints (M2-T1b).

Implements the runtime's framework-free
:class:`hecate_runtime.harness_checkpoint.HarnessCheckpointStore` seam over
the package-owned ``durable_harness_checkpoint`` table. These rows are a
*recovery authority* (not the discardable ``durable_checkpoint`` cache):

- ``save`` enforces the per-thread monotonic write-epoch CAS in one
  transaction — an expired worker that writes an older epoch loses and
  receives :class:`StaleHarnessCheckpointWriteError` instead of silently
  overwriting newer progress;
- ``save`` additionally binds the write to the worker's live dispatch
  fence (``expected_lease``): the presented lease generation is validated
  against the authoritative lease row in the SAME transaction, so a
  superseded worker can neither mint a newer epoch nor overwrite newer
  progress even when its epoch arithmetic would pass the CAS;
- a row that cannot be parsed — or whose body no longer matches its
  recorded integrity digest — raises
  :class:`HarnessCheckpointCorruptError`: corruption is never downgraded
  to "no checkpoint";
- transport/dialect failures raise
  :class:`HarnessCheckpointUnavailableError` — a brief storage outage keeps
  the run recoverable instead of fabricating a first-execution verdict;
- the persisted body and metadata pass the shared zero-plaintext-credential
  guard before the integrity digest is taken (the harness payload inside
  the body is the adapter's opaque JSON and receives the same scan).

The same module hosts :class:`SqlHarnessRunRecordStore`, the
idempotency-keyed cross-process resume record for governed harness runs.
"""

from __future__ import annotations

import asyncio
import builtins
from datetime import UTC, datetime
from typing import Any

from hecate_runtime.harness_checkpoint import (
    HarnessCheckpointCorruptError,
    HarnessCheckpointRecord,
    HarnessCheckpointStore,
    HarnessCheckpointUnavailableError,
    StaleHarnessCheckpointWriteError,
)

from hecate_durable.credential_guard import redact_plaintext_credentials
from hecate_durable.storage.lease import LeaseHandle, StaleFenceError, task_dispatch_lease_key
from hecate_durable.storage.models import HarnessCheckpointRow, HarnessRunRecordRow

HARNESS_EVENT_TAIL_SIZE = 500


class SqlHarnessCheckpointStore(HarnessCheckpointStore):
    """HarnessCheckpointStore implementation over SQLAlchemy 2.0 (sync engine).

    The contract is async; sync engine access follows the package's
    ``asyncio.to_thread`` pattern (the same shape as ``SqlCheckpointStore``).
    """

    def __init__(self, session_factory, *, leases=None) -> None:
        # A configured sessionmaker (e.g. ``SqlDurableStore.session_factory``).
        # ``leases`` — the durable package's LeaseManager; when wired, writes
        # presenting ``expected_lease`` are validated against the LIVE lease
        # row inside the save transaction.
        self._session_factory = session_factory
        self._leases = leases

    # -- sync core ------------------------------------------------------------------

    def load_sync(self, thread_id: str, checkpoint_ns: str, checkpoint_id: str) -> HarnessCheckpointRecord | None:
        from sqlalchemy import select

        with self._read() as session:
            row = session.execute(
                select(HarnessCheckpointRow).where(
                    HarnessCheckpointRow.thread_id == thread_id,
                    HarnessCheckpointRow.checkpoint_ns == checkpoint_ns,
                    HarnessCheckpointRow.checkpoint_id == checkpoint_id,
                )
            ).scalar_one_or_none()
            return None if row is None else self._record_of(row)

    def load_latest_sync(self, thread_id: str, checkpoint_ns: str) -> HarnessCheckpointRecord | None:
        from sqlalchemy import select

        with self._read() as session:
            row = session.execute(
                select(HarnessCheckpointRow)
                .where(
                    HarnessCheckpointRow.thread_id == thread_id,
                    HarnessCheckpointRow.checkpoint_ns == checkpoint_ns,
                )
                .order_by(HarnessCheckpointRow.write_epoch.desc(), HarnessCheckpointRow.checkpoint_id.desc())
                .limit(1)
            ).scalar_one_or_none()
            return None if row is None else self._record_of(row)

    def save_sync(self, record: HarnessCheckpointRecord, *, expected_lease=None) -> None:
        from sqlalchemy import select

        from .lease import LeaseHandle

        metadata, _ = redact_plaintext_credentials(record.metadata)
        body = record.body if isinstance(record.body, dict) else record.body
        if isinstance(body, dict):
            # Zero-plaintext guard over the whole persisted body (metadata,
            # JSON pending writes, anything a host wrote raw): secret-shaped
            # plaintext becomes a secret_ref in the persisted copy.
            body, _ = redact_plaintext_credentials(body)
        body_digest = self._body_digest(body)
        try:
            with self._session_factory() as session, session.begin():
                if expected_lease is not None:
                    # The write binds to the worker's dispatch fence: the
                    # presented generation must still be the live holder in
                    # this same transaction, or the write is refused.
                    if self._leases is None:
                        raise StaleHarnessCheckpointWriteError(record.thread_id, record.write_epoch, -1)
                    self._leases.assert_valid(
                        session,
                        LeaseHandle(
                            expected_lease.lease_key,
                            expected_lease.holder,
                            expected_lease.fencing_token,
                            "",
                        ),
                    )
                latest = session.execute(
                    select(HarnessCheckpointRow.write_epoch)
                    .where(
                        HarnessCheckpointRow.thread_id == record.thread_id,
                        HarnessCheckpointRow.checkpoint_ns == record.checkpoint_ns,
                    )
                    .order_by(HarnessCheckpointRow.write_epoch.desc())
                    .limit(1)
                ).scalar_one_or_none()
                current = int(latest or 0)
                existing = session.execute(
                    select(HarnessCheckpointRow).where(
                        HarnessCheckpointRow.thread_id == record.thread_id,
                        HarnessCheckpointRow.checkpoint_ns == record.checkpoint_ns,
                        HarnessCheckpointRow.checkpoint_id == record.checkpoint_id,
                    )
                ).scalar_one_or_none()
                if existing is not None and record.write_epoch == existing.write_epoch:
                    self._overwrite(existing, record, body, metadata, body_digest)
                    return
                if record.write_epoch <= current:
                    raise StaleHarnessCheckpointWriteError(record.thread_id, record.write_epoch, current)
                if existing is not None:
                    # Fenced overwrite: the SAME checkpoint row progresses to a
                    # strictly newer epoch (e.g. pending writes appended by the
                    # lease holder) — an expired worker's lower epoch is
                    # refused above, never silently merged.
                    self._overwrite(existing, record, body, metadata, body_digest)
                    existing.write_epoch = int(record.write_epoch)
                    return
                session.add(
                    HarnessCheckpointRow(
                        thread_id=record.thread_id,
                        checkpoint_ns=record.checkpoint_ns,
                        checkpoint_id=record.checkpoint_id,
                        parent_checkpoint_id=record.parent_checkpoint_id,
                        write_epoch=int(record.write_epoch),
                        binding_digest=record.binding_digest,
                        body=body,
                        body_sha256=body_digest,
                        metadata_json=metadata,
                        created_at=datetime.now(UTC).isoformat(),
                    )
                )
        except StaleFenceError as exc:
            raise StaleHarnessCheckpointWriteError(
                record.thread_id,
                record.write_epoch,
                exc.current_token,
            ) from exc
        except StaleHarnessCheckpointWriteError:
            raise
        except HarnessCheckpointCorruptError:
            raise
        except Exception as exc:
            raise HarnessCheckpointUnavailableError(f"harness checkpoint save failed: {exc}") from exc

    def list_sync(self, thread_id: str, checkpoint_ns: str, *, limit: int = 10) -> list[HarnessCheckpointRecord]:
        from sqlalchemy import select

        with self._read() as session:
            rows = (
                session.execute(
                    select(HarnessCheckpointRow)
                    .where(
                        HarnessCheckpointRow.thread_id == thread_id,
                        HarnessCheckpointRow.checkpoint_ns == checkpoint_ns,
                    )
                    .order_by(HarnessCheckpointRow.write_epoch.desc(), HarnessCheckpointRow.checkpoint_id.desc())
                    .limit(limit)
                )
                .scalars()
                .all()
            )
            return [self._record_of(row) for row in rows]

    def delete_thread_sync(self, thread_id: str) -> int:
        from sqlalchemy import delete

        try:
            with self._session_factory() as session, session.begin():
                result = session.execute(
                    delete(HarnessCheckpointRow).where(HarnessCheckpointRow.thread_id == thread_id)
                )
                return int(result.rowcount or 0)
        except Exception as exc:
            raise HarnessCheckpointUnavailableError(f"harness checkpoint delete failed: {exc}") from exc

    def current_epoch_sync(self, thread_id: str, checkpoint_ns: str) -> int:
        from sqlalchemy import func, select

        with self._read() as session:
            epoch = session.execute(
                select(func.max(HarnessCheckpointRow.write_epoch)).where(
                    HarnessCheckpointRow.thread_id == thread_id,
                    HarnessCheckpointRow.checkpoint_ns == checkpoint_ns,
                )
            ).scalar_one_or_none()
            return int(epoch or 0)

    # -- async contract ----------------------------------------------------------------

    async def load(self, thread_id: str, checkpoint_ns: str, checkpoint_id: str) -> HarnessCheckpointRecord | None:
        try:
            return await asyncio.to_thread(self.load_sync, thread_id, checkpoint_ns, checkpoint_id)
        except HarnessCheckpointCorruptError:
            raise
        except HarnessCheckpointUnavailableError:
            raise
        except Exception as exc:
            raise HarnessCheckpointUnavailableError(f"harness checkpoint load failed: {exc}") from exc

    async def load_latest(self, thread_id: str, checkpoint_ns: str) -> HarnessCheckpointRecord | None:
        try:
            return await asyncio.to_thread(self.load_latest_sync, thread_id, checkpoint_ns)
        except HarnessCheckpointCorruptError:
            raise
        except HarnessCheckpointUnavailableError:
            raise
        except Exception as exc:
            raise HarnessCheckpointUnavailableError(f"harness checkpoint load failed: {exc}") from exc

    async def save(self, record: HarnessCheckpointRecord, *, expected_lease=None) -> None:
        await asyncio.to_thread(self.save_sync, record, expected_lease=expected_lease)

    async def list(self, thread_id: str, checkpoint_ns: str, *, limit: int = 10) -> list[HarnessCheckpointRecord]:
        return await asyncio.to_thread(self.list_sync, thread_id, checkpoint_ns, limit=limit)

    async def delete_thread(self, thread_id: str) -> int:
        return await asyncio.to_thread(self.delete_thread_sync, thread_id)

    async def current_epoch(self, thread_id: str, checkpoint_ns: str) -> int:
        return await asyncio.to_thread(self.current_epoch_sync, thread_id, checkpoint_ns)

    # -- helpers ----------------------------------------------------------------------

    def _read(self):
        """Autocommit read session when the store exposes one (see SqlDurableStore)."""
        read_factory = getattr(self, "_read_session_factory", None) or self._session_factory
        return read_factory()

    @staticmethod
    def _body_digest(body: Any) -> str | None:
        """Tamper-evidence digest over the persisted body JSON."""
        import hashlib
        import json

        try:
            return (
                "sha256:"
                + hashlib.sha256(
                    json.dumps(body, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
                ).hexdigest()
            )
        except (TypeError, ValueError):  # pragma: no cover — non-JSON bodies cannot digest
            return None

    @staticmethod
    def _overwrite(
        existing: HarnessCheckpointRow,
        record: HarnessCheckpointRecord,
        body: dict,
        metadata: dict,
        body_digest: str | None,
    ) -> None:
        """Idempotent re-write of the same checkpoint under the same epoch."""
        try:
            existing.parent_checkpoint_id = record.parent_checkpoint_id
            existing.binding_digest = record.binding_digest
            existing.body = body
            existing.body_sha256 = body_digest
            existing.metadata_json = metadata
        except Exception as exc:  # pragma: no cover — column coercion failures
            raise HarnessCheckpointCorruptError(f"harness checkpoint overwrite failed: {exc}") from exc

    @classmethod
    def _record_of(cls, row: HarnessCheckpointRow) -> HarnessCheckpointRecord:
        try:
            body = row.body
            metadata = row.metadata_json or {}
            if not isinstance(body, dict):
                raise ValueError("checkpoint body is not a JSON object")
            if row.body_sha256 is not None and cls._body_digest(body) != row.body_sha256:
                raise ValueError("checkpoint body does not match its recorded integrity digest")
            return HarnessCheckpointRecord(
                thread_id=row.thread_id,
                checkpoint_ns=row.checkpoint_ns,
                checkpoint_id=row.checkpoint_id,
                parent_checkpoint_id=row.parent_checkpoint_id,
                write_epoch=int(row.write_epoch),
                binding_digest=row.binding_digest,
                body=body,
                metadata=metadata,
            )
        except Exception as exc:
            raise HarnessCheckpointCorruptError(
                f"harness checkpoint row {row.checkpoint_id!r} is corrupt: {exc}"
            ) from exc

    async def list_ids(self, thread_id: str, checkpoint_ns: str) -> builtins.list[str]:
        """Debug helper: checkpoint ids of one thread, newest first."""
        rows = await self.list(thread_id, checkpoint_ns, limit=50)
        return [row.checkpoint_id for row in rows]


def attach_harness_checkpoint_store(store) -> SqlHarnessCheckpointStore:
    """Build the checkpoint store over an existing ``SqlDurableStore``."""
    factory = SqlHarnessCheckpointStore(store.session_factory, leases=store.leases)
    # Reuse the store's autocommit read engine when it has one (mirrors the
    # ledger's read path so checkpoint reads never convoy behind writers).
    read_factory = getattr(store, "_read_session_factory", None)
    if read_factory is not None:
        factory._read_session_factory = read_factory  # noqa: SLF001 — same-package wiring
    return factory


class SqlHarnessRunRecordStore:
    """Cross-process recovery records for governed harness runs (M2-T1b).

    Idempotency-keyed and tenant-scoped: a fresh worker re-submitting the
    same key finds the paused run's durable record, and the recorded
    binding/config digests arbitrate the resume (配置冻结) while the
    workspace scope refuses cross-tenant adoption.
    """

    def __init__(self, session_factory, store=None) -> None:
        self._session_factory = session_factory
        self._store = store

    def save_sync(
        self,
        *,
        run_id: str,
        idempotency_key: str,
        workspace_id: str | None,
        state: str,
        binding_digest: str | None,
        config_digest: str | None,
        request_snapshot: dict,
        wait: dict | None = None,
        detail: dict | None = None,
        lease: LeaseHandle | None = None,
    ) -> None:
        from datetime import UTC, datetime

        from sqlalchemy import select

        now = datetime.now(UTC).isoformat()
        request_snapshot, _ = redact_plaintext_credentials(request_snapshot)
        wait, _ = redact_plaintext_credentials(wait)
        detail, _ = redact_plaintext_credentials(detail or {})
        try:
            with self._session_factory() as session, session.begin():
                if lease is not None:
                    self._assert_task_lease(session, request_snapshot, lease)
                # A re-armed run updates only the original durable identity.
                row = session.execute(
                    select(HarnessRunRecordRow).where(HarnessRunRecordRow.idempotency_key == idempotency_key)
                ).scalar_one_or_none()
                if row is None:
                    session.add(
                        HarnessRunRecordRow(
                            run_id=run_id,
                            idempotency_key=idempotency_key,
                            workspace_id=workspace_id,
                            state=state,
                            binding_digest=binding_digest,
                            config_digest=config_digest,
                            request_snapshot=request_snapshot,
                            wait=wait,
                            detail=detail,
                            created_at=now,
                            updated_at=now,
                        )
                    )
                    return
                if (row.run_id, row.workspace_id, row.config_digest) != (run_id, workspace_id, config_digest):
                    raise ValueError("harness run record already belongs to another execution")
                row.state = state
                row.binding_digest = binding_digest
                row.request_snapshot = request_snapshot
                row.wait = wait
                # Merge, not replace: the durable detail carries facts owned
                # by other contract paths (the resume claim's
                # ``resume_holder`` / ``resume_lease_token`` fencing facts).
                # A blind replace would silently erase the takeover basis a
                # crashed worker's successor needs.
                row.detail = {**(row.detail or {}), **detail}
                row.updated_at = now
        except Exception as exc:
            raise HarnessCheckpointUnavailableError(f"harness run record save failed: {exc}") from exc

    def load_by_idempotency_key_sync(self, idempotency_key: str, workspace_id: str | None) -> dict | None:
        """The record for one key, tenant-checked; a foreign workspace is a refusal."""
        from sqlalchemy import select

        with self._read() as session:
            row = session.execute(
                select(HarnessRunRecordRow).where(HarnessRunRecordRow.idempotency_key == idempotency_key)
            ).scalar_one_or_none()
            if row is None:
                return None
            if (workspace_id is not None or row.workspace_id is not None) and row.workspace_id != workspace_id:
                raise HarnessCheckpointUnavailableError(
                    f"harness run record {row.run_id!r} belongs to another workspace; resume refused"
                )
            return self._row_dict(row)

    def load_by_run_id_sync(self, run_id: str) -> dict | None:
        from sqlalchemy import select

        with self._read() as session:
            row = session.execute(
                select(HarnessRunRecordRow).where(HarnessRunRecordRow.run_id == run_id)
            ).scalar_one_or_none()
            return None if row is None else self._row_dict(row)

    def record_judgment_sync(self, idempotency_key: str, judgment: dict) -> None:
        """Persist the host's approval judgment beside the paused run (once).

        The judgment is part of the durable wait record: a fresh worker
        reads it instead of re-asking, and its presence is what makes the
        approval consumable exactly once.
        """
        from datetime import UTC, datetime

        from sqlalchemy import select

        now = datetime.now(UTC).isoformat()
        with self._session_factory() as session, session.begin():
            row = session.execute(
                select(HarnessRunRecordRow).where(HarnessRunRecordRow.idempotency_key == idempotency_key)
            ).scalar_one_or_none()
            if row is None:
                raise HarnessCheckpointUnavailableError(f"harness run record {idempotency_key!r} is missing")
            judgments = dict(row.wait or {}).get("judgments") or {}
            key = str(judgment.get("action_key") or judgment.get("tool") or "")
            if key and key in judgments:
                return  # idempotent: the judgment is already durable
            judgments[key] = judgment
            merged_wait = {**(row.wait or {}), "judgments": judgments}
            row.wait, _ = redact_plaintext_credentials(merged_wait)
            row.updated_at = now

    def read_judgment_sync(self, idempotency_key: str) -> dict:
        """The durable approval judgments of one paused run (host-read)."""
        from sqlalchemy import select

        with self._read() as session:
            row = session.execute(
                select(HarnessRunRecordRow).where(HarnessRunRecordRow.idempotency_key == idempotency_key)
            ).scalar_one_or_none()
            if row is None:
                return {}
            return dict((row.wait or {}).get("judgments") or {})

    def _assert_task_lease(self, session, snapshot: dict, lease: LeaseHandle) -> None:
        task_ref = snapshot.get("task_ref") or {}
        expected_key = task_dispatch_lease_key(task_ref.get("issuer_domain", ""), task_ref.get("id", ""))
        if self._store is None or lease.lease_key != expected_key:
            raise ValueError("harness run requires its own task dispatch lease")
        self._store.leases.assert_valid(session, lease)

    def claim_resume_sync(self, run_id: str, *, lease: LeaseHandle) -> dict | None:
        """Transactionally claim a paused or dead-worker run for resume.

        A conditional CAS: concurrent or replayed resume commands produce
        exactly one winner; the loser receives ``None`` and must not
        re-arm.

        ``paused`` claims unconditionally (the run is suspended, nobody is
        driving it). ``resuming`` and ``running`` take over only with a
        fencing token STRICTLY greater than the one recorded with the run
        (its creation write, or a stuck earlier claim): the in-memory run
        of a worker that lost or released its lease is unrecoverable, so
        the takeover arbitrates on the lease generation — the same or an
        older generation is refused.
        """
        from sqlalchemy import select, update

        now = datetime.now(UTC).isoformat()
        with self._session_factory() as session, session.begin():
            row = session.execute(
                select(HarnessRunRecordRow).where(HarnessRunRecordRow.run_id == run_id)
            ).scalar_one_or_none()
            if row is None:
                return None
            try:
                self._assert_task_lease(session, row.request_snapshot or {}, lease)
            except (StaleFenceError, ValueError):
                return None
            detail = dict(row.detail or {})
            stored_token = detail.get("resume_lease_token")
            if row.state in ("resuming", "running"):
                claimed_token = stored_token if isinstance(stored_token, int) else detail.get("harness_worker_fence")
                takeover = isinstance(claimed_token, int) and lease.fencing_token > claimed_token
                if not takeover:
                    return None
            elif row.state != "paused":
                return None
            new_detail = {**detail, "resume_holder": lease.holder, "resume_lease_token": lease.fencing_token}
            claimed = session.execute(
                update(HarnessRunRecordRow)
                .where(
                    HarnessRunRecordRow.run_id == run_id,
                    HarnessRunRecordRow.state == row.state,
                    HarnessRunRecordRow.updated_at == row.updated_at,
                )
                .values(state="resuming", updated_at=now, detail=new_detail)
            )
            return self._row_dict(row) if claimed.rowcount == 1 else None

    def save_event_tail(self, run_id: str, events: list[dict], *, next_cursor: int, lease: LeaseHandle) -> None:
        """Persist a bounded, redacted event tail under the task's live lease."""
        from sqlalchemy import select

        redacted, _ = redact_plaintext_credentials(events[-HARNESS_EVENT_TAIL_SIZE:])
        with self._session_factory() as session, session.begin():
            row = session.execute(
                select(HarnessRunRecordRow).where(HarnessRunRecordRow.run_id == run_id)
            ).scalar_one_or_none()
            if row is None:
                raise ValueError("harness run record is missing")
            self._assert_task_lease(session, row.request_snapshot, lease)
            session.refresh(row)
            detail = dict(row.detail or {})
            saved_cursor = (detail.get("event_tail") or {}).get("cursor")
            if isinstance(saved_cursor, int) and next_cursor <= saved_cursor:
                return  # A slow reader can finish saving after the backend publishes its final page.
            detail["event_tail"] = {"events": redacted, "cursor": next_cursor}
            row.detail = detail
            row.updated_at = datetime.now(UTC).isoformat()

    def pending_input_supplement_sync(self, task_issuer: str, task_id: str) -> dict | None:
        """The newest pending live input revision of the task's linked run (补件).

        The durable input-revision machinery is the platform's supplement
        record; a resume consumes it in order — the supplement arrives
        AFTER the original conversation history. The run linkage is the
        task row's own (single source of truth).
        """
        supplements = self._input_supplements_sync(task_issuer, task_id, runner_recovery=False)
        return supplements[-1] if supplements else None

    def pending_input_supplements_sync(self, task_issuer: str, task_id: str) -> list[dict]:
        """ALL pending live input revisions of the task's linked run, in order.

        Ordered by the durable revision sequence (oldest first): a host
        delivers them one at a time, each exactly once, the checkpoint
        chain (or the delivery journal) marking what already entered
        reasoning. The run linkage is the task row's own (single source
        of truth) — a successor run reads its own pending supplements.
        """
        return self._input_supplements_sync(task_issuer, task_id, runner_recovery=True)

    def _input_supplements_sync(self, task_issuer: str, task_id: str, *, runner_recovery: bool) -> list[dict]:
        from sqlalchemy import select

        from .models import InputRevisionRow, TaskStateRow

        with self._read() as session:
            task = session.execute(
                select(TaskStateRow).where(
                    TaskStateRow.task_issuer == task_issuer,
                    TaskStateRow.task_id == task_id,
                )
            ).scalar_one_or_none()
            if task is None or task.run_issuer is None or task.run_id is None:
                return []
            rows = (
                session.execute(
                    select(InputRevisionRow)
                    .where(
                        InputRevisionRow.task_issuer == task_issuer,
                        InputRevisionRow.task_id == task_id,
                        InputRevisionRow.run_issuer == task.run_issuer,
                        InputRevisionRow.run_id == task.run_id,
                        InputRevisionRow.settled_reason.is_(None),
                        # Both runner supplement families: the platform's
                        # live supplements and the wake-recorded controller
                        # revisions. The harness checkpoint chain (not the
                        # bind boundary) decides what already entered
                        # reasoning.
                        InputRevisionRow.source.in_(("live_input", "provide_input"))
                        if runner_recovery
                        else InputRevisionRow.effective_turn.is_(None),
                    )
                    .order_by(InputRevisionRow.seq)
                )
                .scalars()
                .all()
            )
            return [
                {
                    "revision_id": row.revision_id,
                    "source_ref": row.source_ref,
                    "content": row.content or {},
                }
                for row in rows
            ]

    def bind_pending_supplements_sync(self, task_issuer: str, task_id: str, *, lease=None) -> list[dict]:
        """Bind the run's pending input revisions at the next boundary.

        Return previously bound revisions as well, so a worker can recover
        after the platform bind commits and before it journals delivery.
        Beyond the LIVE supplements this binds, the task's full replayable
        revision history (the platform's ``provide_input`` wake answers,
        bound at their causal boundaries) rides the same list: the harness
        delivery journal dedupes per revision id, so each supplement
        reaches the reasoning thread exactly once across resumes.
        """
        from sqlalchemy import select

        from .models import TaskStateRow

        if lease is None:
            return []
        with self._read() as session:
            task = session.execute(
                select(TaskStateRow).where(
                    TaskStateRow.task_issuer == task_issuer,
                    TaskStateRow.task_id == task_id,
                )
            ).scalar_one_or_none()
            if task is None or task.run_issuer is None or task.run_id is None:
                return []
        from hecate_durable.contracts.references import BackendRef, RefKind

        run_ref = BackendRef(RefKind.RUN, task.run_issuer, task.run_id)
        bound = self._store.bind_pending_input_revisions(
            BackendRef(RefKind.TASK, task_issuer, task_id),
            run_ref,
            lease=lease,
            include_bound=True,
        )
        bound_ids = {entry.get("revision_id") for entry in bound}
        combined = list(bound)
        history = self._store.list_input_revisions(BackendRef(RefKind.TASK, task_issuer, task_id), run_ref)
        for row in history:
            revision_id = row.get("revision_id")
            if revision_id in bound_ids:
                continue
            bound_ids.add(revision_id)
            combined.append(
                {
                    "revision_id": revision_id,
                    "seq": row.get("seq"),
                    "effective_turn": row.get("effective_turn"),
                    "content": row.get("content") or {},
                }
            )
        combined.sort(key=lambda entry: (entry.get("effective_turn") is None, entry.get("seq") or 0))
        return combined

    async def record_judgment(self, idempotency_key: str, judgment: dict) -> None:
        await asyncio.to_thread(self.record_judgment_sync, idempotency_key, judgment)

    async def read_judgment(self, idempotency_key: str) -> dict:
        return await asyncio.to_thread(self.read_judgment_sync, idempotency_key)

    async def claim_resume(self, run_id: str, *, lease: LeaseHandle) -> dict | None:
        return await asyncio.to_thread(self.claim_resume_sync, run_id, lease=lease)

    async def save(self, **kwargs: Any) -> None:
        await asyncio.to_thread(self.save_sync, **kwargs)

    async def load_by_idempotency_key(self, idempotency_key: str, workspace_id: str | None) -> dict | None:
        return await asyncio.to_thread(self.load_by_idempotency_key_sync, idempotency_key, workspace_id)

    async def load_by_run_id(self, run_id: str) -> dict | None:
        return await asyncio.to_thread(self.load_by_run_id_sync, run_id)

    def _read(self):
        read_factory = getattr(self, "_read_session_factory", None) or self._session_factory
        return read_factory()

    @staticmethod
    def _row_dict(row: HarnessRunRecordRow) -> dict:
        return {
            "run_id": row.run_id,
            "created_at": row.created_at,
            "idempotency_key": row.idempotency_key,
            "workspace_id": row.workspace_id,
            "state": row.state,
            "binding_digest": row.binding_digest,
            "config_digest": row.config_digest,
            "request_snapshot": row.request_snapshot or {},
            "wait": row.wait,
            "detail": row.detail or {},
        }


def attach_harness_run_record_store(store) -> SqlHarnessRunRecordStore:
    """Build the run-record store over an existing ``SqlDurableStore``."""
    factory = SqlHarnessRunRecordStore(store.session_factory, store=store)
    read_factory = getattr(store, "_read_session_factory", None)
    if read_factory is not None:
        factory._read_session_factory = read_factory  # noqa: SLF001 — same-package wiring
    return factory


__all__ = [
    "SqlHarnessCheckpointStore",
    "attach_harness_checkpoint_store",
]
