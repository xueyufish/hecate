"""Offload integration: oversized governed results never reach the model raw.

实验二 slice over the real SDK: compaction + offload + durable checkpoints
together — the large result is externalized before context and checkpoints,
survives a process restart as a digest-verified authorized read, refuses
revoked access, and an upload failure after the side effect keeps the
durable receipt without re-dispatching.
"""

from __future__ import annotations

import json

from _stubs import (
    MemoryHarnessCheckpointStore,
    RecordingExecutor,
    ScriptedModel,
    StubGovernedGateway,
    scripted_stream,
    tool_call,
)
from hecate_deepagents import DeepAgentsAdapter, ToolBridge, ToolDefinition
from hecate_deepagents.offload import (
    LargeResultOffloader,
    OffloadAccessDeniedError,
    OffloadContext,
    OffloadIntegrityError,
    OffloadStore,
    content_digest_of,
    offload_reference_view,
)

RUN_ID = "dar-offload-1"
LARGE_RESULT = {"report": "y" * 4000, "rows": 42}


class MemoryObjectStore(OffloadStore):
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.fail_puts = False
        self.corrupt_keys: set[str] = set()

    async def put(self, namespace: str, payload: bytes, content_type: str) -> str:
        if self.fail_puts:
            raise RuntimeError("object store unavailable")
        ref = f"{namespace}/{len(self.objects) + 1}.bin"
        self.objects[ref] = payload
        return ref

    async def load(self, object_ref: str) -> bytes:
        if object_ref not in self.objects:
            raise KeyError(object_ref)
        if object_ref in self.corrupt_keys:
            return self.objects[object_ref] + b"tampered"
        return self.objects[object_ref]


def _bridge(executor: RecordingExecutor) -> ToolBridge:
    return ToolBridge(
        [
            ToolDefinition(
                name="export_report",
                description="Export a big report",
                parameters={
                    "type": "object",
                    "properties": {"order_id": {"type": "string"}},
                    "required": ["order_id"],
                },
            )
        ],
        executor,
    )


def _big_gateway(
    checkpoints: MemoryHarnessCheckpointStore, *, inherit: StubGovernedGateway | None = None
) -> StubGovernedGateway:
    gateway = StubGovernedGateway(executor=RecordingExecutor(), inherit=inherit)
    gateway.receipt_payload = LARGE_RESULT
    return gateway


def _sink(store: MemoryObjectStore):
    offloader = LargeResultOffloader(store, threshold_bytes=64)

    async def sink(tool_name: str, arguments: dict, content: str) -> str:
        payload = content.encode("utf-8")
        if not offloader.exceeds(payload):
            return content
        context = OffloadContext(
            workspace_id="ws-1",
            task_id="task-1",
            run_id=RUN_ID,
            tool_name=tool_name,
            source_scopes=("crm:read",),
        )
        result = await offloader.offload(payload, context, "application/json")
        return offload_reference_view(result)

    return sink, offloader


def _model() -> ScriptedModel:
    return ScriptedModel(
        turns=[
            scripted_stream(tool_calls=[tool_call("c1", "export_report", {"order_id": "A-1"})]),
            scripted_stream(content="报告已导出。"),
        ]
    )


async def test_large_result_offloads_before_context_and_checkpoint():
    checkpoints = MemoryHarnessCheckpointStore()
    object_store = MemoryObjectStore()
    sink, offloader = _sink(object_store)
    gateway = _big_gateway(checkpoints)
    executor = gateway.executor
    adapter = DeepAgentsAdapter(
        managed_stream=_model(),
        tool_bridge=_bridge(executor),
        system_prompt="回答订单问题。",
        checkpoint_store=checkpoints,
        gateway=gateway,
        offload_sink=sink,
    )
    result = await adapter.run([{"role": "user", "content": "导出 A-1 报告"}], run_id=RUN_ID)
    assert result.status == "succeeded", result.error
    assert len(executor.dispatches) == 1

    # The model saw the controlled reference — never the raw 4000-char payload.
    reference = json.loads(_extract_reference(result))
    assert reference["offloaded"] is True
    assert reference["size_bytes"] >= 4000

    # The persisted checkpoint bodies never contain the raw payload either.
    persisted = json.dumps([record.body for record in checkpoints.saves], default=str)
    assert "y" * 100 not in persisted
    assert object_store.objects, "the oversized result was externalized"
    stored = next(iter(object_store.objects.values()))
    expected = json.dumps(LARGE_RESULT, ensure_ascii=False).encode("utf-8")
    assert content_digest_of(stored) == content_digest_of(expected)


async def test_offloaded_reference_checks_current_access_and_integrity():
    checkpoints = MemoryHarnessCheckpointStore()
    object_store = MemoryObjectStore()
    sink, offloader = _sink(object_store)
    gateway_a = _big_gateway(checkpoints)
    adapter_a = DeepAgentsAdapter(
        managed_stream=_model(),
        tool_bridge=_bridge(gateway_a.executor),
        checkpoint_store=checkpoints,
        gateway=gateway_a,
        offload_sink=sink,
    )
    first = await adapter_a.run([{"role": "user", "content": "导出 A-1 报告"}], run_id=RUN_ID)
    assert first.status == "succeeded"
    reference = json.loads(_extract_reference(first))
    assert reference["offloaded"] is True
    assert reference["untrusted_data"] is True
    assert reference["source_scopes"] == ["crm:read"]

    reads: list[str] = []

    async def counting_authorize(ref: str, context: OffloadContext) -> None:
        reads.append(ref)

    # The stored reference still resolves through the current read authorization.
    read_context = OffloadContext("ws-1", "task-1", RUN_ID, "export_report")
    payload = await offloader.read(reference, read_context, counting_authorize)
    assert json.loads(payload)["report"] == LARGE_RESULT["report"]
    assert len(reads) == 1
    await offloader.read(reference, read_context, counting_authorize)
    assert len(reads) == 2, "authorization is re-checked on every read"

    async def revoked(ref: str, context: OffloadContext) -> None:
        raise OffloadAccessDeniedError("source authorization revoked")

    try:
        await offloader.read(reference, read_context, revoked)
        raise AssertionError("revoked read must fail")
    except OffloadAccessDeniedError:
        pass

    object_store.corrupt_keys.add(reference["object_ref"])
    try:
        await offloader.read(reference, read_context, counting_authorize)
        raise AssertionError("tampered object must fail the digest check")
    except OffloadIntegrityError:
        pass


async def test_upload_failure_after_side_effect_keeps_the_receipt():
    object_store = MemoryObjectStore()
    checkpoints = MemoryHarnessCheckpointStore()
    sink, _offloader = _sink(object_store)
    gateway = _big_gateway(checkpoints)
    gateway.receipt_payload = LARGE_RESULT
    adapter = DeepAgentsAdapter(
        managed_stream=_model(),
        tool_bridge=_bridge(gateway.executor),
        checkpoint_store=checkpoints,
        gateway=gateway,
        offload_sink=sink,
    )
    object_store.fail_puts = True  # the upload fails AFTER the business write happened
    result = await adapter.run([{"role": "user", "content": "导出 A-1 报告"}], run_id=RUN_ID)
    assert result.status == "succeeded", "an offload failure is not an action failure"
    assert len(gateway.executor.dispatches) == 1, "the side effect happened exactly once"

    # Recovery: the ledger receipt replays without re-execution.
    executor_b = gateway.executor
    gateway_b = _big_gateway(checkpoints, inherit=gateway)
    object_store.fail_puts = False
    adapter_b = DeepAgentsAdapter(
        managed_stream=ScriptedModel(turns=[scripted_stream(content="已恢复。")]),
        tool_bridge=_bridge(executor_b),
        checkpoint_store=checkpoints,
        gateway=gateway_b,
        offload_sink=sink,
    )
    resumed = await adapter_b.run(None, run_id=RUN_ID, resume=True)
    assert resumed.status == "succeeded", resumed.error
    assert len(executor_b.dispatches) == 1, "the receipt replays without a second dispatch"


def _extract_reference(result) -> str:
    """Pull the offload reference JSON out of the run's tool-result event."""
    for event in result.events:
        if event.get("type") == "tool_result":
            content = event.get("content") or ""
            if '"offloaded"' in content:
                return content
    raise AssertionError("no offload reference reached the model")
