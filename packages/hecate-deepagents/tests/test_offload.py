"""Controlled ObjectStorage offload: references, integrity, authorization (§6.5)."""

from __future__ import annotations

import pytest
from hecate_deepagents.offload import (
    LargeResultOffloader,
    OffloadAccessDeniedError,
    OffloadContext,
    OffloadedResult,
    OffloadIntegrityError,
    OffloadUnavailableError,
    content_digest_of,
    offload_reference_view,
)

CONTEXT = OffloadContext(
    workspace_id="ws-1",
    task_id="task-1",
    run_id="run-1",
    tool_name="export_report",
    action_ref="exec-1",
    source_scopes=("crm:read",),
)


class MemoryObjectStore:
    """In-memory OffloadStore double with revocation and fault injection."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.fail_puts = False
        self.corrupt_keys: set[str] = set()
        self.tenant_of: dict[str, str] = {}
        self.puts = 0

    async def put(self, namespace: str, payload: bytes, content_type: str) -> str:
        self.puts += 1
        if self.fail_puts:
            raise RuntimeError("object store unavailable")
        ref = f"{namespace}/{self.puts}.bin"
        self.objects[ref] = payload
        self.tenant_of[ref] = namespace.split("/")[1]
        return ref

    async def load(self, object_ref: str) -> bytes:
        if object_ref not in self.objects:
            raise KeyError(object_ref)
        if object_ref in self.corrupt_keys:
            return self.objects[object_ref] + b"tampered"
        return self.objects[object_ref]


def _offloader(store: MemoryObjectStore, **kwargs) -> LargeResultOffloader:
    return LargeResultOffloader(store, threshold_bytes=64, preview_chars=20, **kwargs)


async def _authorize(ref: str, context: OffloadContext) -> None:
    return None


async def test_large_result_offloads_with_controlled_reference():
    store = MemoryObjectStore()
    offloader = _offloader(store)
    payload = ("x" * 200).encode("utf-8")
    result = await offloader.offload(payload, CONTEXT, "application/json")
    view = result.to_model_view()
    assert view["offloaded"] is True
    assert view["content_digest"] == content_digest_of(payload)
    assert view["size_bytes"] == 200
    assert view["source_scopes"] == ["crm:read"]
    assert view["untrusted_data"] is True
    assert view["preview"].startswith("x" * 20)
    assert "truncated" in view["preview"] and "…" in view["preview"]
    assert view["object_ref"] not in payload.decode()


async def test_small_results_stay_in_context():
    offloader = _offloader(MemoryObjectStore())
    assert offloader.exceeds(b"tiny") is False


async def test_read_reauthorizes_and_verifies_digest():
    store = MemoryObjectStore()
    offloader = _offloader(store)
    payload = ("y" * 100).encode("utf-8")
    result = await offloader.offload(payload, CONTEXT, "application/json")
    reads: list[str] = []

    async def counting_authorize(ref: str, context: OffloadContext) -> None:
        reads.append(ref)

    loaded = await offloader.read(result.to_model_view(), CONTEXT, counting_authorize)
    assert loaded == payload
    assert len(reads) == 1

    # A second read re-checks authorization (逐次鉴权), never cached.
    await offloader.read(result.to_model_view(), CONTEXT, counting_authorize)
    assert len(reads) == 2


async def test_revoked_authorization_blocks_the_read():
    store = MemoryObjectStore()
    offloader = _offloader(store)
    result = await offloader.offload(("z" * 100).encode("utf-8"), CONTEXT, "application/json")

    async def revoked(ref: str, context: OffloadContext) -> None:
        raise OffloadAccessDeniedError("source authorization revoked")

    with pytest.raises(OffloadAccessDeniedError):
        await offloader.read(result.to_model_view(), CONTEXT, revoked)


async def test_cross_tenant_read_is_refused():
    store = MemoryObjectStore()
    offloader = _offloader(store)
    result = await offloader.offload(("w" * 100).encode("utf-8"), CONTEXT, "application/json")
    foreign = OffloadContext(
        workspace_id="ws-2",
        task_id="task-9",
        run_id="run-9",
        tool_name="export_report",
    )

    async def tenant_check(ref: str, context: OffloadContext) -> None:
        if store.tenant_of.get(ref) != context.workspace_id:
            raise OffloadAccessDeniedError("cross-tenant read refused")

    with pytest.raises(OffloadAccessDeniedError):
        await offloader.read(result.to_model_view(), foreign, tenant_check)


async def test_digest_mismatch_refuses_the_object():
    store = MemoryObjectStore()
    offloader = _offloader(store)
    result = await offloader.offload(("v" * 100).encode("utf-8"), CONTEXT, "application/json")
    store.corrupt_keys.add(result.object_ref)
    with pytest.raises(OffloadIntegrityError):
        await offloader.read(result.to_model_view(), CONTEXT, _authorize)


async def test_upload_failure_fabricates_no_reference():
    store = MemoryObjectStore()
    store.fail_puts = True
    offloader = _offloader(store)
    with pytest.raises(OffloadUnavailableError):
        await offloader.offload(("u" * 100).encode("utf-8"), CONTEXT, "application/json")


async def test_restart_resolves_the_reference_again():
    """A fresh offloader (new process objects) resolves the same reference."""
    store = MemoryObjectStore()
    offloader_a = _offloader(store)
    payload = ("t" * 100).encode("utf-8")
    result = await offloader_a.offload(payload, CONTEXT, "application/json")
    offloader_b = _offloader(store)
    assert await offloader_b.read(result.to_model_view(), CONTEXT, _authorize) == payload


async def test_malformed_references_are_refused():
    offloader = _offloader(MemoryObjectStore())
    with pytest.raises(OffloadIntegrityError):
        await offloader.read({"object_ref": ""}, CONTEXT, _authorize)
    with pytest.raises(OffloadIntegrityError):
        await offloader.read({"object_ref": "x", "content_digest": "md5:nope"}, CONTEXT, _authorize)


def test_reference_view_is_model_readable_text():
    result = OffloadedResult(
        object_ref="ns/1.bin",
        content_digest="sha256:" + "0" * 64,
        content_type="application/json",
        size_bytes=10,
        source_scopes=["crm:read"],
        untrusted_data=True,
        preview="preview",
    )
    text = offload_reference_view(result)
    assert "ns/1.bin" in text
    assert "sha256:" in text
