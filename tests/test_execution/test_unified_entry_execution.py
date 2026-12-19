"""G3 architecture and historical direct receipt recovery."""

from pathlib import Path

import pytest
from hecate_runtime.errors import ExecutionStoppedError

from hecate.execution.legacy_chat_recovery import recover_legacy_tool_turn


class StubReceiptRegistry:
    """A read-only replay seam with separately recorded attempted invocations."""

    def __init__(self, confirmed: bool) -> None:
        self.confirmed = confirmed
        self.lookups = []

    async def completed_result(self, name, arguments, context):
        self.lookups.append((name, arguments, context))
        return self.confirmed, {"value": 5}


def _messages():
    return [
        {"role": "user", "content": "calculate"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "historical", "function": {"name": "calculate", "arguments": "{}"}}],
        },
    ]


async def test_confirmed_historical_receipt_can_resume_through_controller():
    registry = StubReceiptRegistry(True)
    recovered = await recover_legacy_tool_turn(_messages(), registry, "session")
    assert recovered[-1]["tool_call_id"] == "historical"
    assert recovered[-1]["role"] == "tool"
    assert "5" in recovered[-1]["content"]
    assert len(registry.lookups) == 1
    assert "chat:session:0:calculate:" in registry.lookups[0][2]["invocation_id"]


async def test_unconfirmed_history_stops_without_new_action_dispatch():
    registry = StubReceiptRegistry(False)
    with pytest.raises(ExecutionStoppedError) as stopped:
        await recover_legacy_tool_turn(_messages(), registry, "session")
    assert stopped.value.reason_category == "needs_review"
    assert len(registry.lookups) == 2
    assert registry.lookups[-1][2]["invocation_id"] == "chat:session:historical"


def test_chat_transport_contains_no_independent_tool_loop():
    path = Path(__file__).resolve().parents[2] / "src/hecate/channel/api/v1/chat.py"
    source = path.read_text(encoding="utf-8")
    for removed in ("_execute_tool_calls", "_chat_with_tools", "_stream_chat_with_tools", "_resume_pending_tool_turn"):
        assert removed not in source
    assert "EntryExecutionService" in source
