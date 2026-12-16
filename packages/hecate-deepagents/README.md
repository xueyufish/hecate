# hecate-deepagents

Deep Agents harness adapter for Hecate: managed model calls, host-authorized
tools, and execution events. The package lets the Hecate platform and the
managed runner drive the [Deep Agents](https://docs.langchain.com/oss/python/deepagents/overview)
harness (LangChain/LangGraph) while Hecate keeps every enterprise control —
agent identity, model selection, credentials, budgets, tool authorization,
and the action ledger.

## Positioning

Hecate owns the enterprise surface; Deep Agents owns the reasoning loop:

| Capability | Owner |
| --- | --- |
| Agent definitions, versions, identity | Hecate |
| Model selection, call authorization, credentials | Hecate |
| Model budgets and settlement | Hecate |
| Tool registration and authorization | Hecate |
| Task / Run / Step / Wait records | Hecate |
| Approvals and the action ledger | Hecate |
| Reasoning loop, context compression, tool choice | Deep Agents |
| Message/event/state translation | this adapter |

Framework types (LangChain messages, LangGraph events, harness state) never
leave the adapter boundary: consumers see plain dicts and the host-injected
callbacks. The package depends only on `hecate-runtime` contracts and the
Deep Agents SDK — never on the `hecate` main application or `hecate-runner`.

## Installation

The package lives in the Hecate uv workspace:

```bash
uv sync --package hecate-deepagents
```

Standalone consumption installs the wheel next to the `hecate-runtime` wheel
(both workspace-only):

```bash
uv build --package hecate-deepagents --wheel
uv build --package hecate-runtime --wheel
uv pip install dist/hecate_runtime-*.whl dist/hecate_deepagents-*.whl
```

## Minimal runnable example

```python
import asyncio

from hecate_deepagents import DeepAgentsAdapter, ToolBridge, ToolDefinition


async def lookup_order(name: str, arguments: dict) -> str:
    """Host-side controlled executor (read-only sample tool)."""
    return f"order {arguments['order_id']} is shipped"


async def host_model_stream(messages: list[dict], config: dict):
    """Scripted host model for a local demonstration with no provider credentials."""
    if messages[-1]["role"] == "tool":
        yield {"content": messages[-1]["content"], "finish_reason": "stop"}
    else:
        yield {
            "tool_calls": [{
                "id": "order-lookup",
                "type": "function",
                "function": {"name": "lookup_order", "arguments": '{"order_id": "A-1"}'},
            }],
            "finish_reason": "tool_calls",
        }


async def main() -> None:
    tools = ToolBridge(
        [
            ToolDefinition(
                name="lookup_order",
                description="Look up an order by id",
                parameters={
                    "type": "object",
                    "properties": {"order_id": {"type": "string"}},
                    "required": ["order_id"],
                },
            )
        ],
        lookup_order,
    )
    adapter = DeepAgentsAdapter(
        managed_stream=host_model_stream,  # see "Managed model injection"
        tool_bridge=tools,
        system_prompt="Answer order questions using the tools.",
    )
    result = await adapter.run([{"role": "user", "content": "订单 A-1 到哪了？"}])
    print(result.status, result.final_text, result.usage)


asyncio.run(main())
```

## Managed model injection

Every model call, including reasoning and context compaction, streams
through the host-provided `managed_stream` callback. The
production host binds `RuntimePort.llm_invoke_structured`, so provider
selection, budget reservation, settlement, and unknown-usage holds stay
inside Hecate. The harness never sees credentials or endpoints.

```python
from hecate.core.composition.deepagents import assemble_deepagents_config

config = assemble_deepagents_config(port, model_config=authorized_model_config)
```

The host resolves the model identifier and provider settings before assembly.
The adapter supplies the current authorized tool schemas on each call. The
callback contract is one async iterator of structured chunks per call:

- `{"content": <text delta>, "tool_calls": None}` — streamed text,
- `{"content": None, "tool_calls": None, "usage": {...}}` — terminal usage,
- `{"content": None, "tool_calls": [...], "finish_reason": <str|None>}` —
  final assembled tool calls (OpenAI function format) and the end state.

## Tool registration

Host-authorized tools are declared as `ToolDefinition(name, description,
parameters)` plus one async executor. The bridge:

- passes the declared JSON schema to the managed model call,
- validates every proposal before dispatch, using local schema references
  and rejecting undeclared keys unless the host schema permits them,
- rejects unregistered names without dispatch,
- returns executor errors to the model as error tool results, so a failing
  tool cannot crash the reasoning loop and a bad argument never executes.

## Normal vs streaming execution

- `await adapter.run(messages)` — one `RunResult` with terminal status,
  final text, aggregated usage, model-call count, and the full event list.
- `async for event in adapter.stream(messages)` — live events
  (`text_delta`, `tool_proposal`, `tool_result`, `usage`) ending with a
  terminal `run_result` event. Each event carries a per-run monotonic
  `sequence`.

## Cancellation and error handling

`start()` returns a `RunHandle`; `handle.cancel()` stops the run
cooperatively (no further model or tool calls) and `handle.wait()` yields a
`cancelled` result with the usage recorded so far. Model-call limits,
recursion limits, and a wall-clock timeout ride `ExecutionLimits`. Model
failures, harness failures, and timeouts map to `failed` with the error
text. Invalid input messages and graph configuration errors also produce
terminal results. Closing the streaming iterator requests cancellation and
waits for the managed stream to close.

## Usage accounting

The adapter records per-call usage and aggregates a run-level figure
(`prompt_tokens`, `completion_tokens`, `total_tokens`, `model_calls`) on the
result and on the live handle. Accounting is observational: budget
reservation and settlement happen once, inside the managed model path, and
compaction calls travel the same path so their tokens are captured too.

## Security boundary

- Model provider and credentials stay with Hecate; the harness receives only
  the injected callback. No automatic fallback to unauthorized providers.
- Thread files (when enabled) live in per-run graph state (`StateBackend`),
  never on the host filesystem. Shell/`execute`, arbitrary network access,
  local skill auto-loading, shared memory, default sub-agents (`task`), and
  external trace uploads are disabled within each run, including when the
  host has ambient LangSmith tracing enabled. The effective tool list is
  asserted in tests against the host allowlist.
- Each run builds a fresh graph, managed model, and recorder. The default
  execution mode uses no checkpointer.

## Supported today / deferred

The adapter supports host-managed models through `DeepAgentsExecutionBackend`,
streaming, multi-turn and same-turn multi-tool calls, cancellation, call limits,
managed compaction, and thread-scoped files.

### Durable integration in development (M2-T1b)

- `HarnessBinding` includes the adapter and SDK versions, thread reference,
  agent version, configuration digest, and checkpoint format. The adapter
  derives the digest from JSON configuration and authorized tool names.
  Registration with the platform Run and tenant remains to be integrated.
- Injecting a `HarnessCheckpointStore` enables the LangGraph checkpointer.
  The SQL store persists checkpoints, their parents, and pending writes,
  filters plaintext credentials from typed graph messages, metadata and JSON
  pending-write values before serialization, stores a body integrity digest,
  and refuses corrupted bodies on read. Resume
  passes `None` as input and validates the stored binding and format.
  Writes present the worker's dispatch lease (`lease=`): the store
  validates the presented generation inside the save transaction, so a
  superseded worker can neither mint a newer epoch nor overwrite newer
  progress.
- `GovernedActionGateway` commits proposals through Accepted Decision and
  dispatches through the Action Ledger. It accepts host callbacks for
  policy, approval, and wait recording; a pending approval requires both a
  gate verdict path and a wait recorder before the adapter reports
  `paused`. Unresolved actions persist durable original-action references
  on the task record BEFORE the first possible side effect; a successor
  gateway (`adopt_original_run=`) matches re-proposals by durable content,
  re-validates task, tenant, original execution id, arguments and the
  current lease, and then either reuses the recorded receipt read-only
  (different durable successor run) or dispatches under the original
  stable identity (same linkage) — the ledger's ownership checks stay
  intact. The gateway checks current policy before reading a receipt across
  Run linkages and uses the durable approval ledger for action-bound
  judgments. Identical original actions still need a stable occurrence
  selector for successor recovery.
- `LargeResultOffloader` supports opaque references, an authorization
  callback for reads, and content digest checks. `build_offload_sink`
  assembles it over the platform `ObjectStorage`: governed succeeded
  results pass through the sink before model context and checkpoints, and
  an upload failure after the side effect degrades the content with an
  explicit marker while the durable receipt stays untouched.
- Cross-process recovery: durable mode with a run-record store re-arms a
  paused run when the same idempotency key is re-submitted from a fresh
  process — the recorded configuration digest refuses silent upgrades and
  the workspace scope refuses cross-tenant adoption. The paused wait is
  claimed transactionally with lease-based takeover: a claimant that dies
  mid-resume is replaced by a newer lease generation. Approval judgments
  persist in the local approval ledger. In the subprocess test, two input
  revisions bind at the platform boundary and arrive in order. Fault
  coverage is still needed for platform approval consumption and for a
  worker exiting after binding a revision but before delivering it.

### Platform entry migration (M2-T1c)

- The platform assembles durable task dispatch through
  `hecate.core.composition.harness.assemble_platform_harness` with the
  governed gateway, durable checkpoint and run-record stores, the
  offload sink over platform ObjectStorage, and the host model callback
  from the shared `RuntimePort`. The current interactive entry uses
  an in-process backend and still needs durable governance and verification.
- Supplement content is delivered through the durable delivery journal:
  a revision carrying its own `messages` envelope delivers verbatim; any
  other non-empty JSON object (the platform's raw `provide_input` fields)
  renders as ONE user turn carrying the field content
  (`supplement_messages` in `hecate.execution.deepagents_backend`). The
  run-record store's bind flow returns the task's full revision history
  (live supplements AND wake answers) and the delivery journal delivers
  each revision exactly once across resumes; a resume whose interrupted
  turn's committed actions are all settled re-delivers them inside the
  resumed turn, while an unresolved action arbitrates through the plain
  resume first.
- Platform wait envelopes (input request, versioned timer declaration,
  agent-child acceptance) pause the harness through
  `PlatformHarnessActionGateway` after the action's ledger outcome
  settled — the pause payload carries the action's stable execution
  identity. Migration evidence and acceptance scope:
  [M2-T1c record](../../docs/research/m2-t1c-deep-agents-platform-migration.md).

See the [recovery evidence and remaining acceptance tests](../../docs/research/m2-t1b-deep-agents-recovery.md)
for the scope of the SQLite, HTTP, and checkpointer tests.
