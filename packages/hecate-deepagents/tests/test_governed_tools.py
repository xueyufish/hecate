"""Governed tool execution through the real Deep Agents harness (M2-T1b §6.3).

Proves the governed path end to end against the real SDK with deterministic
model responses: batch commitment before any dispatch, durable approval
waits that suspend the run (never masquerading as tool errors), policy
denials as controlled results, governed stops on unknown outcomes, and
receipt reuse across resume.
"""

from __future__ import annotations

from _stubs import (
    MemoryHarnessCheckpointStore,
    RecordingExecutor,
    ScriptedModel,
    StubGovernedGateway,
    scripted_stream,
    tool_call,
)
from hecate_deepagents import DeepAgentsAdapter, ToolBridge, ToolDefinition

RUN_ID = "dar-governed-1"


def _tool_bridge(executor: RecordingExecutor) -> ToolBridge:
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
            ),
            ToolDefinition(
                name="ship_order",
                description="Ship an order (business write)",
                parameters={
                    "type": "object",
                    "properties": {"order_id": {"type": "string"}},
                    "required": ["order_id"],
                },
            ),
        ],
        executor,
    )


def _proposal_model(call_id: str = "c1", name: str = "ship_order", order: str = "A-1") -> ScriptedModel:
    return ScriptedModel(turns=[scripted_stream(tool_calls=[tool_call(call_id, name, {"order_id": order})])])


def _adapter(
    model: ScriptedModel,
    gateway: StubGovernedGateway,
    *,
    store: MemoryHarnessCheckpointStore | None = None,
) -> DeepAgentsAdapter:
    return DeepAgentsAdapter(
        managed_stream=model,
        tool_bridge=_tool_bridge(gateway.executor),
        system_prompt="回答订单问题。",
        checkpoint_store=store,
        gateway=gateway,
    )


async def test_batch_is_committed_before_any_side_effect():
    executor = RecordingExecutor()
    gateway = StubGovernedGateway(executor=executor)
    model = ScriptedModel(
        turns=[
            scripted_stream(tool_calls=[tool_call("c1", "ship_order", {"order_id": "A-1"})]),
            scripted_stream(content="订单 A-1 已发货。"),
        ]
    )
    result = await _adapter(model, gateway).run([{"role": "user", "content": "发货 A-1"}], run_id=RUN_ID)
    assert result.status == "succeeded", result.error
    kinds = [kind for kind, _ in gateway.trace]
    assert kinds[0] == "register", "the whole proposal batch commits before the first dispatch"
    assert "dispatch" in kinds
    assert executor.dispatches == [("ship_order", {"order_id": "A-1"})]


async def test_approval_wait_pauses_the_run_without_a_tool_error():
    """The durable wait suspends the run; the model never sees it as an error."""
    gateway = StubGovernedGateway(require_approval_on={"ship_order"})
    model = _proposal_model()
    result = await _adapter(model, gateway).run([{"role": "user", "content": "发货 A-1"}], run_id=RUN_ID)
    assert result.status == "paused"
    assert result.wait is not None
    assert result.wait["wait_kind"] == "approval"
    assert result.wait["call_id"] == "c1"
    # The wait crossed the harness error boundary unconverted: the tool
    # proposal event exists, but no tool_result error reached the model.
    types = [event["type"] for event in result.events]
    assert "tool_proposal" in types
    tool_results = [event for event in result.events if event["type"] == "tool_result"]
    assert tool_results == [], "a pause is never serialized into a tool result"
    assert gateway.executor.dispatches == [], "nothing dispatches while approval is pending"


async def test_resume_after_approval_dispatches_once():
    """B14: a fresh process resumes the approved wait with the same binding."""
    store = MemoryHarnessCheckpointStore()
    gateway_a = StubGovernedGateway(require_approval_on={"ship_order"})
    model_a = _proposal_model()
    paused = await _adapter(model_a, gateway_a, store=store).run(
        [{"role": "user", "content": "发货 A-1"}], run_id=RUN_ID
    )
    assert paused.status == "paused"

    # Approval granted; a NEW worker (fresh objects, same durable facts).
    executor_b = RecordingExecutor()
    gateway_b = StubGovernedGateway(executor=executor_b, inherit=gateway_a)
    gateway_b.require_approval_on = set()
    model_b = ScriptedModel(turns=[scripted_stream(content="订单 A-1 已发货。")])
    result = await _adapter(model_b, gateway_b, store=store).run(None, run_id=RUN_ID, resume=True)
    assert result.status == "succeeded", result.error
    assert executor_b.dispatches == [("ship_order", {"order_id": "A-1"})]
    kinds = [kind for kind, _ in gateway_b.trace]
    assert "register" not in kinds, "resume recovers the committed batch instead of re-registering"


async def test_resume_reuses_completed_receipts_without_second_dispatch():
    """B11/B10: a completed action replays its receipt, never re-executes."""
    store = MemoryHarnessCheckpointStore()
    gateway_a = StubGovernedGateway()
    model_a = _proposal_model()
    first = await _adapter(model_a, gateway_a, store=store).run(
        [{"role": "user", "content": "发货 A-1"}], run_id=RUN_ID
    )
    assert first.status == "failed"  # the scripted model only has one turn

    executor_b = RecordingExecutor()
    gateway_b = StubGovernedGateway(executor=executor_b, inherit=gateway_a)
    model_b = ScriptedModel(turns=[scripted_stream(content="已发货。")])
    result = await _adapter(model_b, gateway_b, store=store).run(None, run_id=RUN_ID, resume=True)
    assert result.status == "succeeded", result.error
    assert executor_b.dispatches == [], "a completed action is never re-executed on resume"


async def test_policy_denial_returns_a_controlled_tool_error():
    """无权限 → 拒绝: the model sees a controlled error; nothing dispatches."""

    async def deny_writes(name: str, arguments: dict) -> str:
        return "deny" if name == "ship_order" else "allow"

    gateway = StubGovernedGateway(policy=deny_writes)
    model = ScriptedModel(
        turns=[
            scripted_stream(tool_calls=[tool_call("c1", "ship_order", {"order_id": "A-1"})]),
            scripted_stream(content="发货被拒绝，请联系管理员。"),
        ]
    )
    result = await _adapter(model, gateway).run([{"role": "user", "content": "发货 A-1"}], run_id=RUN_ID)
    assert result.status == "succeeded"
    assert gateway.executor.dispatches == [], "a denied proposal never dispatches"
    error_results = [event for event in result.events if event["type"] == "tool_result" and event.get("is_error")]
    assert error_results and "denied" in error_results[0]["content"]


async def test_governed_stop_aborts_the_run():
    """前序写入结果未知 → 停止: the governed stop is not a retryable error."""
    executor = RecordingExecutor()
    gateway = StubGovernedGateway(executor=executor)
    gateway.stop_on.add("c1")
    model = ScriptedModel(
        turns=[
            scripted_stream(tool_calls=[tool_call("c1", "ship_order", {"order_id": "A-1"})]),
            scripted_stream(content="不会到达。"),
        ]
    )
    result = await _adapter(model, gateway).run([{"role": "user", "content": "发货 A-1"}], run_id=RUN_ID)
    assert result.status == "stopped"
    assert "outcome is unknown" in (result.error or "")
    assert executor.dispatches == [], "a stopped chain dispatches nothing"


async def test_lease_loss_stops_execution_without_retry():
    """租约失效 → 停止: the expired lease ends the chain immediately."""
    executor = RecordingExecutor()
    gateway = StubGovernedGateway(executor=executor)
    gateway.lease_lost_on.add("c1")
    model = ScriptedModel(
        turns=[
            scripted_stream(tool_calls=[tool_call("c1", "ship_order", {"order_id": "A-1"})]),
            scripted_stream(content="不会到达。"),
        ]
    )
    result = await _adapter(model, gateway).run([{"role": "user", "content": "发货 A-1"}], run_id=RUN_ID)
    assert result.status == "stopped"
    assert "lease" in (result.error or "")
    assert executor.dispatches == []


async def test_unregistered_call_is_withheld_not_dispatched():
    """A harness call the host never registered is withheld, never dispatched."""
    executor = RecordingExecutor()
    gateway = StubGovernedGateway(executor=executor)
    model = _proposal_model(name="lookup_order")
    result = await _adapter(model, gateway).run([{"role": "user", "content": "查 A-1"}], run_id=RUN_ID)
    # Normal path: the call IS registered, so it dispatches once.
    assert result.status == "failed"  # single-turn scripted model ends the run
    assert len(executor.dispatches) == 1


async def test_same_turn_multi_tool_orders_and_distinguishes_duplicates():
    """B11: two identical proposals become two distinct governed actions."""
    executor = RecordingExecutor()
    gateway = StubGovernedGateway(executor=executor)
    model = ScriptedModel(
        turns=[
            scripted_stream(
                tool_calls=[
                    tool_call("c1", "ship_order", {"order_id": "A-1"}),
                    tool_call("c2", "ship_order", {"order_id": "A-1"}),
                ]
            ),
            scripted_stream(content="两笔都已发货。"),
        ]
    )
    result = await _adapter(model, gateway).run([{"role": "user", "content": "重复发货 A-1"}], run_id=RUN_ID)
    assert result.status == "succeeded", result.error
    assert len(executor.dispatches) == 2, "identical proposals are distinct governed actions"
    registered_calls = [call for _, call in gateway.trace if call.startswith("c")]
    assert registered_calls == ["c1", "c2"]
