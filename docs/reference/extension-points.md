# Extension Points Reference

The runtime kernel defines a set of abstract interfaces (ABCs) that let you customize how execution talks to the world — LLM invocation, tool execution, event storage, context management, and safety hooks. Each interface ships with a default implementation suitable for testing or single-process use; production deployments provide concrete adapters wired in `src/hecate/core/composition/`.

The kernel has **no platform dependencies** (no imports of platform domains, durable storage, or the Runner). All kernel ABCs live in `packages/hecate-runtime/src/hecate_runtime/`. In addition to the kernel ABCs below, the plugin system defines **multiple SPI types** (Tool / Extension / Trigger / Model / Channel / Evaluator / Auth / Secret) — see the [Plugin Manifest Schema](plugin-manifest.md).

---

## Extension point inventory

| # | Extension point | File | Abstract methods | Default implementation |
|---|----------------|------|-----------------|----------------------|
| 1 | [RuntimePort](#1-runtimeport) | `ports.py` | `llm_invoke`, `tool_execute`, `knowledge_query`, `checkpoint_save`, `checkpoint_load`, `conversation_load`, `conversation_save`, `create_span`, `end_span` | Production adapter in `src/hecate/core/composition/runtime_port_adapter.py` |
| 2 | [EventStore](#2-eventstore) | `eventstore.py` | `append`, `get_events`, `replay`, `get_version` | `InMemoryEventStore` |
| 3 | [ContextEngine](#3-contextengine) | `context.py` | `select_messages`, `compress`, `estimate_tokens` | `InMemoryContextEngine` |
| 4 | [EvictionPolicy](#4-evictionpolicy) | `eviction.py` | `should_evict`, `select_victim` | `NoEviction`, `SizeBasedEviction` |
| 5 | [Guardrail Hooks](#5-guardrail-hooks) | `guardrail.py` (chain in `middleware.py`) | `on_pre_llm_call`, `on_post_llm_call`, `on_pre_tool_call`, `on_post_tool_call` (each wraps as a single stage of an ordered chain) | `NoOpPreLLMHook`, `NoOpPostLLMHook`, `NoOpPreToolHook`, `NoOpPostToolHook`; chain assembly in `src/hecate/core/composition/guardrail_platform.py` (kernel facade in `security/guardrail_assembly.py`) |
| 6 | [RetryStrategy](#6-retrystrategy) | `retry.py` | `should_retry`, `get_backoff` | `NoRetryStrategy` |
| 7 | [DecisionSink](#7-decisionsink) | `decision_sink.py` | `emit` | `NullDecisionSink` |
| 8 | [PolicyLayer](#8-policylayer) | `src/hecate/tools/policy/` | `name`, `evaluate` | Composable layers in `ToolPolicyPipeline` |
| 9 | [SessionStartHook](#9-session-hooks) | `session_hooks.py` | `on_session_start` | `NoOpSessionStartHook` |
| 10 | [SessionEndHook](#9-session-hooks) | `session_hooks.py` | `on_session_end` | `NoOpSessionEndHook` |
| 11 | [UserPromptSubmitHook](#9-session-hooks) | `session_hooks.py` | `on_user_prompt_submit` | `NoOpUserPromptSubmitHook` |
| 12 | [PreCompactHook](#9-session-hooks) | `session_hooks.py` | `on_pre_compact` | `NoOpPreCompactHook` |
| 13 | [SessionStateStore](#10-sessionstatestore) | `session_state.py` | `save`, `load`, `list_recent` | `InMemorySessionStateStore`; production Redis / PostgreSQL / Tiered (`src/hecate/studio/session_state/`) |
| 14 | [TaskAllocator](#11-taskallocator) | `task_allocator.py` | `allocate` | `SemanticTaskAllocator`, `RoundRobinTaskAllocator` |
| 15 | [ApprovalCallback](#12-approvalcallback) | `tool_access.py` (emits events via `services/security/approval.py`) | `request_approval` | Fail-closed default (`NoAnswerApprovalCallback` in `guardrail_assembly.py`); real wired implementation emits `APPROVAL_ASKED`/`APPROVAL_DECIDED` event pair |
| 16 | [MiddlewareChain](#13-middlewarechain) | `middleware.py` | `Chain.run` (ordered stages, BLOCK short-circuit, SANITIZE pass-through) | Chain kernel in `middleware.py`; builders in `middleware_factory.py`; legacy hooks adapt via `middleware_adapters.py` |
| 17 | [MonotonicDenialTracker](#14-monotonicdenialtracker) | `monotonic_denials.py` | `deny`, `is_denied` | Per-session in-memory tracker wired by the kernel guardrail assembly facade |
| 18 | [ShellAnalyzer](#15-shellanalyzer) | `shell_analysis.py` | `decompose_command`, `analyze_command` | Module-level pure functions feeding content-aware gating in `tool_access.py` |

Additionally, [ConflictResolver](#conflictresolver-temporal) in the Temporal worker provides concurrent-update resolution for multi-agent scenarios (a concrete class, not an ABC).

---

## 1. RuntimePort

**File**: `packages/hecate-runtime/src/hecate_runtime/ports.py`

The boundary interface between the execution engine and external capability services (LLM providers, tool runners, knowledge bases, checkpoint storage, conversation history, observability). The engine calls these methods to perform I/O without importing any service module.

This is the **Ports and Adapters** pattern — the engine depends on the abstract port, and production code supplies an adapter wiring each method to the concrete service layer. Unit tests provide lightweight mocks.

### Abstract methods

```python
class RuntimePort(ABC):
    @abstractmethod
    def llm_invoke(self, messages: list[dict], config: dict) -> AsyncGenerator[str, None]
    
    @abstractmethod
    async def tool_execute(self, name: str, args: dict, context: dict | None = None) -> Any
    
    @abstractmethod
    async def knowledge_query(self, query: str, kb_ids: list[UUID]) -> list[dict]
    
    @abstractmethod
    async def checkpoint_save(self, state: dict) -> UUID
    
    @abstractmethod
    async def checkpoint_load(self, checkpoint_id: UUID) -> dict
    
    @abstractmethod
    async def conversation_load(self, session_id: UUID) -> list[dict]
    
    @abstractmethod
    async def conversation_save(self, session_id: UUID, messages: list[dict]) -> None
    
    @abstractmethod
    async def create_span(
        self, name: str, parent_id: str | None = None,
        attributes: dict[str, Any] | None = None,
    ) -> SpanContext | None
    
    @abstractmethod
    async def end_span(
        self, span_id: str,
        output_data: dict[str, Any] | None = None,
        usage: dict[str, int] | None = None,
    ) -> None
```

### Method details

| Method | Purpose |
|--------|---------|
| `llm_invoke` | Invoke an LLM, yielding token strings as they are generated. `config` carries model name, temperature, etc. |
| `tool_execute` | Execute a registered tool by name with the given arguments. Returns the tool's value. |
| `knowledge_query` | Query knowledge bases by UUID list. Returns document chunk dicts with content and metadata. |
| `checkpoint_save` | Persist execution state. Returns a checkpoint UUID. |
| `checkpoint_load` | Load a previously saved checkpoint by UUID. Returns the state dict. |
| `conversation_load` | Load message history for a session. Returns message dicts in chronological order. |
| `conversation_save` | Persist conversation messages for a session. |
| `create_span` | Create an observability span for tracing. Returns `SpanContext` or `None` if tracing is inactive. |
| `end_span` | Finalize a span, recording optional output and usage data. |

### SpanContext

`create_span` returns a `SpanContext` dataclass:

```python
@dataclass(frozen=True)
class SpanContext:
    span_id: str
    trace_id: str
    parent_id: str | None = None
```

---

## 2. EventStore

**File**: `src/hecate/runtime/eventstore.py`

Abstract interface for append-only event persistence — the **execution-state source of truth** (Log-as-Truth, [ADR-030](../design/adr/030-event-sourced-execution-state.md)). Records granular execution events (node start/end, tool calls, channel writes with post-adjudication values, `STEP_END` commit points, interrupts) as a versioned log. Channel state is fully reconstructable by folding the log (`fold_session`, `runtime/logfold.py`); checkpoints are just materialized caches of that fold.

### Abstract methods

```python
class EventStore(ABC):
    @abstractmethod
    async def append(self, event: Event) -> UUID
    
    @abstractmethod
    async def get_events(
        self, session_id: UUID, from_version: int = 0,
    ) -> list[Event]
    
    @abstractmethod
    def replay(
        self, session_id: UUID, from_version: int = 0,
    ) -> AsyncGenerator[Event, None]
    
    @abstractmethod
    async def get_version(self, session_id: UUID) -> int
```

| Method | Behavior |
|--------|----------|
| `append` | Persist an event. Returns its UUID. |
| `get_events` | Retrieve events for a session from a given version (inclusive). Version-ascending order. |
| `replay` | Yield events as an async stream for incremental replay. |
| `get_version` | Return the current (highest) version number for a session. Returns 0 if no events exist. |

### Optional override: `acquire_event_lock`

```python
@asynccontextmanager
async def acquire_event_lock(
    self, session_id: UUID, *, timeout_ms: int = 30000,
) -> AsyncGenerator[None, None]
```

Default is a no-op. Distributed implementations (e.g., Redis-backed) should override with proper lock semantics.

### Event types

```
NODE_START, NODE_END, TOOL_CALL, TOOL_RESULT, CHANNEL_WRITE,
LLM_REQUEST, LLM_RESPONSE, INTERRUPT, RESUME, ERROR, PII_DETECTED, CUSTOM
```

### Built-in implementation: `InMemoryEventStore`

For testing and single-process use. Production uses `PostgresEventStore`.

---

## 3. ContextEngine

**File**: `src/hecate/runtime/context.py`

Abstract interface for context management — message selection, compression, and token estimation. This is the bottom layer for context operations; higher-level orchestration delegates to it.

### Abstract methods

```python
class ContextEngine(ABC):
    @abstractmethod
    def select_messages(
        self, history: list[dict[str, Any]], budget: int,
    ) -> list[dict[str, Any]]
    
    @abstractmethod
    def compress(
        self, messages: list[dict[str, Any]],
    ) -> list[dict[str, Any]]
    
    @abstractmethod
    def estimate_tokens(
        self, messages: list[dict[str, Any]],
    ) -> int
```

| Method | Behavior |
|--------|----------|
| `select_messages` | Select messages that fit within the token budget (keeps most recent). |
| `compress` | Reduce token usage by compressing/removing messages. |
| `estimate_tokens` | Estimate total token count for a message list. |

### Built-in implementation: `InMemoryContextEngine`

Simple heuristics: ~4 characters per token for estimation, keeps most recent messages that fit the budget, removes oldest messages beyond the `max_messages` threshold (default 50).

---

## 4. EvictionPolicy

**File**: `src/hecate/runtime/eviction.py`

Abstract interface for channel eviction. Controls when and which items are removed from `topic` channels that can grow unboundedly during long-running sessions.

### Abstract methods

```python
class EvictionPolicy(ABC):
    @abstractmethod
    def should_evict(
        self, channel_name: str, current_size: int, context: dict,
    ) -> bool
    
    @abstractmethod
    def select_victim(self, items: list[Any]) -> list[Any]
```

| Method | Behavior |
|--------|----------|
| `should_evict` | Return `True` if eviction should occur for this channel. Called after each write. |
| `select_victim` | Return the list of items to **keep** (items not returned are evicted). |

### Built-in implementations

| Implementation | Behavior |
|----------------|---------|
| `NoEviction` | Never evicts — preserves unbounded growth. Default. |
| `SizeBasedEviction(max_size)` | Evicts oldest items when channel exceeds `max_size`. Keeps the most recent items. |

---

## 5. Guardrail Hooks

**File**: `src/hecate/runtime/guardrail.py`, `src/hecate/runtime/middleware.py`

Each of the four hook positions is an **ordered middleware chain**. The chain semantics (stage order, BLOCK short-circuit, SANITIZE pass-through, monotonic tightening) are fixed by the engine kernel; stages cannot re-order or skip other stages. The four legacy hook ABCs (`PreLLMHook`, `PostLLMHook`, `PreToolHook`, `PostToolHook`) remain as backward-compatible single-stage adapters wrapped by `HookStageAdapter` so existing implementations slot into a chain without rewrites.

```python
class GuardrailAction(StrEnum):
    ALLOW = "allow"       # execution continues unchanged
    BLOCK = "block"       # execution halts with a reason
    SANITIZE = "sanitize" # execution continues with modified data

@dataclass
class GuardrailResult:
    action: GuardrailAction = GuardrailAction.ALLOW
    reason: str = ""
    modified_data: dict | None = None
```

A SANITIZE result without `modified_data` is treated as a contract violation by the chain kernel and surfaced as BLOCK with the originating stage's identity — silent fall-through to ALLOW is forbidden (see [Concepts: Guardrails](../concepts/guardrails.md#middleware-chain-and-tool-policy)).

### PreLLMHook (legacy single-stage)

Intercepts **before** sending messages to the LLM. Use cases: prompt injection detection, PII redaction, content policy enforcement. Kept as a single-stage adapter for backward compatibility; the production wiring runs it as the first stage of the `AGENT_REQUEST` chain.

```python
class PreLLMHook(ABC):
    @abstractmethod
    async def on_pre_llm_call(
        self, messages: list[dict], model: str, tools: list[dict] | None,
    ) -> GuardrailResult
```

**Default**: `NoOpPreLLMHook` — allows all calls.

### PostLLMHook (legacy single-stage)

Intercepts **after** receiving the LLM response. Use cases: output toxicity detection, sensitive data masking. Backward-compatible single-stage adapter for the `LLM_RESPONSE` chain.

```python
class PostLLMHook(ABC):
    @abstractmethod
    async def on_post_llm_call(
        self, response: dict, messages: list[dict],
    ) -> GuardrailResult
```

**Default**: `NoOpPostLLMHook` — allows all responses.

### PreToolHook (legacy single-stage)

Intercepts **before** executing a tool. Use cases: tool authorization, argument validation, dangerous operation blocking. Adapter for the `TOOL_PRE_EXECUTE` chain.

```python
class PreToolHook(ABC):
    matcher: str | None = None  # tool name pattern: exact, pipe-separated, or regex

    @abstractmethod
    async def on_pre_tool_call(
        self, name: str, arguments: dict, context: dict | None,
    ) -> GuardrailResult
```

The `matcher` class attribute filters which tools trigger the hook. `None` means all tools.

**Default**: `NoOpPreToolHook` — allows all tool calls.

### PostToolHook (legacy single-stage)

Intercepts **after** a tool has executed. Use cases: result validation, evidence tracking, output sanitization. Adapter for the `TOOL_RESULT` chain.

```python
class PostToolHook(ABC):
    matcher: str | None = None

    @abstractmethod
    async def on_post_tool_call(
        self, name: str, result: Any, context: dict | None,
    ) -> GuardrailResult
```

**Default**: `NoOpPostToolHook` — allows all tool results.

The direct chat API and platform task dispatcher use [platform guardrail assembly](../../src/hecate/core/composition/guardrail_platform.py) to compose configured hooks and workspace policy.

---

## 6. RetryStrategy

**File**: `src/hecate/runtime/retry.py`

Abstract interface for retry decisions. Implementations decide whether an error warrants a retry and how long to wait before the next attempt. The strategy is **stateless** — the `RetryExecutor` passes the current attempt number (0-based) to each call.

### Abstract methods

```python
class RetryStrategy(ABC):
    @abstractmethod
    def should_retry(self, error: Exception, attempt: int) -> bool
    
    @abstractmethod
    def get_backoff(self, attempt: int) -> float
```

| Method | Behavior |
|--------|----------|
| `should_retry` | Return `True` if the error warrants a retry at the given attempt number. |
| `get_backoff` | Return the delay in seconds before the next attempt. |

### Optional override: `with_config`

```python
def with_config(self, **overrides: Any) -> RetryStrategy
```

Default returns `self` (no-op). Subclasses with configurable parameters override this to produce a new instance with merged settings.

### Built-in implementation: `NoRetryStrategy`

Never retries — errors propagate immediately. This is the default, preserving the pre-retry behavior. The production implementation is `DefaultRetryStrategy` (in `services/`), which uses `ErrorClassifier` for intelligent retry decisions.

---

## 7. DecisionSink

**File**: `src/hecate/runtime/decision_sink.py`

Abstract interface for security/audit decision recording. Each tool decision (approve/deny/ask) is emitted as an event for the audit trail.

### Abstract methods

```python
class DecisionSink(ABC):
    @abstractmethod
    def emit(self, event: dict[str, Any]) -> None
```

| Method | Behavior |
|--------|----------|
| `emit` | Accept a security audit event dict (keys include `agent_id`, tool metadata, decision, timestamp). MUST be non-blocking — buffer and return immediately; real DB writes happen in a background flush cycle. |

### Built-in implementations

| Implementation | Behavior |
|----------------|---------|
| `NullDecisionSink` | Discards events silently. Default when no service is registered. |

The production adapter (in `services/`) persists events to the audit log tables. `ToolDecisionEmitter` is the non-abstract helper that wraps a `DecisionSink`.

---

## 8. PolicyLayer

**File**: `src/hecate/runtime/policy_pipeline.py`

Abstract interface for a single policy decision stage. Layers are composed into a `ToolPolicyPipeline` that evaluates tool-call visibility and execution permissions.

### Abstract methods

```python
class PolicyLayer(ABC):
    @abstractmethod
    def name(self) -> str
    @abstractmethod
    def evaluate(self, context: PolicyContext, decision: PolicyDecision) -> PolicyDecision
```

| Method | Behavior |
|--------|----------|
| `name` | Stable layer identifier (used in logs and error messages). |
| `evaluate` | Inspect/mutate the `PolicyDecision` flowing through the pipeline (e.g. deny, require approval, allow). |

### Built-in implementations

Composable layers built into `ToolPolicyPipeline`, including rule-based allow/deny lists, risk-based approval requirements, and sandbox-scope enforcement. The pipeline exposes `evaluate_visibility` and `evaluate_execution` entry points. `PermissionMode` (StrEnum) selects between `STRICT` and permissive modes.

---

## 9. Session Hooks

**File**: `src/hecate/runtime/session_hooks.py`

Four abstract hook interfaces that fire at session lifecycle boundaries, letting extensions observe or veto lifecycle transitions. All return a `HookResult` and may emit a `HookAction` (e.g. allow/deny/redirect). This section covers inventory rows 17–20 — the four interfaces below share one section rather than each getting its own.

### Abstract methods

```python
class SessionStartHook(ABC):
    @abstractmethod
    async def on_session_start(self, context: SessionContext) -> HookResult

class SessionEndHook(ABC):
    @abstractmethod
    async def on_session_end(self, context: SessionContext) -> HookResult

class UserPromptSubmitHook(ABC):
    @abstractmethod
    async def on_user_prompt_submit(self, context: SessionContext) -> HookResult

class PreCompactHook(ABC):
    @abstractmethod
    async def on_pre_compact(self, context: SessionContext) -> HookResult
```

| Hook | Fires |
|------|-------|
| `SessionStartHook` | When a session is created / resumed, before the first LLM call. |
| `SessionEndHook` | When a session ends, before state finalization. |
| `UserPromptSubmitHook` | When a user prompt enters the session, before context assembly. |
| `PreCompactHook` | Before context compaction/offloading kicks in. |

### Built-in implementations

| Implementation | Behavior |
|----------------|---------|
| `NoOpSessionStartHook` / `NoOpSessionEndHook` / `NoOpUserPromptSubmitHook` / `NoOpPreCompactHook` | Pass-through defaults. |

---

## 10. SessionStateStore

**File**: `src/hecate/runtime/session_state.py`

Abstract interface for durable session state (summary, memory, conversation metadata) independent of the checkpoint store. Used by long-running sessions to persist `SessionState` between invocations.

### Abstract methods

```python
class SessionStateStore(ABC):
    @abstractmethod
    async def save(self, org_id: uuid.UUID, user_id: uuid.UUID, session_id: uuid.UUID, state: SessionState) -> None
    @abstractmethod
    async def load(self, org_id: uuid.UUID, user_id: uuid.UUID, session_id: uuid.UUID) -> SessionState | None
    @abstractmethod
    async def list_recent(self, org_id: uuid.UUID, user_id: uuid.UUID, limit: int = 10) -> list[SessionSummary]
```

| Method | Behavior |
|--------|----------|
| `save` | Persist a session state snapshot. |
| `load` | Retrieve the latest snapshot, or `None` if absent. |
| `list_recent` | Return recent session summaries for a user. |

### Built-in implementations

| Implementation | Behavior |
|----------------|---------|
| `InMemorySessionStateStore` | Dict-backed store for tests and single-process use. Default. |

Production stores live in `src/hecate/studio/session_state/`: Redis, PostgreSQL, and a tiered store combining both. Optimistic concurrency uses `SessionStateConflictError`; sessions that no longer exist raise `SessionNotFoundError`.

---

## 11. TaskAllocator

**File**: `src/hecate/runtime/task_allocator.py`

Abstract interface for task-to-agent assignment in dynamic orchestration. Given a task and a set of candidate agents, selects the best-fit agent (creating one if allowed).

### Abstract methods

```python
class TaskAllocator(ABC):
    @abstractmethod
    async def allocate(self, task: str, candidates: list[Any], create_if_not_found: bool = False) -> Any | None
```

| Method | Behavior |
|--------|----------|
| `allocate` | Return the best-fit agent for `task`, or `None` when no candidate matches and creation is disabled. |

### Built-in implementations

| Implementation | Behavior |
|----------------|---------|
| `SemanticTaskAllocator` | Selects via semantic similarity between task description and agent capabilities. |
| `RoundRobinTaskAllocator` | Rotates through candidates deterministically. |

---

## 12. ApprovalCallback

**File**: `src/hecate/runtime/tool_access.py`

Abstract interface for human-in-the-loop approval. When a tool call requires approval (per policy/risk level), the engine invokes the callback and blocks until a decision arrives.

### Abstract methods

```python
class ApprovalCallback(ABC):
    @abstractmethod
    async def request_approval(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        risk_level: str,
        context: dict[str, Any],
    ) -> ApprovalDecision
```

| Method | Behavior |
|--------|----------|
| `request_approval` | Block until an `ApprovalDecision` (approve/deny) is produced for the pending tool call. |

### Built-in implementations

**Fail-closed by default**. When no `ApprovalCallback` is configured, tool policy evaluation denies the call with `Tool requires approval but no callback configured` rather than auto-approving — see [Concepts: Guardrails](../concepts/guardrails.md#middleware-chain-and-tool-policy) and the guardrail-upgrade-trio spec. Production deployments wire the callback to the dashboard's human-in-the-loop approval UI; the wiring goes through the kernel facade `packages/hecate-runtime/src/hecate_runtime/security/guardrail_assembly.py::assemble_guardrails` with the platform bridge `src/hecate/core/composition/guardrail_platform.py`. `RiskLevel`, `AccessDecision`, and `ApprovalScope` enums define the policy vocabulary.

The wired callback is responsible for emitting `APPROVAL_ASKED` and `APPROVAL_DECIDED` events to the `EventStore` (enclosed by a `TURN_START` / `TURN_END` window). See [Event Catalog — Engine event log](../reference/event-catalog.md#engine-event-log-event-sourced-state).

### Once-only consumption

An `ONCE`-scoped approval is consumed on first use: a subsequent call for the same `tool_call_id` does NOT reuse the consumed grant. `SESSION`/`PROJECT`/`GLOBAL` scopes only cache when the grant is backed by a durable `APPROVAL_DECIDED` event — an in-memory-only grant is treated as `ONCE`.

---

## 13. MiddlewareChain

**File**: `src/hecate/runtime/middleware.py`

The waterfall chain kernel (1.3.5i E3). Each of the four legacy hook positions (see [Guardrail Hooks](#5-guardrail-hooks)) hosts an ordered chain of stages. A stage receives `(ctx, call_next)` and must either call `call_next()` — pass-through, optionally with modified data — or short-circuit with a `StageDecision`. The kernel enforces chain-level semantics that stages cannot bypass: BLOCK short-circuits with the originating stage's identity, a SANITIZE without `modified_data` is a contract violation surfaced as BLOCK, and decisions tighten monotonically downstream (a later stage can never loosen an earlier BLOCK). Builders in `middleware_factory.py` assemble chains per agent with scope filtering; legacy `PreLLMHook`/`PostLLMHook`/`PreToolHook`/`PostToolHook` implementations wrap as single stages via `middleware_adapters.py` without code changes.

## 14. MonotonicDenialTracker

**File**: `src/hecate/runtime/monotonic_denials.py`

Per-session tracker enforcing the monotonic denial invariant (9.4 content-aware gating upgrade): once `deny(tool_call_id)` is recorded, `is_denied` reports it for the rest of the session — no guard ordering can resurrect a denied call. The `MONOTONIC.DENIAL` log invariant fail-stops execution if a denied `tool_call_id` executes again.

## 15. ShellAnalyzer

**File**: `src/hecate/tools/tool/shell_analysis.py`

Content-aware shell inspection (9.4 content-aware gating upgrade). `decompose_command` performs a quote-aware operator split of a shell command into pipeline segments; `analyze_command` runs dangerous-pattern analysis per segment (command substitution, redirect targets, chained operators). `ToolAccessPolicy._match_dangerous_patterns` routes shell tool arguments through these functions so gating decisions see command **content**, not just the tool's static `risk_level`.

---

## ConflictResolver (Temporal)

**File**: `src/hecate/runtime/temporal/conflict.py`

Resolves conflicts when multiple agents update the same channel simultaneously. Unlike the other extension points, `ConflictResolver` is a **concrete class** (not an ABC) — it provides multiple resolution strategies out of the box.

### Resolution strategies

| Strategy | Description |
|----------|-------------|
| `LAST_WRITE_WINS` | The proposed value replaces the current value (default fallback). |
| `MERGE_LIST` | Concatenates lists with deduplication. |
| `MERGE_MAP` | Shallow-merges dicts (proposed overwrites current). |
| `HUMAN_APPROVAL` | Creates a `PendingApproval` entry; external systems (Temporal Signals) resolve via `resolve_approval()`. |
| `DISTRIBUTED_LOCK` | First agent to acquire the lock wins; others must retry. |
| `NEGOTIATION` | Delegates to P2P negotiator (falls back to last-write-wins). |

### Key methods

```python
class ConflictResolver:
    def resolve(
        self, channel_key: str, current_value: Any, proposed_value: Any,
        behavior: Any | None = None, agent_id: str | None = None,
        require_approval: bool = False,
    ) -> ConflictResult
    
    def resolve_approval(
        self, conflict_id: str, approved: bool, approver: str | None = None,
    ) -> ConflictResult
    
    async def resolve_distributed(
        self, channel_key: str, current_value: Any, proposed_value: Any,
        strategy: ConflictStrategy, agent_id: str | None = None,
        lock_ttl: float = 30.0,
    ) -> ConflictResult
```

---

## See also

- **[ADR-037: Agent-Native Execution Model](../design/adr/037-agent-native-execution-model.md)** — the execution model these extension points serve.
- **[ADR-037: Agent-Native Execution Model](../design/adr/037-agent-native-execution-model.md)** — the execution model these extension points serve.
- **[Guardrails and Hooks Tutorial](../tutorials/05-guardrails-hooks.md)** — hands-on guide to writing custom guardrail hooks.
- **[Context Engineering Tutorial](../tutorials/07-context-engineering.md)** — observe the context pipeline in action.
- **[Architecture Decision Records](../design/adr/)** — design rationale for each extension point.
