"""Controlled ObjectStorage offload for oversized harness results (M2-T1b).

Large tool results must not verbatim-replicate into every persistence
boundary (graph checkpoints, tool messages, events, ledger payloads). The
offloader moves them into the host's ``ObjectStorage``-backed seam and hands
the model a controlled reference instead:

- the host store owns the bytes and resolves access authorization on every
  read (:func:`LargeResultOffloader.read`) — credentials never reach the
  model, and a reference is never an address the model can aim elsewhere;
- references carry tenant/task/run/action provenance, a sha256 content
  digest, ``source_scopes`` and the ``untrusted_data`` marker so downstream
  consumers keep the original data classification (plan §6.5);
- failures are explicit: an upload failure raises
  :class:`OffloadUnavailableError` instead of producing an unusable
  reference, a digest mismatch raises :class:`OffloadIntegrityError`, and a
  revoked or cross-tenant read raises :class:`OffloadAccessDeniedError`.
"""

from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

OFFLOAD_SCHEMA_VERSION = 1
DEFAULT_THRESHOLD_BYTES = 16_000
DEFAULT_PREVIEW_CHARS = 400


class OffloadUnavailableError(RuntimeError):
    """The object store rejected the upload; no reference was fabricated."""


class OffloadIntegrityError(RuntimeError):
    """Stored bytes do not match the recorded digest; the object is refused."""


class OffloadAccessDeniedError(RuntimeError):
    """The current principal may not read this object (revoked/foreign scope)."""


@dataclass(frozen=True)
class OffloadContext:
    """Provenance bound into every reference (tenant, task, run, action)."""

    workspace_id: str
    task_id: str
    run_id: str
    tool_name: str
    action_ref: str = ""
    source_scopes: tuple[str, ...] = ()


class OffloadStore:
    """Host-injected object-storage seam (see ``hecate.core.storage``).

    Implementations enforce tenant scoping and per-read authorization; the
    offloader never bypasses them and never stores credentials.
    """

    async def put(self, namespace: str, payload: bytes, content_type: str) -> str:  # noqa: ARG002
        """Persist bytes under one logical namespace; returns an opaque ref."""
        raise NotImplementedError("hosts must inject an OffloadStore")

    async def load(self, object_ref: str) -> bytes:
        """Read bytes for one opaque ref (authorization is host-owned)."""
        raise NotImplementedError("hosts must inject an OffloadStore")


ReadAuthorizer = Callable[[str, OffloadContext], Awaitable[None]]
"""Re-checked on every read; raise :class:`OffloadAccessDeniedError` to refuse."""


@dataclass(frozen=True)
class OffloadedResult:
    """The controlled reference handed to the model in place of raw bytes."""

    object_ref: str
    content_digest: str
    content_type: str
    size_bytes: int
    source_scopes: list[str]
    untrusted_data: bool
    preview: str

    def to_model_view(self) -> dict[str, Any]:
        """The JSON view embedded in the tool result content."""
        return {
            "offloaded": True,
            "schema_version": OFFLOAD_SCHEMA_VERSION,
            "object_ref": self.object_ref,
            "content_digest": self.content_digest,
            "content_type": self.content_type,
            "size_bytes": self.size_bytes,
            "source_scopes": list(self.source_scopes),
            "untrusted_data": self.untrusted_data,
            "preview": self.preview,
        }


def content_digest_of(payload: bytes) -> str:
    """``sha256:...`` digest recorded beside every offloaded object."""
    return "sha256:" + hashlib.sha256(payload).hexdigest()


class LargeResultOffloader:
    """Offload oversized tool results into the host object store."""

    def __init__(
        self,
        store: OffloadStore,
        *,
        threshold_bytes: int = DEFAULT_THRESHOLD_BYTES,
        preview_chars: int = DEFAULT_PREVIEW_CHARS,
        namespace_prefix: str = "hecate-offload",
        untrusted_data: bool = True,
    ) -> None:
        if threshold_bytes <= 0:
            raise ValueError("threshold_bytes must be positive")
        self._store = store
        self._threshold = threshold_bytes
        self._preview = preview_chars
        self._namespace_prefix = namespace_prefix
        self._untrusted = untrusted_data

    def exceeds(self, payload: bytes) -> bool:
        """Whether this payload must be offloaded before entering context."""
        return len(payload) > self._threshold

    async def offload(self, payload: bytes, context: OffloadContext, content_type: str) -> OffloadedResult:
        """Store one oversized result and return its controlled reference.

        An upload failure never fabricates a reference — the caller keeps
        the original action fact and decides per the recovery matrix
        (§6.5: 工具已写入但 Offload 失败 → 保留原始动作事实).
        """
        namespace = self._namespace(context)
        try:
            object_ref = await self._store.put(namespace, payload, content_type)
        except Exception as error:  # noqa: BLE001 — transport failures are offload failures
            raise OffloadUnavailableError(f"object store rejected the upload: {error}") from error
        if not isinstance(object_ref, str) or not object_ref.strip():
            raise OffloadUnavailableError("object store returned an unusable reference")
        return OffloadedResult(
            object_ref=object_ref,
            content_digest=content_digest_of(payload),
            content_type=content_type,
            size_bytes=len(payload),
            source_scopes=list(context.source_scopes),
            untrusted_data=self._untrusted,
            preview=self._preview_of(payload),
        )

    async def read(self, reference: dict[str, Any], context: OffloadContext, authorize: ReadAuthorizer) -> bytes:
        """Authorized read of one offloaded object with digest verification.

        Authorization is re-checked on EVERY access (§6.5: 逐次鉴权), the
        loaded bytes must match the recorded digest, and a reference that
        is missing required fields is refused instead of guessed at.
        """
        object_ref = reference.get("object_ref")
        expected_digest = reference.get("content_digest")
        if not isinstance(object_ref, str) or not object_ref:
            raise OffloadIntegrityError("offload reference carries no object_ref")
        if not isinstance(expected_digest, str) or not expected_digest.startswith("sha256:"):
            raise OffloadIntegrityError("offload reference carries no usable content_digest")
        await authorize(object_ref, context)
        try:
            payload = await self._store.load(object_ref)
        except OffloadAccessDeniedError:
            raise
        except Exception as error:  # noqa: BLE001 — transport failures stay honest
            raise OffloadUnavailableError(f"object store read failed: {error}") from error
        if content_digest_of(payload) != expected_digest:
            raise OffloadIntegrityError(f"object {object_ref!r} does not match its recorded digest")
        return payload

    def _namespace(self, context: OffloadContext) -> str:
        """Controlled logical namespace: tenant/task/run scoped, never free-form."""
        return f"{self._namespace_prefix}/{context.workspace_id}/{context.task_id}/{context.run_id}"

    def _preview_of(self, payload: bytes) -> str:
        text = payload.decode("utf-8", errors="replace")
        if len(text) <= self._preview:
            return text
        return text[: self._preview] + f"…[truncated {len(text) - self._preview} chars]"


def offload_reference_view(result: OffloadedResult) -> str:
    """Serialize a reference as the tool-result content the model receives."""
    import json

    return json.dumps(result.to_model_view(), ensure_ascii=False)
