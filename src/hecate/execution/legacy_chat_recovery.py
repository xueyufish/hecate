"""Read confirmed receipts for outstanding turns of historical direct chat sessions."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from hecate_governance.claims import OutcomeUnknownError
from hecate_llm.tool_calling import create_tool_result_message, parse_tool_calls
from hecate_runtime.errors import ExecutionStoppedError


async def recover_legacy_tool_turn(
    messages: list[dict[str, Any]], registry: Any, session_id: str
) -> list[dict[str, Any]]:
    """Restore prior results without allowing an unproven action to dispatch again."""
    recovered = list(messages)
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if message.get("role") != "assistant" or not message.get("tool_calls"):
            continue
        end = index + 1
        while end < len(messages) and messages[end].get("role") == "tool":
            end += 1
        done = {item.get("tool_call_id") for item in messages[index + 1 : end]}
        pending = [tool for tool in parse_tool_calls(message["tool_calls"]) if tool["id"] not in done]
        if not pending:
            continue
        prefix = messages[:index]
        turn = sum(1 for item in prefix if item.get("role") == "assistant" and item.get("tool_calls"))
        history = hashlib.sha256(json.dumps(prefix, sort_keys=True, default=str).encode()).hexdigest()[:16]
        results = []
        for tool in pending:
            arguments = tool.get("arguments") or {}
            digest = hashlib.sha256(
                json.dumps(arguments, sort_keys=True, separators=(",", ":"), default=repr).encode("utf-8")
            ).hexdigest()[:16]
            logical_id = f"chat:{session_id}:{turn}:{tool['name']}:{digest}:{history}"
            try:
                confirmed, result = await registry.completed_result(
                    tool["name"], arguments, {"session_id": session_id, "invocation_id": logical_id}
                )
                if not confirmed:
                    confirmed, result = await registry.completed_result(
                        tool["name"],
                        arguments,
                        {"session_id": session_id, "invocation_id": f"chat:{session_id}:{tool['id']}"},
                    )
            except OutcomeUnknownError as exc:
                raise ExecutionStoppedError("needs_review", str(exc), logical_id) from exc
            if not confirmed:
                raise ExecutionStoppedError("needs_review", "historical direct tool outcome is unconfirmed", logical_id)
            results.append({"tool_call_id": tool["id"], "result": result, "is_error": False})
        if end < len(messages):
            # Later conversation already occurred without a complete receipt;
            # reinserting a missing outcome would reinterpret that history.
            raise ExecutionStoppedError("needs_review", "historical direct turn is incomplete before newer messages")
        recovered[end:end] = [create_tool_result_message(**item) for item in results]
    return recovered
