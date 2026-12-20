"""Hecate managed chat model for the Deep Agents harness.

``HecateManagedChatModel`` is a LangChain ``BaseChatModel`` whose every model
call — including reasoning and context compaction — streams
through a host-injected managed callback (the production host binds
``RuntimePort.llm_invoke_structured``). The framework never sees provider
credentials or endpoints: the callback is the only model access path, so
budget reservation, settlement, and provider selection stay with the host.

The host callback contract is one async iterator of structured chunks:

- ``{"content": <text delta>, "tool_calls": None}`` — streamed text,
- ``{"content": None, "tool_calls": None, "usage": {...}}`` — terminal usage,
- ``{"content": None, "tool_calls": [...], "finish_reason": <str|None>}`` —
  final assembled tool calls (OpenAI function format) and end state.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from typing import Any

from hecate_runtime.no_progress import NoProgressLimitError
from langchain_core.callbacks import AsyncCallbackManagerForLLMRun, CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_core.utils.function_calling import convert_to_openai_tool

from hecate_deepagents.messages import MessageConversionError, parse_tool_calls, to_platform_messages, to_usage_metadata
from hecate_deepagents.tools import OutcomeUnknownBlockError, ToolDefinition

ManagedModelStream = Callable[
    [list[dict[str, Any]], dict[str, Any]], AsyncIterator[dict[str, Any]] | Awaitable[AsyncIterator[dict[str, Any]]]
]
"""Host callback producing the structured stream for one model call."""


def _tool_schema(tool: Any) -> dict[str, Any]:
    """Faithful OpenAI schema for a tool: host definitions pass through verbatim."""
    definition = getattr(tool, "definition", None)
    if isinstance(definition, ToolDefinition):
        return definition.to_openai_schema()
    return convert_to_openai_tool(tool)


class CancelRequestedError(RuntimeError):
    """The host requested cancellation before a model call."""


class ModelAdmissionRefusedError(RuntimeError):
    """The host refused a model call before provider dispatch."""


class ManagedModelError(RuntimeError):
    """A managed model call failed or was misconfigured."""


class HecateManagedChatModel(BaseChatModel):
    """Chat model routing every call through the host-managed stream."""

    model_id: str = "hecate-managed"
    stream_callback: Any = None
    invoke_config: dict[str, Any] = {}

    def __init__(self, *, model_id: str, stream_callback: ManagedModelStream, **kwargs: Any) -> None:
        if not callable(stream_callback):
            raise ManagedModelError("stream_callback must be callable")
        kwargs.update({"model_id": model_id, "stream_callback": stream_callback})
        super().__init__(**kwargs)

    @property
    def _llm_type(self) -> str:
        return "hecate-managed"

    @property
    def model_name(self) -> str:
        """Model identifier reported to the harness and tooling."""
        return self.model_id

    def _get_ls_params(self, stop: list[str] | None = None, **kwargs: Any) -> Any:
        """Stable provider identity so Deep Agents resolves our harness profile."""
        from langchain_core.language_models.chat_models import LangSmithParams

        params = LangSmithParams(ls_provider="hecate_managed", ls_model_name=self.model_id)
        if stop is not None:
            params["ls_stop"] = stop
        return params

    def bind_tools(
        self,
        tools: Sequence[Any],
        *,
        tool_choice: Any = None,
        strict: bool | None = None,
        **kwargs: Any,
    ) -> Any:
        """Bind authorized tools as OpenAI function schemas for the host call.

        Controlled tools (carrying a host ``ToolDefinition``) pass their
        declared schema through verbatim; any other tool converts through the
        standard LangChain schema path.
        """
        if tool_choice is not None:
            raise ManagedModelError("tool_choice is not supported by the managed model path")
        schemas = [_tool_schema(tool) for tool in tools]
        return self.bind(tools=schemas, **kwargs)

    # --- generation ----------------------------------------------------------------

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        """Blocking generation; supported only outside a running event loop."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(self._agenerate(messages, stop, run_manager, **kwargs))
        raise ManagedModelError(
            "synchronous model generation inside a running event loop is not supported; "
            "the Deep Agents harness drives async execution paths"
        )

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        """One managed model call aggregated into a final message."""
        content_parts: list[str] = []
        tool_calls: list[dict[str, Any]] = []
        usage: dict[str, Any] | None = None
        finish_reason: str | None = None
        try:
            async with open_managed_stream(
                self.stream_callback, to_platform_messages(messages, include_metadata=False), self._call_config(kwargs)
            ) as stream:
                async for chunk in stream:
                    tool_calls.extend(_complete_tool_calls(chunk))
                    chunk_usage = chunk.get("usage")
                    if isinstance(chunk_usage, dict) and chunk_usage:
                        usage = chunk_usage
                    chunk_finish = chunk.get("finish_reason")
                    if isinstance(chunk_finish, str) and chunk_finish:
                        finish_reason = chunk_finish
                    content = chunk.get("content")
                    if isinstance(content, str) and content:
                        content_parts.append(content)
        except (
            asyncio.CancelledError,
            CancelRequestedError,
            ModelAdmissionRefusedError,
            NoProgressLimitError,
            OutcomeUnknownBlockError,
        ):
            raise
        except Exception as error:
            raise ManagedModelError(f"managed model stream failed: {error}") from error
        message = AIMessage(
            content="".join(content_parts),
            tool_calls=[
                {
                    "name": call["function"]["name"],
                    "args": call["args"],
                    "id": call.get("id") or "",
                    "type": "tool_call",
                }
                for call in tool_calls
            ],
            usage_metadata=to_usage_metadata(usage),
            response_metadata={"finish_reason": finish_reason, "model_name": self.model_id},
            additional_kwargs={"hecate_usage": usage} if usage else {},
        )
        return ChatResult(generations=[ChatGeneration(message=message)])

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        """Stream text deltas, then a terminal chunk with tool calls and usage."""
        config = self._call_config(kwargs)
        platform_messages = to_platform_messages(messages, include_metadata=False)
        tool_calls: list[dict[str, Any]] = []
        usage: dict[str, Any] | None = None
        finish_reason: str | None = None
        try:
            async with open_managed_stream(self.stream_callback, platform_messages, config) as stream:
                async for chunk in stream:
                    tool_calls.extend(_complete_tool_calls(chunk))
                    chunk_usage = chunk.get("usage")
                    if isinstance(chunk_usage, dict) and chunk_usage:
                        usage = chunk_usage
                    chunk_finish = chunk.get("finish_reason")
                    if isinstance(chunk_finish, str) and chunk_finish:
                        finish_reason = chunk_finish
                    content = chunk.get("content")
                    if isinstance(content, str) and content:
                        yield ChatGenerationChunk(
                            message=AIMessageChunk(
                                content=content,
                                response_metadata={"model_name": self.model_id},
                            )
                        )
        except (
            asyncio.CancelledError,
            CancelRequestedError,
            ModelAdmissionRefusedError,
            NoProgressLimitError,
            OutcomeUnknownBlockError,
        ):
            raise
        except Exception as error:
            raise ManagedModelError(f"managed model stream failed: {error}") from error
        final_chunk = ChatGenerationChunk(
            message=AIMessageChunk(
                content="",
                tool_call_chunks=[
                    {
                        "name": call["function"]["name"],
                        "args": call["function"].get("arguments", ""),
                        "id": call.get("id") or "",
                        "index": index,
                        "type": "tool_call_chunk",
                    }
                    for index, call in enumerate(tool_calls)
                ],
                usage_metadata=to_usage_metadata(usage),
                response_metadata={"finish_reason": finish_reason, "model_name": self.model_id},
                additional_kwargs={"hecate_usage": usage} if usage else {},
            )
        )
        if tool_calls or usage or finish_reason:
            yield final_chunk

    # --- helpers -------------------------------------------------------------------

    def _call_config(self, kwargs: dict[str, Any]) -> dict[str, Any]:
        """Build the host call config: model id, tools, and invoke parameters."""
        config = dict(self.invoke_config)
        bound_tools = kwargs.get("tools")
        config["tools"] = list(bound_tools) if bound_tools else None
        return config


@asynccontextmanager
async def open_managed_stream(
    callback: ManagedModelStream,
    messages: list[dict[str, Any]],
    config: dict[str, Any],
) -> AsyncIterator[AsyncIterator[dict[str, Any]]]:
    """Normalize the host callback into an async iterator of structured chunks."""
    outcome = callback(messages, config)
    stream = outcome if isinstance(outcome, AsyncIterator) else await outcome
    try:
        yield stream
    finally:
        close = getattr(stream, "aclose", None)
        if close is not None:
            await close()


def _complete_tool_calls(chunk: dict[str, Any]) -> list[dict[str, Any]]:
    """Validate assembled tool calls before handing them to LangChain."""
    calls = []
    call_ids: set[str] = set()
    try:
        for call in parse_tool_calls(chunk.get("tool_calls")):
            if not call.id:
                raise MessageConversionError("tool call is missing an ID")
            if call.id in call_ids:
                raise MessageConversionError("duplicate tool call ID")
            call_ids.add(call.id)
            args = call.parsed_arguments()
            calls.append(
                {
                    "id": call.id,
                    "function": {"name": call.name, "arguments": call.arguments or "{}"},
                    "args": args,
                }
            )
    except MessageConversionError as error:
        raise ManagedModelError(f"managed model returned malformed tool arguments: {error}") from error
    return calls
