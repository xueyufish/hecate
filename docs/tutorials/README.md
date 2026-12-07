# Tutorials

End-to-end, hands-on guides that walk you through building real features with Hecate. Each tutorial is self-contained — pick the one that matches what you want to build.

If you are new, start with the [Quickstart](../getting-started/quickstart.md) first.

---

## Learning path

### Foundational — anyone can follow (~1 hour)

1. **[Build Your First Agent](01-first-agent.md)** *(15 min)* — create a configured agent, bind tools, run multi-turn sessions, master the CLI workflow.
2. **[Knowledge Base and RAG](02-knowledge-base.md)** *(25 min)* — upload documents, configure chunking and embedding, let your agent answer from your own data.
3. **[MCP Tool Integration](03-mcp-integration.md)** *(20 min)* — connect external MCP servers as tool providers, or expose Hecate itself as an MCP server.

### Intermediate — comfortable with Python async + Hecate CLI (~2 hours)

4. **[Guardrails and Hooks](05-guardrails-hooks.md)** *(20 min)* — enable built-in PII masking and injection defense, configure shell hooks, write custom Python guardrails.

### Advanced — engine internals awareness helpful (~3 hours)

5. **[Context Engineering](07-context-engineering.md)** *(25 min)* — observe the per-call context pipeline, configure token budgets, enable Context Offloading for long-running agents.
6. **[Evaluate an Agent](08-agent-evaluation.md)** *(20 min)* — build an evaluation dataset, run built-in evaluators, read scores, detect regressions when you change an agent.
7. **[A2A Protocol](09-a2a-protocol.md)** *(25 min)* — connect Hecate to other A2A-compliant agents for cross-framework orchestration; expose Hecate as an A2A server.
8. **[OpenAI SDK Compatibility](10-openai-compatibility.md)** *(20 min)* — use Hecate as a drop-in replacement for OpenAI with the official SDK, litellm, langchain-openai, instructor, and vllm clients.

> Deterministic multi-step orchestration and human approval loops are covered as task-oriented how-to guides: [Handle human input waits](../how-to/handle-task-input-waits.md), [Decide human approval waits](../how-to/decide-task-approvals.md), and [Observe parent-child task relationships](../how-to/observe-parent-child-tasks.md).

---

## Difficulty legend

| | |
|---|---|
| 🟢 Foundational | Anyone can follow. No Hecate internals needed. |
| 🟡 Intermediate | Comfortable with Python async + the `hecate` CLI. |
| 🔴 Advanced | Useful to understand the runtime kernel and its extension points before starting. |

## Tutorial index

| # | Title | Level | Time | Tags |
|---|---|---|---|---|
| 01 | [Build Your First Agent](01-first-agent.md) | 🟢 | 15 min | agent, cli, rest, sessions |
| 02 | [Knowledge Base and RAG](02-knowledge-base.md) | 🟢 | 25 min | rag, vector store, embeddings |
| 03 | [MCP Tool Integration](03-mcp-integration.md) | 🟢 | 20 min | mcp, tools, plugins |
| 01 | [Guardrails and Hooks](05-guardrails-hooks.md) | 🟡 | 20 min | security, hooks, pii |
| 02 | [Context Engineering](07-context-engineering.md) | 🔴 | 25 min | context, tokens, offloading |
| 03 | [Evaluate an Agent](08-agent-evaluation.md) | 🔴 | 20 min | evaluation, datasets, metrics |
| 04 | [A2A Protocol](09-a2a-protocol.md) | 🔴 | 25 min | a2a, interop, signing |
| 05 | [OpenAI SDK Compatibility](10-openai-compatibility.md) | 🟡 | 20 min | openai, sdk, streaming |

---

## End-to-end use cases

For complete business scenarios that combine multiple features, see [Use Cases](../use-cases/README.md):

- **Customer support bot** — RAG over your docs + guardrails + human escalation
- **Code review agent** — MCP filesystem + multi-agent + evaluation
- **Research team** — multi-agent + context engineering + evaluation

---

## Conventions used in every tutorial

- **API key**: We use `dev-key-change-me` (the default in `.env.example`). Replace with whatever you set in `HECATE_API_KEYS`.
- **Agent IDs**: Real UUIDs like `a1b2c3d4-e5f6-7890-abcd-ef1234567890` — copy from responses.
- **Both REST API and CLI**: When both are available, we show REST first (it makes the data model explicit) then CLI (faster for daily use).
- **Troubleshooting at the end**: Each tutorial ends with a small troubleshooting table for the most common issues.