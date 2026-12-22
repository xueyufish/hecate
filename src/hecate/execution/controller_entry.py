"""Graph-free entry execution engine over the Agent Controller (M1-T2).

Replaces the studio graph service (``WorkflowExecutionService``) as the
execution mechanism behind ``EntryExecutionService``. The observable
contract is unchanged: ``execute`` returns the same response dict for
non-streaming runs and the same event-chunk stream for streaming runs
(``{"type": "message", "content": ...}`` deltas and ``{"type": "values",
"state": {...}}`` state views), and durable waits propagate as their
signal exceptions.

Execution is the shared Agent Controller decision loop: the accepted
decision chain keyed by the entry's run reference is the continuation,
so a resumed execution replays its committed turns instead of restoring
a graph checkpoint. Token deltas reach the stream through a port tee
(the controller's own events are turn-level), preserving the message
chunk contract.

Features that only ever executed as graph-template nodes (suggestions,
opening remarks, knowledge retrieval, citation provenance, grounding
scoring) and graph-DSL modes are refused with stable, auditable reasons
until they bind to versioned business handlers
(``hecate.execution.versioned_handlers``).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import uuid
from collections.abc import AsyncIterator
from typing import Any

from anyio import CancelScope
from hecate_runtime.accepted_decision import DecisionValidationError, RunRef
from hecate_runtime.action_ledger import (
    ActionClaimVerdict,
    ActionLedgerHook,
    ToolExecutionResolution,
    ToolExecutionState,
    stable_execution_id,
    tool_arguments_digest,
)
from hecate_runtime.agent_controller import (
    CONTROLLER_LOOP_MARKER,
    AgentController,
    AgentTurn,
    ControllerExecutionDriver,
    ControllerLimits,
    ControllerRunSpec,
    PortTurnResponderSource,
)
from hecate_runtime.errors import ExecutionStoppedError, MaxSuperstepsError
from hecate_runtime.ports import RuntimePort
from hecate_runtime.types import StreamMode

logger = logging.getLogger(__name__)

# Stable refusal reasons: records and callers can key on these strings.
GRAPH_MODE_RETIRED = "graph_workflow_retired"
FEATURE_PENDING_HANDLER = "feature_pending_handler_binding"


def port_pre_approval_check(port: Any) -> Any:
    """The port governance's authoritative pre-approval evaluation, when the port carries one.

    ``PlatformGovernance.pre_approval_check`` runs the whole chain short of
    the approval binding — hard deny, ceiling, parameters and provenance,
    sandbox feasibility — on trusted registry metadata. The entry executors
    and the harness gateway consult it BEFORE any approval is requested, so
    every entry keeps the boundary's fixed order: a refusal at an entry
    leaves zero asks, zero consumption and zero dispatch.
    """
    check = getattr(getattr(port, "_governance", None), "pre_approval_check", None)
    return check if callable(check) else None


def port_preflight(port: Any) -> Any:
    """The port governance's non-raising preflight (receipt re-checks on recovery)."""
    preflight = getattr(getattr(port, "_governance", None), "preflight", None)
    return preflight if callable(preflight) else None


class RetiredFeatureError(ValueError):
    """Stable refusal for graph-only modes and features.

    Still a ``ValueError`` (the admission contract), with the auditable
    ``reason`` token attached so protocol adapters can render the refusal
    machine-readably without parsing the message.
    """

    def __init__(self, message: str, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


_RETIRED_MODES = ("three_layer", "workflow")
_FEATURE_FLAGS = ("kb_ids", "citation_provenance", "grounding_scoring", "enable_suggestions", "generate_opening")

_TERMINAL_TYPES = ("controller/final_answer", "controller/stopped")


class _LocalFence:
    """Process-local single-writer fence for runs without durable leases.

    The in-memory decision double rejects writes without an authoritative
    validator. Entry runs mint unique run identities per execution and
    resume serially on one identity, so a first-committer registry mirrors
    the durable lease check at process scope. Durable deployments inject
    their ``SqlDurableStore`` and keep the database-backed fence instead.
    """

    def __init__(self) -> None:
        self._holders: dict[tuple[str, str], tuple[Any, Any, Any]] = {}

    def __call__(self, run_ref: RunRef, ownership: Any) -> None:
        from hecate_runtime.accepted_decision import StaleDecisionFenceError

        key = (run_ref.issuer_domain, run_ref.run_id)
        presented = (
            getattr(ownership, "lease_key", None),
            getattr(ownership, "fence_token", None),
            getattr(ownership, "holder", None),
        )
        first = self._holders.setdefault(key, presented)
        if first != presented:
            raise StaleDecisionFenceError("entry-local-fence", -1, -1)


class InProcessActionLedger(ActionLedgerHook):
    """In-process receipts for entries without durable stores (M1-T2).

    Intent/claim/outcome live in this instance's memory: at most one claim
    per execution id, and the recorded outcome lets in-process recovery
    backfill without re-executing a write. Process restarts lose the
    receipts — durable receipts are the ``SqlActionLedgerHook`` on the
    platform path. The entry assembly wires this when a caller supplies no
    ledger, so accepted tool actions keep their fenced dispatch contract
    in non-durable contexts.
    """

    def __init__(self) -> None:
        self._states: dict[str, ToolExecutionResolution] = {}

    async def validate_accepted_dispatch(self, *, run_ref: Any, ownership: Any, execution_id: str) -> None:
        if ownership is None:
            raise DecisionValidationError("accepted actions require fenced ownership")

    async def resolve(self, *, session_id: str, execution_id: str) -> ToolExecutionResolution:
        return self._states.get(execution_id, ToolExecutionResolution(ToolExecutionState.NEVER_STARTED))

    async def record_claim(
        self,
        *,
        session_id: str,
        execution_id: str,
        tool_call_id: str,
        tool_name: str,
        arguments: dict,
        arguments_digest: str,
        side_effect_class: str,
    ) -> ActionClaimVerdict:
        existing = self._states.get(execution_id)
        if existing is not None:
            return ActionClaimVerdict(claimed=False, resolution=existing)
        self._states[execution_id] = ToolExecutionResolution(
            ToolExecutionState.CLAIMED, arguments_digest=arguments_digest, tool_name=tool_name
        )
        return ActionClaimVerdict(claimed=True)

    async def record_outcome(
        self,
        *,
        session_id: str,
        execution_id: str,
        tool_call_id: str,
        tool_name: str,
        arguments_digest: str,
        status: str,
        result: Any = None,
        **kwargs: Any,
    ) -> None:
        self._states[execution_id] = ToolExecutionResolution(
            ToolExecutionState.OUTCOME_UNKNOWN if status == "unknown" else ToolExecutionState(status)
        )


class _StreamTee(RuntimePort):
    """Forward a port unchanged while copying text deltas to the stream queue.

    The controller's responder consumes the structured stream to
    completion; the entry's streaming contract still needs token-level
    message chunks, so this tee mirrors each ``content`` delta into the
    run's unified stream queue alongside the controller's own turn
    events, in causal order. Non-stream port faces delegate verbatim.
    """

    def __init__(self, inner: RuntimePort, stream_queue: asyncio.Queue[tuple[str, Any]]) -> None:
        self._inner = inner
        self._queue = stream_queue
        self.last_model_messages: list[dict[str, Any]] | None = None
        self.turn_messages: list[dict[str, Any]] = []
        self.usage: dict[str, int] = {}

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def llm_invoke_structured(self, *args: Any, **kwargs: Any):
        # The latest model view is the run's accumulated conversation —
        # the graph channel snapshot's replacement for session history.
        view = kwargs.get("messages") if "messages" in kwargs else (args[0] if args else None)
        if isinstance(view, list):
            self.last_model_messages = [dict(m) if isinstance(m, dict) else m for m in view]
        from hecate.execution.entry_usage import accumulate_usage

        usage = None
        async for chunk in self._inner.llm_invoke_structured(*args, **kwargs):
            if isinstance(chunk, dict):
                content = chunk.get("content")
                if chunk.get("usage"):
                    usage = chunk["usage"]
                if isinstance(content, str) and content:
                    await self._queue.put(("delta", content))
            yield chunk
        self.usage = accumulate_usage(self.usage, usage)

    def llm_invoke(self, *args: Any, **kwargs: Any):
        return self._inner.llm_invoke(*args, **kwargs)

    async def tool_execute(self, *args: Any, **kwargs: Any) -> Any:
        return await self._inner.tool_execute(*args, **kwargs)

    async def knowledge_query(self, *args: Any, **kwargs: Any) -> Any:
        return await self._inner.knowledge_query(*args, **kwargs)

    async def checkpoint_save(self, *args: Any, **kwargs: Any) -> Any:
        return await self._inner.checkpoint_save(*args, **kwargs)

    async def checkpoint_load(self, *args: Any, **kwargs: Any) -> Any:
        return await self._inner.checkpoint_load(*args, **kwargs)

    async def conversation_load(self, *args: Any, **kwargs: Any) -> Any:
        return await self._inner.conversation_load(*args, **kwargs)

    async def conversation_save(self, *args: Any, **kwargs: Any) -> Any:
        return await self._inner.conversation_save(*args, **kwargs)

    async def create_span(self, *args: Any, **kwargs: Any) -> Any:
        return await self._inner.create_span(*args, **kwargs)

    async def end_span(self, *args: Any, **kwargs: Any) -> Any:
        return await self._inner.end_span(*args, **kwargs)


class _EntryTurnSource(PortTurnResponderSource):
    """Capture controller output before the harness projects it for the provider."""

    def __init__(self, tee: _StreamTee, input_message_count: int, **kwargs: Any) -> None:
        super().__init__(tee, **kwargs)
        self._tee = tee
        self._input_message_count = input_message_count

    def responder_for(self, messages: list[dict[str, Any]], input_refs: dict[str, Any]) -> Any:
        self._tee.turn_messages = messages[self._input_message_count :]
        return super().responder_for(messages, input_refs)


class _EvidenceContextChainFactory:
    """Authorize evidence before compaction and load citations after policy processing."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def resolve(self, node_config: dict[str, Any] | None = None, model: str | None = None) -> Any:
        return self._inner.resolve(node_config, model=model)

    def chain_for_node(self, node_config: dict[str, Any] | None = None, model: str | None = None) -> Any:
        from hecate_runtime.context_processors import (
            ContextProcessorChain,
            EvidenceAuthorizationProcessor,
            EvidencePrefetchProcessor,
        )

        chain = self._inner.chain_for_node(node_config, model=model)
        return ContextProcessorChain(
            [EvidenceAuthorizationProcessor(), *chain.processors, EvidencePrefetchProcessor()],
            failure_policy=chain.failure_policy,
            session_state=chain.session_state,
            compaction_summarizer=getattr(chain, "_compaction_summarizer", None),
            model_window_provider=getattr(chain, "_model_window_provider", None),
            compaction_listener=getattr(chain, "_compaction_listener", None),
        )


class ControllerEntryEngine:
    """Entry execution engine: Agent Controller behind the entry contract.

    Constructor mirrors the studio service's consumed face so the entry
    service can swap its construction line; ``execute`` keeps the same
    keyword surface and result shapes. ``durable_store`` supplies the
    accepted-decision persistence (a ``hecate_durable`` ``SqlDurableStore``
    on the platform; ``None`` keeps an in-process chain for tests and
    stateless calls, which are deliberately not resumable).
    """

    def __init__(
        self,
        port: Any,
        db: Any = None,
        action_hook: Any = None,
        pre_tool_hook: Any = None,
        post_tool_hook: Any = None,
        suggestion_service: Any = None,
        checkpoint_store: Any = None,
        event_store: Any = None,
        access_policy: Any = None,
        approval_callback: Any = None,
        tool_policy_rules: list | None = None,
        middleware_chains: dict | None = None,
        denial_tracker: Any = None,
        durable_store: Any = None,
        context_chain_factory: Any = None,
    ) -> None:
        self._port = port
        self._db = db
        self._action_hook = action_hook
        self._pre_tool_hook = pre_tool_hook
        self._post_tool_hook = post_tool_hook
        self._checkpoint_store = checkpoint_store
        self._event_store = event_store
        self._access_policy = access_policy
        self._approval_callback = approval_callback
        self._tool_policy_rules = tool_policy_rules
        self._middleware_chains = middleware_chains
        self._denial_tracker = denial_tracker
        self._durable_store = durable_store
        self._context_chain_factory = context_chain_factory

    async def execute(
        self,
        agent_mode: str = "chat",
        messages: list[dict] | None = None,
        model: str = "gpt-4o",
        system_prompt: str = "You are a helpful assistant.",
        tools: list[dict] | None = None,
        stream: bool = False,
        session_id: str | uuid.UUID | None = None,
        agent_id: str | uuid.UUID | None = None,
        user_id: str | uuid.UUID | None = None,
        kb_ids: list[str] | None = None,
        enable_suggestions: bool = False,
        generate_opening: bool = False,
        agent_persona: str | None = None,
        workflow_id: uuid.UUID | None = None,
        max_iterations: int = 10,
        channel_id: str | None = None,
        channel_capabilities: object | None = None,
        workspace_id: uuid.UUID | None = None,
        agent_version: int | None = None,
        workflow_version: int | None = None,
        version_selector: str = "published_preferred",
        citation_provenance: dict | None = None,
        grounding_scoring: dict | None = None,
        skill_ref_manifest: list[dict[str, Any]] | None = None,
        resume_interrupted: bool = False,
        input_data: dict[str, Any] | None = None,
        run_ref: dict[str, str] | None = None,
        ownership: Any = None,
        execution_context: dict[str, Any] | None = None,
        model_options: dict[str, Any] | None = None,
    ) -> dict[str, Any] | AsyncIterator[dict[str, Any]]:
        """Execute one entry run on the Agent Controller.

        ``run_ref`` carries the entry's correlated run identity
        (``{"issuer_domain", "run_id"}``); the accepted-decision chain is
        keyed by it so an approval wake or crash recovery replays the same
        committed turns. Absent ``run_ref`` mints a one-shot identity.
        ``resume_interrupted`` needs no extra machinery here: continuing
        the same run identity IS the resumption.

        ``execution_context`` (M1-T5a) carries the dispatch-stamped live
        retrieval grant and persisting evidence tracker into the engine
        session's tool contexts.

        Accepted tool actions require ``ownership`` (a lease-backed
        ``DecisionOwnership``) together with the constructor's
        ``action_hook``: without both the kernel fails the dispatch
        closed, never executing unowned writes.
        """
        self._refuse_retired(
            agent_mode, kb_ids, citation_provenance, grounding_scoring, enable_suggestions, generate_opening
        )
        if input_data is not None:
            raise ValueError("input_data requires workflow mode and a channel mapping")
        messages = messages or []
        session_uuid = session_id if isinstance(session_id, uuid.UUID) else uuid.UUID(str(session_id or uuid.uuid4()))
        if not resume_interrupted:
            messages = await self._restore_chat_history(session_uuid, messages, user_id=user_id, agent_id=agent_id)

        system_prompt = await self._resolve_system_prompt(
            system_prompt, agent_id, agent_version, skill_ref_manifest, agent_persona
        )
        driver, stream_queue, tee = self._assemble(
            messages=messages,
            system_prompt=system_prompt,
            model=model,
            model_options=model_options,
            tools=tools or [],
            max_iterations=max_iterations,
            run_ref=run_ref,
            ownership=ownership,
            session_uuid=session_uuid,
            # M1-T5a: the dispatch-stamped execution context (live
            # retrieval grant + persisting evidence capture) merges into
            # the engine session's base context.
            execution_context={
                "session_id": str(session_uuid),
                **({"agent_id": str(agent_id)} if agent_id is not None else {}),
                **({"workspace_id": str(workspace_id)} if workspace_id is not None else {}),
                **({"user_id": str(user_id)} if user_id is not None else {}),
                **(execution_context or {}),
            },
        )
        if stream:
            return self._stream(
                driver,
                stream_queue,
                session_uuid,
                tee=tee,
                user_id=user_id,
                agent_id=agent_id,
            )
        return await self._run_to_completion(
            driver,
            stream_queue,
            session_uuid,
            tee=tee,
            model=model,
            user_id=user_id,
            agent_id=agent_id,
        )

    # -- session history ----------------------------------------------------

    async def _restore_chat_history(
        self, session_uuid: uuid.UUID, messages: list[dict[str, Any]], *, user_id: Any, agent_id: Any
    ) -> list[dict[str, Any]]:
        """Merge the new turn into a verified user's same-agent logged history.

        The graph runtime's channel snapshot is gone with M1-T2: this engine
        persists the conversation as the session snapshot's ``messages``
        channel value (:meth:`_persist_chat_state`) and restores it here
        with the graph-era merge semantics — explicit client history wins,
        and an exact repeated suffix is not duplicated.
        """
        if not (user_id and agent_id and self._checkpoint_store is not None):
            return messages
        try:
            user_uuid = uuid.UUID(str(user_id))
            existing = await self._checkpoint_store.load(user_uuid, user_uuid, session_uuid)
        except Exception:  # noqa: BLE001 — best-effort history, never blocks chat
            logger.warning("chat_history_restore_failed", exc_info=True)
            return messages
        if existing is None or existing.metadata.get("chat_agent_id") != str(agent_id):
            return messages
        # Explicit client history can include normalized assistant output;
        # preserve that contract instead of appending a conflicting copy.
        if (
            any(m.get("role") in ("assistant", "tool") for m in messages)
            or sum(m.get("role") == "user" for m in messages) > 1
        ):
            return messages
        previous = (existing.channel_state or {}).get("messages") or []
        if not previous or messages[: len(previous)] == previous:
            return messages
        incoming = list(messages)
        if incoming and incoming[0].get("role") == "system" and incoming[0] == previous[0]:
            incoming = incoming[1:]
        # Avoid duplicating an exact suffix when a delta repeats the last turn.
        overlap = 0
        for size in range(1, min(len(previous), len(incoming)) + 1):
            if previous[-size:] == incoming[:size]:
                overlap = size
        return [*previous, *incoming[overlap:]]

    async def _persist_chat_state(
        self, session_uuid: uuid.UUID, tee: _StreamTee | None, final_text: str, *, user_id: Any, agent_id: Any
    ) -> None:
        """Merge the run's conversation into the session snapshot (best-effort).

        Replaces the graph-era channel snapshot with this engine's own
        conversation record so the next turn can restore it. System prompts
        are re-derived per run and never stored. A lock-acquisition
        conflict propagates (fail fast); any other failure is swallowed —
        persistence must not take chat down.
        """
        stored = [
            m for m in self._conversation_from(tee, final_text) if isinstance(m, dict) and m.get("role") != "system"
        ]
        if not stored:
            return
        previous: list[dict[str, Any]] = []
        if self._checkpoint_store is not None and user_id and agent_id:
            from hecate_runtime.session_state import SessionState, SessionStateConflictError

            try:
                user_uuid = uuid.UUID(str(user_id))
                async with self._checkpoint_store.acquire_session_lock(user_uuid, user_uuid, session_uuid):
                    existing = await self._checkpoint_store.load(user_uuid, user_uuid, session_uuid)
                    base = existing or SessionState()
                    previous = (base.channel_state or {}).get("messages") or []
                    snapshot = base.model_copy(
                        update={
                            "channel_state": {**(base.channel_state or {}), "messages": stored},
                            "metadata": {**(base.metadata or {}), "chat_agent_id": str(agent_id)},
                        }
                    )
                    await self._checkpoint_store.save(user_uuid, user_uuid, session_uuid, snapshot)
            except SessionStateConflictError:
                raise
            except Exception:  # noqa: BLE001 - best-effort persistence
                logger.warning("session_state_persist_failed", exc_info=True)
        # The session log is the run's receipt log (M1-T2 log-as-truth) and
        # is written for EVERY run — user-less agent children included —
        # while the snapshot above is the optional user-scoped part.
        new_messages = stored[len(previous) :] if stored[: len(previous)] == previous else []
        # Provider history can include imported tool exchanges and can
        # omit or rewrite generated exchanges. Only the controller's
        # governed output is authoritative for session receipts.
        history = [m for m in new_messages if m.get("role") != "tool" and not m.get("tool_calls")]
        turn_messages = tee.turn_messages if tee is not None else []
        end = len(history) - bool(final_text and history)
        history[end:end] = turn_messages
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await self._append_chat_events(session_uuid, history, turn_messages, superstep=len(previous))

    async def _append_chat_events(
        self,
        session_uuid: uuid.UUID,
        new_messages: list[dict[str, Any]],
        turn_messages: list[dict[str, Any]],
        *,
        superstep: int,
    ) -> None:
        """Append the turn's session-log events (M1-T2 log-as-truth).

        The chat session's event log carries, per tool exchange, a
        TOOL_CALL/TOOL_RESULT receipt pair (digest-bearing, never content)
        and one ``messages``-channel write with the new message slice —
        the receipt replay's content source and the history readers'
        feed. Tool-call identity is the conversation's (server-assigned
        per decision).
        """
        if self._event_store is None or not new_messages:
            return
        from hecate_runtime.eventstore import CURRENT_LOG_SCHEMA_VERSION, Event, EventType

        tool_names: dict[str, str] = {}
        tool_digests: dict[str, str] = {}
        for message in turn_messages:
            for call in message.get("tool_calls") or []:
                if isinstance(call, dict) and call.get("id"):
                    function = call.get("function") or {}
                    call_id = str(call["id"])
                    tool_names[call_id] = str(function.get("name") or "unknown")
                    raw_args = function.get("arguments")
                    try:
                        args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                        tool_digests[call_id] = tool_arguments_digest(args if isinstance(args, dict) else {})
                    except Exception:  # noqa: BLE001 — digest is recovery metadata, not a gate
                        tool_digests[call_id] = ""
        events: list[Event] = []
        for message in turn_messages:
            if message.get("role") != "tool" or message.get("is_error"):
                continue
            call_id = str(message.get("tool_call_id") or "")
            content = message.get("content")
            if call_id not in tool_digests or not tool_digests[call_id] or not isinstance(content, str):
                continue
            execution_id = stable_execution_id(str(session_uuid), call_id)
            events.append(
                Event(
                    session_id=session_uuid,
                    superstep=superstep,
                    event_type=EventType.TOOL_CALL,
                    node_id=None,
                    payload={
                        "execution_id": execution_id,
                        "tool_call_id": call_id,
                        "tool_name": tool_names.get(call_id, "unknown"),
                        "arguments_digest": tool_digests.get(call_id, ""),
                        "schema_version": CURRENT_LOG_SCHEMA_VERSION,
                    },
                )
            )
            events.append(
                Event(
                    session_id=session_uuid,
                    superstep=superstep,
                    event_type=EventType.TOOL_RESULT,
                    node_id=None,
                    payload={
                        "execution_id": execution_id,
                        "tool_call_id": call_id,
                        "tool_name": tool_names.get(call_id, "unknown"),
                        "arguments_digest": tool_digests.get(call_id, ""),
                        "status": "succeeded",
                        # Receipts carry digests only: the content lives in
                        # the messages-channel write below, and a run whose
                        # content is unrecoverable must stop for
                        # reconciliation instead of fabricating one.
                        "result_digest": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                        "schema_version": CURRENT_LOG_SCHEMA_VERSION,
                    },
                )
            )
        events.append(
            Event(
                session_id=session_uuid,
                superstep=superstep,
                event_type=EventType.CHANNEL_WRITE,
                node_id=None,
                payload={"channel": "messages", "value": new_messages, "source": "controller-entry"},
            )
        )
        await self._event_store.append_batch(events)

    # -- admission -----------------------------------------------------------

    def _refuse_retired(
        self,
        agent_mode: str,
        kb_ids: Any,
        citation_provenance: Any,
        grounding_scoring: Any,
        enable_suggestions: bool,
        generate_opening: bool,
    ) -> None:
        """Stable, auditable refusal for graph-only modes and features."""
        if agent_mode in _RETIRED_MODES:
            raise RetiredFeatureError(
                f"agent_mode {agent_mode!r} executed only on the retired graph stack "
                f"(reason: {GRAPH_MODE_RETIRED}); bind a versioned handler for fixed processes",
                GRAPH_MODE_RETIRED,
            )
        if agent_mode != "chat":
            raise ValueError(f"Unknown agent mode: {agent_mode}")
        flags = {
            "kb_ids": kb_ids,
            "citation_provenance": citation_provenance,
            "grounding_scoring": grounding_scoring,
            "enable_suggestions": enable_suggestions,
            "generate_opening": generate_opening,
        }
        pending = [name for name in _FEATURE_FLAGS if flags[name]]
        if pending:
            raise RetiredFeatureError(
                f"features {pending} were graph-template nodes (reason: {FEATURE_PENDING_HANDLER}); "
                "bind versioned handlers before re-enabling",
                FEATURE_PENDING_HANDLER,
            )

    async def _resolve_system_prompt(
        self,
        system_prompt: str,
        agent_id: Any,
        agent_version: int | None,
        skill_ref_manifest: list[dict[str, Any]] | None,
        agent_persona: str | None,
    ) -> str:
        """Agent persona/skills resolution (the studio service's contract).

        A frozen version snapshot wins over the live row and over the
        caller's prompt; the tools-domain skill loader is imported lazily.
        """
        if agent_id is None or self._db is None:
            return agent_persona or system_prompt
        from sqlalchemy import select

        from hecate.models.agent import AgentModel

        agent_uuid = agent_id if isinstance(agent_id, uuid.UUID) else uuid.UUID(str(agent_id))
        persona = agent_persona
        workspace: uuid.UUID | None = None
        skills: list[dict[str, Any]] | None = None
        if agent_version is not None:
            from hecate.studio.agents.versioning import AgentVersionService

            resolved = await AgentVersionService(self._db).resolve(agent_uuid, agent_version)
            cfg = resolved.config
            persona = cfg.get("persona") or persona or system_prompt
            workspace = resolved.workspace_id
            skills = list(resolved.ref_manifest or []) if skill_ref_manifest is None else list(skill_ref_manifest)
        else:
            row = await self._db.execute(select(AgentModel).where(AgentModel.id == agent_uuid, ~AgentModel.deleted))
            agent = row.scalar_one_or_none()
            if agent is not None:
                persona = agent.persona or persona or system_prompt
                workspace = agent.workspace_id
        if persona is None:
            return system_prompt
        if workspace is None:
            return persona
        from hecate.tools.skill.loader import SkillLoader

        loader = SkillLoader(self._db, ref_manifest=skills)
        skills_block = await loader.format_skills(agent_id=agent_uuid, workspace_id=workspace)
        return f"{persona}\n\n{skills_block}" if skills_block else persona

    # -- assembly ------------------------------------------------------------

    def _assemble(
        self,
        *,
        messages: list[dict[str, Any]],
        system_prompt: str,
        model: str,
        model_options: dict[str, Any] | None = None,
        tools: list[dict[str, Any]],
        max_iterations: int,
        run_ref: dict[str, str] | None,
        ownership: Any = None,
        session_uuid: uuid.UUID | None = None,
        execution_context: dict[str, Any] | None = None,
    ) -> tuple[ControllerExecutionDriver, asyncio.Queue[tuple[str, Any]], _StreamTee]:
        """Build the controller over the delta-teeing port and shared driver seam."""
        from hecate_durable.runtime_hook import InMemoryAcceptedDecisionStore, SqlAcceptedDecisionStore
        from hecate_runtime.context_policy import ContextChainFactory
        from hecate_runtime.harness_turn import HarnessTurnPipeline
        from hecate_runtime.tool_call_executor import ToolCallExecutor

        tool_definitions = {
            entry["function"]["name"]: entry
            for entry in tools
            if isinstance(entry, dict) and entry.get("type") == "function" and isinstance(entry.get("function"), dict)
        }
        base_messages = [{"role": "system", "content": system_prompt}, *messages]
        identity = RunRef.from_dict(run_ref) if run_ref is not None else RunRef("hecate-entry", str(uuid.uuid4()))

        stream_queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
        tee = _StreamTee(self._port, stream_queue)
        port: RuntimePort = tee
        executor = ToolCallExecutor(
            port=port,
            pre_tool_hook=self._pre_tool_hook,
            post_tool_hook=self._post_tool_hook,
            action_hook=self._action_hook,
            access_policy=self._access_policy,
            approval_callback=self._approval_callback,
            # M2-T3: the port governance's authoritative pre-approval
            # evaluation runs before the approval callback (the boundary's
            # own fixed order).
            pre_approval_check=port_pre_approval_check(self._port),
            event_store=self._event_store,
            tool_rules=self._tool_policy_rules,
            middleware_chains=self._middleware_chains,
            denial_tracker=self._denial_tracker,
        )
        # Per-turn harness pipeline — the same semantic order the controller
        # dispatch applies: pre-call guard chains, the context chain's
        # projection, provider shaping, and output governance. M1-T5a S07:
        # the chain resolves through an adapter that appends the evidence
        # prefetch processor, so approved cited evidence (filtered by the
        # caller's live scopes) enters the actual model request.
        turn_pipeline = HarnessTurnPipeline(
            context_chain=_EvidenceContextChainFactory(self._context_chain_factory or ContextChainFactory()),
            middleware_chains=self._middleware_chains,
            port=port,
            session_id=str(session_uuid if session_uuid is not None else identity.run_id),
            model=model,
            execution_context=execution_context,
        )
        from hecate.core.composition.runtime_port_adapter import _invoke_params

        source = _EntryTurnSource(
            tee,
            len(base_messages),
            config={"model": model, **_invoke_params(model_options or {})},
            tool_definitions=tool_definitions,
            base_refs={"definition": "controller-entry/1", "model": model},
            pipeline=turn_pipeline,
        )
        initial_refs = {**source.frozen_refs(), "controller": CONTROLLER_LOOP_MARKER, "turn": 1}
        store = (
            SqlAcceptedDecisionStore(self._durable_store)
            if self._durable_store is not None
            else InMemoryAcceptedDecisionStore(validate_ownership=_LocalFence())
        )
        controller = AgentController(
            AgentTurn(store, source.responder_for(base_messages, initial_refs), executor),
            source,
        )
        spec = ControllerRunSpec(
            run_ref=identity,
            base_messages=base_messages,
            ownership=ownership,
            execution_context=execution_context,
            limits=ControllerLimits(max_turns=max_iterations),
        )
        return ControllerExecutionDriver(controller, spec), stream_queue, tee

    # -- execution -----------------------------------------------------------

    async def _pump(
        self,
        driver: ControllerExecutionDriver,
        stream_queue: asyncio.Queue[tuple[str, Any]],
        session_uuid: uuid.UUID,
    ) -> AsyncIterator[tuple[str, Any]]:
        """Drive one run, yielding unified ``('delta', str)`` / ``('event', dict)`` items.

        The driver's own event loop feeds the same queue the port tee
        fills, so deltas surface between turn events in causal order with
        no stalling; a raised failure surfaces as its own item so both
        consumers see identical facts.
        """

        async def run() -> None:
            try:
                stream = driver.execute(
                    session_id=session_uuid,
                    initial_input={},
                    stream_mode=StreamMode.VALUES,
                )
                async for event in stream:
                    await stream_queue.put(("event", event))
            except BaseException as exc:  # noqa: BLE001 — forwarded as a stream item
                await stream_queue.put(("error", exc))
            finally:
                await stream_queue.put(("end", None))

        task = asyncio.create_task(run())
        try:
            while True:
                kind, item = await stream_queue.get()
                if kind == "end":
                    break
                if kind == "error":
                    raise item
                yield (kind, item)
        finally:
            # A cancelled consumer must not strand the producer: it may be
            # parked on a model call that never resumes, and awaiting it
            # un-cancelled would hang the cancelled dispatch forever.
            task.cancel()
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await task

    async def _run_to_completion(
        self,
        driver: ControllerExecutionDriver,
        stream_queue: asyncio.Queue[tuple[str, Any]],
        session_uuid: uuid.UUID,
        *,
        model: str,
        tee: _StreamTee | None = None,
        user_id: Any = None,
        agent_id: Any = None,
    ) -> dict[str, Any]:
        """Non-streaming run: drain the stream and assemble the contract dict.

        The session snapshot is persisted on completion AND on teardown
        (cancellation, failure) — a cancelled run's committed exchange is
        factual history the next turn must see, exactly like the streaming
        path's disconnect contract.
        """
        engine_events: list[dict[str, Any]] = []
        outcome: dict[str, Any] | None = None
        stop_detail: Any = None
        stop_action_ref: Any = None
        final_text = ""
        try:
            async for kind, item in self._pump(driver, stream_queue, session_uuid):
                if kind == "delta":
                    continue
                event = dict(item)
                engine_events.append(event)
                if event.get("type") in _TERMINAL_TYPES and isinstance(event.get("outcome"), dict):
                    outcome = event["outcome"]
                    stop_detail = event.get("detail")
                    stop_action_ref = event.get("action_ref")
            if outcome is None:
                raise ExecutionStoppedError("execution_failed", "controller stream ended without a terminal outcome")
            if outcome.get("state") == "stopped":
                reason = outcome.get("reason") or "unknown"
                if reason == "turn_limit":
                    raise MaxSuperstepsError(f"controller turn limit reached: {reason}")
                raise ExecutionStoppedError(
                    reason,
                    stop_detail or outcome.get("detail") or f"controller stopped: {reason}",
                    action_ref=stop_action_ref or outcome.get("action_ref"),
                )
            final_text = outcome.get("final_text") if isinstance(outcome.get("final_text"), str) else ""
            result: dict[str, Any] = {
                "content": final_text,
                "model": model,
                "usage": tee.usage if tee is not None else {},
                "finish_reason": "stop",
            }
            # Explicit output declarations in this run's new tool results
            # travel as candidates to the entry service, which resolves
            # workspace ownership before publishing them (the graph-era
            # result assembly's contract).
            from hecate.core.output_artifacts import declared_output_artifacts

            declared = declared_output_artifacts({"messages": tee.turn_messages if tee is not None else []})
            if declared is not None:
                result["declared_artifacts"] = declared
            result["_engine_events"] = engine_events
            return result
        finally:
            # Shielded: an unwinding cancellation must not cancel the
            # persist at its first await — the turn's committed exchange and
            # its session-log receipts are history the recovery and the
            # next turn depend on.
            with CancelScope(shield=True):
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await self._persist_chat_state(session_uuid, tee, final_text, user_id=user_id, agent_id=agent_id)

    async def _stream(
        self,
        driver: ControllerExecutionDriver,
        stream_queue: asyncio.Queue[tuple[str, Any]],
        session_uuid: uuid.UUID,
        *,
        tee: _StreamTee | None = None,
        user_id: Any = None,
        agent_id: Any = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Streaming run: yield message deltas and the terminal values view.

        The session snapshot is persisted when the stream ends OR is torn
        down (client disconnect, cancellation) — the disconnect path is a
        first-class contract: the next turn must see this one's exchange.
        """
        outcome: dict[str, Any] | None = None
        stop_detail: Any = None
        stop_action_ref: Any = None
        final_text = ""
        pump = self._pump(driver, stream_queue, session_uuid)
        try:
            async for kind, item in pump:
                if kind == "delta":
                    yield {"type": "message", "content": item}
                    continue
                event = dict(item)
                yield event
                if event.get("type") in _TERMINAL_TYPES and isinstance(event.get("outcome"), dict):
                    outcome = event["outcome"]
                    stop_detail = event.get("detail")
                    stop_action_ref = event.get("action_ref")
            if outcome is None:
                raise ExecutionStoppedError("execution_failed", "controller stream ended without a terminal outcome")
            if outcome.get("state") == "stopped":
                reason = outcome.get("reason") or "unknown"
                if reason == "turn_limit":
                    raise MaxSuperstepsError(f"controller turn limit reached: {reason}")
                raise ExecutionStoppedError(
                    reason,
                    stop_detail or outcome.get("detail") or f"controller stopped: {reason}",
                    action_ref=stop_action_ref or outcome.get("action_ref"),
                )
            final_text = outcome.get("final_text") if isinstance(outcome.get("final_text"), str) else ""
            conversation = self._conversation_from(tee, final_text)
            state: dict[str, Any] = {"messages": conversation}
            if tee is not None and tee.usage:
                state["usage"] = tee.usage
            # Same candidate hoisting as the non-streaming path: the entry
            # service's stream finalizer harvests it from this terminal
            # values view and resolves workspace ownership.
            from hecate.core.output_artifacts import declared_output_artifacts

            declared = declared_output_artifacts({"messages": tee.turn_messages if tee is not None else []})
            if declared is not None:
                state["declared_artifacts"] = declared
            yield {
                "type": "values",
                "state": state,
            }
        finally:
            # Shielded persist even while unwinding: the entry service's
            # stream finalizer makes this awaitable on disconnect, and the
            # shield keeps an in-flight cancellation from losing the turn's
            # committed exchange and its session-log receipts.
            with CancelScope(shield=True):
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await pump.aclose()
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await self._persist_chat_state(session_uuid, tee, final_text, user_id=user_id, agent_id=agent_id)

    @staticmethod
    def _conversation_from(tee: Any, final_text: str) -> list[dict[str, Any]]:
        """The run's conversation: the last model view plus the final answer.

        The model view is the accumulated exchange the controller projected
        (the graph channel snapshot's replacement); the final answer is the
        last model call's output and never appears inside its own input.
        """
        conversation = list(getattr(tee, "last_model_messages", None) or [])
        if final_text or not conversation:
            conversation.append({"role": "assistant", "content": final_text})
        return conversation
