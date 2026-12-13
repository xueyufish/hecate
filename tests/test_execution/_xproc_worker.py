"""Two-process governed recovery worker for the M2-T1b acceptance experiments.

Runs OUTSIDE pytest: the parent test launches this script twice (or more)
with a JSON config; the durable SQLite file, the loopback HTTP downstream
and the object-storage root are shared across processes, while every other
fact (store connections, gateways, backends, leases) is rebuilt per
process.

Roles:

- ``submit_pause``   — submit through the backend, wait for the durable
  approval pause, exit.
- ``resume``         — re-submit the same idempotency key (approval verdict
  read from the durable judgment record), run to completion, report the
  model inputs (补件 ordering evidence) and usage.
- ``resume_dup``     — attempt a resume against an already-claimed or
  completed run; report the refusal.
- ``offload_submit`` — governed run with managed compaction and a large
  offloaded result over the real local object storage.
- ``offload_verify`` — fresh process: authorized, digest-verified read of
  the persisted reference.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from typing import Any

from hecate_deepagents import CompactionOptions, ToolBridge, ToolDefinition
from hecate_durable.contracts.durable import IdempotencyKey
from hecate_durable.contracts.references import BackendRef, RefKind
from hecate_durable.runtime_hook import SqlActionLedgerHook
from hecate_durable.storage import SqlDurableStore
from hecate_durable.storage.harness_checkpoints import (
    attach_harness_checkpoint_store,
    attach_harness_run_record_store,
)
from hecate_durable.storage.lease import task_dispatch_lease_key
from hecate_durable.storage.models import Base
from hecate_runtime.accepted_decision import RunRef
from hecate_runtime.ports import StubRuntimePort
from hecate_runtime.tool_call_executor import ToolCallExecutor

from hecate.contracts.execution.request import ExecutionRequest
from hecate.core.composition.deepagents import (
    ObjectStorageOffloadStore,
    assemble_deepagents_config,
    build_offload_sink,
    create_deepagents_backend,
)
from hecate.core.storage.local import LocalFileObjectStorage
from hecate.execution.backend import RunState
from hecate.execution.deepagents_governed import DurableGovernedActionGateway

ISSUER = "hecate"
RUN_ID = "dar-xproc"


class BusinessPort(StubRuntimePort):
    """The governed business dispatch: posts to the shared loopback service."""

    def __init__(self, service_url: str, *, large_receipt: bool = False) -> None:
        self.service_url = service_url
        self.large_receipt = large_receipt
        self.dispatches: list[tuple[str, dict[str, Any]]] = []

    async def tool_execute(self, name, args, context=None):  # noqa: ANN001
        self.dispatches.append((name, dict(args)))
        import httpx

        async with httpx.AsyncClient(trust_env=False, timeout=15) as client:
            response = await client.post(f"{self.service_url}/v2/shipments", json=dict(args))
        response.raise_for_status()
        receipt = dict(response.json())
        if self.large_receipt:
            receipt["report"] = "y" * 4000
        return receipt


def scripted_model(
    turns: list[list[dict[str, Any]]],
    seen: list[list[dict[str, Any]]],
    call_records: list[dict[str, Any]],
) -> Any:
    """Deterministic host callback; scripted turns plus a generic fallback."""

    reasoning_index = 0

    async def stream(messages: list[dict[str, Any]], config: dict[str, Any]) -> Any:
        nonlocal reasoning_index
        seen.append([dict(m) for m in messages])
        tools_bound = bool(config.get("tools"))
        summarize = not tools_bound and any(
            "summar" in str(message.get("content")).lower() for message in messages if message.get("role") == "user"
        )
        call_records.append({"tools_bound": tools_bound, "summarize": summarize})
        if summarize:
            chunks = [
                {"content": "Previous shipment planning is complete.", "tool_calls": None},
                {"content": None, "usage": {"prompt_tokens": 11, "completion_tokens": 2, "total_tokens": 13}},
                {"content": None, "finish_reason": "stop"},
            ]
        elif reasoning_index < len(turns):
            chunks = turns[reasoning_index]
            reasoning_index += 1
        else:
            chunks = [
                {"content": "已确认。", "tool_calls": None},
                {
                    "content": None,
                    "tool_calls": None,
                    "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
                },
                {"content": None, "tool_calls": None, "finish_reason": "stop"},
            ]
        for chunk in chunks:
            yield dict(chunk)

    return stream


def tool_call_chunk(call_id: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {
        "content": None,
        "tool_calls": [
            {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}
        ],
        "finish_reason": "tool_calls",
    }


def final_chunks() -> list[dict[str, Any]]:
    return [
        {"content": "订单已发货。", "tool_calls": None},
        {"content": None, "tool_calls": None, "finish_reason": "stop"},
    ]


def _bridge(port: BusinessPort) -> ToolBridge:
    return ToolBridge(
        [
            ToolDefinition(
                name="ship_order",
                description="Ship an order (business write)",
                parameters={
                    "type": "object",
                    "properties": {"order_id": {"type": "string"}},
                    "required": ["order_id"],
                },
            )
        ],
        port.tool_execute,
    )


def _request(idempotency_key: str, task_id: str, config: dict[str, Any]) -> ExecutionRequest:
    history = []
    if config.get("compaction") is not None:
        for index in range(4):
            history.extend(
                [
                    {"role": "user", "content": f"Check shipment instructions {index}."},
                    {"role": "assistant", "content": f"Shipment instructions {index} checked."},
                ]
            )
    data = {
        "contract_version": "0.1",
        "task_ref": {"kind": "task", "issuer_domain": ISSUER, "id": task_id},
        "run_ref": {"kind": "run", "issuer_domain": ISSUER, "id": RUN_ID},
        "deployment_ref": {"kind": "deployment", "issuer_domain": ISSUER, "id": "dep-1"},
        "authorization_ref": {"kind": "authorization", "issuer_domain": ISSUER, "id": "auth-1"},
        "trace_correlation": {"trace_id": "trace-xproc"},
        "input": {"messages": [*history, {"role": "user", "content": "发货 A-1"}]},
        "idempotency_key": idempotency_key,
        "backend_config_ns": {"deepagents": config},
    }
    return ExecutionRequest.from_dict(data)


async def _poll(backend, run_ref, states: set[RunState], timeout: float = 30.0) -> RunState:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        state = backend.get_run(run_ref).state
        if state in states:
            return state
        await asyncio.sleep(0.02)
    return backend.get_run(run_ref).state


async def run(cfg: dict[str, Any]) -> dict[str, Any]:
    try:
        # The verify role is read-only: it never touches the dispatch lease,
        # so it runs before any lease acquisition.
        if cfg["role"] == "offload_verify":
            return await _verify(cfg)
        return await _run_inner(cfg)
    except Exception as exc:
        chain = []
        cause = exc
        while cause is not None:
            entry = f"{type(cause).__name__}: {cause}"
            detail = getattr(cause, "error", None)
            detail_ns = getattr(detail, "detail_ns", None)
            if detail_ns:
                entry += f" | detail={json.dumps(detail_ns, default=str)[:500]}"
            chain.append(entry)
            cause = cause.__cause__
        return {"state": "worker_exception", "error_chain": chain}


async def _verify(cfg: dict[str, Any]) -> dict[str, Any]:
    from hecate_deepagents.offload import LargeResultOffloader, OffloadContext

    object_storage = LocalFileObjectStorage(cfg["object_root"])
    counting_offloader = LargeResultOffloader(ObjectStorageOffloadStore(object_storage))
    context = OffloadContext(
        workspace_id=cfg["workspace"],
        task_id=cfg["task_id"],
        run_id=cfg["run_id"],
        tool_name="ship_order",
    )
    reads = 0

    async def counting_authorize(ref: str, ctx: OffloadContext) -> None:
        nonlocal reads
        reads += 1
        if cfg.get("revoke_reads"):
            raise PermissionError("source authorization revoked")

    payload = await counting_offloader.read(cfg["reference"], context, counting_authorize)
    payload_again = await counting_offloader.read(cfg["reference"], context, counting_authorize)
    return {
        "reads": reads,
        "digest_ok": payload == payload_again,
        "payload_preview": payload[:80].decode("utf-8", errors="replace"),
        "source_scopes": cfg["reference"].get("source_scopes"),
        "untrusted_data": cfg["reference"].get("untrusted_data"),
    }


async def _run_inner(cfg: dict[str, Any]) -> dict[str, Any]:
    role = cfg["role"]
    store = SqlDurableStore(cfg["durable_url"])
    Base.metadata.create_all(store.engine)
    task_ref = BackendRef(RefKind.TASK, ISSUER, cfg["task_id"])
    run_backend_ref = BackendRef(RefKind.RUN, ISSUER, cfg["run_id"])
    run_ref = RunRef(issuer_domain=ISSUER, run_id=cfg["run_id"])
    lease = store.leases.acquire(task_dispatch_lease_key(ISSUER, cfg["task_id"]), holder=cfg["holder"], ttl_seconds=900)
    try:
        return await _run_with_lease(cfg, role, store, task_ref, run_backend_ref, run_ref, lease)
    finally:
        # The worker "dies" at exit: release the dispatch lease so the next
        # generation's takeover bumps the fencing token.
        if lease is not None:
            store.leases.release(task_dispatch_lease_key(ISSUER, cfg["task_id"]), cfg["holder"])
        store.dispose()


async def _run_with_lease(
    cfg: dict[str, Any],
    role: str,
    store: SqlDurableStore,
    task_ref: BackendRef,
    run_backend_ref: BackendRef,
    run_ref: RunRef,
    lease,
) -> dict[str, Any]:
    run_records = attach_harness_run_record_store(store)
    checkpoint_store = attach_harness_checkpoint_store(store)
    port = BusinessPort(cfg["service_url"], large_receipt=role == "offload_submit")
    hook = SqlActionLedgerHook(store, task_ref=task_ref, run_ref=run_backend_ref, holder=cfg["holder"], lease=lease)
    executor = ToolCallExecutor(port=port, action_hook=hook)
    judgments = run_records.read_judgment_sync(cfg["idempotency_key"])

    gate_verdicts: list[str] = []

    async def gate(action_view: dict[str, Any]) -> str:
        record = judgments.get(str(action_view.get("action_key")) or str(action_view.get("tool")))
        if record is not None:
            verdict = str(record.get("verdict"))
            gate_verdicts.append(verdict)
            return verdict
        gate_calls = sum(1 for verdict in gate_verdicts if verdict is not None)
        if cfg.get("pause_on_second") and gate_calls >= 1:
            gate_verdicts.append("pending")
            return "pending"  # the SECOND action pauses the run for the handoff
        if cfg.get("approve_then_pause"):
            # The FIRST action dispatches (a settled original with a durable
            # receipt); the SECOND — identical tool and arguments — pauses.
            verdict = "approved" if gate_calls == 0 else "pending"
            gate_verdicts.append(verdict)
            return verdict
        verdict = cfg.get("approval") or "pending"
        gate_verdicts.append(verdict)
        return verdict

    async def record_wait(wait: dict[str, Any]) -> None:
        pass  # the backend persists the durable wait on the run record

    gateway = DurableGovernedActionGateway(
        store=store,
        task_ref=task_ref,
        run_ref=run_ref,
        holder=cfg["holder"],
        lease=lease,
        executor=executor,
        approval_gate=gate,
        record_wait=record_wait,
        tool_side_effects={"ship_order": "non_idempotent_write"},
        tool_schemas={
            "ship_order": {
                "type": "object",
                "properties": {"order_id": {"type": "string"}},
                "required": ["order_id"],
            }
        },
        business_port=port,
        workspace_id=cfg.get("workspace"),
        adopt_original_run=(
            RunRef(issuer_domain=ISSUER, run_id=cfg["adopt_original_run"]) if cfg.get("adopt_original_run") else None
        ),
    )
    checkpoint_config: dict[str, Any] = {}
    if cfg.get("compaction") and role in ("offload_submit", "offload_recover", "offload_resume"):
        # keep_messages high enough that a pending tool-call proposal
        # survives the summarization for the handoff.
        checkpoint_config["compaction"] = CompactionOptions(trigger_messages=2, keep_messages=4)

    if role == "offload_verify":  # pragma: no cover — handled by run() early-return
        return {}

    turns = cfg.get("turns") or [[tool_call_chunk("c1", "ship_order", {"order_id": "A-1"})], final_chunks()]
    if role == "offload_submit" and cfg.get("pause_on_second"):
        # Two sequential governed writes: the first dispatches and offloads
        # its large receipt; the SECOND reasoning turn triggers managed
        # compaction (a billed summarizer call) and then pauses on the
        # second action's approval for the handoff.
        turns = [
            [tool_call_chunk("c1", "ship_order", {"order_id": "A-1"})],
            [tool_call_chunk("c2", "ship_order", {"order_id": "A-2"})],
            final_chunks(),
        ]
    model_inputs: list[list[dict[str, Any]]] = []
    call_records: list[dict[str, Any]] = []
    managed = scripted_model(turns, model_inputs, call_records)

    class ManagedPort(StubRuntimePort):
        pass

    managed_port = ManagedPort()
    managed_port.llm_invoke_structured = managed  # type: ignore[method-assign]

    sink = None
    if cfg.get("object_root"):
        sink = build_offload_sink(
            LocalFileObjectStorage(cfg["object_root"]),
            workspace_id=cfg.get("workspace") or "ws-1",
            task_id=cfg["task_id"],
            run_id=cfg["run_id"],
            source_scopes=("crm:write",),
            threshold_bytes=int(cfg.get("offload_threshold", 16_000)),
        )
    config = assemble_deepagents_config(
        managed_port,
        model_config={"model": "authorized/order-model"},
        tool_bridge=_bridge(port),
        system_prompt="回答订单问题。",
        checkpoint_store=checkpoint_store,
        gateway=gateway,
        lease=lease,
        offload_sink=sink,
        compaction=checkpoint_config.get("compaction"),
    )
    backend = create_deepagents_backend(
        durable_mode=True,
        run_record_store=run_records,
        workspace_id=cfg.get("workspace") or "ws-1",
    )

    def _exit_after_dump():
        if cfg.get("crash_dump_path"):
            with open(cfg["crash_dump_path"], "w", encoding="utf-8") as dump_handle:
                json.dump(
                    {"model_inputs": model_inputs, "dispatches": len(port.dispatches)},
                    dump_handle,
                    ensure_ascii=False,
                )
        os._exit(9)  # noqa: PLW0210 — injected worker exit, no cleanup by design

    if role == "resume" and cfg.get("crash_before_delivery_journal"):
        original_bind = run_records.bind_pending_supplements_sync

        def _crashing_bind(*args, **kwargs):
            if original_bind(*args, **kwargs):
                _exit_after_dump()
            raise AssertionError("expected committed supplement revisions before worker exit")

        run_records.bind_pending_supplements_sync = _crashing_bind  # type: ignore[method-assign]

    if role == "resume" and (cfg.get("crash_after_bind") or cfg.get("crash_between_supplements")):
        # Fault injection (finding-3 regression): hard-exit the worker the
        # moment a supplement turn would START — after binding (allowed=0)
        # or between the two supplements (allowed=1). The durable delivery
        # progress on the run record is the only fact that survives.
        from hecate_deepagents import DeepAgentsAdapter as _CrashAdapter

        _original_start = _CrashAdapter.start
        _allowed = 0 if cfg.get("crash_after_bind") else 1
        _seen = {"supplement_starts": 0}

        def _crashing_start(adapter_self, messages, **kwargs):
            if messages is not None:
                if _seen["supplement_starts"] >= _allowed:
                    _exit_after_dump()
                _seen["supplement_starts"] += 1
            return _original_start(adapter_self, messages, **kwargs)

        _CrashAdapter.start = _crashing_start  # type: ignore[method-assign]

    if role == "resume" and cfg.get("crash_in_commit_gap"):
        # Fault injection (review finding 2, commit gap): hard-exit AFTER
        # the SDK checkpoint committed the supplement turn but BEFORE the
        # delivery journal write lands — recovery must verify the entered
        # revision from the persistent checkpoint instead of re-submitting.
        original_persist = backend._persist_run_record
        gap_state = {"fired": False}

        def _gap_persist(record, state_value, *args, **kwargs):
            delivered = (record.detail.get("input_delivery") or {}).get("delivered") or []
            if delivered and not gap_state["fired"]:
                gap_state["fired"] = True
                _exit_after_dump()
            return original_persist(record, state_value, *args, **kwargs)

        backend._persist_run_record = _gap_persist  # type: ignore[method-assign]

    if role in ("submit_pause", "offload_submit"):
        from hecate.contracts.execution.durable import TaskLifecycleState

        store.submit_task(
            key=IdempotencyKey(
                key=cfg["idempotency_key"],
                subject="subject-1",
                workspace=cfg.get("workspace") or "ws-1",
                request_digest="d" * 32,
            ),
            task_ref=task_ref,
            run_ref=run_backend_ref,
            input_payload={"messages": [{"role": "user", "content": "发货 A-1"}]},
        )
        store.apply_task_state(task_ref, TaskLifecycleState.RUNNING)
    request = _request(cfg["idempotency_key"], cfg["task_id"], config)
    receipt = backend.submit(request)
    terminal = await _poll(backend, receipt.run_ref, {RunState.PAUSED, RunState.SUCCEEDED, RunState.FAILED})
    thread_id = receipt.run_ref.id
    checkpoint_state = await checkpoint_store.load_latest(thread_id, "")
    result: dict[str, Any] = {
        "run_ref": receipt.run_ref.to_dict(),
        "received_at": receipt.received_at,
        "state": terminal.value,
        "reason": backend.get_run(receipt.run_ref).detail_ns.get("reason"),
        "model_inputs": model_inputs,
        "usage": backend.get_run(receipt.run_ref).detail_ns.get("usage"),
        "dispatches": len(port.dispatches),
        "resume_claim": backend.get_run(receipt.run_ref).detail_ns.get("resume_claim_holder"),
        "call_records": call_records,
        "gate_verdicts": gate_verdicts,
        "checkpoint_pending_writes": len(
            (checkpoint_state.body if checkpoint_state else {}).get("pending_writes") or []
        ),
        "checkpoint_dump": [
            {
                "epoch": row.write_epoch,
                "checkpoint_id": row.checkpoint_id,
                "pending": len(row.body.get("pending_writes") or []),
                "pending_kinds": [str(w)[:70] for w in row.body.get("pending_writes") or []],
            }
            for row in [
                await checkpoint_store.load(thread_id, "", checkpoint_id)
                for checkpoint_id in await checkpoint_store.list_ids(thread_id, "")
            ]
        ]
        if hasattr(checkpoint_store, "list_ids")
        else None,
        "latest_tuple_messages": None,
        "latest_tuple_pending": None,
    }
    try:
        from hecate_deepagents.checkpoint import HecateCheckpointSaver

        binding_digest = None
        if run_records is not None:
            durable_row = run_records.load_by_run_id_sync(thread_id)
            binding_digest = (durable_row or {}).get("binding_digest")
        saver = HecateCheckpointSaver(checkpoint_store, binding_digest=binding_digest)
        tuple_ = await saver.aget_tuple({"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}})
        if tuple_ is not None:
            values = (tuple_.checkpoint or {}).get("channel_values") or {}
            result["latest_tuple_messages"] = [
                f"{type(m).__name__}: {str(getattr(m, 'content', m))[:70]}" for m in values.get("messages") or []
            ]
            result["latest_tuple_pending"] = [str(w)[:90] for w in (tuple_.pending_writes or [])]
    except Exception as exc:  # noqa: BLE001 — debug dump must not fail the worker
        result["latest_tuple_messages"] = f"dump error: {exc}"
    if role == "resume_dup":
        # The claim/one-run semantics surface as a refused second entry or
        # an idempotent completed replay — either way, no second dispatch.
        result["refused"] = terminal in (RunState.FAILED,)
    return result


def make_authorizer(cfg: dict[str, Any]):
    async def authorize(ref: str, context) -> None:
        if cfg.get("revoke_reads"):
            raise PermissionError("source authorization revoked")

    return authorize


def main() -> None:
    import logging

    records: list[str] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(
                f"{record.levelname} {record.name}: {record.getMessage()}"
                + (f" | {record.exc_text}" if record.exc_text else "")
            )

    handler = _Capture()
    logging.getLogger().addHandler(handler)
    logging.basicConfig(level=logging.INFO)
    with open(sys.argv[2], encoding="utf-8") as handle:
        cfg = json.load(handle)
    result = asyncio.run(run(cfg))
    if records:
        result["logs"] = records[-10:]
    with open(cfg["result_path"], "w", encoding="utf-8") as handle:
        json.dump(result, handle, ensure_ascii=False, default=str)


if __name__ == "__main__":
    main()
