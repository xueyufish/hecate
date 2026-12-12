"""Deep Agents adapter driven by host-injected Hecate capabilities.

``DeepAgentsAdapter`` assembles one Deep Agents graph per run from:

- a host-managed model stream callback (the only model access path),
- host-authorized tool definitions with a controlled executor,
- the host's system instructions, user input, and execution limits.

The adapter reports streaming text, tool proposals/results, per-call usage,
and a terminal state per run. Runs are isolated: no shared mutable state, no
checkpointer, per-run graph and managed model instances, per-run cancellation.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any

from deepagents import GeneralPurposeSubagentProfile, HarnessProfile, create_deep_agent, register_harness_profile
from deepagents.backends import StateBackend
from deepagents.middleware.filesystem import FilesystemMiddleware, FsToolName
from langchain.agents.middleware import SummarizationMiddleware, ToolErrorMiddleware
from langchain.agents.middleware.types import ToolCallRequest
from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage
from langgraph.errors import GraphRecursionError
from langsmith import tracing_context

from hecate_deepagents.events import (
    RunEventCollector,
    final_text_of,
    text_delta_event,
    tool_proposal_event,
    tool_result_event,
    usage_event,
)
from hecate_deepagents.messages import to_langchain_messages, to_usage_metadata
from hecate_deepagents.model import HecateManagedChatModel, ManagedModelError, ManagedModelStream, open_managed_stream
from hecate_deepagents.tools import ToolBridge

SUCCEEDED = "succeeded"
FAILED = "failed"
CANCELLED = "cancelled"

_RUN_EVENTS_MODES = ["messages", "updates"]
_THREAD_FILE_TOOLS: tuple[FsToolName, ...] = ("ls", "read_file", "write_file", "edit_file", "glob", "grep")


class ModelCallLimitError(RuntimeError):
    """The run exceeded its host-declared model call budget."""


class CancelRequestedError(RuntimeError):
    """The host requested cancellation before the next model call."""


@dataclass(frozen=True)
class ExecutionLimits:
    """Host-declared execution bounds for one run."""

    max_model_calls: int = 64
    recursion_limit: int = 100
    timeout_seconds: float | None = None


@dataclass(frozen=True)
class CompactionOptions:
    """Controlled context compaction routed through the managed model path."""

    trigger_messages: int
    """Summarize when the conversation exceeds this many messages."""
    keep_messages: int = 2
    """Recent messages kept outside the summary."""


@dataclass(frozen=True)
class RunResult:
    """Terminal outcome of one adapter run."""

    run_id: str
    status: str
    final_text: str | None = None
    usage: dict[str, int] | None = None
    model_calls: int = 0
    tool_calls_executed: int = 0
    error: str | None = None
    events: tuple[dict[str, Any], ...] = ()


@dataclass
class _RunModelRecorder:
    """Per-run observer wrapping the host stream callback.

    Counts model calls, captures per-call usage and the exact tool schemas the
    harness bound, enforces the call budget, and raises ``CancelRequestedError``
    between calls once cancellation was requested.
    """

    limits: ExecutionLimits
    collector: RunEventCollector
    cancel_flag: asyncio.Event
    host_stream: ManagedModelStream
    model_calls: int = 0
    tool_calls_executed: int = 0
    usage_log: list[dict[str, int]] = field(default_factory=list)
    bound_tool_names: list[list[str]] = field(default_factory=list)

    def as_callback(self) -> ManagedModelStream:
        """Return the wrapped stream callback for the managed model."""

        async def stream(messages: list[dict[str, Any]], config: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
            self.before_call()
            bound = [entry["function"]["name"] for entry in config.get("tools") or []]
            self.bound_tool_names.append(bound)
            async with open_managed_stream(self.host_stream, messages, config) as internal_stream:
                async for chunk in internal_stream:
                    usage = chunk.get("usage")
                    if isinstance(usage, dict) and (tokens := to_usage_metadata(usage)) is not None:
                        self.usage_log.append(tokens)
                        self.collector.emit(usage_event(usage))
                    yield chunk

        return stream

    def before_call(self) -> None:
        """Pre-call gate: cancellation first, then the call budget."""
        if self.cancel_flag.is_set():
            raise CancelRequestedError("run cancellation was requested")
        if self.model_calls >= self.limits.max_model_calls:
            raise ModelCallLimitError(
                f"model call budget exhausted: limit is {self.limits.max_model_calls} calls per run"
            )
        self.model_calls += 1

    def before_tool(self) -> None:
        """Gate each host tool dispatch on the cancellation state."""
        if self.cancel_flag.is_set():
            raise CancelRequestedError("run cancellation was requested")
        self.tool_calls_executed += 1

    def aggregated_usage(self) -> dict[str, int] | None:
        """Sum recorded per-call usage into one run-level figure."""
        if not self.usage_log:
            return None
        return {
            "prompt_tokens": sum(entry["input_tokens"] for entry in self.usage_log),
            "completion_tokens": sum(entry["output_tokens"] for entry in self.usage_log),
            "total_tokens": sum(entry["total_tokens"] for entry in self.usage_log),
            "model_calls": len(self.usage_log),
        }


class RunHandle:
    """Live control surface for one adapter run."""

    def __init__(self, run_id: str, collector: RunEventCollector, recorder: _RunModelRecorder) -> None:
        self.run_id = run_id
        self._collector = collector
        self._recorder = recorder
        self._cancel_flag = recorder.cancel_flag
        self._task: asyncio.Task[RunResult] | None = None
        self._started = False

    def cancel(self) -> bool:
        """Request cooperative cancellation; returns ``False`` when already terminal."""
        if self._task is None or self._task.done() or self._cancel_flag.is_set():
            return False
        self._cancel_flag.set()
        if self._started:
            self._task.cancel()
        return True

    def listen(self) -> AsyncGenerator[dict[str, Any], None]:
        """Async-iterate live events until the run's terminal sentinel."""
        return self._iter_events()

    @property
    def events(self) -> tuple[dict[str, Any], ...]:
        """All events recorded so far."""
        return tuple(deepcopy(self._collector.events))

    @property
    def model_calls(self) -> int:
        """Model calls made so far."""
        return self._recorder.model_calls

    @property
    def usage(self) -> dict[str, int] | None:
        """Aggregated usage so far."""
        return self._recorder.aggregated_usage()

    async def wait(self) -> RunResult:
        """Await the terminal result."""
        if self._task is None:
            raise RuntimeError("run was not started")
        return await asyncio.shield(self._task)

    async def _iter_events(self) -> AsyncGenerator[dict[str, Any], None]:
        queue = self._collector.listen()
        try:
            while True:
                item = await queue.get()
                if item is None:
                    return
                yield item
        finally:
            self._collector.unsubscribe(queue)


_HARNESS_PROFILE_REGISTERED = False


def _ensure_harness_profile() -> None:
    """Register the Hecate harness profile exactly once.

    The profile disables the auto-added general-purpose subagent so the
    harness exposes no ``task`` delegation tool; cross-agent delegation stays
    a platform-governed capability (M2-T1b and beyond).
    """
    global _HARNESS_PROFILE_REGISTERED
    if _HARNESS_PROFILE_REGISTERED:
        return
    register_harness_profile(
        "hecate_managed",
        HarnessProfile(general_purpose_subagent=GeneralPurposeSubagentProfile(enabled=False)),
    )
    _HARNESS_PROFILE_REGISTERED = True


def _tool_error_content(exc: Exception, request: ToolCallRequest) -> str:
    """Surface a controlled tool failure to the model as an error tool result.

    The executor is host-trusted code, so the error text can carry its
    semantics; the harness never sees stack traces or internal frames.
    """
    name = ""
    try:
        call = getattr(request, "tool_call", None)
        name = str(call.get("name") or "") if isinstance(call, dict) else ""
    except Exception:  # noqa: BLE001 — error reporting must never raise
        name = ""
    return f"tool {name or 'unknown'} failed: {type(exc).__name__}: {exc}"


class _IsolatedFilesystemMiddleware(FilesystemMiddleware):
    """Thread-scoped virtual filesystem with a restricted tool allowlist.

    Files live in graph state (``StateBackend``): the host filesystem, shell
    execution, and network access stay unreachable. With an empty allowlist
    the middleware exposes no tools at all while remaining in the stack as
    the required scaffolding for large-result offload.

    The class ``name`` is kept at ``"FilesystemMiddleware"`` so the Deep
    Agents assembly treats this instance as the in-place replacement of the
    built-in middleware instead of adding a second entry.
    """

    @property
    def name(self) -> str:  # noqa: D102 — matches the replaced built-in
        return "FilesystemMiddleware"

    def __init__(self, enabled_tools: list[FsToolName] | None) -> None:
        super().__init__(backend=StateBackend(), tools=enabled_tools if enabled_tools else ["read_file"])
        if not enabled_tools:
            self.tools = []


class DeepAgentsAdapter:
    """Run autonomous tasks on the Deep Agents harness under host control."""

    def __init__(
        self,
        *,
        managed_stream: ManagedModelStream,
        model_config: dict[str, Any] | None = None,
        tool_bridge: ToolBridge | None = None,
        system_prompt: str = "You are a helpful assistant.",
        limits: ExecutionLimits | None = None,
        thread_files: bool = False,
        compaction: CompactionOptions | None = None,
        agent_name: str = "hecate-deep-agent",
    ) -> None:
        """Store host-injected capabilities; nothing heavy is built here.

        Args:
            managed_stream: Host callback producing structured model streams.
            tool_bridge: Authorized tool definitions plus controlled executor.
            system_prompt: Host-authored instructions for the harness.
            limits: Model call, recursion, and wall-clock bounds.
            thread_files: Expose read/write file tools scoped to the run's
                graph state (never the host filesystem).
            compaction: When set, summarize long conversations through the
                same managed model path.
            agent_name: Harness graph name for diagnostics.
        """
        self._managed_stream = managed_stream
        self._model_config = deepcopy(model_config) if model_config is not None else {}
        self._tool_bridge = tool_bridge
        self._system_prompt = system_prompt
        self._limits = limits or ExecutionLimits()
        if thread_files and tool_bridge and tool_bridge.allowed_names.intersection(_THREAD_FILE_TOOLS):
            raise ValueError("host tool names collide with enabled thread-file tools")
        self._thread_files = thread_files
        self._compaction = compaction
        self._agent_name = agent_name
        _ensure_harness_profile()

    @property
    def effective_tool_names(self) -> list[str]:
        """Tool names exposed to the model: host tools plus optional file tools."""
        names = list(self._tool_bridge.allowed_names) if self._tool_bridge else []
        if self._thread_files:
            names.extend(_THREAD_FILE_TOOLS)
        return sorted(set(names))

    def start(self, messages: list[dict[str, Any]], *, run_id: str | None = None) -> RunHandle:
        """Begin one run on the caller's event loop."""
        resolved_id = run_id or f"dar-{uuid.uuid4()}"
        collector = RunEventCollector()
        recorder = _RunModelRecorder(
            limits=self._limits, collector=collector, cancel_flag=asyncio.Event(), host_stream=self._managed_stream
        )
        handle = RunHandle(resolved_id, collector, recorder)
        loop = asyncio.get_running_loop()
        handle._task = loop.create_task(self._execute(handle, deepcopy(messages)))
        return handle

    async def run(self, messages: list[dict[str, Any]], *, run_id: str | None = None) -> RunResult:
        """Execute one run to its terminal state."""
        handle = self.start(messages, run_id=run_id)
        try:
            return await handle.wait()
        except asyncio.CancelledError:
            handle.cancel()
            await handle.wait()
            raise

    async def stream(
        self, messages: list[dict[str, Any]], *, run_id: str | None = None
    ) -> AsyncGenerator[dict[str, Any], None]:
        """Execute one run while yielding live events, ending with ``run_result``."""
        handle = self.start(messages, run_id=run_id)
        try:
            async with aclosing(handle.listen()) as events:
                async for event in events:
                    yield event
        finally:
            handle.cancel()
            await handle.wait()

    # --- execution -------------------------------------------------------------------

    async def _execute(self, handle: RunHandle, messages: list[dict[str, Any]]) -> RunResult:
        collector = handle._collector
        recorder = handle._recorder
        handle._started = True
        if recorder.cancel_flag.is_set():
            return self._finalize(handle, CANCELLED, collector, recorder, error="cancelled by host request")
        try:
            conversation = to_langchain_messages(messages)
            with tracing_context(enabled=False, parent=False):
                agent = self._build_agent(recorder)
                return await self._drive(handle, agent, conversation)
        except Exception as error:  # noqa: BLE001 - input and configuration failures are terminal outcomes
            return self._finalize(handle, FAILED, collector, recorder, error=str(error))

    async def _drive(self, handle: RunHandle, agent: Any, conversation: list[Any]) -> RunResult:
        collector = handle._collector
        recorder = handle._recorder
        config = {
            "recursion_limit": self._limits.recursion_limit,
            "configurable": {"thread_id": handle.run_id},
        }
        proposal_seen: set[str] = set()
        last_model_message: AIMessage | None = None
        timeout = self._limits.timeout_seconds
        try:
            async with asyncio.timeout(timeout):
                async with aclosing(
                    agent.astream({"messages": conversation}, config, stream_mode=_RUN_EVENTS_MODES)
                ) as stream:
                    async for mode, payload in stream:
                        if mode == "messages":
                            chunk = payload[0] if isinstance(payload, tuple) else payload
                            text = self._chunk_text(chunk)
                            if text:
                                collector.emit(text_delta_event(text))
                            continue
                        for node_update in self._update_messages(payload):
                            if isinstance(node_update, AIMessage):
                                if node_update.tool_calls:
                                    event = tool_proposal_event(
                                        [
                                            {
                                                "id": call.get("id") or "",
                                                "function": {
                                                    "name": call.get("name") or "",
                                                    "arguments": json_dumps(call.get("args") or {}),
                                                },
                                            }
                                            for call in node_update.tool_calls
                                        ]
                                    )
                                    if event is not None:
                                        fresh = [call for call in event["calls"] if call["id"] not in proposal_seen]
                                        proposal_seen.update(call["id"] for call in event["calls"])
                                        if fresh:
                                            collector.emit({**event, "calls": fresh})
                                last_model_message = node_update
                            elif isinstance(node_update, ToolMessage):
                                event = tool_result_event(node_update)
                                if event is not None:
                                    collector.emit(event)
        except CancelRequestedError:
            return self._finalize(handle, CANCELLED, collector, recorder, error="cancelled by host request")
        except asyncio.CancelledError:
            return self._finalize(handle, CANCELLED, collector, recorder, error="cancelled by host request")
        except TimeoutError:
            return self._finalize(handle, FAILED, collector, recorder, error="execution timed out")
        except (ModelCallLimitError, ManagedModelError, GraphRecursionError) as error:
            return self._finalize(handle, FAILED, collector, recorder, error=str(error))
        except Exception as error:  # noqa: BLE001 — any harness failure is a run fact
            return self._finalize(handle, FAILED, collector, recorder, error=f"{type(error).__name__}: {error}")
        if recorder.cancel_flag.is_set():
            return self._finalize(handle, CANCELLED, collector, recorder, error="cancelled by host request")
        final_text = final_text_of([last_model_message] if last_model_message is not None else [])
        if final_text is None:
            return self._finalize(handle, FAILED, collector, recorder, error="model returned no final assistant reply")
        return self._finalize(handle, SUCCEEDED, collector, recorder, final_text=final_text)

    def _build_agent(self, recorder: _RunModelRecorder) -> Any:
        """Assemble one isolated Deep Agents graph for a single run."""
        model = HecateManagedChatModel(
            model_id="hecate-managed",
            stream_callback=recorder.as_callback(),
            invoke_config=deepcopy(self._model_config),
        )
        tools = (
            list(self._tool_bridge.langchain_tools(before_execute=recorder.before_tool)) if self._tool_bridge else []
        )
        fs_tools = list(_THREAD_FILE_TOOLS) if self._thread_files else None
        middleware: list[Any] = [
            _IsolatedFilesystemMiddleware(fs_tools),
            ToolErrorMiddleware(on_error=_tool_error_content),
        ]
        if self._compaction is not None:
            middleware.append(
                SummarizationMiddleware(
                    model,
                    trigger=("messages", self._compaction.trigger_messages),
                    keep=("messages", max(self._compaction.keep_messages, 2)),
                )
            )
        return create_deep_agent(
            model,
            tools=tools,
            system_prompt=self._system_prompt,
            middleware=middleware,
            name=self._agent_name,
        )

    # --- helpers ---------------------------------------------------------------------

    @staticmethod
    def _chunk_text(chunk: Any) -> str:
        content = getattr(chunk, "content", None)
        if isinstance(chunk, AIMessageChunk) and isinstance(content, str) and content:
            return content
        return ""

    @staticmethod
    def _update_messages(payload: Any) -> list[Any]:
        if not isinstance(payload, dict):
            return []
        messages: list[Any] = []
        for update in payload.values():
            if isinstance(update, dict) and isinstance(update.get("messages"), list):
                messages.extend(update["messages"])
        return messages

    def _finalize(
        self,
        handle: RunHandle,
        status: str,
        collector: RunEventCollector,
        recorder: _RunModelRecorder,
        *,
        final_text: str | None = None,
        error: str | None = None,
    ) -> RunResult:
        collector.emit(
            {
                "type": "run_result",
                "status": status,
                "final_text": final_text,
                "error": error,
            }
        )
        collector.close()
        return RunResult(
            run_id=handle.run_id,
            status=status,
            final_text=final_text,
            usage=recorder.aggregated_usage(),
            model_calls=recorder.model_calls,
            tool_calls_executed=recorder.tool_calls_executed,
            error=error,
            events=tuple(collector.events),
        )


def json_dumps(value: Any) -> str:
    """Serialize tool arguments back to the platform JSON string form."""
    import json

    return json.dumps(value, ensure_ascii=False)
