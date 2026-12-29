"""OpenAI-compatible chat completions endpoint.

Implements ``POST /v1/chat/completions`` following the OpenAI Chat Completions API format.
Tool-driven chat executes through the shared platform entry service.
"""

from __future__ import annotations

import inspect
import json
import logging
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from hecate_llm.service import LLMResponse, llm_service
from hecate_runtime.errors import ApprovalWaitSignal, ExecutionStoppedError, MaxSuperstepsError
from hecate_runtime.eventstore import EventStore
from hecate_runtime.session_state import SessionStateStore
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.channel._execution_authority import authorize_http_agent, check_http_authority
from hecate.channel.ai_disclosure import disclose_chat
from hecate.core.auth_context import AuthContext
from hecate.core.composition.entry_assembly import (
    build_tool_registry as _build_tool_registry,
)
from hecate.core.composition.entry_assembly import (
    load_agent_tools as _load_agent_tools,
)
from hecate.core.composition.governance import BudgetRefusedError
from hecate.core.composition.memory_policy import narrowed_tool_names
from hecate.core.composition.principal_identity import AuthorityToolRegistry, ChannelExecutionAuthority
from hecate.core.database import get_db
from hecate.core.deps_event_store import get_event_store
from hecate.core.deps_state_store import get_session_state_store
from hecate.core.deps_workspace import get_auth_context
from hecate.core.output_schema import check_output_schema
from hecate.core.output_schema import schema_feedback as _schema_feedback
from hecate.core.output_schema import strip_markdown_fence as _strip_markdown_fence
from hecate.core.output_schema import validate_output_schema as _validate_output_schema
from hecate.models.agent import AgentModel
from hecate.models.model_provider import ModelProviderModel, ModelRegistryModel

logger = logging.getLogger(__name__)

router = APIRouter()


class ChatMessage(BaseModel):
    """A single message in the conversation."""

    role: str = Field(..., pattern="^(system|user|assistant|tool)$")
    content: str | None = None
    name: str | None = None
    tool_calls: list | None = None
    tool_call_id: str | None = None
    annotations: list[dict[str, Any]] | None = None
    suggested_questions: list[str] | None = None


class ChatStreamOptions(BaseModel):
    """Optional streaming response features."""

    include_usage: bool = False


class ChatCompletionRequest(BaseModel):
    """Request body for chat completions endpoint."""

    model: str
    messages: list[ChatMessage]
    input_artifact_refs: list[dict[str, str]] = Field(default_factory=list)
    stream: bool = False
    stream_options: ChatStreamOptions | None = None
    temperature: float | None = Field(None, ge=0, le=2)
    max_tokens: int | None = Field(None, ge=1)
    tools: list | None = None
    tool_choice: str | dict | None = None
    kb_ids: list[str] | None = None
    session_id: str | None = Field(None, description="Session ID for sequential processing")
    agent_id: str | None = Field(None, description="Agent ID for skill loading")
    generate_opening: bool = Field(default=False, description="Generate opening remarks with starter questions")
    generate_suggestions: bool = Field(default=False, description="Generate follow-up question suggestions")
    output_schema: dict | None = Field(
        default=None,
        description="Optional JSON Schema the final assistant content must satisfy (step5e structured output)",
    )

    @field_validator("input_artifact_refs")
    @classmethod
    def validate_artifact_refs(cls, value: list[dict[str, str]]) -> list[dict[str, str]]:
        """Validate and normalize the structured execution references."""
        from hecate.execution.entry_events import normalize_artifact_refs

        return normalize_artifact_refs(value)

    @field_validator("output_schema")
    @classmethod
    def validate_output_schema(cls, value: dict | None) -> dict | None:
        """Reject malformed schemas before any execution is started."""
        if value is not None:
            check_output_schema(value)
        return value


class ChatCompletionChoice(BaseModel):
    """A single completion choice."""

    index: int = 0
    message: ChatMessage
    finish_reason: str | None = "stop"


class ChatCompletionUsage(BaseModel):
    """Token usage statistics."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


class ChatCompletionResponse(BaseModel):
    """Response body for non-streaming chat completions."""

    id: str = Field(default_factory=lambda: f"chatcmpl-{uuid.uuid4().hex[:12]}")
    object: str = "chat.completion"
    created: int = Field(default_factory=lambda: int(__import__("time").time()))
    model: str
    choices: list[ChatCompletionChoice]
    usage: ChatCompletionUsage = Field(default_factory=ChatCompletionUsage)


class ChatCompletionChunkDelta(BaseModel):
    """Delta for streaming chunks."""

    role: str | None = None
    content: str | None = None


class ChatCompletionChunkChoice(BaseModel):
    """A single chunk choice."""

    index: int = 0
    delta: ChatCompletionChunkDelta
    finish_reason: str | None = None


class ChatCompletionChunk(BaseModel):
    """A single streaming chunk."""

    id: str = Field(default_factory=lambda: f"chatcmpl-{uuid.uuid4().hex[:12]}")
    object: str = "chat.completion.chunk"
    created: int = Field(default_factory=lambda: int(__import__("time").time()))
    model: str
    choices: list[ChatCompletionChunkChoice]


def _messages_to_dicts(messages: list[ChatMessage]) -> list[dict[str, Any]]:
    """Convert Pydantic ChatMessage list to dicts for LiteLLM."""
    result: list[dict[str, Any]] = []
    for m in messages:
        d: dict[str, Any] = {"role": m.role, "content": m.content or ""}
        if m.name:
            d["name"] = m.name
        if m.tool_calls:
            d["tool_calls"] = m.tool_calls
        if m.tool_call_id:
            d["tool_call_id"] = m.tool_call_id
        result.append(d)
    return result


@router.post("/chat/completions", response_model=None)
async def create_chat_completion(
    request: ChatCompletionRequest,
    ctx: Annotated[AuthContext, Depends(get_auth_context)],
    db: Annotated[AsyncSession, Depends(get_db)],
    event_store: Annotated[EventStore, Depends(get_event_store)],
    session_state_store: Annotated[SessionStateStore, Depends(get_session_state_store)],
    http_request: Request,
    http_response: Response,
):
    """Create a chat completion via the unified execution engine.

    Routes all modes through WorkflowExecutionService and PregelRuntime.

    Args:
        request: The chat completion request.
        ctx: The authenticated context.
        db: The async database session.
        event_store: The wired ``EventStore`` singleton (app.state).
        session_state_store: The wired ``SessionStateStore`` singleton (app.state).

    Returns:
        StreamingResponse if stream=True, otherwise ChatCompletionResponse dict.
    """
    from fastapi import HTTPException

    raw_agent = await _load_raw_chat_agent(db, ctx, request.agent_id)
    authority = await authorize_http_agent(db, ctx, raw_agent) if raw_agent is not None else None
    effective_workspace = raw_agent.workspace_id if raw_agent is not None else ctx.workspace_id
    session_id = request.session_id

    # 9.10 wiring: resolve the boot-built DLP scanner (main.py lifespan
    # when DLP_ENABLED) here — the nested helpers don't carry the request.
    dlp_scanner = getattr(http_request.app.state, "dlp_scanner", None)

    if session_id:
        try:
            # Lazy: studio is a sibling domain — cross-domain access is
            # function-level only (no module-level structural coupling).
            from hecate.studio.session_lock import hold_lock_over_stream, session_lock_manager

            # Manual enter/exit instead of ``async with``: for streaming
            # responses the lock must outlive this frame — actual generation
            # happens while the client consumes the body iterator, so the
            # release is bound to the stream's lifetime.
            lock_ctx = session_lock_manager.acquire(session_id)
            lock_info = await lock_ctx.__aenter__()
            try:
                result = await _process_chat(
                    request,
                    db,
                    ctx.user_id,
                    effective_workspace,
                    event_store,
                    session_state_store,
                    dlp_scanner,
                    raw_agent=raw_agent,
                    authority=authority,
                    cancel_check=_disconnect_check(http_request),
                )
            except BaseException:
                await lock_ctx.__aexit__(None, None, None)
                raise
            if isinstance(result, StreamingResponse):
                result.headers["X-Queue-Position"] = str(lock_info["queue_position"])
                result.headers["X-Queue-Wait-Ms"] = str(lock_info["wait_ms"])
                return disclose_chat(hold_lock_over_stream(lock_ctx, result), http_response)
            await lock_ctx.__aexit__(None, None, None)
            return disclose_chat(result, http_response)
        except TimeoutError:
            raise HTTPException(
                status_code=408,
                detail={
                    "error": {
                        "code": "QUEUE_TIMEOUT",
                        "message": "Message timed out waiting in queue. Please try again.",
                        "details": None,
                    }
                },
            ) from None
    else:
        result = await _process_chat(
            request,
            db,
            ctx.user_id,
            effective_workspace,
            event_store,
            session_state_store,
            dlp_scanner,
            raw_agent=raw_agent,
            authority=authority,
            cancel_check=_disconnect_check(http_request),
        )
        return disclose_chat(result, http_response)


async def _load_raw_chat_agent(db: AsyncSession, ctx: AuthContext, agent_id: str | None) -> AgentModel | None:
    """Resolve a raw-request agent within the caller's authorized workspace."""
    if agent_id is None:
        return None
    from fastapi import HTTPException

    try:
        agent_uuid = uuid.UUID(agent_id)
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=404, detail="Agent not found") from exc
    if not ctx.is_system_scope and not ctx.is_workspace_member:
        raise HTTPException(status_code=404, detail="Agent not found")
    query = select(AgentModel).where(AgentModel.id == agent_uuid, ~AgentModel.deleted)
    if not ctx.is_system_scope:
        query = query.where(AgentModel.workspace_id == ctx.workspace_id)
    agent = (await db.execute(query)).scalar_one_or_none()
    if agent is None:
        raise HTTPException(status_code=404, detail="Agent not found")
    return agent


async def _process_chat(
    request: ChatCompletionRequest,
    db: AsyncSession,
    user_id: uuid.UUID,
    workspace_id: uuid.UUID | None = None,
    event_store: EventStore | None = None,
    session_state_store: SessionStateStore | None = None,
    dlp_scanner: Any = None,
    *,
    preloaded_agent: AgentModel | None = None,
    raw_agent: AgentModel | None = None,
    cancel_check: Any | None = None,
    authority: ChannelExecutionAuthority | None = None,
) -> dict | StreamingResponse | JSONResponse:
    """Render terminal conditions consistently on both chat execution paths."""
    if authority is not None:
        await check_http_authority(authority)
    if request.stream and request.output_schema is not None:

        async def validated_stream():
            non_stream = request.model_copy(update={"stream": False})
            result = await _process_chat_impl(
                non_stream,
                db,
                user_id,
                workspace_id,
                event_store,
                session_state_store,
                dlp_scanner,
                preloaded_agent=preloaded_agent,
                raw_agent=raw_agent,
                authority=authority,
                cancel_check=cancel_check,
            )
            if isinstance(result, JSONResponse):
                yield f"data: {result.body.decode()}\n\n"
                yield "data: [DONE]\n\n"
                return
            if not isinstance(result, dict):
                raise TypeError("structured chat must return a non-streaming result")
            if "hecate_correlation" in result:
                correlation_chunk = ChatCompletionChunk(model=result["model"], choices=[]).model_dump()
                correlation_chunk["hecate_correlation"] = result["hecate_correlation"]
                yield "data: " + json.dumps(correlation_chunk) + "\n\n"
            chunk = ChatCompletionChunk(
                model=result["model"],
                choices=[
                    ChatCompletionChunkChoice(
                        delta=ChatCompletionChunkDelta(content=result["choices"][0]["message"]["content"])
                    )
                ],
            )
            yield f"data: {json.dumps(chunk.model_dump())}\n\n"
            include_usage = bool(request.stream_options and request.stream_options.include_usage)
            yield _format_done_chunk(result["model"], result.get("usage") if include_usage else None)

        return StreamingResponse(_stop_safe_stream(validated_stream(), authority), media_type="text/event-stream")
    from hecate.execution.controller_entry import RetiredFeatureError

    try:
        return await _process_chat_impl(
            request,
            db,
            user_id,
            workspace_id,
            event_store,
            session_state_store,
            dlp_scanner,
            preloaded_agent=preloaded_agent,
            raw_agent=raw_agent,
            authority=authority,
            cancel_check=cancel_check,
        )
    except (
        ApprovalWaitSignal,
        ExecutionStoppedError,
        BudgetRefusedError,
        MaxSuperstepsError,
        RetiredFeatureError,
    ) as exc:
        return _stopped_response(_as_loop_stop(exc))


async def _process_chat_impl(
    request: ChatCompletionRequest,
    db: AsyncSession,
    user_id: uuid.UUID,
    workspace_id: uuid.UUID | None = None,
    event_store: EventStore | None = None,
    session_state_store: SessionStateStore | None = None,
    dlp_scanner: Any = None,
    *,
    preloaded_agent: AgentModel | None = None,
    raw_agent: AgentModel | None = None,
    cancel_check: Any | None = None,
    authority: ChannelExecutionAuthority | None = None,
) -> dict | StreamingResponse | JSONResponse:
    """Process a chat completion request via WorkflowExecutionService.

    Agent resolution is split across two entry points:

    - ``POST /v1/chat/completions`` — raw LLM call. ``request.model`` is the
      upstream model id; passing the legacy ``agent/<UUID>`` string here is
      rejected with a 400 redirecting to the agent endpoint.
    - ``POST /v1/agents/{agent_id}/chat/completions`` — the caller loads the
      agent from the URL and passes it via ``preloaded_agent``. ``request.model``
      is ignored; the agent's ``model_config.model`` is authoritative.
    """
    msg_dicts = _messages_to_dicts(request.messages)

    # Reject the legacy model-string agent routing. Use /v1/agents/{id}/chat/completions.
    # Only enforce on the raw /v1/chat/completions path; the agent endpoint
    # already passes preloaded_agent, and the placeholder model string it
    # forwards must not trip this check.
    if request.model.startswith("agent/") and preloaded_agent is None:
        from fastapi import HTTPException

        legacy_agent_id = request.model.removeprefix("agent/").strip()
        raise HTTPException(
            status_code=400,
            detail={
                "error": {
                    "code": "DEPRECATED_ROUTING",
                    "message": (
                        "The 'agent/<UUID>' model-string routing is no longer supported. "
                        "Use POST /v1/agents/{agent_id}/chat/completions instead — the "
                        "agent_id now goes in the URL path."
                    ),
                    "details": {
                        "agent_id": legacy_agent_id,
                        "new_endpoint": f"/v1/agents/{legacy_agent_id}/chat/completions",
                    },
                }
            },
        )

    effective_model = request.model
    agent = preloaded_agent if preloaded_agent is not None else raw_agent
    if agent is not None:
        workspace_id = agent.workspace_id
    if preloaded_agent is not None:
        agent_cfg = preloaded_agent.model_config_db or {}
        resolved_model = agent_cfg.get("model") if isinstance(agent_cfg, dict) else getattr(agent_cfg, "model", None)
        if resolved_model:
            effective_model = resolved_model
    if (
        preloaded_agent is not None
        and preloaded_agent.persona
        and not any(m.get("role") == "system" for m in msg_dicts)
    ):
        msg_dicts.insert(0, {"role": "system", "content": preloaded_agent.persona})

    # Load the agent's configured tools (builtin + DB) and merge with any
    # client-supplied tools; client tools take precedence on name conflict.
    agent_tools: list[dict[str, Any]] = []
    if preloaded_agent is not None:
        # A raw chat agent_id selects the authorized skill context. Only
        # the agent/channel entry itself admits its configured platform tools.
        agent_tools = await _load_agent_tools(
            db, preloaded_agent.tools or [], workspace_id=preloaded_agent.workspace_id
        )
    effective_tools: list[dict[str, Any]] = list(agent_tools)
    if request.tools:
        client_names = {
            t.get("function", {}).get("name")
            for t in request.tools
            if isinstance(t, dict) and isinstance(t.get("function"), dict)
        }
        effective_tools = [t for t in effective_tools if t.get("function", {}).get("name") not in client_names]
        effective_tools.extend(t for t in request.tools if isinstance(t, dict))

    # Memory-policy narrowing (memory-policy capability): applied after the
    # merge so a client-supplied tool cannot bypass the agent's policy —
    # the resolved policy may drop memory tools from the visible surface,
    # never add beyond the platform flag gate.
    if agent is not None and effective_tools:
        merged_names = [
            name for t in effective_tools if isinstance(t, dict) for name in [t.get("function", {}).get("name")] if name
        ]
        if merged_names:
            allowed = set(await narrowed_tool_names(db, agent.workspace_id, agent.id, merged_names))
            effective_tools = [
                t for t in effective_tools if isinstance(t, dict) and t.get("function", {}).get("name") in allowed
            ]
            agent_tools = [
                t for t in agent_tools if isinstance(t, dict) and t.get("function", {}).get("name") in allowed
            ]

    # Parse kb_ids if provided
    parsed_kb_ids: list[str] | None = None
    if request.kb_ids:
        parsed_kb_ids = request.kb_ids

    parsed_agent_id = agent.id if agent is not None else None

    from hecate.core.composition.governance import (
        GovernedModelService,
        build_platform_governance,
    )

    # The existing policy facade's agent_principal field carries the Agent ID.
    # The live identity provider resolves the distinct Principal primary key.
    governance_agent_id = str(agent.id) if agent is not None else None
    governance = build_platform_governance(
        db,
        workspace_id=workspace_id or (agent.workspace_id if agent else None),
        agent_id=agent.id if agent else None,
        identity={"actor": str(user_id), "agent_principal": governance_agent_id},
    )
    call_llm = _CheckedModelService(GovernedModelService(llm_service, governance), cancel_check, authority)

    # Guardrails are assembled once for the shared execution entry and
    # use the agent and workspace's policies.
    bundle = None
    if agent_tools:
        from hecate.core.composition.guardrail_platform import assemble_guardrails

        bundle = await assemble_guardrails(
            db,
            workspace_id=workspace_id,
            agent_id=agent.id if agent is not None else None,
            guardrail_config=getattr(agent, "guardrail_config", None) if agent else None,
            event_store=event_store,
            session_id=uuid.UUID(request.session_id) if request.session_id else None,
            # 9.10 wiring: the scanner reaches the output/tool-result hooks,
            # so the documented 3-point scanning actually runs in the chain.
            dlp_scanner=dlp_scanner,
            user_id=user_id,
        )

    # New tool requests use the shared entry. Historical direct sessions
    # go through its server-side history admission barrier before execution.
    from hecate.execution.entry_routing import (
        PATH_DIRECT,
        PATH_HARNESS,
        SessionPathAccessError,
        read_session_path,
        record_session_path,
        resolve_chat_engine_path,
    )

    effective_workspace = workspace_id if workspace_id is not None else (agent.workspace_id if agent else None)
    try:
        session_path = await read_session_path(
            db, request.session_id, workspace_id=effective_workspace, agent_id=agent.id if agent else None
        )
    except SessionPathAccessError as exc:
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail="Session not found") from exc
    if session_path == PATH_DIRECT and agent is None:
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail="Session not found")
    legacy_session = session_path == PATH_DIRECT
    resolved_path = await resolve_chat_engine_path(
        db, effective_workspace, session_path=session_path, tool_driven=bool(agent_tools)
    )
    use_engine_loop = bool(agent_tools)
    if legacy_session and not agent_tools:
        # Route to the same admission barrier even after the agent's platform
        # tool surface has been withdrawn.
        effective_tools = []
    if agent_tools:
        # Record affinity on the session row (best-effort) so continuations
        # never switch path mid-conversation.
        await record_session_path(db, request.session_id, resolved_path)
    use_enhanced = (
        parsed_kb_ids
        or request.generate_opening
        or request.generate_suggestions
        or use_engine_loop
        or legacy_session
        or request.input_artifact_refs
    )

    provider_cfg = await _get_provider_config(db, effective_model)
    include_usage = bool(request.stream_options and request.stream_options.include_usage)

    if use_enhanced:
        from hecate.core.composition.runtime_port_adapter import _invoke_params, create_runtime_port
        from hecate.execution.entry_events import RunEventMapper
        from hecate.execution.entry_service import CorrelationInput, EntryExecutionService

        model_options = _invoke_params(
            {
                "temperature": request.temperature,
                "max_tokens": request.max_tokens,
                **provider_cfg,
            }
        )
        tool_registry = _build_tool_registry(
            db,
            skill_ref_manifest=getattr(agent, "_resolved_ref_manifest", None),
            workspace_id=agent.workspace_id if agent is not None else workspace_id or uuid.UUID(int=0),
        )

        if authority is not None:
            tool_registry = AuthorityToolRegistry(tool_registry, authority)
        engine_model = _CheckedModelService(llm_service, cancel_check, authority)
        port = create_runtime_port(
            db,
            engine_model,
            tool_registry=tool_registry,
            execution_check=authority.check if authority is not None else None,
            workspace_id=workspace_id or (agent.workspace_id if agent is not None else None),
            agent_id=agent.id if agent is not None else None,
            identity={
                # Verified entry identity: subject from the server-side auth
                # context, agent attribution from the resolved agent row.
                "actor": str(user_id),
                "agent_principal": governance_agent_id,
            },
        )

        # step5d: the entry service owns assembly + Task/Run correlation;
        # this module keeps protocol adaptation only.
        entry = EntryExecutionService(
            port=port,
            entry_name="http-chat",
            db=db,
            harness_enabled=resolved_path == PATH_HARNESS,
            event_store=event_store,
            checkpoint_store=session_state_store,
            access_policy=bundle.access_policy if bundle else None,
            approval_callback=bundle.approval_callback if bundle else None,
            tool_policy_rules=bundle.rules if bundle else None,
            middleware_chains=bundle.middleware_chains if bundle else None,
            denial_tracker=bundle.denial_tracker if bundle else None,
        )
        goal = next(
            (m.get("content", "")[:200] for m in msg_dicts if m.get("role") == "user" and m.get("content")),
            None,
        )
        correlation_input = CorrelationInput(
            workspace_id=effective_workspace,
            agent_id=agent.id if agent is not None else None,
            user_id=user_id,
            session_id=uuid.UUID(request.session_id) if request.session_id else None,
            goal=goal,
        )

        if request.stream and request.output_schema is None:

            async def _stream_with_workflow():
                outcome = await entry.execute(
                    agent_mode="chat",
                    messages=msg_dicts,
                    model=effective_model,
                    model_options=model_options,
                    tools=effective_tools,
                    stream=True,
                    session_id=request.session_id,
                    agent_id=parsed_agent_id,
                    # Tenant scope for the engine's session-state persistence
                    # (checkpoint save on completion and on disconnect).
                    user_id=user_id,
                    workspace_id=effective_workspace,
                    kb_ids=parsed_kb_ids,
                    generate_opening=request.generate_opening,
                    enable_suggestions=request.generate_suggestions,
                    skill_ref_manifest=getattr(agent, "_resolved_ref_manifest", None),
                    correlation=correlation_input,
                    input_artifact_refs=request.input_artifact_refs,
                )
                result_gen = outcome.result

                # step5d contract closure: the run's Task/Run references
                # lead the stream, so streaming and non-streaming clients
                # get the same correlation visibility.
                # OpenAI-safe frame: an empty choices array is a no-op for
                # strict chunk consumers, while the correlation rides the
                # payload for clients that read it.
                correlation_event = ChatCompletionChunk(model=effective_model, choices=[]).model_dump()
                correlation_event["hecate_correlation"] = outcome.correlation.to_dict()
                yield "data: " + json.dumps(correlation_event) + "\n\n"

                if isinstance(result_gen, dict):
                    yield _format_done_chunk(effective_model)
                    return

                # step5d event mapping: when the execution is correlated to a
                # run the adapter renders from platform envelopes (client-safe
                # payloads only); otherwise it falls back to the raw engine
                # stream — never silently claiming registration.
                correlation = outcome.correlation
                use_mapped = (
                    correlation.status == "registered"
                    and correlation.task_ref is not None
                    and correlation.run_ref is not None
                )
                usage = None
                if use_mapped:
                    mapper = RunEventMapper(correlation.task_ref, correlation.run_ref)
                    async for envelope in _map_stream(result_gen, mapper):
                        payload = envelope.payload
                        if payload.get("type") == "message":
                            delta_content = payload.get("content", "")
                            if not delta_content:
                                # Empty deltas (tool-call-only iterations) are
                                # not content — suppress rather than emit
                                # no-op chunks.
                                continue
                            chunk = ChatCompletionChunk(
                                model=effective_model,
                                choices=[
                                    ChatCompletionChunkChoice(
                                        delta=ChatCompletionChunkDelta(content=delta_content),
                                        finish_reason=None,
                                    )
                                ],
                            )
                            yield f"data: {json.dumps(chunk.model_dump())}\n\n"
                        elif payload.get("type") == "values":
                            usage = payload.get("usage")
                            suggested_questions = payload.get("suggested_questions")
                            if suggested_questions:
                                yield (
                                    f"data: {json.dumps({'type': 'suggestions', 'questions': suggested_questions})}\n\n"
                                )
                else:
                    logger.warning(
                        "Chat execution correlation missing (%s); rendering from raw engine stream",
                        correlation.reason,
                    )
                    async for event in result_gen:
                        if event.get("type") == "message":
                            delta_content = event.get("content", "")
                            if not delta_content:
                                continue
                            chunk = ChatCompletionChunk(
                                model=effective_model,
                                choices=[
                                    ChatCompletionChunkChoice(
                                        delta=ChatCompletionChunkDelta(content=delta_content),
                                        finish_reason=None,
                                    )
                                ],
                            )
                            yield f"data: {json.dumps(chunk.model_dump())}\n\n"
                        elif event.get("type") == "values":
                            state = event.get("state", {})
                            usage = state.get("usage")
                            suggested_questions = state.get("suggested_questions")
                            if suggested_questions:
                                yield (
                                    f"data: {json.dumps({'type': 'suggestions', 'questions': suggested_questions})}\n\n"
                                )

                yield _format_done_chunk(effective_model, usage if include_usage else None)

            return StreamingResponse(
                _stop_safe_stream(_stream_with_workflow(), authority),
                media_type="text/event-stream",
            )

        async def validate_final_result(result: dict[str, Any]) -> dict[str, Any]:
            if request.output_schema is None:
                return result

            from hecate.execution.entry_usage import accumulate_usage

            usage = result.get("usage") or {}

            async def retry_final(feedback: str) -> Any:
                nonlocal usage
                if request.input_artifact_refs:
                    from hecate_runtime.errors import ExecutionStoppedError

                    raise ExecutionStoppedError(
                        "artifact_binding_unverified", "Artifact output repair requires a new governed turn"
                    )
                # Repair only the final answer: restarting the graph with tools
                # would allow a formatting retry to repeat business actions.
                retry = await call_llm.chat(
                    messages=(engine_model._last_messages or msg_dicts)
                    + [
                        {"role": "assistant", "content": result.get("content", "")},
                        {"role": "user", "content": _schema_feedback(feedback)},
                    ],
                    model=effective_model,
                    tools=None,
                    **model_options,
                )
                usage = accumulate_usage(usage, retry.usage)
                return retry

            repaired = await _enforce_output_schema(
                LLMResponse(content=result.get("content", ""), model=effective_model),
                request.output_schema,
                retry_final,
            )
            return {
                **result,
                "content": repaired.content,
                "finish_reason": repaired.finish_reason or "stop",
                "usage": usage,
            }

        outcome = await entry.execute(
            agent_mode="chat",
            messages=msg_dicts,
            model=effective_model,
            model_options=model_options,
            tools=effective_tools,
            stream=False,
            session_id=request.session_id,
            agent_id=parsed_agent_id,
            user_id=user_id,
            workspace_id=effective_workspace,
            kb_ids=parsed_kb_ids,
            generate_opening=request.generate_opening,
            enable_suggestions=request.generate_suggestions,
            skill_ref_manifest=getattr(agent, "_resolved_ref_manifest", None),
            correlation=correlation_input,
            input_artifact_refs=request.input_artifact_refs,
            process_result=validate_final_result if request.output_schema is not None else None,
            output_schema=request.output_schema,
        )
        result = outcome.result
        if not isinstance(result, dict):
            raise TypeError(f"Expected dict result for non-streaming chat, got {type(result)}")

        suggested_questions = result.get("suggested_questions")

        response_payload = ChatCompletionResponse(
            model=result.get("model", effective_model),
            choices=[
                ChatCompletionChoice(
                    message=ChatMessage(
                        role="assistant",
                        content=result.get("content", ""),
                        suggested_questions=suggested_questions,
                    ),
                    finish_reason=result.get("finish_reason", "stop"),
                )
            ],
            usage=ChatCompletionUsage(
                prompt_tokens=result.get("usage", {}).get("prompt_tokens", 0),
                completion_tokens=result.get("usage", {}).get("completion_tokens", 0),
                total_tokens=result.get("usage", {}).get("total_tokens", 0),
            ),
        ).model_dump()
        # step5d contract closure: correlation visibility is symmetric with
        # the streaming shape — registered executions carry their Task/Run
        # references, missing registrations carry the explicit reason.
        response_payload["hecate_correlation"] = outcome.correlation.to_dict()
        return response_payload

    # Simple passthrough: no KB, no suggestions — use LLM directly for lowest latency
    if request.stream and request.output_schema is None:
        return StreamingResponse(
            _stop_safe_stream(
                _stream_chat(
                    effective_model,
                    msg_dicts,
                    request.temperature,
                    request.max_tokens,
                    request.tools,
                    timeout=provider_cfg.get("timeout"),
                    num_retries=provider_cfg.get("num_retries"),
                    model_service=call_llm,
                    include_usage=include_usage,
                ),
                authority,
            ),
            media_type="text/event-stream",
        )

    response = await call_llm.chat(
        messages=msg_dicts,
        model=effective_model,
        tools=request.tools,
        temperature=request.temperature,
        max_tokens=request.max_tokens,
        timeout=provider_cfg.get("timeout"),
        num_retries=provider_cfg.get("num_retries"),
    )

    if request.output_schema is not None:
        from hecate.execution.entry_usage import accumulate_usage

        async def retry_plain(feedback: str) -> Any:
            retry = await call_llm.chat(
                messages=msg_dicts
                + [
                    {"role": "assistant", "content": response.content},
                    {"role": "user", "content": _schema_feedback(feedback)},
                ],
                model=effective_model,
                tools=None,
                temperature=request.temperature,
                max_tokens=request.max_tokens,
                timeout=provider_cfg.get("timeout"),
                num_retries=provider_cfg.get("num_retries"),
            )

            retry.usage = accumulate_usage(response.usage, retry.usage)
            return retry

        response = await _enforce_output_schema(response, request.output_schema, retry_plain)
    return ChatCompletionResponse(
        model=response.model or effective_model,
        choices=[
            ChatCompletionChoice(
                message=ChatMessage(
                    role="assistant",
                    content=response.content,
                    tool_calls=response.tool_calls,
                ),
                finish_reason=response.finish_reason or "stop",
            )
        ],
        usage=ChatCompletionUsage(
            prompt_tokens=response.usage.get("prompt_tokens", 0),
            completion_tokens=response.usage.get("completion_tokens", 0),
            total_tokens=response.usage.get("total_tokens", 0),
        ),
    ).model_dump()


async def _map_stream(result_gen, mapper):
    """Map raw engine stream events to contract envelopes (step5d)."""
    async for event in result_gen:
        yield await mapper.map_stream_event(event)


def _format_done_chunk(model: str, usage: dict[str, int] | None = None) -> str:
    """Format the final SSE chunk with finish_reason='stop'.

    Args:
        model: The model identifier.

    Returns:
        SSE-formatted string with done chunk.
    """
    final_chunk = ChatCompletionChunk(
        model=model,
        choices=[
            ChatCompletionChunkChoice(
                delta=ChatCompletionChunkDelta(),
                finish_reason="stop",
            )
        ],
    )
    from hecate.execution.entry_usage import provider_usage

    frames = f"data: {json.dumps(final_chunk.model_dump())}\n\n"
    measured = provider_usage(usage)
    if measured:
        usage_chunk = ChatCompletionChunk(model=model, choices=[]).model_dump()
        usage_chunk["usage"] = measured
        frames += f"data: {json.dumps(usage_chunk)}\n\n"
    return frames + "data: [DONE]\n\n"


async def _get_provider_config(db: AsyncSession, model: str) -> dict[str, Any]:
    """Look up provider-level timeout/retry config for a model.

    Queries model_registry → model_providers to find the provider config.
    Returns empty dict if model not in registry (let litellm use its defaults).

    Args:
        db: The async database session.
        model: The model identifier (e.g., "gpt-4o").

    Returns:
        Dict with optional ``timeout`` and ``num_retries`` keys.
    """
    default_provider_config = {"timeout": 30, "max_retries": 3}

    stmt = (
        select(ModelProviderModel.config)
        .join(ModelRegistryModel, ModelRegistryModel.provider_id == ModelProviderModel.id)
        .where(
            ModelRegistryModel.model_id == model,
            ~ModelRegistryModel.deleted,
            ModelRegistryModel.is_enabled.is_(True),
            ~ModelProviderModel.deleted,
            ModelProviderModel.is_enabled.is_(True),
        )
        .limit(1)
    )
    result = await db.execute(stmt)
    config = result.scalar_one_or_none()
    if config is None:
        return {}

    resolved = {**default_provider_config, **config}
    return {
        "timeout": resolved["timeout"],
        "num_retries": resolved["max_retries"],
    }


async def _stream_chat(
    model: str,
    messages: list[dict[str, Any]],
    temperature: float | None,
    max_tokens: int | None,
    tools: list | None,
    timeout: float | None = None,
    num_retries: int | None = None,
    model_service: Any = None,
    include_usage: bool = False,
):
    """Stream chat completion chunks via LiteLLM (simple passthrough).

    Yields:
        str: SSE-formatted chunks.
    """
    usage = None
    async for chunk in (model_service or llm_service).chat_stream(
        messages=messages,
        model=model,
        tools=tools,
        temperature=temperature,
        max_tokens=max_tokens,
        timeout=timeout,
        num_retries=num_retries,
    ):
        if chunk.get("usage"):
            usage = chunk["usage"]
        sse_chunk = ChatCompletionChunk(
            model=model,
            choices=[
                ChatCompletionChunkChoice(
                    delta=ChatCompletionChunkDelta(content=chunk.get("content")),
                    finish_reason=chunk.get("finish_reason"),
                )
            ],
        )
        yield f"data: {json.dumps(sse_chunk.model_dump())}\n\n"

    yield _format_done_chunk(model, usage if include_usage else None)


def _normalized_schema_response(response: Any) -> Any:
    from copy import copy

    from pydantic import BaseModel

    content = _strip_markdown_fence(response.content)
    if content == response.content:
        return response
    if isinstance(response, BaseModel):
        return response.model_copy(update={"content": content})
    normalized = copy(response)
    normalized.content = content
    return normalized


async def _enforce_output_schema(response: Any, output_schema: dict | None, reinvoke) -> Any:
    """Validate the final answer against the declared schema.

    ``reinvoke(feedback_message)`` re-runs the model round exactly once with
    the violation fed back; a second violation fails with the invalid_output
    reason. Without a declared schema the response passes through unchanged.
    """
    if output_schema is None:
        return response
    violation = _validate_output_schema(response.content, output_schema)
    if violation is None:
        # Normalize a fenced document in place so downstream JSON consumers
        # see the bare document the schema validated.
        return _normalized_schema_response(response)
    retry_response = await reinvoke(violation)
    if retry_response.tool_calls:
        raise _LoopStopError("invalid_output", f"output repair requested new tools; initial violation: {violation}")
    retry_violation = _validate_output_schema(retry_response.content, output_schema)
    if retry_violation is not None:
        raise _LoopStopError(
            "invalid_output",
            f"final answer violates the declared output schema after retry: {violation}",
        )
    return _normalized_schema_response(retry_response)


def _disconnect_check(http_request: Request):
    """Cancel check bound to a starlette request's disconnect state."""

    async def _check() -> bool:
        try:
            return bool(await http_request.is_disconnected())
        except Exception:  # noqa: BLE001 - transport introspection must not break the loop
            return False

    return _check


def _stopped_response(stop: _LoopStopError) -> JSONResponse:
    """409 with the machine-readable stop category for non-stream clients."""
    payload: dict[str, Any] = {
        "error": {
            "type": "execution_stopped",
            "reason_category": stop.reason_category,
            "detail": stop.detail,
            "action_ref": stop.action_ref,
        }
    }
    # step5d contract closure: registered Task/Run references ride the
    # terminal payload (annotated on the exception by the entry service).
    correlation = getattr(stop, "platform_correlation", None)
    if isinstance(correlation, dict):
        payload["correlation"] = correlation
    return JSONResponse(status_code=409, content=payload)


class _LoopStopError(ExecutionStoppedError):
    """Terminal chat condition rendered as a machine-readable stop."""


def _as_loop_stop(exc: Exception | ApprovalWaitSignal) -> _LoopStopError:
    from hecate.execution.controller_entry import RetiredFeatureError

    if isinstance(exc, ApprovalWaitSignal):
        stop = _LoopStopError("waiting_approval", "execution is waiting for an approval decision")
    elif isinstance(exc, ExecutionStoppedError):
        stop = _LoopStopError(exc.reason_category, exc.detail, exc.action_ref)
    elif isinstance(exc, BudgetRefusedError):
        stop = _LoopStopError("budget_exhausted", str(exc))
    elif isinstance(exc, RetiredFeatureError):
        # Graph-era admission refusals render as their stable, auditable
        # reason (never as a generic iteration limit).
        stop = _LoopStopError(exc.reason, str(exc))
    else:
        stop = _LoopStopError("iteration_limit", str(exc))
    correlation = getattr(exc, "platform_correlation", None)
    if isinstance(correlation, dict):
        stop.platform_correlation = correlation
    return stop


async def _stop_safe_stream(source, authority: ChannelExecutionAuthority | None = None):
    from hecate.execution.controller_entry import RetiredFeatureError

    try:
        async for chunk in source:
            if authority is not None:
                await authority.check()
            yield chunk
    except (
        ApprovalWaitSignal,
        ExecutionStoppedError,
        BudgetRefusedError,
        MaxSuperstepsError,
        RetiredFeatureError,
    ) as exc:
        stop = _as_loop_stop(exc)
        payload: dict[str, Any] = {
            "error": {
                "type": "execution_stopped",
                "reason_category": stop.reason_category,
                "detail": stop.detail,
                "action_ref": stop.action_ref,
            }
        }
        correlation = getattr(exc, "platform_correlation", None)
        if isinstance(correlation, dict):
            payload["correlation"] = correlation
        yield f"data: {json.dumps(payload)}\n\n"
        yield "data: [DONE]\n\n"


class _CheckedModelService:
    """Check cancellation and classify budget refusal at every model boundary."""

    def __init__(
        self, service: Any, cancel_check: Any = None, authority: ChannelExecutionAuthority | None = None
    ) -> None:
        self._service = service
        self._cancel_check = cancel_check
        self._authority = authority
        self._last_messages: list[dict[str, Any]] = []

    async def _check(self) -> None:
        if self._authority is not None:
            await self._authority.check()
        if self._cancel_check is not None:
            signal = self._cancel_check()
            if inspect.isawaitable(signal):
                signal = await signal
            if signal:
                raise _LoopStopError("cancelled", "caller cancelled or disconnected before the next model round")

    async def chat(self, **kwargs: Any) -> Any:
        """Check the caller before invoking a metered non-streaming round."""
        await self._check()
        if self._authority is not None and self._authority.principal_id is not None:
            kwargs["before_dispatch"] = self._check
        self._last_messages = list(kwargs.get("messages") or [])
        try:
            response = await self._service.chat(**kwargs)
            if self._authority is not None:
                await self._authority.check()
            return response
        except BudgetRefusedError as exc:
            raise _LoopStopError("budget_exhausted", str(exc)) from exc

    async def chat_stream(self, **kwargs: Any):
        """Handle budget refusal raised while the provider generator advances."""
        await self._check()
        if self._authority is not None and self._authority.principal_id is not None:
            kwargs["before_dispatch"] = self._check
        self._last_messages = list(kwargs.get("messages") or [])
        try:
            async for chunk in self._service.chat_stream(**kwargs):
                if self._authority is not None:
                    await self._authority.check()
                yield chunk
        except BudgetRefusedError as exc:
            raise _LoopStopError("budget_exhausted", str(exc)) from exc
