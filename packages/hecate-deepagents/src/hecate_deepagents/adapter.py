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
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import aclosing
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any

from deepagents import GeneralPurposeSubagentProfile, HarnessProfile, create_deep_agent, register_harness_profile
from deepagents.backends import StateBackend
from deepagents.middleware.filesystem import FilesystemMiddleware, FsToolName
from hecate_runtime.harness_checkpoint import HarnessCheckpointStore
from hecate_runtime.no_progress import NoProgressLimitError
from langchain.agents.middleware import SummarizationMiddleware, ToolErrorMiddleware
from langchain.agents.middleware.types import ToolCallRequest
from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage
from langchain_core.runnables import RunnableConfig
from langgraph.errors import GraphRecursionError
from langsmith import tracing_context

from hecate_deepagents.checkpoint import (
    CheckpointBindingConflictError,
    CheckpointCorruptError,
    CheckpointStoreUnavailableError,
    HecateCheckpointSaver,
)
from hecate_deepagents.events import (
    RunEventCollector,
    final_text_of,
    text_delta_event,
    tool_proposal_event,
    tool_result_event,
    usage_event,
)
from hecate_deepagents.messages import to_langchain_messages, to_platform_messages, to_usage_metadata
from hecate_deepagents.model import (
    CancelRequestedError,
    HecateManagedChatModel,
    ManagedModelError,
    ManagedModelStream,
    ModelAdmissionRefusedError,
    open_managed_stream,
)
from hecate_deepagents.recovery import HarnessBinding, canonical_config_digest, persistable_config_facts
from hecate_deepagents.tools import (
    ExecutionLeaseLostError,
    GovernedToolMiddleware,
    HarnessPauseRequested,
    OutcomeUnknownBlockError,
    ToolBridge,
    ToolProposal,
)

SUCCEEDED = "succeeded"
FAILED = "failed"
CANCELLED = "cancelled"
PAUSED = "paused"
STOPPED = "stopped"

_RUN_EVENTS_MODES = ["messages", "updates"]
_INPUT_MESSAGE_ID = "hecate-input-revision:"
_THREAD_FILE_TOOLS: tuple[FsToolName, ...] = ("ls", "read_file", "write_file", "edit_file", "glob", "grep")


class ModelCallLimitError(RuntimeError):
    """The run exceeded its host-declared model call budget."""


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
    wait: dict[str, Any] | None = None
    """Durable wait payload when ``status`` is ``paused`` (host persists it)."""
    binding_digest: str | None = None
    """Frozen run binding digest (durable mode) for resume validation."""
    no_progress: dict[str, Any] | None = None
    admission_refused: bool = False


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
    observation_check: Callable[[], Awaitable[None]] | None = None
    model_calls: int = 0
    tool_calls_executed: int = 0
    usage_log: list[dict[str, int]] = field(default_factory=list)
    bound_tool_names: list[list[str]] = field(default_factory=list)

    def as_callback(self) -> ManagedModelStream:
        """Return the wrapped stream callback for the managed model."""

        async def stream(messages: list[dict[str, Any]], config: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
            if self.observation_check is not None and not self.cancel_flag.is_set():
                await self.observation_check()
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
        checkpoint_store: HarnessCheckpointStore | None = None,
        gateway: Any | None = None,
        agent_version: str = "unversioned",
        lease: Any | None = None,
        offload_sink: Any | None = None,
        synchronous_checkpoints: bool = False,
        observation_check: Callable[[], Awaitable[None]] | None = None,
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
            checkpoint_store: Durable harness checkpoint store (plan §6.2);
                when set, runs persist resumable reasoning checkpoints under
                a frozen binding digest.
            synchronous_checkpoints: Commit each previous step before the next
                step when the host uses checkpointed messages as decision facts.
            gateway: Governed action gateway (plan §6.3); when set, tool
                calls commit through accepted decisions and the ledger
                before dispatch.
            agent_version: Host-declared agent release version frozen into
                the binding (plan §6.1).
            lease: The worker dispatch fence (duck-typed LeaseFence); when
                set, checkpoint writes present it for in-transaction
                validation and epoch flooring.
            offload_sink: Host callable ``(tool, arguments, content) ->
                content`` applied to succeeded governed results before they
                enter context/checkpoints (oversized results become
                controlled references).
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
        self._checkpoint_store = checkpoint_store
        self._synchronous_checkpoints = synchronous_checkpoints
        self._observation_check = observation_check
        self._gateway = gateway
        self._agent_version = agent_version
        self._lease = lease
        self._offload_sink = offload_sink
        self._last_governed_middleware: GovernedToolMiddleware | None = None
        _ensure_harness_profile()

    @property
    def effective_tool_names(self) -> list[str]:
        """Tool names exposed to the model: host tools plus optional file tools."""
        names = list(self._tool_bridge.allowed_names) if self._tool_bridge else []
        if self._thread_files:
            names.extend(_THREAD_FILE_TOOLS)
        return sorted(set(names))

    def binding_for(self, thread_ref: str) -> HarnessBinding:
        """Freeze the run binding for one thread (plan §6.1)."""
        compaction = (
            {"trigger_messages": self._compaction.trigger_messages, "keep_messages": self._compaction.keep_messages}
            if self._compaction is not None
            else {}
        )
        facts = persistable_config_facts(
            model_config=self._model_config,
            tool_names=self.effective_tool_names,
            system_prompt=self._system_prompt,
            limits={
                "max_model_calls": self._limits.max_model_calls,
                "recursion_limit": self._limits.recursion_limit,
                "timeout_seconds": self._limits.timeout_seconds,
            },
            thread_files=self._thread_files,
            compaction=compaction,
        )
        return HarnessBinding(
            thread_ref=thread_ref,
            harness_sdk_version=_deepagents_version(),
            agent_version=self._agent_version,
            config_digest=canonical_config_digest(facts),
            tool_names=tuple(self.effective_tool_names),
            compaction=compaction,
            model_ref=str(self._model_config.get("model", "")),
            limits=facts["limits"],
        )

    def start(
        self,
        messages: list[dict[str, Any]] | None,
        *,
        run_id: str | None = None,
        resume: bool = False,
        input_revision_id: str | None = None,
        input_revision_ids: dict[int, str] | None = None,
    ) -> RunHandle:
        """Begin one run on the caller's event loop.

        ``resume=True`` continues an existing durable reasoning session
        (``run_id`` is the original thread ref) from its persisted
        checkpoint with ``None`` input — the initial user message and
        historical tool results are never re-submitted (plan §6.2 req 8).
        Pass a host-issued ``input_revision_id`` for a durable supplement,
        or ``input_revision_ids`` to associate selected zero-based message
        positions with independent revisions. Both forms work on a fresh
        or resumed durable thread, recording the IDs in its checkpoint.
        """
        if input_revision_id is not None and input_revision_ids is not None:
            raise ValueError("choose one input revision form")
        if (input_revision_id is not None or input_revision_ids is not None) and (
            not messages or not run_id or self._checkpoint_store is None
        ):
            raise ValueError("an input revision requires nonempty messages, a run id and a checkpoint store")
        revision_ids = dict(input_revision_ids or {})
        if input_revision_id is not None:
            revision_ids = dict.fromkeys(range(len(messages or [])), input_revision_id)
        if any(
            type(index) is not int or index < 0 or index >= len(messages or []) or not revision
            for index, revision in revision_ids.items()
        ):
            raise ValueError("input revisions require valid message positions and nonempty revision IDs")
        if resume and self._checkpoint_store is None:
            raise ValueError("resume requires a checkpoint_store (durable mode)")
        resolved_id = run_id or f"dar-{uuid.uuid4()}"
        collector = RunEventCollector()
        recorder = _RunModelRecorder(
            limits=self._limits,
            collector=collector,
            cancel_flag=asyncio.Event(),
            host_stream=self._managed_stream,
            observation_check=self._observation_check,
        )
        handle = RunHandle(resolved_id, collector, recorder)
        loop = asyncio.get_running_loop()
        handle._task = loop.create_task(
            self._execute(handle, deepcopy(messages), resume=resume, input_revision_ids=revision_ids)
        )
        return handle

    async def run(
        self,
        messages: list[dict[str, Any]] | None,
        *,
        run_id: str | None = None,
        resume: bool = False,
    ) -> RunResult:
        """Execute one run to its terminal state."""
        handle = self.start(messages, run_id=run_id, resume=resume)
        try:
            return await handle.wait()
        except asyncio.CancelledError:
            handle.cancel()
            await handle.wait()
            raise

    async def stream(
        self,
        messages: list[dict[str, Any]] | None,
        *,
        run_id: str | None = None,
        resume: bool = False,
    ) -> AsyncGenerator[dict[str, Any], None]:
        """Execute one run while yielding live events, ending with ``run_result``."""
        handle = self.start(messages, run_id=run_id, resume=resume)
        try:
            async with aclosing(handle.listen()) as events:
                async for event in events:
                    yield event
        finally:
            handle.cancel()
            await handle.wait()

    # --- execution -------------------------------------------------------------------

    async def checkpoint_has_input_revision(
        self, run_id: str, revision_id: str, *, expected_messages: list[dict[str, Any]] | None = None
    ) -> bool:
        """Verify the durable host input id and, when supplied, its complete message contents."""
        prefix = f"{_INPUT_MESSAGE_ID}{revision_id}:"
        expected = (
            {f"{prefix}{index}": message for index, message in enumerate(to_langchain_messages(expected_messages))}
            if expected_messages is not None
            else None
        )
        seen = set()
        async for message in self._checkpoint_messages(run_id):
            message_id = str(getattr(message, "id", ""))
            if not message_id.startswith(prefix):
                continue
            if expected is None:
                return True
            original = expected.get(message_id)
            if original is None or type(message) is not type(original) or message.content != original.content:
                return False
            seen.add(message_id)
        return bool(expected and seen == set(expected))

    async def checkpoint_model_messages(self, run_id: str) -> list[dict[str, Any]]:
        """Read the latest graph conversation without running or advancing the model."""
        if self._checkpoint_store is None:
            raise ValueError("a correction preview requires a durable checkpoint")
        recorder = _RunModelRecorder(
            limits=self._limits,
            collector=RunEventCollector(),
            cancel_flag=asyncio.Event(),
            host_stream=self._managed_stream,
        )
        agent = self._build_agent(recorder, self.binding_for(run_id))
        state = await agent.aget_state({"configurable": {"thread_id": run_id}})
        messages = list((state.values or {}).get("messages") or [])
        if not messages:
            raise ValueError("the correction checkpoint has no conversation")
        return [
            {"role": "system", "content": self._system_prompt},
            *to_platform_messages(messages, include_metadata=False),
        ]

    async def checkpoint_tool_results(self, run_id: str) -> dict[tuple[str, str], set[str]]:
        """Return successful, textual tool messages from the durable thread history."""
        results: dict[tuple[str, str], set[str]] = {}
        async for message in self._checkpoint_messages(run_id):
            if (
                isinstance(message, ToolMessage)
                and message.status == "success"
                and isinstance(message.content, str)
                and not str(message.id or "").startswith(_INPUT_MESSAGE_ID)
            ):
                results.setdefault((message.tool_call_id, message.name or ""), set()).add(message.content)
        return results

    async def checkpoint_has_tool_calls(
        self, run_id: str, call_ids: set[str], *, message_id: str | None = None
    ) -> bool:
        """Verify that one durable model message contains the accepted tool calls."""
        async for message in self._checkpoint_messages(run_id):
            if (
                isinstance(message, AIMessage)
                and (message_id is None or message.id == message_id)
                and call_ids.issubset(call.get("id") or "" for call in message.tool_calls)
            ):
                return True
        return False

    async def _checkpoint_messages(self, run_id: str) -> AsyncIterator[Any]:
        if self._checkpoint_store is None:
            raise ValueError("durable message recovery requires a checkpoint_store")
        binding = self.binding_for(run_id)
        saver = HecateCheckpointSaver(self._checkpoint_store, binding_digest=binding.binding_digest)
        config: RunnableConfig | None = {"configurable": {"thread_id": run_id}}
        seen: set[str] = set()
        while config is not None:
            checkpoint = await saver.aget_tuple(config)
            if checkpoint is None or checkpoint.checkpoint["id"] in seen:
                raise CheckpointCorruptError("durable message recovery could not verify the checkpoint chain")
            seen.add(checkpoint.checkpoint["id"])
            # LangGraph persists message deltas as task writes. An input can
            # also be durable in the start channel before the task applies it.
            values = checkpoint.checkpoint["channel_values"]
            messages = list(values.get("messages") or ())
            start = values.get("__start__")
            if isinstance(start, dict):
                messages.extend(start.get("messages") or ())
            for _, channel, value in checkpoint.pending_writes or ():
                if channel == "messages":
                    messages.extend(value if isinstance(value, (list, tuple)) else [value])
            for message in messages:
                yield message
            config = checkpoint.parent_config

    async def checkpoint_exists(self, run_id: str) -> bool:
        """Whether this thread has a durable checkpoint to resume from.

        A worker that died before its first checkpoint left no thread
        state: the takeover restarts the frozen input on the SAME run
        identity instead of resuming an empty conversation.
        """
        if self._checkpoint_store is None:
            return False
        binding = self.binding_for(run_id)
        saver = HecateCheckpointSaver(self._checkpoint_store, binding_digest=binding.binding_digest)
        config: RunnableConfig | None = {"configurable": {"thread_id": run_id}}
        return await saver.aget_tuple(config) is not None

    async def _execute(
        self,
        handle: RunHandle,
        messages: list[dict[str, Any]] | None,
        *,
        resume: bool = False,
        input_revision_ids: dict[int, str] | None = None,
    ) -> RunResult:
        collector = handle._collector
        recorder = handle._recorder
        handle._started = True
        if recorder.cancel_flag.is_set():
            return self._finalize(handle, CANCELLED, collector, recorder, error="cancelled by host request")
        binding = None
        if self._checkpoint_store is not None:
            binding = self.binding_for(handle.run_id)
        try:
            # Resume normally continues with ``None`` input; a non-empty
            # message list on a resume is the durable input revision
            # (补件) — appended after the checkpointed history.
            conversation = to_langchain_messages(messages) if messages else (None if resume else [])
            if conversation:
                for index, revision_id in (input_revision_ids or {}).items():
                    conversation[index].id = f"{_INPUT_MESSAGE_ID}{revision_id}:{index}"
            with tracing_context(enabled=False, parent=False):
                agent = self._build_agent(recorder, binding)
                return await self._drive(handle, agent, conversation, binding=binding, resume=resume)
        except asyncio.CancelledError:
            return self._finalize(
                handle, CANCELLED, collector, recorder, error="cancelled by host request", binding=binding
            )
        except Exception as error:  # noqa: BLE001 - input and configuration failures are terminal outcomes
            return self._finalize(handle, FAILED, collector, recorder, error=str(error), binding=binding)

    async def _drive(
        self,
        handle: RunHandle,
        agent: Any,
        conversation: list[Any] | None,
        *,
        binding: HarnessBinding | None = None,
        resume: bool = False,
    ) -> RunResult:
        collector = handle._collector
        recorder = handle._recorder
        config = {
            "recursion_limit": self._limits.recursion_limit,
            "configurable": {"thread_id": handle.run_id},
        }
        governed: GovernedToolMiddleware | None = None
        checkpointed_proposal: AIMessage | None = None
        if self._gateway is not None:
            governed = self._governed_middleware()
            if governed is None:
                return self._finalize(
                    handle, FAILED, collector, recorder, error="governed middleware missing", binding=binding
                )
            if resume and await governed.recover_on_resume() is not None:
                snapshot = await agent.aget_state(config)
                history = (snapshot.values or {}).get("messages") or []
                if history and isinstance(history[-1], AIMessage) and history[-1].tool_calls:
                    checkpointed_proposal = history[-1]
        proposal_seen: set[str] = set()
        last_model_message: AIMessage | None = None
        timeout = self._limits.timeout_seconds
        try:
            async with asyncio.timeout(timeout):
                async with aclosing(
                    agent.astream(
                        {"messages": conversation} if conversation is not None else None,
                        config,
                        stream_mode=_RUN_EVENTS_MODES,
                        # A governed decision can pin source messages from the previous
                        # step; its checkpoint must be committed before the next step.
                        durability="sync" if self._synchronous_checkpoints else None,
                    )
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
                                    is_checkpoint_replay = (
                                        checkpointed_proposal is not None
                                        and node_update.id is not None
                                        and node_update.id == checkpointed_proposal.id
                                        and node_update.tool_calls == checkpointed_proposal.tool_calls
                                    )
                                    if governed is not None and not is_checkpoint_replay:
                                        # Commit the whole proposal batch BEFORE
                                        # the tools node runs — the first external
                                        # side effect of this turn must happen
                                        # after the decision is durable (§6.3).
                                        proposals = [
                                            ToolProposal(
                                                call_id=str(call.get("id") or ""),
                                                name=str(call.get("name") or ""),
                                                arguments=dict(call.get("args") or {}),
                                                message_id=node_update.id,
                                            )
                                            for call in node_update.tool_calls
                                        ]
                                        await governed.register_proposals(proposals)
                                    checkpointed_proposal = None
                                last_model_message = node_update
                            elif isinstance(node_update, ToolMessage):
                                event = tool_result_event(node_update)
                                if event is not None:
                                    collector.emit(event)
        except CancelRequestedError:
            return self._finalize(
                handle, CANCELLED, collector, recorder, error="cancelled by host request", binding=binding
            )
        except asyncio.CancelledError:
            return self._finalize(
                handle, CANCELLED, collector, recorder, error="cancelled by host request", binding=binding
            )
        except HarnessPauseRequested as pause:
            return self._finalize(handle, PAUSED, collector, recorder, wait=dict(pause.wait), binding=binding)
        except ExecutionLeaseLostError as lost:
            return self._finalize(
                handle, STOPPED, collector, recorder, error=f"stopped: {lost.detail}", binding=binding
            )
        except OutcomeUnknownBlockError as blocked:
            return self._finalize(
                handle, STOPPED, collector, recorder, error=f"stopped: {blocked.detail}", binding=binding
            )
        except TimeoutError:
            return self._finalize(handle, FAILED, collector, recorder, error="execution timed out", binding=binding)
        except NoProgressLimitError as error:
            return self._finalize(
                handle, FAILED, collector, recorder, error=str(error), binding=binding, no_progress=error.evidence
            )
        except ModelAdmissionRefusedError as error:
            return self._finalize(
                handle, FAILED, collector, recorder, error=str(error), binding=binding, admission_refused=True
            )
        except (ModelCallLimitError, ManagedModelError, GraphRecursionError) as error:
            return self._finalize(handle, FAILED, collector, recorder, error=str(error), binding=binding)
        except (CheckpointCorruptError, CheckpointBindingConflictError) as error:
            # A stored checkpoint this build cannot safely reuse: refuse the
            # dangerous recovery instead of silently restarting (§6.2).
            return self._finalize(
                handle, STOPPED, collector, recorder, error=f"checkpoint unusable: {error}", binding=binding
            )
        except CheckpointStoreUnavailableError as error:
            return self._finalize(
                handle, STOPPED, collector, recorder, error=f"checkpoint store unavailable: {error}", binding=binding
            )
        except Exception as error:  # noqa: BLE001 — any harness failure is a run fact
            return self._finalize(
                handle, FAILED, collector, recorder, error=f"{type(error).__name__}: {error}", binding=binding
            )
        if recorder.cancel_flag.is_set():
            return self._finalize(
                handle, CANCELLED, collector, recorder, error="cancelled by host request", binding=binding
            )
        final_text = final_text_of([last_model_message] if last_model_message is not None else [])
        if final_text is None and resume:
            # A resume that completes without new model activity ends on the
            # checkpointed conversation — its own final answer is the result.
            try:
                state = await agent.aget_state(config)
                final_text = final_text_of(list((state.values or {}).get("messages") or []))
            except Exception:  # noqa: BLE001 — a state read failure stays a failure below
                final_text = None
        if final_text is None:
            return self._finalize(
                handle, FAILED, collector, recorder, error="model returned no final assistant reply", binding=binding
            )
        return self._finalize(handle, SUCCEEDED, collector, recorder, final_text=final_text, binding=binding)

    def _build_agent(self, recorder: _RunModelRecorder, binding: HarnessBinding | None = None) -> Any:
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
            ToolErrorMiddleware(on_error=self._tool_error_gate),
        ]
        if self._gateway is not None:
            governed = GovernedToolMiddleware(self._gateway, offload_sink=self._offload_sink)
            self._last_governed_middleware = governed
            middleware.append(governed)
        if self._compaction is not None:
            middleware.append(
                SummarizationMiddleware(
                    model,
                    trigger=("messages", self._compaction.trigger_messages),
                    keep=("messages", max(self._compaction.keep_messages, 2)),
                )
            )
        checkpointer = None
        if self._checkpoint_store is not None:
            if binding is None:  # pragma: no cover — _execute always freezes a binding in durable mode
                raise ValueError("durable checkpoint mode requires a frozen run binding")
            checkpointer = HecateCheckpointSaver(
                self._checkpoint_store, binding_digest=binding.binding_digest, lease=self._lease
            )
        return create_deep_agent(
            model,
            tools=tools,
            system_prompt=self._system_prompt,
            middleware=middleware,
            checkpointer=checkpointer,
            name=self._agent_name,
        )

    @staticmethod
    def _tool_error_gate(exc: Exception, request: ToolCallRequest) -> str | None:
        """Convert governed failures to tool errors; let control states pass.

        Durable waits, lost leases, unknown outcomes and host-requested
        cancellation must cross the framework error boundary unconverted
        (plan §6.3 tool-error table) — returning ``None`` propagates them
        to the adapter's handlers.
        """
        if isinstance(
            exc, (CancelRequestedError, HarnessPauseRequested, ExecutionLeaseLostError, OutcomeUnknownBlockError)
        ):
            return None
        return _tool_error_content(exc, request)

    def _governed_middleware(self) -> GovernedToolMiddleware | None:
        """The governed middleware instance assembled for the current run."""
        return getattr(self, "_last_governed_middleware", None)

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
        wait: dict[str, Any] | None = None,
        binding: HarnessBinding | None = None,
        no_progress: dict[str, Any] | None = None,
        admission_refused: bool = False,
    ) -> RunResult:
        collector.emit(
            {
                "type": "run_result",
                "status": status,
                "final_text": final_text,
                "error": error,
                **({"wait": deepcopy(wait)} if wait is not None else {}),
                **({"no_progress": deepcopy(no_progress)} if no_progress is not None else {}),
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
            wait=deepcopy(wait),
            binding_digest=binding.binding_digest if binding is not None else None,
            no_progress=deepcopy(no_progress),
            admission_refused=admission_refused,
        )


def _deepagents_version() -> str:
    """The installed Deep Agents SDK version (frozen into run bindings)."""
    from importlib.metadata import version

    try:
        return version("deepagents")
    except Exception:  # pragma: no cover — a missing dist-info must not crash a run
        return "unknown"


def json_dumps(value: Any) -> str:
    """Serialize tool arguments back to the platform JSON string form."""
    import json

    return json.dumps(value, ensure_ascii=False)
