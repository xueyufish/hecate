# Architecture Overview

Hecate is a modular monolith organized into product domains, with a separately
consumable execution kernel and a cross-cutting core. This page gives you the
**mental model** — what Hecate is, how it fits together, and who should use it.
For deep technical detail, see the [design documents](../design/).

---

## What Hecate is (in 30 seconds)

Hecate is an **open-source, self-hosted, Python-first agent platform** for engineering teams building production agents that need to live inside their own infrastructure. The five distinguishing features:

1. **Recoverable agent execution** — an opt-in Agent Controller persists accepted decisions and recorded action results, so runs survive restarts; deterministic workflows run as versioned fixed processes on the same durable foundations
2. **Self-hosted OSS (MIT)** — your data never leaves your network
3. **Multi-protocol by default** — MCP, A2A, and OpenAI-compatible API all first-class
4. **Multi-tenant by default** — Organization → Workspace → RBAC out of the box
5. **Engine-level extensibility** — many engine extension interfaces + multiple plugin SPI types, not just a plugin marketplace

---

## Code organization

The platform package (`src/hecate/`) is a modular monolith. Domain modules own
their capability; `core/` provides infrastructure and the composition root;
`models/` holds the data contracts. Language-agnostic contracts live in
`contracts/`, and the execution control-plane boundary lives in `execution/`.
Independently consumable packages (the runtime kernel, the durable storage
core, the standalone runner, and extracted domain packages) live in the uv
workspace under `packages/`.

| Part | Path | Role |
|-------|------|-----------|
| domains | `src/hecate/studio/`, `ops/`, `tools/`, `enterprise/`, `channel/` | Product capabilities (agent management, observability, tool platform, tenancy, IM channels) |
| execution | `src/hecate/execution/` | Control-plane boundary for task dispatch, entry routing, waits, and child runs |
| contracts | `src/hecate/contracts/` | Language-agnostic schemas shared across boundaries |
| models | `src/hecate/models/` | SQLAlchemy ORM + Pydantic schemas. Pure data definitions. |
| core | `src/hecate/core/` | Config, database, DI, rate limiting, governance composition |
| packages | `packages/hecate-runtime/`, `hecate-durable/`, `hecate-runner/`, ... | Independently consumable kernel, durable storage, and standalone execution host |

Domain modules depend on the runtime kernel through its abstract ports (see
`packages/hecate-runtime/src/hecate_runtime/ports.py`), never on its
implementations; cross-domain edges go through `core/composition/`. This
separation keeps the kernel testable with lightweight stubs and consumable
without the management plane.

---

## Product modules

Hecate's product modules map to the domain layout:

1. **Access Channel** — entry point for all external requests (OpenAI-compatible API, Management API, MCP Server, A2A endpoint)
2. **Agent Studio** — the management dashboard (`web/`): agents, tasks, runs, and platform administration
3. **Execution** — the Agent Controller for autonomous runs, versioned fixed processes for deterministic workflows, durable waits and approvals, and parent-child task orchestration
4. **Ops Center** — observability, alerting, evaluation, cost governance, compliance
5. **Model Hub** — LiteLLM-powered LLM integration with routing, circuit breaker, A/B testing
6. **Tool Platform** — MCP-first tool ecosystem with Docker sandbox execution
7. **Knowledge & Memory** — RAG pipeline (Docling, BGE-M3, Qdrant) and multi-level memory system
8. **Enterprise Foundation** — multi-tenancy (Org → Workspace → RBAC), async database, Alembic migrations
9. **Security** — cross-cutting: guardrail hooks, PII masking, audit trail, RBAC
10. **Ecosystem** — cross-cutting: MCP, A2A, webhooks, OpenAI-compatible API

The modules map to design docs in `docs/design/`:
- Execution → [ADR-037: Agent-Native Execution Model](../design/adr/037-agent-native-execution-model.md) + [Execution Mechanism Matrix](../design/execution-mechanism-matrix.md)
- Knowledge & Memory → [Knowledge & Memory Design](../design/knowledge-memory-design.md)
- Tool Platform → [Tool Platform Design](../design/tool-platform-design.md)
- Model Hub → [Model Hub Design](../design/model-hub-design.md)
- Security → [Security Architecture](../design/security-architecture.md) + [Threat Model](../design/threat-model.md)
- Enterprise Foundation → [Multi-Tenancy Architecture](../design/multi-tenancy-architecture.md) + [Enterprise Foundation Design](../design/enterprise-foundation-design.md)
- Ops Center → [Observability Architecture](../design/observability-architecture.md) + [Ops Center Design](../design/ops-center-design.md)
- Access Channel → [Access Channel Design](../design/access-channel-design.md)
- Ecosystem → [A2A Architecture](../design/a2a-architecture.md) + [Ecosystem Design](../design/ecosystem-design.md)

---

## Request lifecycle

```
Client → Access Channel (auth, rate limit)
    → Chat entry (assemble context, governed model call)
        → Guardrail hooks (pre/post LLM and tool)
        → Tool execution (built-in / custom / MCP, policy-gated)
    → Response (streamed or complete)
```

Platform tasks follow the dispatch path instead: a task is submitted to the
dispatcher, which routes it to the configured execution backend — the direct
chat loop, the durable Agent Controller (opt-in), a versioned fixed process,
or a deterministic workflow whose steps run as real child tasks. Durable waits
(approvals, inputs, timers) park the task and wake it from persisted facts, so
a restarted host resumes without re-executing committed effects.

### Detailed flow with boundaries

```
[Client]
   │ HTTPS
   ▼
[Reverse proxy / TLS terminator]
   │
   ▼
[API layer: auth, rate limit, RBAC]
   │
   ├── /v1/chat/completions      → OpenAI-compatible (drop-in)
   ├── /api/*                    → Management API
   ├── /mcp/                     → MCP server
   ├── /a2a/                     → A2A server (JSON-RPC)
   │   └── /.well-known/agent-card.json (discovery)
   ▼
[Chat entry / task dispatcher]
   │
   ├── Pre-LLM hook → Guardrail checks
   ├── LLM call (via LiteLLM → many providers)
   ├── Post-LLM hook → PII handling
   ├── Tool call (policy-gated)
   │   ├── Built-in tool
   │   ├── Custom tool (in-process)
   │   └── MCP tool (out-of-process)
   ├── Durable facts (tasks, runs, decisions, action results)
   └── Audit log event (every action)
```

---

## Key concepts cheat sheet

Terms you need to know — each is a link to its full concept doc:

| Concept | One-line summary |
|---|---|
| **Agent** | A configured persona + model + tools; the unit of execution |
| [Sessions](sessions.md) | The runtime unit holding conversation state |
| [Skills](skills.md) | Named capabilities in the SkillRegistry |
| [Plugins](plugins.md) | Engine-internal code that extends Hecate |
| [MCP](tools-and-mcp.md) | Agent-to-tool protocol (external tools) |
| [A2A](a2a-protocol.md) | Agent-to-agent protocol (cross-framework) |
| [Knowledge](knowledge-rag.md) | RAG over documents stored in vector DB |
| [Memory](memory.md) | Multi-level architecture (working → compressed → user → knowledge) |
| [Context Engineering](context-engineering.md) | Per-call pipeline that selects what goes in the LLM context |
| [Tools](tools-and-mcp.md) | Callable functions (built-in / custom / MCP) |
| [Guardrails](guardrails.md) | Hook types (Pre/Post LLM/Tool) that gate every action |
| [Model Hub](model-hub.md) | LLM provider layer (many providers via LiteLLM) |
| [Multi-Tenancy](multi-tenancy.md) | Org → Workspace → RBAC, many models with `workspace_id` |
| [Auth](auth-identity.md) | API keys, JWT, OIDC, SAML, LDAP, SCIM |
| [Observability](observability.md) | 4 signals: traces, metrics, logs, audit |
| [DLP](dlp.md) | Outbound content scanning (PII, secrets, leakage) |
| [CLI](cli.md) | 3 entry points: `hecate`, `hecate-migrate`, `hecate-flag-audit` |
| [Budget](budget.md) | Cost tracking per workspace / agent / user |

---

## Design principles

These guide every architectural decision ([ADR-002](../design/adr/002-five-layer-architecture.md) details them):

1. **Open over closed** — many LLM providers, standard protocols (MCP, A2A, OpenAI-compat), no vendor lock-in
2. **Composable over monolithic** — the kernel has no platform dependencies; services are pluggable
3. **Observable over black-box** — every action traced, metered, logged, audited
4. **Security built-in, not bolted-on** — guardrail hooks, PII masking, audit trail at every boundary
5. **Progressive complexity** — start with `chat` mode, grow to controller-driven autonomous runs or deterministic workflows when needed

---

## Who should (and shouldn't) use Hecate

### Choose Hecate if you need

- **Self-hosted** agent platform (data residency / compliance / cost reasons)
- **Multi-tenancy** built-in (you're building for multiple teams / customers)
- **Protocol surface** matter (you use MCP / A2A / OpenAI-compatible clients)
- **Engine-level extensibility** (custom execution backends, guardrail hooks)
- **MIT-licensed OSS** (no per-seat fees, no telemetry)

### Choose something else if you want

- Non-developers building chatbots in days → **Dify**
- Just a Python library → **LangGraph**
- Managed cloud with sales motion → **Salesforce Agentforce** / **CrewAI**
- AWS-native runtime → **AWS Bedrock AgentCore**
- General workflow automation → **n8n**
- Coding assistant in terminal → **Claude Code** / **Codex** / **Hermes Agent**

See [Positioning & Competitive Landscape](../design/positioning.md) for the full comparison.

---

## What's NOT in Hecate

- No-code mobile app for building agents
- Custom model training (Hecate is an inference platform)
- Built-in LLM provider (always proxies to upstream)
- Multi-cloud failover (deploy in your cloud, manage failover at infra layer)
- Hosted SaaS tier (Hecate is OSS, self-hosted only)

---

## Where to go next

Based on your role:

| I want to... | Read | Then |
|---|---|---|
| Get Hecate running locally | [Quickstart](../getting-started/quickstart.md) | [Your First Agent Tutorial](../tutorials/01-first-agent.md) |
| Understand agents in depth | [Agents and Execution Modes](agents.md) | [Build Your First Agent](../tutorials/01-first-agent.md) |
| Orchestrate parent-child work | [Agents and Execution Modes](agents.md) | [Parent-Child Task Observation](../how-to/observe-parent-child-tasks.md) |
| Deploy for production | [Reference Architectures](../design/reference-architectures.md) | [Deploy to Production How-to](../how-to/deploy-production.md) |
| Extend Hecate with custom code | [Plugins](plugins.md) | [Extension Architecture Design](../design/extension-architecture.md) |
| Connect to other agents | [A2A Protocol](a2a-protocol.md) | [A2A Protocol Tutorial](../tutorials/09-a2a-protocol.md) |
| Audit security posture | [Threat Model](../design/threat-model.md) | [Security Architecture](../design/security-architecture.md) |
| See what's coming |  | [GitHub Releases](https://github.com/xueyufish/hecate/releases) |

---

## Further reading

- [ADR-037: Agent-Native Execution Model](../design/adr/037-agent-native-execution-model.md) — the accepted execution direction and its boundary
- [ADR-030: Event-Sourced Execution State](../design/adr/030-event-sourced-execution-state.md) — Log-as-Truth state model
- [Core Concepts](../design/concepts.md) — entity definitions, relationships, data model
- [Architecture Decision Records](../design/adr/) — decision records with context and rationale
- [Glossary](../reference/glossary.md) — comprehensive term definitions
