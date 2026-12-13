"""Durable reasoning checkpoints: the adapter's LangGraph saver (M2-T1b §6.2).

Covers the saver contract over an in-memory host store with the REAL Deep
Agents SDK driving the graph, plus the failure matrix (missing / corrupt /
unavailable / stale writer / foreign binding) and the cross-"process"
resume: a fresh adapter instance rebuilt from the same persisted facts
resumes the original thread without re-submitting the initial user message.
"""

from __future__ import annotations

from dataclasses import replace

import pytest
from _stubs import (
    MemoryHarnessCheckpointStore,
    RecordingExecutor,
    ScriptedModel,
    scripted_stream,
    tool_call,
)
from hecate_deepagents import DeepAgentsAdapter, ToolBridge, ToolDefinition
from hecate_deepagents.checkpoint import (
    CheckpointBindingConflictError,
    CheckpointCorruptError,
    CheckpointStoreUnavailableError,
    HecateCheckpointSaver,
)
from hecate_runtime.harness_checkpoint import (
    HarnessCheckpointRecord,
    StaleHarnessCheckpointWriteError,
)

RUN_ID = "dar-checkpoint-1"


def _blank_checkpoint(checkpoint_id: str = "ck-1") -> dict:
    """A minimal valid LangGraph ``Checkpoint`` payload for saver-level tests."""
    from datetime import UTC, datetime

    return {
        "v": 1,
        "id": checkpoint_id,
        "ts": datetime.now(UTC).isoformat(),
        "channel_values": {},
        "channel_versions": {},
        "versions_seen": {},
        "updated_channels": None,
    }


def _bridge(executor: RecordingExecutor | None = None) -> ToolBridge:
    return ToolBridge(
        [
            ToolDefinition(
                name="lookup_order",
                description="Look up an order",
                parameters={
                    "type": "object",
                    "properties": {"order_id": {"type": "string"}},
                    "required": ["order_id"],
                },
            )
        ],
        executor or RecordingExecutor(),
    )


def _model(tool_call_id: str = "c1", final: str = "订单 A-1 已发货。") -> ScriptedModel:
    return ScriptedModel(
        turns=[
            scripted_stream(tool_calls=[tool_call(tool_call_id, "lookup_order", {"order_id": "A-1"})]),
            scripted_stream(content=final),
        ]
    )


def _adapter(model: ScriptedModel, store: MemoryHarnessCheckpointStore, **kwargs) -> DeepAgentsAdapter:
    return DeepAgentsAdapter(
        managed_stream=model,
        tool_bridge=_bridge(),
        system_prompt="回答订单问题。",
        checkpoint_store=store,
        **kwargs,
    )


# --- persistence through a real run ---------------------------------------------


async def test_durable_run_persists_checkpoints_and_succeeds():
    store = MemoryHarnessCheckpointStore()
    model = _model()
    adapter = _adapter(model, store)
    result = await adapter.run([{"role": "user", "content": "订单 A-1 到哪了？"}], run_id=RUN_ID)
    assert result.status == "succeeded"
    assert result.binding_digest is not None and len(result.binding_digest) == 64
    assert len(store.checkpoint_id_values()) >= 2, "each superstep persists a checkpoint"
    record = await store.load_latest(RUN_ID, "")
    assert record is not None
    assert record.binding_digest == result.binding_digest
    assert record.write_epoch >= 1


async def test_binding_digest_is_stable_across_reassembly():
    """The same persistable facts derive the same binding in any process."""
    first = _adapter(_model(), MemoryHarnessCheckpointStore())
    second = _adapter(_model(), MemoryHarnessCheckpointStore())
    assert first.binding_for("t-1").binding_digest == second.binding_for("t-1").binding_digest


async def test_config_drift_changes_the_binding_digest():
    model_a = _model()
    model_b = _model()
    adapter_a = DeepAgentsAdapter(
        managed_stream=model_a, tool_bridge=_bridge(), checkpoint_store=MemoryHarnessCheckpointStore()
    )
    adapter_b = DeepAgentsAdapter(
        managed_stream=model_b,
        tool_bridge=_bridge(),
        system_prompt="不同的指令。",
        checkpoint_store=MemoryHarnessCheckpointStore(),
    )
    assert adapter_a.binding_for("t-1").binding_digest != adapter_b.binding_for("t-1").binding_digest


# --- cross-"process" resume -------------------------------------------------------


async def test_fresh_process_resumes_thread_without_duplicate_user_message():
    """A rebuilt adapter continues the same thread from persisted state.

    The first run proposes the tool call and the host cancels the worker
    the moment the proposal is durable (a process death before the tools
    node completes). A NEW adapter + NEW model + NEW bridge — the same
    durable store — resumes with ``resume=True``: the tool executes once
    and the replayed model input contains the original user message
    exactly once.
    """
    store = MemoryHarnessCheckpointStore()
    executor_a = RecordingExecutor()
    model_a = ScriptedModel(turns=[scripted_stream(tool_calls=[tool_call("c1", "lookup_order", {"order_id": "A-1"})])])
    adapter_a = DeepAgentsAdapter(
        managed_stream=model_a,
        tool_bridge=_bridge(executor_a),
        checkpoint_store=store,
        agent_version="agent-v1",
    )
    # Drive the run live and "kill the worker" as soon as the proposal is
    # durable — before the business tool dispatches.
    from hecate_deepagents import RunHandle

    handle: RunHandle = adapter_a.start([{"role": "user", "content": "订单 A-1 到哪了？"}], run_id=RUN_ID)
    proposal_seen = False
    async for event in handle.listen():
        if event.get("type") == "tool_proposal":
            proposal_seen = True
            handle.cancel()
            break
    assert proposal_seen
    result_a = await handle.wait()
    assert result_a.status == "cancelled"
    assert executor_a.dispatches == [], "no business dispatch before the worker died"
    assert await store.load_latest(RUN_ID, "") is not None, "the model-node checkpoint is durable"

    # New "process": fresh objects, same durable store and facts.
    executor_b = RecordingExecutor()
    model_b = ScriptedModel(turns=[scripted_stream(content="订单 A-1 已发货。")])
    adapter_b = DeepAgentsAdapter(
        managed_stream=model_b,
        tool_bridge=_bridge(executor_b),
        checkpoint_store=store,
        agent_version="agent-v1",
    )
    result_b = await adapter_b.run(None, run_id=RUN_ID, resume=True)
    assert result_b.status == "succeeded", result_b.error
    assert len(executor_b.dispatches) == 1, "the pending tool call executes exactly once on resume"
    user_texts = [str(m.get("content")) for m in model_b.calls[-1]["messages"] if m.get("role") == "user"]
    assert user_texts == ["订单 A-1 到哪了？"], "resume must not duplicate the initial user message"


# --- failure matrix ----------------------------------------------------------------


async def test_corrupt_checkpoint_refuses_dangerous_recovery():
    store = MemoryHarnessCheckpointStore()
    adapter = _adapter(_model(), store)
    await adapter.run([{"role": "user", "content": "订单 A-1 到哪了？"}], run_id=RUN_ID)
    latest = await store.load_latest(RUN_ID, "")
    store.corrupt_next_load = latest.checkpoint_id
    executor = RecordingExecutor()
    model = ScriptedModel(turns=[scripted_stream(content="不该发生的回答")])
    revived = DeepAgentsAdapter(managed_stream=model, tool_bridge=_bridge(executor), checkpoint_store=store)
    result = await revived.run(None, run_id=RUN_ID, resume=True)
    assert result.status == "stopped"
    assert "checkpoint unusable" in (result.error or "")
    assert executor.dispatches == [], "a corrupt checkpoint must not silently restart execution"


async def test_unavailable_store_keeps_the_run_recoverable_not_first_execution():
    store = MemoryHarnessCheckpointStore()
    adapter = _adapter(_model(), store)
    await adapter.run([{"role": "user", "content": "订单 A-1 到哪了？"}], run_id=RUN_ID)
    store.fail_reads = True
    model = ScriptedModel(turns=[scripted_stream(content="x")])
    revived = DeepAgentsAdapter(managed_stream=model, tool_bridge=_bridge(), checkpoint_store=store)
    result = await revived.run(None, run_id=RUN_ID, resume=True)
    assert result.status == "stopped"
    assert "checkpoint store unavailable" in (result.error or "")


async def test_stale_writer_cannot_overwrite_newer_progress():
    store = MemoryHarnessCheckpointStore()
    saver = HecateCheckpointSaver(store, binding_digest="d" * 64)
    config = {"configurable": {"thread_id": "t-stale", "checkpoint_ns": ""}}
    checkpoint = _blank_checkpoint()
    await saver.aput(config, checkpoint, {"source": "input", "step": 0, "parents": {}}, {})
    stale = HarnessCheckpointRecord(
        thread_id="t-stale",
        checkpoint_ns="",
        checkpoint_id="ck-0",
        parent_checkpoint_id=None,
        write_epoch=0,
        binding_digest="d" * 64,
        body=await _encoded_checkpoint(saver, checkpoint),
        metadata={},
    )
    with pytest.raises(StaleHarnessCheckpointWriteError):
        await store.save(stale)


async def test_foreign_binding_cannot_adopt_the_thread():
    store = MemoryHarnessCheckpointStore()
    adapter = _adapter(_model(), store)
    await adapter.run([{"role": "user", "content": "订单 A-1 到哪了？"}], run_id=RUN_ID)
    model = ScriptedModel(turns=[scripted_stream(content="x")])
    drifted = DeepAgentsAdapter(
        managed_stream=model,
        tool_bridge=_bridge(),
        system_prompt="另一个版本的指令。",
        checkpoint_store=store,
    )
    result = await drifted.run(None, run_id=RUN_ID, resume=True)
    assert result.status == "stopped"
    assert "checkpoint unusable" in (result.error or "")


async def test_checkpointer_saver_maps_unavailable_reads():
    store = MemoryHarnessCheckpointStore()
    saver = HecateCheckpointSaver(store)
    config = {"configurable": {"thread_id": "t-unavail", "checkpoint_ns": ""}}
    checkpoint = _blank_checkpoint()
    await saver.aput(config, checkpoint, {"source": "input", "step": 0, "parents": {}}, {})
    store.fail_reads = True
    with pytest.raises(CheckpointStoreUnavailableError):
        await saver.aget_tuple(config)


async def test_checkpointer_saver_maps_corrupt_bodies():
    store = MemoryHarnessCheckpointStore()
    saver = HecateCheckpointSaver(store, binding_digest="d" * 64)
    config = {"configurable": {"thread_id": "t-corrupt", "checkpoint_ns": ""}}
    checkpoint = _blank_checkpoint()
    await saver.aput(config, checkpoint, {"source": "input", "step": 0, "parents": {}}, {})
    record = await store.load_latest("t-corrupt", "")
    broken = HarnessCheckpointRecord(
        thread_id=record.thread_id,
        checkpoint_ns=record.checkpoint_ns,
        checkpoint_id=record.checkpoint_id,
        parent_checkpoint_id=record.parent_checkpoint_id,
        write_epoch=record.write_epoch,
        binding_digest=record.binding_digest,
        body={"unexpected": "shape"},
        metadata=record.metadata,
    )
    await store.save(broken)
    with pytest.raises(CheckpointCorruptError):
        await saver.aget_tuple(config)


@pytest.mark.parametrize(
    ("body_overrides", "reason"),
    [
        ({"format_version": 999}, "unsupported format version"),
        ({"pending_writes": [["broken"]]}, "invalid pending writes"),
    ],
)
async def test_saver_refuses_invalid_checkpoint_payloads(body_overrides, reason):
    store = MemoryHarnessCheckpointStore()
    saver = HecateCheckpointSaver(store, binding_digest="d" * 64)
    config = {"configurable": {"thread_id": "t-invalid", "checkpoint_ns": ""}}
    await saver.aput(config, _blank_checkpoint(), {"source": "input", "step": 0, "parents": {}}, {})
    record = await store.load_latest("t-invalid", "")
    await store.save(replace(record, body={**record.body, **body_overrides}))
    with pytest.raises(CheckpointCorruptError, match=reason):
        await saver.aget_tuple(config)


async def test_saver_refuses_a_mismatched_checkpointer_identity():
    store = MemoryHarnessCheckpointStore()
    saver = HecateCheckpointSaver(store)
    config = {"configurable": {"thread_id": "t-identity", "checkpoint_ns": ""}}
    await saver.aput(config, _blank_checkpoint(), {"source": "input", "step": 0, "parents": {}}, {})
    record = await store.load_latest("t-identity", "")
    await store.save(replace(record, checkpoint_id="other-id", write_epoch=record.write_epoch + 1))
    with pytest.raises(CheckpointCorruptError, match="mismatched identity"):
        await saver.aget_tuple(config)


@pytest.mark.parametrize("writer_digest", ["a" * 64, None])
async def test_saver_raises_binding_conflict_on_foreign_rows(writer_digest):
    store = MemoryHarnessCheckpointStore()
    writer = HecateCheckpointSaver(store, binding_digest=writer_digest)
    config = {"configurable": {"thread_id": "t-foreign", "checkpoint_ns": ""}}
    checkpoint = _blank_checkpoint()
    await writer.aput(config, checkpoint, {"source": "input", "step": 0, "parents": {}}, {})
    reader = HecateCheckpointSaver(store, binding_digest="b" * 64)
    with pytest.raises(CheckpointBindingConflictError):
        await reader.aget_tuple(config)


async def test_pending_writes_survive_the_roundtrip():
    store = MemoryHarnessCheckpointStore()
    saver = HecateCheckpointSaver(store, binding_digest="d" * 64)
    config = {"configurable": {"thread_id": "t-writes", "checkpoint_ns": ""}}
    checkpoint = _blank_checkpoint()
    put_config = await saver.aput(config, checkpoint, {"source": "input", "step": 0, "parents": {}}, {})
    await saver.aput_writes(
        put_config, [("messages", {"role": "tool", "content": "r"}), ("__interrupt__", {"x": 1})], "task-9"
    )
    tuple_ = await saver.aget_tuple(config)
    assert tuple_ is not None
    assert tuple_.pending_writes is not None
    channels = {entry[1] for entry in tuple_.pending_writes}
    assert channels == {"messages", "__interrupt__"}


async def _encoded_checkpoint(saver: HecateCheckpointSaver, checkpoint) -> dict:
    body = saver._encode_pair(checkpoint, {"source": "input", "step": 0, "parents": {}})
    return body


async def test_graph_messages_are_credential_filtered_before_persistence(monkeypatch):
    """Typed graph messages persist with registered credentials redacted."""
    import json as json_module

    from hecate_runtime.credential_guard import register_known_credentials

    monkeypatch.setattr("hecate_runtime.credential_guard._KNOWN_CREDENTIALS", set())
    registered = register_known_credentials(["sk-registered-secret-42", "sk-field-secret"])
    assert registered == 2

    store = MemoryHarnessCheckpointStore()
    executor = RecordingExecutor()
    executor.results = {"lookup_order": {"api_key": "sk-field-secret", "note": "bearer sk-registered-secret-42"}}
    model = ScriptedModel(
        turns=[
            scripted_stream(tool_calls=[tool_call("c1", "lookup_order", {"order_id": "A-1"})]),
            scripted_stream(content="查到了。"),
        ]
    )
    adapter = DeepAgentsAdapter(
        managed_stream=model,
        tool_bridge=_bridge(executor),
        checkpoint_store=store,
    )
    result = await adapter.run([{"role": "user", "content": "订单 A-1 到哪了？"}], run_id="dar-cred-1")
    assert result.status == "succeeded", result.error

    persisted = json_module.dumps([record.body for record in store.saves], default=str)
    assert "sk-field-secret" not in persisted
    assert "sk-registered-secret-42" not in persisted

    # A fresh process restores the typed state and finishes on the
    # checkpointed conversation — the redacted markers stay readable.
    revived = DeepAgentsAdapter(
        managed_stream=ScriptedModel(turns=[]), tool_bridge=_bridge(executor), checkpoint_store=store
    )
    resumed = await revived.run(None, run_id="dar-cred-1", resume=True)
    assert resumed.status == "succeeded", resumed.error


async def test_bearer_messages_are_filtered_in_decoded_state_and_pending_writes(monkeypatch):
    """A typed message stays readable without storing its plaintext bearer value."""
    from langchain_core.messages import AIMessage

    monkeypatch.setattr("hecate_runtime.credential_guard._KNOWN_CREDENTIALS", set())
    message = AIMessage(content="Bearer synthetic-checkpoint-credential")
    store = MemoryHarnessCheckpointStore()
    saver = HecateCheckpointSaver(store)
    config = {"configurable": {"thread_id": "t-bearer", "checkpoint_ns": ""}}
    checkpoint = _blank_checkpoint()
    checkpoint["channel_values"] = {"messages": [message]}
    put_config = await saver.aput(config, checkpoint, {"source": "input", "step": 0, "parents": {}}, {})
    await saver.aput_writes(put_config, [("messages", [message])], "task-bearer")
    restored = await saver.aget_tuple(config)
    assert restored is not None
    assert restored.pending_writes is not None
    messages = [restored.checkpoint["channel_values"]["messages"][0], restored.pending_writes[0][2][0]]
    for saved in messages:
        assert isinstance(saved, AIMessage)
        assert "synthetic-checkpoint-credential" not in str(saved.content)
        assert "redacted:" in str(saved.content)


async def test_late_pending_writes_preserve_the_checkpoint_epoch():
    """A task can report pending writes after its child checkpoint is saved."""
    import asyncio

    store = MemoryHarnessCheckpointStore()
    saver = HecateCheckpointSaver(store)
    config = {"configurable": {"thread_id": "t-late", "checkpoint_ns": ""}}
    metadata = {"source": "input", "step": 0, "parents": {}}
    parent = await saver.aput(config, _blank_checkpoint("ck-parent"), metadata, {})
    await saver.aput(parent, _blank_checkpoint("ck-child"), metadata, {})
    await asyncio.gather(
        saver.aput_writes(parent, [("messages", "one")], "task-a"),
        saver.aput_writes(parent, [("messages", "two")], "task-b"),
    )
    latest = await saver.aget_tuple(config)
    assert latest is not None and latest.checkpoint["id"] == "ck-child"
    saved_parent = await store.load("t-late", "", "ck-parent")
    assert saved_parent is not None and saved_parent.write_epoch == 1
    restored_parent = await saver.aget_tuple(parent)
    assert restored_parent is not None and restored_parent.pending_writes is not None
    assert {write[2] for write in restored_parent.pending_writes} == {"one", "two"}
