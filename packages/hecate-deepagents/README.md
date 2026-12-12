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
- Each run gets a fresh graph, managed model, and recorder — no shared
  mutable state, no checkpointer, no cross-run or cross-tenant leakage.
- Business actions keep their stable platform `execution_id` governance;
  framework tool-call ids are reasoning-scope only.

## Supported today / deferred

Supported: host-managed model integration through the execution contract
(`DeepAgentsExecutionBackend`), streaming, multi-turn and same-turn
multi-tool calls, cancellation, call limits, compaction via the managed
path, run isolation, capability declaration.

Deferred to later work packages (M2-T1b+): durable checkpoints, accepted
decision / action-ledger integration, approval interrupts, production entry
migration, and process/network-level isolation.
