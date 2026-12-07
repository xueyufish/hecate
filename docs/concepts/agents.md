# Agents and Execution Modes

An **Agent** is Hecate's core execution unit — an autonomous entity configured with a persona, a model, tools, knowledge, and memory. When a user sends a message, the agent decides how to respond based on its configuration and its **execution mode**.

Understanding the three execution modes is the single most important concept in Hecate. The mode determines what runs when a chat request arrives: a single LLM call, a preset three-stage pipeline, or a deterministic workflow of child steps.

---

## What makes up an Agent

Every agent carries the same set of configurable parts, regardless of mode:

| Part | Purpose | Example |
|------|---------|---------|
| **Persona** | The system prompt that defines the agent's character and instructions | "You are a security analyst who answers questions about audit logs." |
| **Model config** | Primary model, optional fallback, and inference parameters (temperature, max tokens) | `gpt-4o` with temperature 0.2, fallback to `gpt-4o-mini` |
| **Tools** | Capabilities the agent can invoke — built-in, custom, or discovered via MCP | Web search, code execution, a custom HTTP tool |
| **Knowledge bases** | Document collections the agent can search via RAG retrieval | An internal wiki, a product manual |
| **Memory blocks** | Named regions in the context window the agent can read and edit | `user_profile`, `current_task` |
| **Risk level** | Security classification governing how the agent may operate | `LOW`, `MEDIUM`, `HIGH`, `CRITICAL` |

These parts are attached at the agent level so the same configuration works across all three modes. The mode controls *how* they are used, not *whether* they are available.

---

## The three execution modes

### `chat` — single LLM call

The simplest mode. When a message arrives, Hecate assembles the conversation context, runs a single LLM call with the agent's persona and tools, and returns the response. Tools and knowledge bases are available, but there is no multi-step planning.

```
User message → [Assemble context + LLM call] → Response
```

**Use it when:** you want direct Q&A, single-task automation, or a ChatGPT-like experience backed by your own tools and knowledge.

This is the default mode and what the [first agent tutorial](../tutorials/01-first-agent.md) uses.

### `three_layer` — Guard → Plan → Execute

A preset pipeline that adds structure to complex single-agent tasks. Each incoming message passes through three stages:

1. **Guard** — security check and risk assessment. Decides whether the request is safe to process and classifies its risk level.
2. **Plan** — task decomposition and skill selection. Breaks the request into steps and picks the right skills and tools for each.
3. **Execute** — the sub-agent carries out the plan, calling tools and producing the response.

```
User message → [Guard] → [Plan] → [Execute] → Response
                   │          │          │
                   └──────────┴──────────┘
                        feedback loop
```

After each execution pass the pipeline evaluates whether the task is complete and decides whether to loop back to planning or finish.

**Use it when:** a single LLM call is not enough and you want built-in safety checks and planning, but you do not need the full flexibility of a custom workflow.

### `workflow` — deterministic child steps

The structured mode for deterministic, model-free orchestration. A platform task's input declares an explicit **step sequence** (`workflow.steps`) — each step is submitted as a real child task and the parent parks in a durable wait until the child's verified callback arrives. Steps never decide themselves via an LLM; an explicit `mode: "controller"` step runs a full durable Agent Controller child on the same agent, with tool feedback driving further turns inside the child.

```
Task input → [Dispatcher] → Step 1 child task → verified callback
                                 → Step 2 child task → verified callback
                                     → ... → parent completes
```

Progress lives exclusively in persisted facts: a restarted dispatcher re-derives the next step from the task's persisted input and never re-submits a step. Delegation stays an Agent-child-only feature — a workflow step cannot mint further children. See the [execution mechanism matrix](../design/execution-mechanism-matrix.md) for how the workflow path compares with the direct chat loop and the standalone runner.

**Use it when:** you need a deterministic, auditable, restart-safe pipeline of agent or controller steps. The [parent-child observation how-to](../how-to/observe-parent-child-tasks.md) walks through how delegated child runs are recorded on both task sides.

---

## Choosing a mode

| If you need... | Use |
|----------------|-----|
| Direct Q&A with optional tools and knowledge | `chat` |
| Built-in safety checks and planning for a single agent | `three_layer` |
| Deterministic multi-step orchestration with child tasks | `workflow` |

All three modes share the same governed model access, tool execution machinery, and guardrail hooks. Moving from `chat` to `three_layer` to `workflow` is an increase in structure, not a change in platform — your tools, knowledge bases, and memory blocks carry over.

---

## Further reading

- [Core Concepts: Agent](../design/concepts.md#agent) — the full entity definition with all fields
- [Build Your First Agent](../tutorials/01-first-agent.md) — hands-on tutorial using `chat` mode
- [Observe parent-child task relationships](../how-to/observe-parent-child-tasks.md) — reading delegation facts on both task sides
