"""LangGraph checkpointer backed by the host-injected checkpoint store.

``HecateCheckpointSaver`` adapts the LangGraph ``BaseCheckpointSaver``
protocol onto the framework-free :class:`hecate_runtime.harness_checkpoint.
HarnessCheckpointStore` seam: the host (platform or runner) injects the
durable storage and the binding guard, while the framework-specific
serialization, namespace handling and pending-write bookkeeping stay inside
this adapter (plan §5.1 — the checkpoint *format* belongs to the adapter,
the *storage* to Hecate).

Failure mapping is honest by construction:

- store returns ``None`` → no tuple (a genuine first execution or a
  confirmed loss handled by the recovery matrix, not by this class);
- :class:`HarnessCheckpointCorruptError` / binding mismatch →
  :class:`CheckpointCorruptError` (permanent refusal);
- :class:`HarnessCheckpointUnavailableError` →
  :class:`CheckpointStoreUnavailableError` (transient — the run stays
  recoverable and must not be misread as a first execution);
- stale write epoch → :class:`StaleCheckpointWriteError` (an expired
  worker never overwrites newer progress).
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

from hecate_runtime.harness_checkpoint import (
    HarnessCheckpointCorruptError,
    HarnessCheckpointRecord,
    HarnessCheckpointStore,
    HarnessCheckpointUnavailableError,
    StaleHarnessCheckpointWriteError,
)
from langgraph.checkpoint.base import (
    BaseCheckpointSaver,
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
    EmptyChannelError,
    PendingWrite,
    RunnableConfig,
)

from hecate_deepagents.recovery import CHECKPOINT_FORMAT_VERSION


class CheckpointCorruptError(RuntimeError):
    """A stored checkpoint exists but this build cannot safely reuse it."""


class CheckpointStoreUnavailableError(RuntimeError):
    """The checkpoint store could not be consulted right now."""


class StaleCheckpointWriteError(RuntimeError):
    """A checkpoint write lost the epoch race; the caller must stop."""


class CheckpointBindingConflictError(CheckpointCorruptError):
    """The stored checkpoint belongs to a different run binding."""


class HecateCheckpointSaver(BaseCheckpointSaver):
    """Async-first checkpointer over one host checkpoint store.

    Args:
        store: Host-injected durable checkpoint store.
        binding_digest: Frozen binding digest every write stamps and every
            read verifies — a foreign binding can never adopt the thread.
        lease: The worker's live dispatch fence (duck-typed ``LeaseFence``:
            ``lease_key`` / ``holder`` / ``fencing_token``). Every write
            presents it; the store validates it inside the save transaction,
            so an expired worker can neither mint a newer epoch nor
            overwrite newer progress.
    """

    def __init__(
        self,
        store: HarnessCheckpointStore,
        *,
        binding_digest: str | None = None,
        lease: Any | None = None,
    ) -> None:
        super().__init__()
        self._store = store
        self._binding_digest = binding_digest
        self._lease = lease
        self._pending_lock = asyncio.Lock()
        # (thread_id, checkpoint_id) → event resolved when the row's save
        # completes. langgraph overlaps ``aput`` with the tasks'
        # ``aput_writes`` calls; a write must never inspect the store before
        # its addressed checkpoint row is committed (durable recovery §6.4).
        self._inflight_saves: dict[tuple[str, str], asyncio.Event] = {}

    @property
    def store(self) -> HarnessCheckpointStore:
        """The injected host store."""
        return self._store

    # --- read path -------------------------------------------------------------------

    async def aget_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        """Load the newest (or addressed) checkpoint tuple for the thread."""
        thread_id = str(config["configurable"]["thread_id"])
        checkpoint_ns = str(config["configurable"].get("checkpoint_ns") or "")
        addressed = get_checkpoint_id(config)
        record = await self._load(thread_id, checkpoint_ns, addressed)
        if record is None:
            return None
        self._verify_binding(record, thread_id)
        checkpoint, metadata = self._decode_pair(record)
        checkpoint_config = {
            "configurable": {
                "thread_id": thread_id,
                "checkpoint_ns": checkpoint_ns,
                "checkpoint_id": record.checkpoint_id,
            }
        }
        parent_config = None
        if record.parent_checkpoint_id:
            parent_config = {
                "configurable": {
                    "thread_id": thread_id,
                    "checkpoint_ns": checkpoint_ns,
                    "checkpoint_id": record.parent_checkpoint_id,
                }
            }
        pending = self._decode_pending(record)
        return CheckpointTuple(
            config=checkpoint_config,
            checkpoint=checkpoint,
            metadata=metadata,
            parent_config=parent_config,
            pending_writes=pending,
        )

    async def alist(
        self,
        config: RunnableConfig | None,
        *,
        filter: dict[str, Any] | None = None,
        before: RunnableConfig | None = None,
        limit: int | None = None,
    ) -> Any:  # noqa: ANN401 — the protocol asks for an async iterator
        """Newest-first history of one thread (or every thread when ``None``)."""
        if config is None:
            return
            yield  # pragma: no cover — the universal listing is not a recovery path
        thread_id = str(config["configurable"]["thread_id"])
        checkpoint_ns = str(config["configurable"].get("checkpoint_ns") or "")
        try:
            records = await self._store.list(thread_id, checkpoint_ns, limit=limit or 10)
        except HarnessCheckpointCorruptError as error:
            raise CheckpointCorruptError(str(error)) from error
        except HarnessCheckpointUnavailableError as error:
            raise CheckpointStoreUnavailableError(str(error)) from error
        for record in records:
            if before is not None:
                before_id = get_checkpoint_id(before)
                if before_id and record.checkpoint_id >= before_id:
                    continue
            if filter and not all(_metadata_matches(record.metadata, key, value) for key, value in filter.items()):
                continue
            tuple_ = await self.aget_tuple(
                {
                    "configurable": {
                        "thread_id": thread_id,
                        "checkpoint_ns": checkpoint_ns,
                        "checkpoint_id": record.checkpoint_id,
                    }
                }
            )
            if tuple_ is not None:
                yield tuple_

    async def aget(self, config: RunnableConfig) -> Checkpoint | None:
        """Convenience read of the raw checkpoint payload."""
        tuple_ = await self.aget_tuple(config)
        return None if tuple_ is None else tuple_.checkpoint

    # --- write path ------------------------------------------------------------------

    async def aput(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: Any,  # noqa: ANN401 — ChannelVersions, unused by this store
    ) -> RunnableConfig:
        """Persist one checkpoint atomically under write-epoch fencing."""
        del new_versions
        thread_id = str(config["configurable"]["thread_id"])
        checkpoint_ns = str(config["configurable"].get("checkpoint_ns") or "")
        parent_id = get_checkpoint_id(config)
        body = self._encode_pair(checkpoint, metadata)
        # The write epoch stays monotonic per thread, and when the harness
        # runs under a worker dispatch lease the lease generation floors it —
        # every write also presents the live fence, validated in-transaction
        # by the store, so a superseded worker can neither mint a newer
        # epoch nor overwrite newer progress.
        save_ready = asyncio.Event()
        self._inflight_saves[(thread_id, str(checkpoint["id"]))] = save_ready
        try:
            await self._save_checkpoint_with_retry(thread_id, checkpoint_ns, checkpoint, metadata, parent_id, body)
        finally:
            self._inflight_saves.pop((thread_id, str(checkpoint["id"])), None)
            save_ready.set()
        return {
            "configurable": {
                "thread_id": thread_id,
                "checkpoint_ns": checkpoint_ns,
                "checkpoint_id": str(checkpoint["id"]),
            }
        }

    async def _save_checkpoint_with_retry(
        self,
        thread_id: str,
        checkpoint_ns: str,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        parent_id: str | None,
        body: dict[str, Any],
    ) -> None:
        """Persist one checkpoint row, retrying benign epoch races."""
        for attempt in range(4):
            current = await self._store.current_epoch(thread_id, checkpoint_ns)
            epoch = max(current + 1, self._lease_floor())
            record = HarnessCheckpointRecord(
                thread_id=thread_id,
                checkpoint_ns=checkpoint_ns,
                checkpoint_id=str(checkpoint["id"]),
                parent_checkpoint_id=parent_id,
                write_epoch=epoch,
                binding_digest=self._binding_digest,
                body=body,
                metadata=self._credential_safe(metadata),
            )
            try:
                await self._save(record, thread_id)
            except StaleCheckpointWriteError as error:
                # Two writers racing for the SAME next epoch is a benign
                # allocation race — retry with a bumped epoch. A writer whose
                # presented epoch is strictly behind (a superseded worker or
                # a lost lease) must stop instead of retrying.
                if error.current_epoch != epoch or attempt == 3:
                    raise
                continue
            return
        raise StaleCheckpointWriteError(  # pragma: no cover — loop exhausted
            f"checkpoint epoch allocation kept racing for thread {thread_id!r}"
        )

    async def aput_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        """Attach pending writes to an existing checkpoint (interrupt bookkeeping)."""
        thread_id = str(config["configurable"]["thread_id"])
        checkpoint_ns = str(config["configurable"].get("checkpoint_ns") or "")
        checkpoint_id = get_checkpoint_id(config)
        if not checkpoint_id:
            raise CheckpointCorruptError("aput_writes requires an addressed checkpoint")
        async with self._pending_lock:
            record = await self._load(thread_id, checkpoint_ns, checkpoint_id)
            if record is None:
                # langgraph overlaps this write with the addressed
                # checkpoint's own ``aput`` save (both are in-flight tasks on
                # this loop). Wait for that save, then reload — dropping the
                # write here would silently lose durable recovery history
                # (the resumed run would continue without the model's or the
                # tools' messages, the M2-T1b once-only recovery anti-goal).
                for _ in range(6):
                    ready = self._inflight_saves.get((thread_id, checkpoint_id))
                    if ready is not None:
                        with contextlib.suppress(TimeoutError):
                            await asyncio.wait_for(asyncio.shield(ready.wait()), timeout=5)
                    record = await self._load(thread_id, checkpoint_ns, checkpoint_id)
                    if record is not None:
                        break
                    await asyncio.sleep(0.05)
            if record is None:
                raise CheckpointCorruptError(
                    f"pending writes target checkpoint {checkpoint_id!r} "
                    f"that was never committed on thread {thread_id!r}"
                )
            self._verify_binding(record, thread_id)
            pending = list(record.body.get("pending_writes") or [])
            pending.extend(self._encode_pending(writes, task_id, task_path))
            # These writes belong to the addressed checkpoint. Its epoch
            # stays fixed even if another superstep has saved a newer row.
            updated = replace(record, body={**record.body, "pending_writes": pending})
            await self._save(updated, thread_id)

    async def adelete_thread(self, thread_id: str) -> None:
        """Drop every checkpoint of one thread."""
        try:
            await self._store.delete_thread(thread_id)
        except HarnessCheckpointCorruptError as error:
            raise CheckpointCorruptError(str(error)) from error
        except HarnessCheckpointUnavailableError as error:
            raise CheckpointStoreUnavailableError(str(error)) from error

    # --- sync counterparts -----------------------------------------------------------

    def get_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        raise NotImplementedError("HecateCheckpointSaver is async-only; use aget_tuple")

    def put(self, *args: Any, **kwargs: Any) -> RunnableConfig:
        raise NotImplementedError("HecateCheckpointSaver is async-only; use aput")

    def put_writes(self, *args: Any, **kwargs: Any) -> None:
        raise NotImplementedError("HecateCheckpointSaver is async-only; use aput_writes")

    def list(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        raise NotImplementedError("HecateCheckpointSaver is async-only; use alist")

    def delete_thread(self, thread_id: str) -> None:
        raise NotImplementedError("HecateCheckpointSaver is async-only; use adelete_thread")

    # --- helpers ---------------------------------------------------------------------

    async def _load(
        self, thread_id: str, checkpoint_ns: str, checkpoint_id: str | None
    ) -> HarnessCheckpointRecord | None:
        try:
            if checkpoint_id:
                return await self._store.load(thread_id, checkpoint_ns, checkpoint_id)
            return await self._store.load_latest(thread_id, checkpoint_ns)
        except HarnessCheckpointCorruptError as error:
            raise CheckpointCorruptError(str(error)) from error
        except HarnessCheckpointUnavailableError as error:
            raise CheckpointStoreUnavailableError(str(error)) from error

    async def _save(self, record: HarnessCheckpointRecord, thread_id: str) -> None:
        try:
            await self._store.save(record, expected_lease=self._lease)
        except HarnessCheckpointCorruptError as error:
            raise CheckpointCorruptError(str(error)) from error
        except HarnessCheckpointUnavailableError as error:
            raise CheckpointStoreUnavailableError(str(error)) from error
        except StaleHarnessCheckpointWriteError as error:
            raise StaleCheckpointWriteError(
                f"expired worker cannot overwrite newer checkpoint progress on thread {thread_id!r}: {error}"
            ) from error

    def _verify_binding(self, record: HarnessCheckpointRecord, thread_id: str) -> None:
        if record.binding_digest != self._binding_digest:
            raise CheckpointBindingConflictError(
                f"checkpoint for thread {thread_id!r} belongs to binding {record.binding_digest!r}, "
                f"not {self._binding_digest!r}"
            )

    def _lease_floor(self) -> int:
        """The lease generation a fresh write must at least reach (0 without one)."""
        fence = getattr(self._lease, "fencing_token", None)
        return int(fence) if isinstance(fence, int) and fence > 0 else 0

    @staticmethod
    def _credential_safe(value: Any) -> Any:
        """Zero-plaintext projection for persistable scalar/JSON values.

        Metadata and JSON-safe pending-write values pass the shared guard
        before serialization — secret-shaped plaintext becomes a
        ``secret_ref`` reference in the PERSISTED copy only. Non-JSON
        objects are returned UNTOUCHED (their framework-owned serialization
        is protected by the store's body integrity digest instead).
        """
        from hecate_runtime.credential_guard import redact_plaintext_credentials

        if isinstance(value, (str, int, float, bool)) or value is None:
            redacted, _ = redact_plaintext_credentials(value)
            return redacted
        if isinstance(value, dict):
            redacted, _ = redact_plaintext_credentials(value)
            return redacted
        if isinstance(value, (list, tuple)):
            return [HecateCheckpointSaver._credential_safe(item) for item in value]
        return value

    def _encode_pair(self, checkpoint: Checkpoint, metadata: CheckpointMetadata) -> dict[str, Any]:
        import base64

        payload_type, payload = self.serde.dumps_typed(self._credential_safe_checkpoint(checkpoint))
        meta_type, meta = self.serde.dumps_typed(self._credential_safe(dict(metadata)))
        return {
            "format_version": CHECKPOINT_FORMAT_VERSION,
            "checkpoint_type": payload_type,
            "checkpoint_payload": base64.b64encode(payload).decode("ascii"),
            "metadata_type": meta_type,
            "metadata_payload": base64.b64encode(meta).decode("ascii"),
        }

    def _credential_safe_checkpoint(self, checkpoint: Checkpoint) -> Checkpoint:
        """Filter plaintext credentials out of the typed graph state.

        LangGraph messages are pydantic models: each one is dumped to its
        dict form, passed through the shared credential guard (secret-shaped
        fields and registered values become ``secret_ref`` markers), and
        reconstructed as the SAME message type — so the persisted copy is
        clean while the in-memory state and the restored type shape stay
        intact. Non-message values filter through the JSON guard.
        """

        values = checkpoint.get("channel_values")
        if not isinstance(values, dict):
            return checkpoint
        filtered_values: dict[str, Any] = {}
        changed = False
        for channel, value in values.items():
            new_value = self._credential_safe_message(value)
            filtered_values[channel] = new_value
            if new_value is not value:
                changed = True
        if not changed:
            return checkpoint
        filtered = dict(checkpoint)
        filtered["channel_values"] = filtered_values
        from typing import cast

        return cast(Checkpoint, filtered)

    def _credential_safe_message(self, value: Any) -> Any:
        from hecate_runtime.credential_guard import redact_plaintext_credentials

        if isinstance(value, list):
            return [self._credential_safe_message(item) for item in value]
        if isinstance(value, tuple):
            return tuple(self._credential_safe_message(item) for item in value)
        dump = getattr(value, "model_dump", None)
        if dump is None or not callable(dump):
            return self._credential_safe(value)
        try:
            original = dump()
            redacted, findings = redact_plaintext_credentials(original)
            if not findings:
                return value
            content = redacted.get("content")
            if isinstance(original.get("content"), str) and isinstance(content, dict) and "secret_ref" in content:
                redacted["content"] = content["secret_ref"]
            return type(value).model_validate(redacted)
        except Exception:
            # A validation error may embed the unredacted input.
            raise CheckpointCorruptError("credential-filtered checkpoint message cannot be restored") from None

    def _decode_pair(self, record: HarnessCheckpointRecord) -> tuple[Checkpoint, CheckpointMetadata]:
        import base64
        from typing import cast

        body = record.body
        if not isinstance(body, dict) or "checkpoint_payload" not in body:
            raise CheckpointCorruptError(f"checkpoint {record.checkpoint_id} has an unreadable body")
        if body.get("format_version") != CHECKPOINT_FORMAT_VERSION:
            raise CheckpointCorruptError(f"checkpoint {record.checkpoint_id} has an unsupported format version")
        try:
            checkpoint = cast(
                Checkpoint,
                self.serde.loads_typed((body["checkpoint_type"], base64.b64decode(body["checkpoint_payload"]))),
            )
            metadata = cast(
                CheckpointMetadata,
                self.serde.loads_typed((body["metadata_type"], base64.b64decode(body["metadata_payload"]))),
            )
        except CheckpointCorruptError:
            raise
        except Exception as error:  # noqa: BLE001 — any decode failure is corruption, never a miss
            raise CheckpointCorruptError(f"checkpoint {record.checkpoint_id} failed to decode: {error}") from error
        if not isinstance(checkpoint, dict) or checkpoint.get("id") != record.checkpoint_id:
            raise CheckpointCorruptError(f"checkpoint {record.checkpoint_id} decoded to a mismatched identity")
        if not isinstance(metadata, dict):
            raise CheckpointCorruptError(f"checkpoint {record.checkpoint_id} has invalid metadata")
        return checkpoint, metadata

    def _encode_pending(
        self, writes: Sequence[tuple[str, Any]], task_id: str, task_path: str
    ) -> Sequence[Sequence[Any]]:
        import base64

        del task_path  # the installed PendingWrite tuple is (task_id, channel, value)
        encoded: list[list[Any]] = []
        for channel, value in writes:
            value_type, value_payload = self.serde.dumps_typed(self._credential_safe_message(value))
            encoded.append([task_id, channel, value_type, base64.b64encode(value_payload).decode("ascii")])
        return encoded

    def _decode_pending(self, record: HarnessCheckpointRecord) -> Sequence[PendingWrite] | None:
        import base64

        raw = record.body.get("pending_writes")
        if not raw:
            return None
        # PendingWrite is a ``(task_id, channel, value)`` tuple alias; the
        # value round-trips through the serde — never a stringified object.
        try:
            return [
                (entry[0], entry[1], self.serde.loads_typed((entry[2], base64.b64decode(entry[3])))) for entry in raw
            ]
        except Exception as error:  # noqa: BLE001
            raise CheckpointCorruptError(f"checkpoint {record.checkpoint_id} has invalid pending writes") from error


def _json_safe(value: Any) -> Any:
    """Best-effort JSON-safe projection for metadata values."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return str(value)


def _metadata_matches(metadata: Any, key: str, expected: Any) -> bool:
    if isinstance(metadata, dict):
        return metadata.get(key) == expected
    return getattr(metadata, key, None) == expected


def get_checkpoint_id(config: RunnableConfig) -> str | None:
    """Extract the optional checkpoint_id from a config (protocol helper)."""
    from langgraph.checkpoint.base import get_checkpoint_id as protocol_get

    return protocol_get(config)


__all__ = [
    "CheckpointBindingConflictError",
    "CheckpointCorruptError",
    "CheckpointStoreUnavailableError",
    "EmptyChannelError",
    "HecateCheckpointSaver",
    "StaleCheckpointWriteError",
]
