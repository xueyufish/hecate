"""Conversion of Deep Agents reasoning streams into platform event dicts.

Events are plain JSON-compatible dicts with a per-run monotonic ``sequence``:
``text_delta``, ``tool_proposal``, ``tool_result``, ``usage`` and terminal
``run_result`` events. The framework shapes (LangChain messages, LangGraph
node updates) stay inside the adapter boundary.
"""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, ToolMessage

from hecate_deepagents.messages import parse_tool_calls

TERMINAL_SENTINEL: Any = None


def text_delta_event(text: str) -> dict[str, Any]:
    """One streamed text fragment."""
    return {"type": "text_delta", "text": text}


def tool_proposal_event(tool_calls: list[dict[str, Any]] | None) -> dict[str, Any] | None:
    """One model tool proposal batch (``None`` when the reply proposes nothing)."""
    views = parse_tool_calls(tool_calls)
    if not views:
        return None
    return {
        "type": "tool_proposal",
        "calls": [{"id": view.id, "name": view.name, "arguments": view.arguments} for view in views],
    }


def tool_result_event(message: BaseMessage) -> dict[str, Any] | None:
    """One executed tool result reaching the conversation."""
    if not isinstance(message, ToolMessage):
        return None
    content = message.content
    if not isinstance(content, str):
        content = json.dumps(content, ensure_ascii=False, default=repr)
    status = getattr(message, "status", None)
    return {
        "type": "tool_result",
        "tool_call_id": message.tool_call_id,
        "tool_name": getattr(message, "name", "") or "",
        "content": content,
        "is_error": status == "error",
    }


def usage_event(usage: dict[str, Any]) -> dict[str, Any]:
    """One terminal per-model-call usage record."""
    return {"type": "usage", "usage": dict(usage)}


def final_text_of(messages: list[BaseMessage]) -> str | None:
    """Extract the final assistant text from the run's resulting messages."""
    for message in reversed(messages):
        if isinstance(message, AIMessage) and not message.tool_calls:
            content = message.content
            return content if isinstance(content, str) else str(content)
    return None


@dataclass
class RunEventCollector:
    """Sequence-stamps adapter events and fans them out to live subscribers."""

    _sequence: int = 0
    _closed: bool = False
    events: list[dict[str, Any]] = field(default_factory=list)
    _listeners: list[asyncio.Queue[dict[str, Any] | None]] = field(default_factory=list)

    def emit(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Stamp, record, and fan out one event."""
        self._sequence += 1
        stamped = {"sequence": self._sequence, **payload}
        self.events.append(stamped)
        for listener in self._listeners:
            listener.put_nowait(deepcopy(stamped))
        return stamped

    def listen(self) -> asyncio.Queue[dict[str, Any] | None]:
        """Open a live subscription; the queue ends with a ``None`` sentinel.

        Events already recorded before the subscription are replayed first so
        subscribers observe the full sequence without gaps.
        """
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        for event in self.events:
            queue.put_nowait(deepcopy(event))
        if self._closed:
            queue.put_nowait(TERMINAL_SENTINEL)
        else:
            self._listeners.append(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any] | None]) -> None:
        """Detach a subscription when its consumer stops listening."""
        if queue in self._listeners:
            self._listeners.remove(queue)

    def close(self) -> None:
        """End every live subscription."""
        self._closed = True
        for listener in self._listeners:
            listener.put_nowait(TERMINAL_SENTINEL)
        self._listeners.clear()
