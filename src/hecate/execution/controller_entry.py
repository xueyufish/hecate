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
import logging
import uuid
from collections.abc import AsyncIterator
from typing import Any

from hecate_runtime.accepted_decision import RunRef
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

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def llm_invoke_structured(self, *args: Any, **kwargs: Any):
        async for chunk in self._inner.llm_invoke_structured(*args, **kwargs):
            if isinstance(chunk, dict):
                content = chunk.get("content")
                if isinstance(content, str) and content:
                    await self._queue.put(("delta", content))
            yield chunk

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
    ) -> dict[str, Any] | AsyncIterator[dict[str, Any]]:
        """Execute one entry run on the Agent Controller.

        ``run_ref`` carries the entry's correlated run identity
        (``{"issuer_domain", "run_id"}``); the accepted-decision chain is
        keyed by it so an approval wake or crash recovery replays the same
        committed turns. Absent ``run_ref`` mints a one-shot identity.
        ``resume_interrupted`` needs no extra machinery here: continuing
        the same run identity IS the resumption.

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

        system_prompt = await self._resolve_system_prompt(
            system_prompt, agent_id, agent_version, skill_ref_manifest, agent_persona
        )
        driver, stream_queue = self._assemble(
            messages=messages,
            system_prompt=system_prompt,
            model=model,
            tools=tools or [],
            max_iterations=max_iterations,
            run_ref=run_ref,
            ownership=ownership,
            session_uuid=session_uuid,
        )
        if stream:
            return self._stream(driver, stream_queue, session_uuid)
        return await self._run_to_completion(driver, stream_queue, session_uuid, model=model)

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
            raise ValueError(
                f"agent_mode {agent_mode!r} executed only on the retired graph stack "
                f"(reason: {GRAPH_MODE_RETIRED}); bind a versioned handler for fixed processes"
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
            raise ValueError(
                f"features {pending} were graph-template nodes (reason: {FEATURE_PENDING_HANDLER}); "
                "bind versioned handlers before re-enabling"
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
        tools: list[dict[str, Any]],
        max_iterations: int,
        run_ref: dict[str, str] | None,
        ownership: Any = None,
        session_uuid: uuid.UUID | None = None,
    ) -> tuple[ControllerExecutionDriver, asyncio.Queue[tuple[str, Any]]]:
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
        port: RuntimePort = _StreamTee(self._port, stream_queue)
        executor = ToolCallExecutor(
            port=port,
            pre_tool_hook=self._pre_tool_hook,
            post_tool_hook=self._post_tool_hook,
            action_hook=self._action_hook,
            access_policy=self._access_policy,
            approval_callback=self._approval_callback,
            event_store=self._event_store,
            tool_rules=self._tool_policy_rules,
            middleware_chains=self._middleware_chains,
            denial_tracker=self._denial_tracker,
        )
        # Per-turn harness pipeline — the same semantic order the controller
        # dispatch applies: pre-call guard chains, the context chain's
        # projection, provider shaping, and output governance.
        turn_pipeline = HarnessTurnPipeline(
            context_chain=self._context_chain_factory or ContextChainFactory(),
            middleware_chains=self._middleware_chains,
            port=port,
            session_id=str(session_uuid if session_uuid is not None else identity.run_id),
            model=model,
        )
        source = PortTurnResponderSource(
            port,
            config={"model": model},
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
            limits=ControllerLimits(max_turns=max_iterations),
        )
        return ControllerExecutionDriver(controller, spec), stream_queue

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
            with contextlib.suppress(Exception):
                await task

    async def _run_to_completion(
        self,
        driver: ControllerExecutionDriver,
        stream_queue: asyncio.Queue[tuple[str, Any]],
        session_uuid: uuid.UUID,
        *,
        model: str,
    ) -> dict[str, Any]:
        """Non-streaming run: drain the stream and assemble the contract dict."""
        engine_events: list[dict[str, Any]] = []
        outcome: dict[str, Any] | None = None
        async for kind, item in self._pump(driver, stream_queue, session_uuid):
            if kind == "delta":
                continue
            event = dict(item)
            engine_events.append(event)
            if event.get("type") in _TERMINAL_TYPES and isinstance(event.get("outcome"), dict):
                outcome = event["outcome"]
        if outcome is None:
            raise ExecutionStoppedError("execution_failed", "controller stream ended without a terminal outcome")
        if outcome.get("state") == "stopped":
            reason = outcome.get("reason") or "unknown"
            if reason == "turn_limit":
                raise MaxSuperstepsError(f"controller turn limit reached: {reason}")
            raise ExecutionStoppedError(reason, f"controller stopped: {reason}")
        content = outcome.get("final_text") if isinstance(outcome.get("final_text"), str) else ""
        result: dict[str, Any] = {
            "content": content,
            "model": model,
            "usage": {},
            "finish_reason": "stop",
        }
        result["_engine_events"] = engine_events
        return result

    async def _stream(
        self,
        driver: ControllerExecutionDriver,
        stream_queue: asyncio.Queue[tuple[str, Any]],
        session_uuid: uuid.UUID,
    ) -> AsyncIterator[dict[str, Any]]:
        """Streaming run: yield message deltas and the terminal values view."""
        outcome: dict[str, Any] | None = None
        async for kind, item in self._pump(driver, stream_queue, session_uuid):
            if kind == "delta":
                yield {"type": "message", "content": item}
                continue
            event = dict(item)
            yield event
            if event.get("type") in _TERMINAL_TYPES and isinstance(event.get("outcome"), dict):
                outcome = event["outcome"]
        if outcome is None:
            raise ExecutionStoppedError("execution_failed", "controller stream ended without a terminal outcome")
        if outcome.get("state") == "stopped":
            reason = outcome.get("reason") or "unknown"
            if reason == "turn_limit":
                raise MaxSuperstepsError(f"controller turn limit reached: {reason}")
            raise ExecutionStoppedError(reason, f"controller stopped: {reason}")
        final_text = outcome.get("final_text") if isinstance(outcome.get("final_text"), str) else ""
        yield {
            "type": "values",
            "state": {"messages": [{"role": "assistant", "content": final_text}]},
        }
