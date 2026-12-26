"""Composition entry binding the Deep Agents backend to host capabilities.

The platform adapter resolves the execution definition — the managed model
callback from the shared ``RuntimePort``, the authorized tool bridge, the
system instructions, and execution limits — BEFORE submission, exactly like
the builtin backend's ``builtin`` namespace. This module assembles that
``deepagents`` namespace from explicit host capabilities so integration tests
(and the M2-T1c production entry migration) can drive the harness through the
existing ``AgentExecutionBackend`` contract without touching ORM.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Mapping
from inspect import isawaitable
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from hecate_runtime.ports import RuntimePort

from hecate.core.composition.runtime_port_adapter import _invoke_params
from hecate.execution.deepagents_backend import DeepAgentsExecutionBackend

if TYPE_CHECKING:
    from hecate_deepagents import CompactionOptions, ExecutionLimits, ToolBridge


def create_deepagents_backend(
    *,
    issuer_domain: str = "hecate-deepagents",
    durable_mode: bool = False,
    run_record_store: Any | None = None,
    workspace_id: str | None = None,
) -> DeepAgentsExecutionBackend:
    """Create the Deep Agents execution backend.

    ``durable_mode=True`` requires a host-injected checkpoint store and
    governed action gateway (see :func:`assemble_deepagents_config`).
    ``run_record_store`` + ``workspace_id`` enable the cross-process resume
    entry: re-submitting the same idempotency key from a fresh process
    re-arms a paused run from its durable record — the recorded digests
    arbitrate the resume (config freeze) and a foreign workspace is
    refused.
    """
    return DeepAgentsExecutionBackend(
        issuer_domain=issuer_domain,
        durable_mode=durable_mode,
        run_record_store=run_record_store,
        workspace_id=workspace_id,
    )


class ObjectStorageOffloadStore:
    """``OffloadStore`` seam over the platform ``ObjectStorage``.

    References are opaque object keys inside the tenant/task/run-scoped
    namespace; every read goes back through :meth:`ObjectStorage.download`,
    so authorization stays a host decision per access and no storage
    credentials ever reach the model.
    """

    def __init__(self, storage: Any, *, namespace_prefix: str = "hecate-offload") -> None:
        self._storage = storage
        self._namespace_prefix = namespace_prefix

    async def put(self, namespace: str, payload: bytes, content_type: str) -> str:
        import uuid as uuid_module

        key = f"{namespace}/{uuid_module.uuid4().hex}.bin"
        await self._storage.upload(key, payload, content_type)
        return key

    async def load(self, object_ref: str) -> bytes:
        return await self._storage.download(object_ref)


def build_offload_sink(
    object_storage: Any,
    *,
    workspace_id: str,
    task_id: str,
    run_id: str,
    source_scopes: tuple[str, ...] = (),
    threshold_bytes: int = 16_000,
    untrusted_data: bool = True,
    resource_tool: Callable[[str], bool | Awaitable[bool]] | None = None,
):
    """Assemble the governed-tool offload sink over platform ObjectStorage.

    Large succeeded tool results are externalized BEFORE entering the model
    context (and any subsequent checkpoint): the model receives a controlled
    reference with digest, size, ``source_scopes`` and the
    ``untrusted_data`` marker. An upload failure raises — the governed
    middleware degrades the content with an explicit marker while the
    durable action receipt stays untouched.
    """
    from hecate_deepagents.offload import LargeResultOffloader, OffloadContext, offload_reference_view

    from hecate.tools.gateway.connector import is_controlled_connector

    offloader = LargeResultOffloader(
        ObjectStorageOffloadStore(object_storage), threshold_bytes=threshold_bytes, untrusted_data=untrusted_data
    )

    async def sink(tool_name: str, arguments: dict[str, Any], content: str) -> str:
        payload = content.encode("utf-8")
        if not offloader.exceeds(payload):
            return content
        protected = resource_tool(tool_name) if resource_tool is not None else "__" in tool_name
        if isawaitable(protected):
            protected = await protected
        if tool_name == "execute_skill_script" or is_controlled_connector(tool_name) or protected:
            return "[protected tool result exceeds the inline release limit]"
        context = OffloadContext(
            workspace_id=workspace_id,
            task_id=task_id,
            run_id=run_id,
            tool_name=tool_name,
            source_scopes=source_scopes,
        )
        result = await offloader.offload(
            payload,
            context,
            "application/json",
        )
        reference = offload_reference_view(result)
        metadata = {**result.to_model_view(), "receipt_release": "ordinary/v1"}
        await object_storage.upload(
            f"{result.object_ref}.meta.json",
            json.dumps(metadata, ensure_ascii=False).encode("utf-8"),
            "application/json",
        )
        return reference

    return sink


def build_offload_reader(
    object_storage: Any,
    *,
    authorize: Any,
):
    """Managed read path for offloaded references (per-access authorization).

    ``authorize(object_ref, context)`` is re-checked on EVERY read and
    raises to refuse; the returned bytes are digest-verified by the
    offloader before use.
    """
    from hecate_deepagents.offload import LargeResultOffloader

    offloader = LargeResultOffloader(ObjectStorageOffloadStore(object_storage))

    async def read(reference: dict[str, Any], context: Any) -> bytes:
        return await offloader.read(reference, context, authorize)

    return read


def build_run_offload_read_tool(
    storage: Any,
    *,
    workspace_id: str,
    task_id: str,
    run_id: str,
    resolve_scopes: Callable[[], Awaitable[list[str] | None]],
) -> Any:
    """Build a governed reader for references written by this platform Run."""
    from hecate_deepagents.offload import OffloadAccessDeniedError, OffloadContext, OffloadIntegrityError

    owner_prefix = f"hecate-offload/{workspace_id}/{task_id}/{run_id}/"
    offload_context = OffloadContext(workspace_id, task_id, run_id, "read_offloaded_result")

    async def verify_owner(object_ref: str, _context: OffloadContext) -> None:
        if (
            not object_ref.startswith(owner_prefix)
            or re.fullmatch(r"[0-9a-f]{32}\.bin", object_ref.removeprefix(owner_prefix)) is None
        ):
            raise OffloadAccessDeniedError("offloaded result belongs to a different execution")

    read = build_offload_reader(storage, authorize=verify_owner)

    async def execute(_name: str, args: dict[str, Any], _context: dict[str, Any] | None = None) -> dict[str, Any]:
        supplied = args.get("reference")
        object_ref = supplied.get("object_ref") if isinstance(supplied, dict) else None
        offset = args.get("offset", 0)
        if not isinstance(object_ref, str) or type(offset) is not int or offset < 0:
            raise ValueError("a controlled reference and nonnegative offset are required")
        await verify_owner(object_ref, offload_context)
        trusted = json.loads(await storage.download(f"{object_ref}.meta.json"))
        if not isinstance(trusted, dict) or trusted.get("object_ref") != object_ref:
            raise OffloadIntegrityError("offload metadata does not match the requested object")
        if trusted.get("receipt_release") != "ordinary/v1":
            raise OffloadAccessDeniedError("offloaded result has no trusted receipt release classification")
        scopes = trusted.get("source_scopes")
        if not isinstance(scopes, list) or not all(isinstance(scope, str) for scope in scopes):
            raise OffloadIntegrityError("offload metadata has no trusted source scopes")
        granted = await resolve_scopes()
        if granted is None or not set(scopes).issubset(granted):
            raise OffloadAccessDeniedError("offloaded result is outside the current source grant")
        content = (await read(trusted, offload_context)).decode("utf-8")
        # Keep the read result below the offload threshold, including JSON escapes.
        end = offset + 1000
        return {"content": content[offset:end], "next_offset": end if end < len(content) else None}

    return SimpleNamespace(
        definition={
            "name": "read_offloaded_result",
            "description": "Read a bounded slice of a large tool result from this run",
            "parameters": {
                "type": "object",
                "required": ["reference"],
                "properties": {
                    "reference": {"type": "object"},
                    "offset": {"type": "integer", "minimum": 0, "description": "Character offset from next_offset"},
                },
            },
        },
        execute=execute,
    )


def assemble_deepagents_config(
    port: RuntimePort,
    *,
    model_config: Mapping[str, Any],
    tool_bridge: ToolBridge | None = None,
    system_prompt: str = "You are a helpful assistant.",
    limits: ExecutionLimits | None = None,
    thread_files: bool = False,
    compaction: CompactionOptions | None = None,
    checkpoint_store: Any | None = None,
    gateway: Any | None = None,
    agent_version: str = "unversioned",
    lease: Any | None = None,
    offload_sink: Any | None = None,
) -> dict[str, Any]:
    """Build the ``backend_config_ns['deepagents']`` payload for one submission.

    ``port`` is any ``RuntimePort``-shaped object; its
    ``llm_invoke_structured`` becomes the managed model stream, with the
    host-selected model and the production port's supported invoke parameters.

    Args:
        port: RuntimePort-shaped host port (production adapter or stub).
        model_config: Host-resolved model identifier and request settings.
        tool_bridge: Optional authorized tool bridge (definitions + executor).
        system_prompt: Host-authored instructions for the harness.
        limits: Optional adapter ``ExecutionLimits``.
        thread_files: Expose file tools scoped to the run's graph state.
        compaction: Optional adapter ``CompactionOptions``.
        checkpoint_store: Durable harness checkpoint store (M2-T1b §6.2) —
            a ``hecate_runtime.harness_checkpoint.HarnessCheckpointStore``;
            when set, runs persist resumable reasoning checkpoints.
        gateway: Governed action gateway (M2-T1b §6.3, e.g.
            ``DurableGovernedActionGateway``); when set, tool proposals
            commit through accepted decisions and the ledger.
        agent_version: Host-declared agent release version frozen into the
            run binding.
        lease: The worker dispatch fence; checkpoint writes present it for
            in-transaction validation and epoch flooring.
        offload_sink: Host callable externalizing oversized governed tool
            results before context/checkpoints (see :func:`build_offload_sink`).

    Returns:
        The config namespace dict consumed by ``DeepAgentsExecutionBackend``.
    """
    resolved_model = dict(model_config)
    model = resolved_model.get("model")
    if not isinstance(model, str) or not model.strip():
        raise ValueError("model_config must include the host-authorized model identifier")
    if checkpoint_store is not None and lease is None:
        # Persistent deployments must fence checkpoint writes with the run's
        # dispatch lease — an unfenced durable writer cannot arbitrate
        # against a superseded worker.
        raise ValueError("checkpoint_store requires the worker dispatch lease (lease=)")

    return {
        "managed_stream": port.llm_invoke_structured,
        "model_config": {"model": model, **_invoke_params(resolved_model)},
        "tool_bridge": tool_bridge,
        "system_prompt": system_prompt,
        "limits": limits,
        "thread_files": thread_files,
        "compaction": compaction,
        "checkpoint_store": checkpoint_store,
        "gateway": gateway,
        "agent_version": agent_version,
        "lease": lease,
        "offload_sink": offload_sink,
    }
