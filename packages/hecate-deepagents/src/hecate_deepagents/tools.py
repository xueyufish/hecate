"""Controlled tool bridge between host-authorized tools and Deep Agents.

The host (platform or managed runner) supplies explicit tool definitions plus
one asynchronous executor callback. The bridge wraps each definition as a
LangChain tool so the Deep Agents harness can propose calls, while execution
always routes through the host executor: arguments are validated against the
declared JSON schema, unregistered names are rejected outright, and tool
errors surface as failed tool results instead of crashing the reasoning loop.

M2-T1b adds the governed path: a host-injected
:class:`GovernedActionGateway` turns same-turn tool proposals into committed,
platform-identified actions (accepted decisions, ledger claims, approvals)
before any external side effect. Control states that must never become
ordinary model-visible tool errors — durable approval/input waits, lost
execution leases, unknown outcomes — propagate as exceptions
(:class:`HarnessPauseRequested`, :class:`ExecutionLeaseLostError`,
:class:`OutcomeUnknownBlockError`) through the harness error middleware
boundary, where ``on_error`` declines to convert them.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass, field, replace
from typing import Any, Protocol, runtime_checkable

import jsonschema
from langchain.agents.middleware.types import AgentMiddleware, ToolCallRequest
from langchain_core.messages import ToolMessage
from langchain_core.tools import BaseTool
from referencing import Registry


class ToolNotAuthorizedError(LookupError):
    """The model proposed a tool the host never authorized."""

    def __init__(self, name: str) -> None:
        super().__init__(f"tool {name!r} is not authorized for this run")
        self.name = name


class ToolArgumentError(ValueError):
    """Tool arguments failed the declared JSON schema."""

    def __init__(self, name: str, message: str) -> None:
        super().__init__(f"invalid arguments for tool {name!r}: {message}")
        self.name = name


@dataclass(frozen=True)
class ToolDefinition:
    """Host-authorized tool definition (name, description, JSON schema)."""

    name: str
    description: str
    parameters: dict[str, Any]

    def to_openai_schema(self) -> dict[str, Any]:
        """OpenAI function-tool schema passed to the managed model call."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": deepcopy(self.parameters),
            },
        }


ToolExecutor = Callable[[str, dict[str, Any]], Awaitable[Any]]
"""Async ``(name, arguments) -> result`` callback provided by the host."""


class ControlledTool(BaseTool):
    """LangChain tool whose execution is delegated to the host executor."""

    definition: ToolDefinition
    executor: ToolExecutor
    args_schema: dict[str, Any]

    def __init__(self, definition: ToolDefinition, executor: ToolExecutor) -> None:
        super().__init__(
            name=definition.name,
            description=definition.description,
            args_schema=deepcopy(definition.parameters),
            definition=definition,
            executor=executor,
        )

    def _run(self, **kwargs: Any) -> Any:
        raise NotImplementedError("ControlledTool only supports async execution")

    async def _arun(self, **kwargs: Any) -> Any:
        return await invoke_controlled_tool(self.definition, self.executor, kwargs)


class ToolBridge:
    """Wrap host-authorized tool definitions for the Deep Agents harness."""

    def __init__(
        self,
        definitions: list[ToolDefinition],
        executor: ToolExecutor,
        *,
        allowed_names: frozenset[str] | None = None,
    ) -> None:
        seen: dict[str, ToolDefinition] = {}
        for definition in definitions:
            if definition.name in seen:
                raise ValueError(f"duplicate tool definition {definition.name!r}")
            seen[definition.name] = definition
        self._allowed = frozenset(seen) if allowed_names is None else frozenset(allowed_names)
        if unknown := self._allowed.difference(seen):
            raise ValueError(f"allowlist includes undefined tools: {sorted(unknown)}")
        self._definitions = {
            name: replace(definition, parameters=deepcopy(definition.parameters))
            for name, definition in seen.items()
            if name in self._allowed
        }
        self._executor = executor

    @property
    def definitions(self) -> dict[str, ToolDefinition]:
        """Authorized tool definitions keyed by name."""
        return deepcopy(self._definitions)

    @property
    def allowed_names(self) -> frozenset[str]:
        """Tool names the model may call."""
        return self._allowed

    def langchain_tools(self, *, before_execute: Callable[[], None] | None = None) -> list[BaseTool]:
        """LangChain tool instances exposed to the Deep Agents harness."""

        async def execute(name: str, arguments: dict[str, Any]) -> Any:
            if before_execute is not None:
                before_execute()
            return await self._executor(name, arguments)

        return [ControlledTool(definition, execute) for definition in self.definitions.values()]

    def model_tool_schemas(self) -> list[dict[str, Any]]:
        """OpenAI tool schemas for the managed model call ``config['tools']``."""
        return [definition.to_openai_schema() for definition in self._definitions.values()]

    def reject_unregistered(self, name: str) -> None:
        """Raise unless ``name`` is an authorized tool."""
        if name not in self._allowed:
            raise ToolNotAuthorizedError(name)


async def invoke_controlled_tool(
    definition: ToolDefinition,
    executor: ToolExecutor,
    arguments: dict[str, Any],
) -> Any:
    """Validate arguments and execute one host-authorized tool.

    Schema validation happens before the executor is touched, so an invalid
    call never reaches host code. The executor's return value is serialized
    to a JSON string (plain dicts round-trip verbatim; anything else is
    stringified) to keep the tool result a stable text payload.
    """
    _validate_arguments(definition, arguments)
    result = await executor(definition.name, arguments)
    return _serialize_result(result)


def _validate_arguments(definition: ToolDefinition, arguments: dict[str, Any]) -> None:
    # Declared properties are the entire accepted argument surface: undeclared
    # keys are rejected fail-closed so a hallucinated parameter never reaches
    # host code unless the host schema explicitly allows them.
    schema = dict(definition.parameters)
    schema.setdefault("additionalProperties", False)
    try:
        jsonschema.validate(instance=arguments, schema=schema, registry=Registry())
    except jsonschema.ValidationError as error:
        raise ToolArgumentError(definition.name, error.message) from error


def _serialize_result(result: Any) -> str:
    if isinstance(result, str):
        return result
    try:
        return json.dumps(result, ensure_ascii=False, default=repr)
    except (TypeError, ValueError):
        return repr(result)


# --- governed execution (M2-T1b) ---------------------------------------------------


@dataclass(frozen=True)
class ToolProposal:
    """One harness tool proposal awaiting platform governance.

    ``origin_call_id`` is the model's own temporary tool-call id — used only
    for reasoning-message correlation; the stable business action identity is
    derived by the host from the committed decision step and action key.
    """

    call_id: str
    name: str
    arguments: dict[str, Any]
    message_id: str | None = None


@dataclass(frozen=True)
class ActionExecutionRef:
    """Stable reference to one committed action inside a decision batch."""

    decision_step_id: str
    action_key: str
    execution_id: str


@dataclass(frozen=True)
class ControlledActionResult:
    """Governed outcome of one action, handed back to the middleware.

    ``content`` is the model-visible text (already serialized/desensitized by
    the host). ``status`` follows the tool-error classification table: only
    ``succeeded``/``failed``/``withheld`` become tool results; ``paused`` and
    ``stopped`` abort the run through their control-flow exceptions.
    """

    status: str
    content: str
    ref: ActionExecutionRef | None = None
    wait: dict[str, Any] | None = None
    stop_reason: str | None = None


class HarnessPauseRequested(Exception):  # noqa: N818 — a control signal, not an error
    """A durable host wait (approval/input) must suspend the reasoning run.

    Raised through the tool-execution boundary; the adapter converts it into
    a terminal ``paused`` result carrying ``wait`` — the host persists the
    wait record and releases the worker. Never serialized to the model as an
    ordinary tool error.
    """

    def __init__(self, wait: dict[str, Any]) -> None:
        super().__init__(f"harness pause requested: {wait.get('wait_kind', 'unknown')}")
        self.wait = wait


class ExecutionLeaseLostError(Exception):
    """The dispatch lease or ownership fence expired mid-run.

    Execution must stop without retry — a stale worker cannot dispatch new
    actions or overwrite newer recovery progress.
    """

    def __init__(self, detail: str = "execution lease lost") -> None:
        super().__init__(detail)
        self.detail = detail


class OutcomeUnknownBlockError(Exception):
    """A previous related action's outcome is unknown; dispatching is blocked.

    The run stops and the affected actions stay pending reconciliation —
    never re-dispatched automatically.
    """

    def __init__(self, detail: str, *, action_ref: str | None = None) -> None:
        super().__init__(detail)
        self.detail = detail
        self.action_ref = action_ref


@runtime_checkable
class GovernedActionGateway(Protocol):
    """Host seam that governs one same-turn batch of tool proposals.

    Lifecycle per model turn:

    1. :meth:`register_batch` — called by the adapter the moment the model's
       tool-call reply is observed, BEFORE the harness executes any tool, so
       the whole batch is committed (accepted decision + actions) ahead of
       the first external side effect (plan §6.3).
    2. :meth:`resolve` — maps a framework ``tool_call_id`` to its committed
       action; unknown ids mean the proposal was never registered.
    3. :meth:`execute` — dispatches one committed action under the platform's
       governance (authorization, ledger claims, receipts). Statuses
       ``paused``/``stopped`` abort the run via the control-flow exceptions.
    """

    async def register_batch(self, proposals: list[ToolProposal]) -> str:
        """Commit the whole proposal batch; returns the decision step id."""
        ...

    async def recover_pending_batch(self) -> dict[str, ActionExecutionRef]:
        """Find this run's committed-but-unconsumed batch on resume.

        Returns the recovered batch's framework-call-id → committed-action
        reference mapping (empty when nothing is pending) so a fresh worker
        re-binds the harness's replayed tool calls to their original
        committed actions.
        """
        ...

    async def resolve(self, call_id: str) -> ActionExecutionRef | None:
        """Map a framework tool-call id to its committed action reference."""
        ...

    async def execute(self, ref: ActionExecutionRef) -> ControlledActionResult:
        """Dispatch one committed action under platform governance."""
        ...


@dataclass
class _BatchTracker:
    """Per-run registry of committed batches awaiting harness execution."""

    step_by_call: dict[str, ActionExecutionRef] = field(default_factory=dict)
    current_step: str | None = None


class GovernedToolMiddleware(AgentMiddleware):
    """Execute harness tool calls through the governed action gateway.

    Placement: AFTER ``ToolErrorMiddleware`` in the adapter's middleware list
    so control-flow exceptions pass through the error middleware's
    ``on_error`` first, which declines to convert them (returning ``None``
    propagates). Ordinary governed failures surface as error tool results;
    durable waits, lost leases and unknown outcomes never do.

    ``offload_sink`` — when set, a succeeded result's content passes through
    it before becoming a ToolMessage: oversized results leave the context
    (and any subsequent checkpoint) as controlled references while the
    ledger receipt stays untouched. A sink failure never fakes a failure of
    the action itself — the side effect already happened; the content
    degrades to a truncated marker with an explicit offload note.
    """

    def __init__(
        self,
        gateway: GovernedActionGateway,
        *,
        offload_sink: Callable[[str, dict[str, Any], str], Awaitable[str]] | None = None,
        offload_failure_marker_chars: int = 500,
    ) -> None:
        super().__init__()
        self._gateway = gateway
        self._offload_sink = offload_sink
        self._offload_marker = offload_failure_marker_chars
        self._tracker = _BatchTracker()

    @property
    def gateway(self) -> GovernedActionGateway:
        """The injected governed gateway."""
        return self._gateway

    def registered_refs(self) -> dict[str, ActionExecutionRef]:
        """Committed action references mapped by framework call id."""
        return dict(self._tracker.step_by_call)

    async def register_proposals(self, proposals: list[ToolProposal]) -> str:
        """Commit a model proposal and remember its call-id mapping."""
        step_id = await self._gateway.register_batch(proposals)
        self._tracker.current_step = step_id
        for proposal in proposals:
            ref = await self._gateway.resolve(proposal.call_id)
            if ref is not None:
                self._tracker.step_by_call[proposal.call_id] = ref
        return step_id

    async def recover_on_resume(self) -> str | None:
        """Re-map the run's committed-but-unconsumed batch after a restart."""
        recovered = await self._gateway.recover_pending_batch()
        self._tracker.step_by_call.update(recovered or {})
        if recovered:
            self._tracker.current_step = next(iter(recovered.values())).decision_step_id
            return self._tracker.current_step
        return None

    async def awrap_tool_call(self, request: ToolCallRequest, handler):  # noqa: ANN001, ANN202
        """Route one harness tool call through the gateway."""
        call = request.tool_call
        call_id = str(call.get("id") or "")
        name = str(call.get("name") or "")
        ref = self._tracker.step_by_call.get(call_id)
        if ref is None:
            # A call the host never registered (resume replay of an
            # unconsumed batch, or a mis-ordered call): recover first, then
            # refuse rather than dispatch ungoverned.
            await self.recover_on_resume()
            ref = self._tracker.step_by_call.get(call_id)
        if ref is None:
            return ToolMessage(
                content=f"tool {name!r} was not committed through the platform decision path; execution withheld",
                tool_call_id=call_id,
                name=name,
                status="error",
            )
        result = await self._gateway.execute(ref)
        if result.status == "paused":
            raise HarnessPauseRequested(result.wait or {"wait_kind": "unknown"})
        if result.status == "stopped":
            raise OutcomeUnknownBlockError(
                result.content or result.stop_reason or "governed execution stopped", action_ref=ref.execution_id
            )
        content = result.content
        if result.status == "succeeded" and self._offload_sink is not None:
            try:
                content = await self._offload_sink(name, dict(call.get("args") or {}), content)
            except Exception as exc:  # noqa: BLE001 — offload failure keeps the action fact
                content = (
                    content[: self._offload_marker]
                    + f" [offload unavailable: {type(exc).__name__}; the execution receipt stays durable]"
                )
        return ToolMessage(
            content=content,
            tool_call_id=call_id,
            name=name,
            status="error" if result.status in ("failed", "withheld") else "success",
        )

    def wrap_tool_call(self, request: ToolCallRequest, handler):  # noqa: ANN001, ANN202
        """The adapter drives the harness asynchronously only."""
        raise NotImplementedError("GovernedToolMiddleware is async-only (the adapter uses astream)")


async def execute_governed_call(
    gateway: GovernedActionGateway,
    proposals: list[ToolProposal],
    call_id: str,
) -> ControlledActionResult:
    """Commit (once) and dispatch one call — convenience for direct hosts.

    Registers the batch when its call has not been registered yet, then
    executes. Direct consumers (runner adapters, tests) use this; the graph
    path uses :class:`GovernedToolMiddleware`.
    """
    if await gateway.resolve(call_id) is None:
        await gateway.register_batch(proposals)
    ref = await gateway.resolve(call_id)
    if ref is None:
        raise LookupError(f"call {call_id!r} was not part of the committed batch")
    return await gateway.execute(ref)
