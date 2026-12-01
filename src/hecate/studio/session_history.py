"""Session history projections over recorded event logs (M1-T2).

Read-side projections that keep the history of graph-era records
readable after the graph stack retires: the conversation message list
and the per-trace message/citation correlations are derived from the
event stream (``LLM_REQUEST``/``LLM_RESPONSE``/``TOOL_RESULT``/
``CHANNEL_WRITE`` records), never from graph execution. The graph
replay presentation (timeline assembly, state inspection) that used to
sit beside these readers retires with it.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from hecate_runtime.eventstore import Event, EventType


def _is_attributed(trace_id: str | None) -> bool:
    """True iff trace_id is a non-degenerate correlation value."""
    if trace_id is None:
        return False
    return trace_id != "0" * 32


def derive_message_bodies(
    events: list[Event],
    trace_ids: list[str],
) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """Associate LLM_RESPONSE / TOOL_RESULT events with subsequent messages writes.

    Returns a mapping keyed by ``(trace_id, event_id_or_type)`` (using event
    ``id`` for unique correlation). For each LLM_RESPONSE / TOOL_RESULT, the
    corresponding assistant or tool message in the same node execution window
    is appended under the same key.

    Read-side projection only; does not mutate events.
    """
    # Build per-trace view, preserving order.
    by_trace: dict[str, list[Event]] = {}
    for ev in events:
        if not _is_attributed(ev.trace_id):
            continue
        by_trace.setdefault(ev.trace_id, []).append(ev)

    result: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for trace_id in trace_ids:
        trace_events = by_trace.get(trace_id, [])
        for i, ev in enumerate(trace_events):
            etype = ev.event_type.value if hasattr(ev.event_type, "value") else str(ev.event_type)
            if etype not in {EventType.LLM_RESPONSE.value, EventType.TOOL_RESULT.value}:
                continue
            # Look forward for messages-channel writes within the same node window.
            # Window is bounded by the next NODE_END for the same node_id, or
            # the next different-node event.
            same_node = ev.node_id
            body_messages: list[dict[str, Any]] = []
            for later in trace_events[i + 1 :]:
                if later.node_id != same_node:
                    break
                ltype = later.event_type.value if hasattr(later.event_type, "value") else str(later.event_type)
                if ltype == EventType.CHANNEL_WRITE.value:
                    payload = later.payload or {}
                    if payload.get("channel") == "messages":
                        body_messages.append(payload.get("value"))
            result[(trace_id, str(ev.id))] = body_messages

    return result


def derive_citation_badges(
    events: list[Event],
    trace_ids: list[str],
) -> dict[str, dict[str, Any]]:
    """Derive citation badge summaries for assistant messages (1.3.5e Stage 2).

    Mirrors :func:`derive_message_bodies` correlation: for each
    ``LLM_RESPONSE`` event, the assistant messages written to the messages
    channel within the same node window are inspected for the citation map
    metadata. Returns a mapping keyed by ``f"{trace_id}::{version}"``
    (versions are unique per session) with ``cited`` / ``unresolved``
    marker lists; sessions without citation provenance simply have no
    entries.
    """
    by_trace: dict[str, list[Event]] = {}
    for ev in events:
        if not _is_attributed(ev.trace_id):
            continue
        by_trace.setdefault(ev.trace_id, []).append(ev)

    result: dict[str, dict[str, Any]] = {}
    for trace_id in trace_ids:
        trace_events = by_trace.get(trace_id, [])
        for i, ev in enumerate(trace_events):
            etype = ev.event_type.value if hasattr(ev.event_type, "value") else str(ev.event_type)
            if etype != EventType.LLM_RESPONSE.value:
                continue
            same_node = ev.node_id
            cited: list[str] = []
            unresolved: list[str] = []
            for later in trace_events[i + 1 :]:
                if later.node_id != same_node:
                    break
                ltype = later.event_type.value if hasattr(later.event_type, "value") else str(later.event_type)
                if ltype != EventType.CHANNEL_WRITE.value:
                    continue
                payload = later.payload or {}
                if payload.get("channel") != "messages":
                    continue
                value = payload.get("value")
                if not isinstance(value, dict) or value.get("role") != "assistant":
                    continue
                citations = value.get("citations")
                if not isinstance(citations, dict):
                    continue
                for marker in citations.get("cited", []) or []:
                    if marker not in cited:
                        cited.append(str(marker))
                for marker in citations.get("unresolved", []) or []:
                    if marker not in unresolved:
                        unresolved.append(str(marker))
            if cited or unresolved:
                result[f"{trace_id}::{ev.version}"] = {"cited": cited, "unresolved": unresolved}
    return result


async def derive_session_messages(session_id: uuid.UUID, event_store: Any) -> list[dict[str, Any]]:
    """Project the conversation message list from the event log (A2 closure).

    Source of truth is the event stream: each ``LLM_REQUEST`` payload
    carries the full message list passed to the model at that turn,
    and ``CHANNEL_WRITE`` events on the ``messages`` channel carry
    incremental additions. Returns the deduplicated, time-ordered
    message list for the session. Pure read-side projection.

    Args:
        session_id: Conversation session to project.
        event_store: An ``EventStore`` implementation (in-memory or PG).

    Returns:
        List of message dicts in chronological order. Each dict has
        ``role``, ``content``, and ``created_at`` keys suitable for
        the ``MessageReadSchema`` shape.
    """
    events: list[Event] = []
    # EventStore.get_events is declared async. InMemoryEventStore
    # returns a list; PGEventStore returns an async iterator. Resolve
    # both shapes by inspecting the awaited result.
    raw = await event_store.get_events(session_id=session_id)
    events = [ev async for ev in raw] if hasattr(raw, "__aiter__") else list(raw)

    # Sort by (superstep, version) so multi-stream events stay in causal order.
    events.sort(key=lambda e: (e.superstep, getattr(e, "version", 0)))

    messages: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()
    for ev in events:
        etype = ev.event_type.value if hasattr(ev.event_type, "value") else str(ev.event_type)
        payload = ev.payload or {}
        if etype == EventType.LLM_REQUEST.value:
            for msg in payload.get("messages") or []:
                if not isinstance(msg, dict):
                    continue
                key = (msg.get("role", ""), json.dumps(msg.get("content"), sort_keys=True, default=str))
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                messages.append(
                    {
                        "role": msg.get("role", ""),
                        "content": msg.get("content"),
                        "created_at": ev.timestamp.isoformat() if ev.timestamp else None,
                    }
                )
        elif etype == EventType.CHANNEL_WRITE.value:
            if payload.get("channel") != "messages":
                continue
            value = payload.get("value")
            if isinstance(value, dict):
                key = (value.get("role", ""), json.dumps(value.get("content"), sort_keys=True, default=str))
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                messages.append(
                    {
                        "role": value.get("role", ""),
                        "content": value.get("content"),
                        "created_at": ev.timestamp.isoformat() if ev.timestamp else None,
                    }
                )

    return messages
