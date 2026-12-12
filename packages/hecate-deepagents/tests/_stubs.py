"""Shared deterministic stubs for the Deep Agents adapter tests.

The scripted host stream replays the exact chunk shape the production
``RuntimePort.llm_invoke_structured`` yields (content deltas, terminal usage,
final assembled tool calls plus ``finish_reason``), so the real Deep Agents
SDK drives multi-turn execution against a deterministic managed path.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any


def tool_call(call_id: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """One complete OpenAI-format tool call with JSON-encoded arguments."""
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
    }


def scripted_stream(
    *,
    content: str | None = None,
    tool_calls: list[dict[str, Any]] | None = None,
    usage: dict[str, Any] | None = None,
    finish_reason: str | None = "stop",
) -> list[dict[str, Any]]:
    """The chunk sequence of one managed model call."""
    chunks: list[dict[str, Any]] = []
    if content is not None:
        chunks.append({"content": content, "tool_calls": None})
    if usage is not None:
        chunks.append({"content": None, "tool_calls": None, "usage": dict(usage)})
    chunks.append({"content": None, "tool_calls": tool_calls, "finish_reason": finish_reason})
    return chunks


@dataclass
class ScriptedModel:
    """Host callback replaying scripted model calls and recording every input."""

    turns: list[list[dict[str, Any]]]
    calls: list[dict[str, Any]] = field(default_factory=list)
    fail_on_turn: int | None = None
    fail_message: str = "managed model unavailable"
    gate: asyncio.Event | None = None
    """When set, the matching turn waits on this event before streaming."""
    gate_on_turn: int | None = None

    async def __call__(self, messages: list[dict[str, Any]], config: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        self.calls.append({"messages": [dict(m) for m in messages], "config": dict(config)})
        turn_index = len(self.calls) - 1
        if self.fail_on_turn is not None and turn_index == self.fail_on_turn:
            raise RuntimeError(self.fail_message)
        if self.gate is not None and self.gate_on_turn is not None and turn_index == self.gate_on_turn:
            await self.gate.wait()
        return self._iterate(self.turns[turn_index])

    async def _iterate(self, chunks: list[dict[str, Any]]) -> AsyncIterator[dict[str, Any]]:
        for chunk in chunks:
            yield chunk

    @property
    def bound_tool_names(self) -> list[list[str]]:
        """Tool names bound per call, in call order."""
        return [[tool["function"]["name"] for tool in call["config"].get("tools") or []] for call in self.calls]

    @property
    def seen_user_texts(self) -> list[str]:
        """User-role message texts of the latest call."""
        if not self.calls:
            return []
        return [str(m.get("content")) for m in self.calls[-1]["messages"] if m.get("role") == "user"]


@dataclass
class RecordingExecutor:
    """Controlled tool executor recording every authorized dispatch."""

    results: dict[str, Any] = field(default_factory=dict)
    dispatches: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    error_on: str | None = None

    async def __call__(self, name: str, arguments: dict[str, Any]) -> Any:
        self.dispatches.append((name, dict(arguments)))
        if self.error_on == name:
            raise RuntimeError(f"tool {name} exploded")
        return self.results.get(name, {"ok": True, "name": name})
