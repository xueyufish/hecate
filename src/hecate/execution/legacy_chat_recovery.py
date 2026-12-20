"""Verify historical direct chat receipts against their authoritative ledger."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from hecate_governance.claims import OutcomeUnknownError
from hecate_llm.tool_calling import create_tool_result_message
from hecate_runtime.errors import ExecutionStoppedError

from hecate.core.composition.governance import GovernanceDeniedError


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate argument key")
        result[key] = value
    return result


def _legacy_calls(raw: Any, seen: set[str]) -> list[tuple[str, str, dict[str, Any]]]:
    if not isinstance(raw, list) or not raw:
        raise ExecutionStoppedError("needs_review", "historical direct tool call list is malformed")
    calls = []
    for call in raw:
        try:
            if not isinstance(call, dict):
                raise ValueError("tool call must be an object")
            call_id, function = call["id"], call["function"]
            name, arguments = function["name"], function["arguments"]
            if not isinstance(call_id, str) or not call_id.strip() or call_id in seen:
                raise ValueError("empty or duplicate tool call identity")
            if not isinstance(name, str) or not name.strip():
                raise ValueError("tool name is missing")
            if isinstance(arguments, str):
                arguments = json.loads(arguments, object_pairs_hook=_unique_keys)
            if not isinstance(arguments, dict):
                raise ValueError("tool arguments must be an object")
            json.dumps(arguments, allow_nan=False)
        except (ValueError, TypeError, KeyError) as exc:
            raise ExecutionStoppedError("needs_review", "historical direct tool call is malformed") from exc
        seen.add(call_id)
        calls.append((call_id, name, arguments))
    return calls


async def recover_legacy_tool_turn(
    messages: list[dict[str, Any]], registry: Any, session_id: str
) -> list[dict[str, Any]]:
    """Reconstruct supplied, receipt-verified turns for read-only history inspection.

    This verifies individual claims only. It cannot prove that the client
    supplied every historical call and must not be used to admit execution.
    """
    recovered: list[dict[str, Any]] = []
    seen: set[str] = set()
    index, turn = 0, 0
    while index < len(messages):
        message = messages[index]
        if message.get("role") == "tool":
            raise ExecutionStoppedError("needs_review", "historical direct tool result has no preceding accepted call")
        if message.get("role") != "assistant" or not message.get("tool_calls"):
            recovered.append(message)
            index += 1
            continue
        calls = _legacy_calls(message["tool_calls"], seen)
        call_ids = {call_id for call_id, _, _ in calls}
        end = index + 1
        supplied: dict[str, dict[str, Any]] = {}
        while end < len(messages) and messages[end].get("role") == "tool":
            item = messages[end]
            supplied_id = item.get("tool_call_id")
            if not isinstance(supplied_id, str) or supplied_id not in call_ids or supplied_id in supplied:
                raise ExecutionStoppedError("needs_review", "historical direct tool result identity is invalid")
            supplied[supplied_id] = item
            end += 1
        if end < len(messages) and set(supplied) != call_ids:
            raise ExecutionStoppedError("needs_review", "historical direct turn is incomplete before newer messages")

        prefix = messages[:index]
        history = hashlib.sha256(json.dumps(prefix, sort_keys=True, default=str).encode()).hexdigest()[:16]
        confirmed_results = {}
        for call_id, name, arguments in calls:
            digest = hashlib.sha256(
                json.dumps(arguments, sort_keys=True, separators=(",", ":"), default=repr).encode("utf-8")
            ).hexdigest()[:16]
            logical_id = f"chat:{session_id}:{turn}:{name}:{digest}:{history}"
            try:
                confirmed, result = await registry.completed_result(
                    name, arguments, {"session_id": session_id, "invocation_id": logical_id}
                )
                if not confirmed:
                    confirmed, result = await registry.completed_result(
                        name, arguments, {"session_id": session_id, "invocation_id": f"chat:{session_id}:{call_id}"}
                    )
            except (OutcomeUnknownError, GovernanceDeniedError) as exc:
                raise ExecutionStoppedError(
                    "needs_review", "historical direct receipt cannot be verified", logical_id
                ) from exc
            if not confirmed:
                raise ExecutionStoppedError("needs_review", "historical direct tool outcome is unconfirmed", logical_id)
            trusted = create_tool_result_message(call_id, result)
            if call_id in supplied and supplied[call_id].get("content") != trusted["content"]:
                raise ExecutionStoppedError(
                    "needs_review", "historical direct tool result conflicts with its receipt", logical_id
                )
            confirmed_results[call_id] = trusted
        recovered.append(message)
        # Preserve the old result order where it is supplied, since the
        # original history bytes participate in later legacy invocation IDs.
        recovered.extend(confirmed_results[call_id] for call_id in supplied)
        recovered.extend(confirmed_results[call_id] for call_id, _, _ in calls if call_id not in supplied)
        index = end
        turn += 1
    return recovered
