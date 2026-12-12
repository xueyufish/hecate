"""RuntimePort structured stream: finish_reason forwarding and budget boundaries.

M2-T1a extends ``_ProductionRuntimePort.llm_invoke_structured`` to forward the
provider end state (``finish_reason``) that ``hecate_llm.service`` already
produces — the Deep Agents managed model consumes it, and every other chunk
consumer keeps working (the key is additive).

Covers:

- finish_reason reaches both the terminal usage chunk and the final chunk;
- a mid-stream break holds the budget reservation as UNKNOWN (queryable);
- a cancel keeps the entire reservation UNKNOWN;
- two concurrent streams stay independent: the broken one holds UNKNOWN
  while the healthy one settles ACTUAL.
"""

from __future__ import annotations

import asyncio
from contextlib import aclosing
from types import SimpleNamespace
from typing import Any

import pytest
from hecate_deepagents import DeepAgentsAdapter, ToolBridge, ToolDefinition
from hecate_governance.usage import MemoryBudgetLedger, UsageStatus

from hecate.core.composition.governance import (
    GovernanceMode,
    GovernanceService,
    PlatformGovernance,
)
from hecate.core.composition.runtime_port_adapter import _ProductionRuntimePort
from tests.test_core.test_governance_facts import _AllowProfile


def _governance(limit: float = 1000.0) -> tuple[PlatformGovernance, MemoryBudgetLedger]:
    import hecate_governance.usage as usage_module

    ledger = MemoryBudgetLedger(limit=int(limit))
    governance = PlatformGovernance(
        GovernanceService(_AllowProfile()),
        GovernanceMode.ENFORCED,
        model_budget=usage_module.BudgetGate(ledger),
    )
    return governance, ledger


def _port(governance: PlatformGovernance, llm: Any) -> _ProductionRuntimePort:
    return _ProductionRuntimePort(db=None, llm_service=llm, governance=governance)  # type: ignore[arg-type]


def _all_keys(ledger: MemoryBudgetLedger) -> list[str]:
    return list(ledger._accounts.keys())  # noqa: SLF001


async def _collect(stream: Any) -> list[dict[str, Any]]:
    return [chunk async for chunk in stream]


class TestFinishReasonForwarding:
    async def test_structured_stream_surfaces_finish_reason_on_terminal_chunks(self) -> None:
        class _LLM:
            async def chat_stream(self, messages, model, tools, **kwargs):
                yield {"content": "先回答", "tool_calls": None, "finish_reason": None}
                yield {
                    "content": None,
                    "tool_calls": [
                        type(
                            "Delta",
                            (),
                            {
                                "index": 0,
                                "id": "c1",
                                "type": "function",
                                "function": type("Fn", (), {"name": "t", "arguments": "{}"})(),
                            },
                        )()
                    ],
                    "finish_reason": None,
                }
                yield {"content": None, "tool_calls": None, "finish_reason": "tool_calls"}
                yield {
                    "content": None,
                    "tool_calls": None,
                    "finish_reason": None,
                    "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
                }

        governance, _ = _governance()
        chunks = await _collect(
            _port(governance, _LLM()).llm_invoke_structured(
                [{"role": "user", "content": "go"}], {"model": "m", "max_tokens": 10}
            )
        )
        usage_chunks = [chunk for chunk in chunks if chunk.get("usage")]
        final_chunks = [chunk for chunk in chunks if chunk.get("tool_calls")]
        assert usage_chunks and usage_chunks[0]["finish_reason"] == "tool_calls"
        assert final_chunks and final_chunks[0]["finish_reason"] == "tool_calls"

    async def test_stream_without_finish_reason_stays_none(self) -> None:
        class _LLM:
            async def chat_stream(self, messages, model, tools, **kwargs):
                yield {"content": "plain"}

        governance, _ = _governance()
        chunks = await _collect(
            _port(governance, _LLM()).llm_invoke_structured(
                [{"role": "user", "content": "go"}], {"model": "m", "max_tokens": 10}
            )
        )
        final = chunks[-1]
        assert final["tool_calls"] is None
        assert final["finish_reason"] is None


async def test_sdk_tool_round_trip_and_cancel_keep_budget_records_independent() -> None:
    entered_cancelled_stream = asyncio.Event()
    dispatches = []

    class _ScriptedProvider:
        async def chat_stream(self, messages, model, tools, **kwargs):
            assert model == "authorized/order-model"
            assert kwargs["max_tokens"] == 24
            if any(message["content"] == "cancel this order query" for message in messages):
                yield {"content": "partial"}
                entered_cancelled_stream.set()
                await asyncio.Event().wait()
                return
            if messages[-1]["role"] == "tool":
                assert messages[-1]["tool_call_id"] == "lookup-1"
                assert messages[-1]["content"] == "订单已发货"
                yield {"content": "订单已发货", "finish_reason": "stop"}
            else:
                assert [tool["function"]["name"] for tool in tools] == ["lookup_order"]
                for call_id, name, arguments in [
                    ("lookup-1", "lookup_order", '{"order_id":"'),
                    (None, None, 'A-1"}'),
                ]:
                    function = SimpleNamespace(name=name, arguments=arguments)
                    delta = SimpleNamespace(index=0, id=call_id, type="function", function=function)
                    yield {"tool_calls": [delta]}
                yield {"finish_reason": "tool_calls"}
            yield {"usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}}

    async def execute(name, arguments):
        dispatches.append((name, arguments))
        return "订单已发货"

    governance, ledger = _governance()
    port = _port(governance, _ScriptedProvider())
    bridge = ToolBridge(
        [
            ToolDefinition(
                "lookup_order",
                "Look up an order",
                {"type": "object", "properties": {"order_id": {"type": "string"}}, "required": ["order_id"]},
            )
        ],
        execute,
    )
    adapter = DeepAgentsAdapter(
        managed_stream=port.llm_invoke_structured,
        model_config={"model": "authorized/order-model", "max_tokens": 24},
        tool_bridge=bridge,
    )
    async with (
        asyncio.timeout(5),
        aclosing(adapter.stream([{"role": "user", "content": "cancel this order query"}])) as cancelled,
    ):
        assert (await anext(cancelled))["text"] == "partial"
        await entered_cancelled_stream.wait()
        healthy = adapter.start([{"role": "user", "content": "find order A-1"}])
    async with asyncio.timeout(5):
        healthy_result = await healthy.wait()

    assert healthy_result.final_text == "订单已发货"
    assert healthy_result.model_calls == 2
    assert healthy_result.usage["total_tokens"] == 20
    assert healthy_result.tool_calls_executed == 1
    assert dispatches == [("lookup_order", {"order_id": "A-1"})]
    records = [await ledger.usage_for(key) for key in _all_keys(ledger)]
    assert [record.status for record in records].count(UsageStatus.ACTUAL) == 2
    assert [record.status for record in records].count(UsageStatus.UNKNOWN) == 1


class TestBudgetBoundaryOnBreakage:
    async def test_mid_stream_break_holds_unknown_and_is_queryable(self) -> None:
        class _BrokenLLM:
            async def chat_stream(self, messages, model, tools, **kwargs):
                yield {"content": "partial", "tool_calls": None, "finish_reason": None}
                raise ConnectionError("stream died mid-call")

        governance, ledger = _governance()
        with pytest.raises(ConnectionError):
            await _collect(
                _port(governance, _BrokenLLM()).llm_invoke_structured(
                    [{"role": "user", "content": "go"}], {"model": "m", "max_tokens": 10}
                )
            )
        records = [await ledger.usage_for(key) for key in _all_keys(ledger)]
        assert records and all(record.status is UsageStatus.UNKNOWN for record in records)

    async def test_cancellation_keeps_the_entire_reservation(self) -> None:
        class _CancelledLLM:
            async def chat_stream(self, messages, model, tools, **kwargs):
                yield {"content": "partial", "tool_calls": None, "finish_reason": None}
                raise asyncio.CancelledError

        governance, ledger = _governance()
        with pytest.raises(asyncio.CancelledError):
            await _collect(
                _port(governance, _CancelledLLM()).llm_invoke_structured(
                    [{"role": "user", "content": "go"}], {"model": "m", "max_tokens": 10}
                )
            )
        for key in _all_keys(ledger):
            assert (await ledger.usage_for(key)).status is UsageStatus.UNKNOWN

    async def test_concurrent_streams_settle_independently(self) -> None:
        class _HealthyLLM:
            async def chat_stream(self, messages, model, tools, **kwargs):
                yield {"content": "ok", "tool_calls": None, "finish_reason": None}
                yield {"content": None, "tool_calls": None, "finish_reason": "stop"}
                yield {
                    "content": None,
                    "tool_calls": None,
                    "finish_reason": None,
                    "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
                }

        class _BrokenLLM:
            async def chat_stream(self, messages, model, tools, **kwargs):
                yield {"content": "partial", "tool_calls": None, "finish_reason": None}
                raise ConnectionError("stream died")

        governance, ledger = _governance()
        port = _port(governance, _HealthyLLM())
        healthy_task = asyncio.create_task(
            _collect(
                port.llm_invoke_structured([{"role": "user", "content": "healthy"}], {"model": "m", "max_tokens": 10})
            )
        )
        broken_port = _port(governance, _BrokenLLM())
        with pytest.raises(ConnectionError):
            await _collect(
                broken_port.llm_invoke_structured(
                    [{"role": "user", "content": "broken"}], {"model": "m", "max_tokens": 10}
                )
            )
        await healthy_task

        records = [await ledger.usage_for(key) for key in _all_keys(ledger)]
        statuses = {record.status for record in records}
        assert UsageStatus.ACTUAL in statuses
        assert UsageStatus.UNKNOWN in statuses
        unknown = [record for record in records if record.status is UsageStatus.UNKNOWN]
        actual = [record for record in records if record.status is UsageStatus.ACTUAL]
        assert len(unknown) == 1 and len(actual) == 1
