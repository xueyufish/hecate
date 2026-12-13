"""Framework-free harness checkpoint contract (M2-T1b).

Durable autonomous harnesses (Deep Agents today) need their reasoning
checkpoints to survive process restarts without turning the host into a
framework implementation. This module owns the framework-neutral seam:

- :class:`HarnessCheckpointRecord` — one opaque, host-storable checkpoint
  row (thread, namespace, parent link, write epoch, binding digest and a
  JSON body owned by the harness adapter);
- :class:`HarnessCheckpointStore` — the async persistence ABC hosts inject
  (SQL over the durable schema today; other stores may follow);
- the three failure modes recovery must distinguish: a row that is
  genuinely absent (:class:`HarnessCheckpointMissError` is never raised —
  loaders return ``None``), a row that exists but cannot be interpreted
  (:class:`HarnessCheckpointCorruptError`), and a store that could not be
  consulted at all (:class:`HarnessCheckpointUnavailableError`).

The contract stays self-contained like the rest of the runtime wheel: no
framework imports, no storage imports. Named consumers: the Deep Agents
checkpointer adapter (``hecate_deepagents.checkpoint``) and the durable SQL
store (``hecate_durable.storage.harness_checkpoints``).
"""

from __future__ import annotations

import abc
from dataclasses import dataclass


class HarnessCheckpointCorruptError(RuntimeError):
    """A stored checkpoint row exists but cannot be interpreted.

    Raised for malformed payloads, digest mismatches, or an unreadable
    body — never for storage transport failures and never for a missing
    row. Recovery must treat this as a permanent refusal to reuse the
    reasoning state, not as a first execution.
    """


class HarnessCheckpointUnavailableError(RuntimeError):
    """The checkpoint store could not be consulted right now.

    Transport, dialect and timeout failures — transient conditions that
    must keep the run recoverable instead of misreading the attempt as
    "no checkpoint ever existed".
    """


class StaleHarnessCheckpointWriteError(RuntimeError):
    """A checkpoint write lost the write-epoch race against a newer writer.

    An expired worker must never overwrite progress a newer execution
    already persisted; hosts arbitrate with the monotonic per-thread
    ``write_epoch``. The same error also reports a lost lease generation
    (the presented fence is no longer the resource's current holder).
    """

    def __init__(self, thread_id: str, presented_epoch: int, current_epoch: int) -> None:
        super().__init__(
            f"stale checkpoint write for thread {thread_id!r}: "
            f"presented epoch {presented_epoch}, current {current_epoch}"
        )
        self.thread_id = thread_id
        self.presented_epoch = presented_epoch
        self.current_epoch = current_epoch


class LeaseFence:
    """Duck-typed view of the worker dispatch lease a write must present.

    ``fencing_token`` doubles as the checkpoint write epoch: every lease
    takeover bumps the token, so a superseded worker can never mint a
    newer epoch than the worker that took over. Hosts pass their live
    handle (structural fields only — the kernel stays free of any lease
    implementation).
    """

    lease_key: str
    holder: str
    fencing_token: int


@dataclass(frozen=True)
class HarnessCheckpointRecord:
    """One harness-owned checkpoint row in host storage.

    ``body`` is the harness adapter's serialized checkpoint payload —
    opaque to the host beyond JSON-safety checks. ``write_epoch`` is the
    monotonic per-(thread, namespace) writer generation used for stale
    worker fencing. ``binding_digest`` pins the run binding the checkpoint
    belongs to so a foreign or drifted binding cannot silently adopt the
    thread's reasoning state.
    """

    thread_id: str
    checkpoint_ns: str
    checkpoint_id: str
    parent_checkpoint_id: str | None
    write_epoch: int
    binding_digest: str | None
    body: dict
    metadata: dict


class HarnessCheckpointStore(abc.ABC):
    """Host-injected persistence for harness reasoning checkpoints.

    Loaders return ``None`` for a genuinely absent checkpoint and raise
    :class:`HarnessCheckpointUnavailableError` when the store could not be
    consulted — absence and unavailability are never conflated. Implementations
    must enforce the write-epoch CAS in :meth:`save` so an expired worker
    cannot overwrite newer progress.
    """

    @abc.abstractmethod
    async def load(self, thread_id: str, checkpoint_ns: str, checkpoint_id: str) -> HarnessCheckpointRecord | None:
        """Read one checkpoint row; ``None`` only when the row does not exist."""

    @abc.abstractmethod
    async def load_latest(self, thread_id: str, checkpoint_ns: str) -> HarnessCheckpointRecord | None:
        """Read the newest checkpoint row of one thread namespace."""

    @abc.abstractmethod
    async def save(self, record: HarnessCheckpointRecord, *, expected_lease: LeaseFence | None = None) -> None:
        """Insert or replace one checkpoint row under write-epoch fencing.

        Re-writing the same ``checkpoint_id`` is idempotent only when the
        stored row carries the same ``write_epoch``; a lower epoch than the
        thread's current maximum raises
        :class:`StaleHarnessCheckpointWriteError`.

        ``expected_lease`` — when the harness runs under a worker dispatch
        lease, every write presents the worker's live fence (duck-typed
        :class:`LeaseFence`); the store must verify, in the SAME transaction,
        that this exact generation still holds the resource before applying
        the row. A worker whose lease was taken over can neither mint a
        newer epoch nor overwrite newer progress.
        """

    @abc.abstractmethod
    async def list(self, thread_id: str, checkpoint_ns: str, *, limit: int = 10) -> list[HarnessCheckpointRecord]:
        """Newest-first listing of one thread namespace's checkpoints."""

    @abc.abstractmethod
    async def delete_thread(self, thread_id: str) -> int:
        """Drop every checkpoint of one thread; returns the removed count."""

    async def current_epoch(self, thread_id: str, checkpoint_ns: str) -> int:
        """Current maximum write epoch of one thread namespace (0 when empty)."""
        latest = await self.load_latest(thread_id, checkpoint_ns)
        return 0 if latest is None else latest.write_epoch
