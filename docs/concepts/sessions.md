# Sessions

A session groups agent interaction history and context. Use it to associate messages and tool activity across conversation turns. Platform tasks and runs carry the durable execution lifecycle, including waits, decisions, and child task callbacks.

---

## Session vs conversation vs message

Three related concepts:

| Concept | What it is | Lifetime |
|---|---|---|
| **Conversation** | The user-facing thread (multiple sessions can share one conversation) | Indefinite (until user deletes) |
| **Session** | Runtime context for agent interaction | Depends on the storage backend and application lifecycle |
| **Message** | A single exchange (user input → agent response) | Permanent |

```
Conversation 1: "Help me build a Python web app"
├── Session A: Initial planning (10 messages, completed)
├── Session B: Implementation round 1 (20 messages, interrupted for review)
└── Session C: Implementation round 2 (resumed from B, completed)
```

A conversation is the user-facing thread. A session identifies the context and history used by execution.

---

## Sessions and the event log

Session history remains readable through the management API. Durable task recovery uses the facts recorded for the task and its runs. See [Observe parent-child tasks](../how-to/observe-parent-child-tasks.md) for run and child events.

## Session state storage backends

Set `SESSION_STATE_STORE_BACKEND` to `memory`, `redis`, `postgres`, or `tiered`. The development default is memory. Review the [environment variable reference](../reference/env-vars.md) before deploying a persistent backend.

---

## Multi-turn conversations with sessions

The OpenAI-compatible endpoint supports `session_id` for multi-turn:

```bash
# First message — creates session
curl -X POST http://localhost:8000/v1/agents/abc-123/chat/completions \
  -H "Authorization: Bearer $HECATE_API_KEYS" \
  -d '{
    "messages": [{"role": "user", "content": "I have a Python app that crashes on startup"],
    "session_id": "550e8400-e29b-41d4-a716-446655440000"
  }'

# Follow-up — same session, agent has memory
curl -X POST http://localhost:8000/v1/agents/abc-123/chat/completions \
  -d '{
    "messages": [{"role": "user", "content": "How do I check the logs?"],
    "session_id": "550e8400-e29b-41d4-a716-446655440000"
  }'
```

The second request has memory of the first because both share the `session_id`. The agent understands "logs" refers to the Python app mentioned in turn 1.

---

## Retired graph session operations

The graph commit-point, fork, and state-update endpoints return HTTP 410 with `graph_workflow_retired`. See the [session API handlers](../../src/hecate/studio/api/sessions.py) for the compatibility responses.

## Human approval for platform tasks

A durable task can park on an approval wait and continue after a qualifying decision is persisted. See [Decide human approval waits](../how-to/decide-task-approvals.md).

## Related documents

- [ADR-030: Event-Sourced Execution State](../design/adr/030-event-sourced-execution-state.md) — the Log-as-Truth state model behind sessions
- [Memory System](memory.md) — what's in session memory vs persistent memory
- [Context Engineering](context-engineering.md) — how the engine decides what to include in each LLM call
- [Tutorial: Build Your First Agent](../tutorials/01-first-agent.md) — hands-on session usage
- [Decide human approval waits](../how-to/decide-task-approvals.md) — the approval wait loop
- [Reference: Data Models](../reference/data-models.md) — SessionModel schema
- [Architecture Center](../design/) — broader architecture