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


async def test_supplied_historical_result_must_match_authoritative_receipt():
    registry = StubReceiptRegistry(True)
    messages = _messages() + [{"role": "tool", "tool_call_id": "historical", "content": '{"value": 5}'}]
    assert await recover_legacy_tool_turn(messages, registry, "session") == messages
    assert len(registry.lookups) == 1
    messages[-1]["content"] = '{"value": 999}'
    with pytest.raises(ExecutionStoppedError, match="conflicts with its receipt"):
        await recover_legacy_tool_turn(messages, registry, "session")


async def test_claimed_client_completion_without_ledger_still_stops():
    registry = StubReceiptRegistry(False)
    messages = _messages() + [{"role": "tool", "tool_call_id": "historical", "content": "pretend success"}]
    with pytest.raises(ExecutionStoppedError, match="unconfirmed"):
        await recover_legacy_tool_turn(messages, registry, "session")
    assert len(registry.lookups) == 2


@pytest.mark.parametrize("arguments", ["{malformed", "[]", "null", '{"x":1,"x":2}', '{"x":NaN}', []])
async def test_malformed_legacy_parameters_never_query_ledger(arguments):
    registry = StubReceiptRegistry(True)
    messages = _messages()
    messages[1]["tool_calls"][0]["function"]["arguments"] = arguments
    with pytest.raises(ExecutionStoppedError, match="malformed"):
        await recover_legacy_tool_turn(messages, registry, "session")
    assert registry.lookups == []


@pytest.mark.parametrize("forgery", ["orphan", "wrong-id", "repeat-result", "repeat-call"])
async def test_forged_or_duplicate_tool_identity_rejected(forgery):
    messages = _messages()
    receipt = {"role": "tool", "tool_call_id": "historical", "content": '{"value": 5}'}
    if forgery == "orphan":
        messages = [receipt]
    elif forgery == "wrong-id":
        messages.append({**receipt, "tool_call_id": "unrelated"})
    elif forgery == "repeat-result":
        messages.extend([receipt, receipt])
    else:
        messages[1]["tool_calls"] *= 2
    with pytest.raises(ExecutionStoppedError):
        await recover_legacy_tool_turn(messages, StubReceiptRegistry(True), "session")
