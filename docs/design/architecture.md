# Hecate Architecture

This document describes the system's architecture, design principles, and component relationships. Per-module implementation details live in the dedicated design documents listed in [Further Reading](#further-reading) below.

---

## Overview

Hecate enables enterprises to build, orchestrate, and run AI Agent applications on their own infrastructure. The existing implementation groups product modules in a layered dependency hierarchy, with Security and Ecosystem as cross-cutting concerns that span all modules.

The built-in execution runtime serves direct chat and platform tasks. Direct chat uses a governed model and tool loop. Platform tasks can opt into the recoverable Agent Controller, bind to a versioned process handler, or run deterministically through an explicit sequence of child tasks. Durable execution stores accepted decisions, results, waits, and child callbacks so the host can recover from recorded facts. See [ADR-037](adr/037-agent-native-execution-model.md) and the [execution mechanism matrix](execution-mechanism-matrix.md).

The runtime kernel reaches platform services through RuntimePort. The [extension points reference](../reference/extension-points.md) lists the kernel interfaces and their implementations.

**Plugin SPI Types** — pluggable extension interfaces implemented as Python base classes (the `Base` suffix follows the `AgentScope` convention; the `abc.ABC` mechanism enforces the contract):

| Type | Base class | Purpose |
|-----|-----|---------|
| `Tool` | `ToolPluginBase` | Callable tools agents can invoke |
| `Extension` | `ExtensionPluginBase` | Runtime interceptors auto-wired into guardrail hooks |
| `Trigger` | `TriggerPluginBase` | Event-driven invocation (webhook / schedule / MQ) |
| `Model` | `ModelPluginBase` | Custom LLM providers |
| `Channel` | `ChannelBase` | External communication channels (incl. notification adapters) |
| `Evaluator` | `EvaluatorBase` | Built-in evaluators covering LLM quality, RAG retrieval, and agent-level assessment |
| `AuthProvider` | `AuthProvider` | Authentication methods (JWT/APIKey built-in) |
| `SecretProvider` | `SecretProvider` | Secret storage backends |

All SPI extension points depend on `Plugin SPI Core` (PluginRegistry + PluginManifest + PluginLifecycle) for registration and lifecycle management. See the [Extension Points reference](../reference/extension-points.md) for the full inventory with abstract methods and default implementations.

---

## Module Architecture

The sections below describe the product modules and their responsibilities.

### Access Channel

The entry point for all external requests, exposes four API surfaces:
  - OpenAI-compatible interface at `/v1/` , for seamless integration with existing tools.
  - Management API at `/api/`,  for Agent/Workflow/Session/Knowledge Base CRUD.
  - MCP Server endpoint at `/mcp`, for Streamable HTTP transport per the **latest MCP specification** (stateless core; shipped recently in change `mcp-streamable-http`).
  - A2A endpoint at `/.well-known/agent.json`, for Agent Card discovery + task lifecycle for cross-framework agent communication.

Beyond the HTTP APIs, external entry points include the embeddable web widget at `/embed/chat`, IM inbound webhooks (Feishu, Slack), and the `hecate` CLI. All entry points handle authentication (API Key + JWT with Argon2), rate limiting, quota enforcement, multi-channel adaptation, and inbound IM routing.

Current entries reach execution through different application services; their actual paths are inventoried in the platform baseline. step3 defines a language-neutral execution request/receipt contract and step5 migrates entry groups to it. A shared Task/Run lifecycle or uniform request contract is a target until each entry has passed its compatibility tests.

> See [Access Channel Design](access-channel-design.md) for L2 architecture, API surfaces, and implementation details.

### Agent Studio

The management dashboard (`web/`) for building and configuring agents: agent configurator, prompt management with analytics, task/run observation with approvals and commands, and reusable templates. Agent configuration is API-first — the dashboard is an administration surface over the same management APIs the CLI and SDKs use.

> See the [Architecture Overview](../concepts/overview.md) for the dashboard's role in the platform.

### Execution

The built-in execution mechanisms: the direct chat loop, the opt-in recoverable Agent Controller (persisting accepted decisions and action results across restarts), versioned-handler fixed processes, and deterministic workflows whose steps run as real child tasks with verified callbacks. Execution state is **event-sourced** — the append-only event log is the source of truth and checkpoints are materialized caches (Log-as-Truth, [ADR-030](adr/030-event-sourced-execution-state.md)). Durable waits (approval, input, timer) park tasks and wake them from persisted facts.

> See [ADR-037](adr/037-agent-native-execution-model.md) for the accepted execution model and the [Execution Mechanism Matrix](execution-mechanism-matrix.md) for the maintained behavior comparison.

### Ops Center

Unified administrative control plane consolidating observability, alerting, evaluation, deployment management, cost governance, and compliance into a single operator interface. Provides distributed tracing (Trace→Span→Generation hierarchy via OpenTelemetry), structured logging, metrics collection with TimescaleDB store, and audit logging. The evaluation engine includes a catalogue of built-in evaluators covering LLM quality, RAG retrieval, and agent-level assessment, with dataset management and regression testing support. See [ADR-028](adr/028-observability-evaluation-enhancement.md) for the enhancement roadmap.

> See [Ops Center Design](ops-center-design.md) for L2 architecture, component breakdown, and API definitions.

### Model Hub

LLM integration layer powered by LiteLLM, supporting multiple providers. Provides intelligent routing (4 strategies), circuit breaker pattern for fault tolerance, A/B testing and gray release for model comparison, unified tool calling across providers, and provider configuration management.

> See [Model Hub Design](model-hub-design.md) for L2 architecture, model catalog, lifecycle management, and governance.

### Tool Platform

MCP-first tool ecosystem with bidirectional support (**latest MCP spec**, stateless core, shipped recently in change `mcp-streamable-http`): MCP Client consumes external tools, MCP Server exposes Hecate as a tool provider. Includes a tool registry, **Docker-isolated execution sandbox** for code execution, **sandboxed headless Chromium browser automation** with per-environment domain allow-lists (fail-closed) and built-in tools covering file/code operations and browser interaction, agent tool system, search tools, and granular tool security policies. See [Tool Platform Design](tool-platform-design.md) and `docs/how-to/browser-automation.md`.

> See [Tool Platform Design](tool-platform-design.md) for L2 architecture, plugin ecosystem, and tool operations.

### Knowledge & Memory

RAG pipeline and multi-level memory system. The RAG pipeline covers document ingestion, chunking, BGE-M3 embedding (dense + sparse), vector storage, and hybrid search. The memory system provides four levels: L1 working memory (named blocks in context window), L2 conversation memory (auto-compression pipeline), L3 user memory (cross-session persistent facts), and L4 knowledge memory (RAG-backed).

> See [Knowledge & Memory Design](knowledge-memory-design.md) for L2 architecture, RAG pipeline, knowledge graph, and memory system.

### Enterprise Foundation

Infrastructure layer providing multi-tenancy (Organization → Workspace → User with data-level isolation via `workspace_id` foreign keys on all tenant-scoped data models), async SQLAlchemy 2.0 database access with Alembic migrations (PostgreSQL, MySQL, SQLite), Pydantic Settings v2, secret management, rate limiting, async task scheduling, Docker Compose deployment, and health checks.

> See [Enterprise Foundation Design](enterprise-foundation-design.md) for L2 architecture, multi-tenancy, security, and deployment infrastructure.

### Security

Cross-cutting security shield spanning all platform layers. Engine-level guardrail hooks (Pre/Post LLM/Tool) provide interception at the four critical points in the execution loop. PII anonymization with encryption protects sensitive data in prompts and responses. LLM Guard scans inputs and outputs for harmful content. RBAC enforces role-based access at the workspace level. A structured audit trail records all security-relevant events.

> See [Security Architecture](security-architecture.md) for L2 architecture, guardrail hooks, and security controls.

### Ecosystem

Integration and extensibility layer. Native MCP support (Client + Server with Streamable HTTP transport, **latest MCP spec · stateless core**, shipped recently), webhook notifications, event dispatcher, and OpenAI-compatible API ensure broad interoperability. A2A Protocol enables cross-framework agent communication — Hecate agents can be discovered and invoked by external platforms, and external agents can be used as sub-agents in Hecate workflows.

> See [Ecosystem Design](ecosystem-design.md) for L2 architecture, marketplace, and protocol integrations.

---

## Control Plane, Execution Access, and Trust Boundaries

These accepted target boundaries are implemented incrementally. The existing module sections describe reference capabilities; they do not certify a complete control plane or independently installable execution host. See ADR-034/035/037 for decisions and remaining gaps.

Hecate's management and governance layers remain a **modular monolith**: capability domains are progressively assigned sub-packages inside the same process and codebase, and no present requirement justifies splitting the control plane into microservices. Process-isolated components (gateways, non-Python clients) join as separate processes, containers, or remote services through versioned contracts — not by being absorbed into the monolith. External runtime integration is out of the current plan (ADR-037); the boundary mechanics remain recorded for a future proposal.

**Runtime call chains vs source dependency directions.** At runtime, a request flows protocol/UI entry → domain application service → injected adapter → backend; neutral contracts are types, not a forwarding service. In source, domain services and adapters each depend on neutral contracts, adapters may depend on vendor SDKs, and domain services must never import concrete adapters — `core/composition/` assembles implementations. Contracts depend on no domain, ORM, web framework, or vendor SDK. Same-process callers invoke public interfaces only; reaching around them through a shared database is prohibited. Interface naming follows the repo rules (`XxxPort` is reserved for runtime↔domain hexagonal seams).

**Trust boundaries and enforcement points.** Every protected side-effect path names an enforcement point and an authoritative state writer. External identity/policy services may make decisions, but actions execute only through Hecate's tool gateway or a verified execution gateway, which link the policy decision and the execution receipt. Each piece of state has a single authoritative writer: the control plane owns platform task responsibility/acceptance and desired configuration, while executors own actual run state, checkpoints, and internal loops — the platform stores projections with source and sequence, never dual-writes executor state. Historical hosted-runtime registration semantics (out of the current plan; revival requires a new proposal) distinguish harness/session ownership, sandbox/file-and-command ownership, and the tool-and-data enforcement point; the platform only claims control it actually exercises, and unverifiable controls are reported as `unsupported`/`cooperative` rather than `enforced`.

**Capability domains.** The platform's responsibilities group into capability domains — Agent Engineering, AgentOps, Agent Control Plane, Agent Governance, Security, Evaluation, and the MCP/A2A enterprise access layer. They are organizational boundaries for ownership and future extraction, not today's deployment units: the domains must not each build a second Agent identity, task state, or approval source of truth.


**Standalone host and managed connectivity.** The standalone host owns local Task/Run/Action records and starts without platform management tables; management and execution stores keep distinct owners even if they share a database server. Network modes are registered separately from deployment modes. Managed disconnection preserves only the granted scope and expiry/max-staleness window; it never changes the trust root or switches to standalone authorization. Instant central revocation requires an online decision. Reconnection re-verifies identity, grants and ownership before new work; historical events are imported with their actual source, no retroactive approvals, and active Runs retain their original mode and binding. Local evidence failure blocks protected actions; central upload may buffer within the declared policy but does not replay business actions.

## Capability Domains and Target Sub-Packages

Each separable candidate unit designates an internal package, a public application interface, the data/state it owns, and its events. Cross-package calls go only through public interfaces and neutral DTOs/events; built-in Python implementations may be injected in-process, while cross-language or isolated deployments join through out-of-process adapters of the same interface — no speculative RPC layer is built in advance.

| Capability domain | Current code location (candidate) | Target sub-package | Owns | Explicitly does not own |
|---|---|---|---|---|
| Agent Engineering | `studio/` (agents, workflows, templates, prompts) | `studio/engineering/` | Drafts and build records; submits artifacts through the release interface | Release admission state; execution |
| AgentOps | `ops/` (health, costs, traces, alerts, quotas) | `ops/agentops/` | Alerting and disposition records | Task/Run state (queried from the control-plane package) |
| Agent Control Plane | scattered across `studio/`/`channel/` | `execution/` + `collaboration/` | Deployment desired config, platform task responsibility/acceptance, run projections, control requests; teams, assignments, delegation acceptance | Runtime-internal checkpoints; rewriting backend execution facts |
| Agent Governance | `enterprise/`, `ops/api/audit.py`, `tools/policy/` | `enterprise/governance/` (+ `ops/evidence/` as needed) | Policy/approval/release decisions; governance evidence write & query | Enforcement itself (delegated to gateways via versioned receipts) |
| Security | `enterprise/auth/`, `enterprise/vault/`, `tools/gateway/`, `tools/policy/` | existing packages stay separate | Identity resolution, credentials, action enforcement — coordinated via versioned authorization request/decision/execution receipts | A merged mega-package |
| Evaluation | `ops/evaluation/` | existing package, external evaluators in adapter sub-package | Evaluation tasks and results | Release approval (consumed by Governance as evidence references) |
| MCP/A2A access | `tools/mcp/`, `channel/a2a/` | existing packages + gateway adapters | Protocol sessions and mappings | Task/Run, identity authorization, and Action state (owned by platform packages) |

**Boundary rules for new code and incremental migration.** The ORM may stay in shared `models/`, but each table has exactly one domain responsible for its reads/writes; other domains query through the owning domain's service and must not import its repository or write its tables. `core/composition/` only assembles implementations and gains no new business logic. Existing domain layering tests protect top-level dependency directions; the planned package-internal boundary checks extend `tests/test_layering_domain.py` with per-subpackage rules (no cross-subpackage implementation imports, no direct writes to another domain's tables) so that new code cannot reintroduce them.

**Registered exceptions** (each carries an owner, migration step, and exit condition; owners are assigned when the owning change starts, per the repo's assignment policy):

| Exception | Location | Responsible domain / assignment | Migration step | Exit condition |
|---|---|---|---|---|
| MCP handlers write `AgentModel` rows directly | `tools/mcp/server.py` (agent create/update) | tools/mcp + studio/engineering; implementation/acceptance owners assigned at change start | Action-enforcement work moves CRUD behind the owning service | MCP handlers no longer write agent tables |
| MCP handlers write `KnowledgeBase` rows directly | `tools/mcp/server.py` (knowledge create) | tools/mcp + Knowledge provider owner; people assigned at change start | Knowledge ownership lands with the knowledge domain service | MCP handlers no longer write knowledge tables |
| Legacy prompt optimizer wrote `PromptVersionModel` directly | Former `ops/prompt_optimization/review.py` | Ops and the prompt-owning Studio service | M1-T1 retired the 6.19 loop. Published versions retain provenance. M1-T3 handles the history tables. | Met. Ops has stopped writing prompt version tables. |
| Function-level lazy imports crossing domains | `src/hecate/runtime/` (inventory in `src/hecate/runtime/AGENTS.md`, each row with its own exit condition) | runtime + each referenced capability owner; people assigned at change start | Tracked per row in that inventory; standalone-profile cleanup lands with the shared-assembly work | Each row's recorded exit condition |

---

## Design Principles

### Open Over Closed

Hecate integrates model providers via LiteLLM, adopts MCP  and A2A as first-class integration protocols, and maintains API compatibility with OpenAI's format. No vendor lock-in is the core brand promise.

### Composable Over Monolithic

MCP and A2A provide protocol access alongside HTTP/JSON and backend-specific adapters. Execution, Memory/Knowledge, evaluation, observability and gateway capabilities use independent public contracts and support windows. Current same-process extension seams do not establish independent deployment: real replacement, clean installation and single-capability upgrades are validated by the owning steps. The three-layer Agent (Guard → Plan → Execute) is a preset for structured chat.

### Observable Over Black Box

HTTP traces, model and tool spans, and run events provide different views of execution. For durable tasks, inspect recorded run events and parent-child relationships through the management API. See [Observe parent-child tasks](../how-to/observe-parent-child-tasks.md).

### Security Built-in, Not Bolted-on

Risk levels (LOW/MEDIUM/HIGH/CRITICAL) and approval scopes (once/session/project/global) are modeled on Tool and Agent entities from the start. Four engine-level guardrail hooks (Pre/Post LLM/Tool) provide interception points. Code execution runs in sandboxed containers with network, resource, and filesystem isolation.

### Progressive Complexity

Start with direct chat. Use a versioned workflow for an explicit sequence of steps, or enable the Agent Controller for an open task that needs durable decisions and action results.

### Developer Experience First

Use the dashboard to administer agents and observe runs. Use the HTTP APIs or Python interfaces to integrate execution into another application.

---

## Code Architecture

The modules are implemented across six domain directories and two cross-cutting layers with strict dependency rules. These rules ensure the runtime remains framework-agnostic and testable in isolation.

### Layer Dependencies

| Module | Path | May Import | Key Rule |
|-------|------|-----------|----------|
| `runtime/` | `src/hecate/runtime/` | `jsonschema` only | Zero deps on other domains or workspace wheels. Sole external exception: `jsonschema` for DSL validation. Pinned by the subprocess self-sufficiency probe. |
| `models/` | `src/hecate/models/` | SQLAlchemy, Pydantic | Pure data definitions (ORM + Pydantic schemas). No business logic. |
| `core/` | `src/hecate/core/` | config, database, DI, composition root, plugin loader | Cross-cutting infrastructure shared by all domains; the only place allowed to wire workspace wheels together. |
| `enterprise/` `tools/` `channel/` `studio/` `ops/` | `src/hecate/<domain>/` | `models/`, `core/`, `runtime/` abstract interfaces, own package | No cross-domain structural coupling — domain-to-domain edges go through `core/composition/`. Wheel wheels (`hecate_enterprise`, `hecate_ops`, `hecate_llm`, ...) are consumed only via composition-root wiring. |
| `api/` (management routers) | `src/hecate/api/` | domain services via `core/` deps | Route layer only; scheduled to migrate into the owning domains. |

The runtime domain defines all abstract interfaces (see
`src/hecate/runtime/AGENTS.md` for the extension-point inventory). Domains
provide concrete implementations wired by the composition root. This
separation keeps the runtime testable with lightweight stubs instead of
integration dependencies.

### Request Lifecycle

The access layer authenticates and validates each request. A direct chat request assembles conversation context, invokes the model through governance, and streams or returns the response. Tool calls pass through the policy and guardrail pipeline.

A platform task reaches the dispatcher through the task API. The dispatcher selects the execution path from the task definition. A fixed process resolves its recorded handler binding. A deterministic workflow submits its next child step and waits for a verified callback. The Agent Controller drives model and action turns and persists accepted decisions and recorded outcomes. When a durable run waits for approval, input, or a timer, the host resumes from the matching recorded fact. See [Agents and Execution Modes](../concepts/agents.md) for the available entry points.

---

## Multi-Tenancy Model

Hecate models tenancy as a three-level hierarchy:

- **Organization** — Top-level tenant boundary. Owns users and workspaces.
- **Workspace** — Isolated environment within an organization. Agents, workflows, knowledge bases, and tools belong to a workspace.
- **User** — Authenticated actor within an organization, with role-based access (admin/editor/viewer).

Tenant isolation is enforced via `workspace_id` foreign keys on all tenant-scoped data models. This provides data-level isolation without requiring separate database instances per tenant.

---

## Further Reading

### Module Design Documents

Ordered to match the [Module Architecture](#module-architecture) walkthrough above.

- [Access Channel Design](access-channel-design.md) — API surfaces, authentication, gateway control plane, multi-channel adaptation, zero-trust identity
- [Execution Mechanism Matrix](execution-mechanism-matrix.md) — maintained behavior comparison of the direct chat loop, deterministic Workflow, and standalone Runner
- [Ops Center Design](ops-center-design.md) — Unified ops console, observability, evaluation engine, budget governance, audit logging
- [Model Hub Design](model-hub-design.md) — LLM integration via LiteLLM (multiple providers), intelligent routing, circuit breaker, A/B testing, gray release
- [Tool Platform Design](tool-platform-design.md) — MCP Client + Server, plugin ecosystem, sandboxed execution, browser automation, tool security policies
- [Knowledge & Memory Design](knowledge-memory-design.md) — RAG pipeline, hybrid search, knowledge graph, four-level memory system
- [Enterprise Foundation Design](enterprise-foundation-design.md) — Multi-tenancy, database access and migrations, configuration, secret management, rate limiting, task scheduling
- [Security Architecture](security-architecture.md) — Guardrail hooks, PII anonymization, LLM Guard, RBAC, structured audit trail
- [Ecosystem Design](ecosystem-design.md) — Native MCP (Client + Server), webhooks, event dispatcher, A2A protocol, marketplace design

### Deep Dives

Sub-domain deep-dives beyond the module-level documents.

- [RAG Pipeline Design](rag-pipeline-design.md) — Document ingestion, chunking, BGE-M3 embedding, hybrid search, RRF fusion, citation system

### Cross-Cutting References

- [Core Concepts](concepts.md) — Entity definitions, relationships, data model, storage design

### Architecture Decision Records

- [ADR Directory](adr/) — architecture decisions with context and rationale; topic-grouped index at `adr/INDEX.md`

### Project Process

- [OpenSpec Specs](../../openspec/specs/) — Feature-level specifications with requirements and scenarios
