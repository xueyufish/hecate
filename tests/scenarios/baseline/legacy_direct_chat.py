"""Historical direct chat comparator, retained only for regression evidence."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import uuid
from typing import TYPE_CHECKING, Any

from hecate_governance.claims import OutcomeUnknownError
from hecate_llm.service import LLMResponse, llm_service
from hecate_llm.tool_calling import inject_tool_results, parse_tool_calls
from hecate_runtime.guardrail import GuardrailAction
from hecate_runtime.middleware import Phase

from hecate.channel.api.v1.chat import _CheckedModelService, _enforce_output_schema, _LoopStopError, _schema_feedback

if TYPE_CHECKING:
    from hecate.tools.tool.registry import ToolRegistry

from hecate.core.composition.governance import BudgetRefusedError

logger = logging.getLogger(__name__)


def _history_ref(messages: list[dict[str, Any]]) -> str:
    return hashlib.sha256(json.dumps(messages, sort_keys=True, default=str).encode()).hexdigest()[:16]


async def _resume_pending_tool_turn(messages, registry, session_id, *, cancel_check=None, **tool_options):
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if message.get("role") != "assistant" or not message.get("tool_calls"):
            continue
        tail = messages[index + 1 :]
        if any(item.get("role") != "tool" for item in tail):
            return messages
        done = {item.get("tool_call_id") for item in tail}
        pending = [tc for tc in parse_tool_calls(message["tool_calls"]) if tc["id"] not in done]
        if not pending:
            return messages
        await _CheckedModelService(None, cancel_check)._check()
        prefix = messages[:index]
        results = await _execute_tool_calls(
            registry,
            pending,
            session_id,
            turn_index=_count_tool_turns(prefix),
            history_ref=_history_ref(prefix),
            **tool_options,
        )
        return inject_tool_results(messages, message["tool_calls"], results)
    return messages


def _count_tool_turns(messages: list[dict[str, Any]]) -> int:
    """Number of assistant tool-call turns already in the conversation.

    Persisted history makes this stable across restarts and re-entry, unlike
    the model-generated ``tool_call.id``. Used as the round counter in the
    replay identity.
    """
    return sum(1 for m in messages if m.get("role") == "assistant" and m.get("tool_calls"))


def _replay_invocation_id(session_id: str | None, turn_index: int, tool_name: str, arguments: dict[str, Any]) -> str:
    """Logical-call identity for the direct loop (step5e replay).

    Stable across restarts for the same logical call: session + round +
    tool + normalized-argument digest. Distinct arguments produce distinct
    identities without colliding on the round.
    """
    import hashlib
    import json as _json

    digest = hashlib.sha256(
        _json.dumps(arguments, sort_keys=True, separators=(",", ":"), default=repr).encode("utf-8")
    ).hexdigest()
    return f"chat:{session_id or 'anon'}:{turn_index}:{tool_name}:{digest[:16]}"


def _is_unknown_outcome_error(exc: BaseException) -> bool:
    """Whether the exception leaves the tool outcome unknowable.

    Matches the explicit governance exception and the duck-typed
    ``outcome_unknown`` flag the runtime receipt classifier recognizes.
    """
    if isinstance(exc, OutcomeUnknownError):
        return True
    return bool(getattr(exc, "outcome_unknown", False))


async def _execute_tool_calls(
    tool_registry: ToolRegistry,
    tool_calls: list[dict[str, Any]],
    session_id: str | None,
    *,
    turn_index: int = 0,
    history_ref: str | None = None,
    access_policy: Any | None = None,
    tool_rules: list | None = None,
    approval_callback: Any | None = None,
    risk_overrides: dict[str, str] | None = None,
    middleware_chains: dict | None = None,
    denial_tracker: Any | None = None,
    agent_id: Any | None = None,
    workspace_id: Any | None = None,
) -> list[dict[str, Any]]:
    """Execute parsed tool calls, returning results for inject_tool_results.

    Args:
        tool_registry: The tool registry to execute against.
        tool_calls: Parsed tool calls (id, name, arguments).
        session_id: Optional session id passed as tool context.
        access_policy: Optional ``ToolAccessPolicy`` evaluated before execution
            (T0.2 path-A guardrail wiring). When ``None``, behavior matches the
            pre-change direct tool loop.
        tool_rules: ``ToolRule`` list used by ``access_policy``.
        approval_callback: Optional ``ApprovalCallback`` consulted when policy
            returns ``REQUIRE_APPROVAL``.
        risk_overrides: Per-tool-name risk level overrides; missing names
            default to ``"low"``.

    Returns:
        List of result dicts with tool_call_id, result, and is_error.
    """
    from hecate_runtime.tool_access import AccessDecision

    risk_overrides = risk_overrides or {}

    async def _execute_one(tc: dict[str, Any]) -> dict[str, Any]:
        """Run guardrails + execution for a single tool call.

        Independent for each call so the outer caller can dispatch all calls
        concurrently (see ``asyncio.gather`` below).
        """
        # step5e replay identity: stable across restarts (turn index comes
        # from the persisted history; the digest from the normalized args).
        # The model-generated tc.id is display-only and never part of the
        # identity, so a re-entry re-derives the same logical-call key.
        tool_context: dict[str, Any] = {
            "session_id": session_id or "",
            "invocation_id": _replay_invocation_id(
                session_id, turn_index, tc.get("name", ""), tc.get("arguments") or {}
            ),
        }
        if history_ref is not None:
            tool_context["invocation_id"] += f":{history_ref}"
        if hasattr(tool_registry, "completed_result"):
            try:
                replayed, result = await tool_registry.completed_result(
                    tc["name"], tc.get("arguments") or {}, tool_context
                )
                if not replayed and session_id:
                    legacy_context = {**tool_context, "invocation_id": f"chat:{session_id}:{tc['id']}"}
                    replayed, result = await tool_registry.completed_result(
                        tc["name"], tc.get("arguments") or {}, legacy_context
                    )
                if replayed:
                    return {"tool_call_id": tc["id"], "result": result, "is_error": False}
            except Exception as exc:
                if _is_unknown_outcome_error(exc):
                    raise _LoopStopError("needs_review", str(exc), tool_context["invocation_id"]) from exc
                raise
        approval_ref = None
        # Path-A guardrail evaluation (T0.2): same five-layer policy the
        # ToolWorker uses, kept consistent with the production chat surface.
        if access_policy is not None:
            tc_name = tc.get("name", "")
            tc_args = tc.get("arguments") or {}
            if isinstance(tc_args, str):
                import json

                try:
                    tc_args = json.loads(tc_args)
                except json.JSONDecodeError:
                    tc_args = {}
            risk_level = risk_overrides.get(tc_name, "low")
            # T3.3 (guardrail-upgrade-trio): monotonic-denial check. A denied
            # tool_call_id is refused without re-running the policy pipeline.
            tc_id = tc.get("id", "")
            if denial_tracker is not None and tc_id and denial_tracker.is_denied(tc_id):
                return {
                    "tool_call_id": tc_id,
                    "result": "Tool denied by access policy",
                    "is_error": True,
                }
            # T1.5: pre-tool chain runs before access policy. When the chain
            # BLOCKs, the policy is skipped — chain decision is authoritative.
            pre_chain = (middleware_chains or {}).get(Phase.TOOL_PRE_EXECUTE)
            if pre_chain is not None:

                async def _pass(data):
                    return data

                pre_chain.set_handler(_pass)
                pre_data = {"name": tc_name, "arguments": tc_args, "context": None}
                pre_decision, _ = await pre_chain.run(pre_data)
                if pre_decision.action == GuardrailAction.BLOCK:
                    if denial_tracker is not None and tc_id:
                        denial_tracker.deny(tc_id)
                    return {
                        "tool_call_id": tc["id"],
                        "result": f"Tool blocked: {pre_decision.reason}",
                        "is_error": True,
                    }
            tool_meta = {
                "name": tc_name,
                "risk_level": risk_level,
                "approval_required": risk_level == "critical",
                "sandbox_enabled": False,
            }
            decision = access_policy.evaluate(
                tool_meta,
                tool_rules or [],
                {"tool_name": tc_name},
                arguments=tc_args,
            )
            if decision == AccessDecision.DENY:
                if denial_tracker is not None and tc_id:
                    denial_tracker.deny(tc_id)
                return {
                    "tool_call_id": tc["id"],
                    "result": "Tool denied by access policy",
                    "is_error": True,
                }
            if decision == AccessDecision.REQUIRE_APPROVAL:
                if approval_callback is None:
                    if denial_tracker is not None and tc_id:
                        denial_tracker.deny(tc_id)
                    return {
                        "tool_call_id": tc["id"],
                        "result": "Tool requires approval but no callback configured",
                        "is_error": True,
                    }
                approval = await approval_callback.request_approval(
                    tool_name=tc_name,
                    arguments=tc_args,
                    risk_level=risk_level,
                    context={"session_id": session_id or "", "tool_call_id": tc_id},
                )
                approval_ref = approval.approval_ref
                if not approval.approved:
                    if denial_tracker is not None and tc_id:
                        denial_tracker.deny(tc_id)
                    return {
                        "tool_call_id": tc["id"],
                        "result": f"Tool call rejected: {approval.reason}",
                        "is_error": True,
                    }
        tool_context.update({"approval_ref": approval_ref, "tool_policy_rules": tool_rules or []})
        if agent_id is not None:
            tool_context["agent_id"] = str(agent_id)
        if workspace_id is not None:
            tool_context["workspace_id"] = str(workspace_id)
        try:
            result = await tool_registry.execute(
                tc["name"],
                tc.get("arguments") or {},
                context=tool_context,
            )
            return {"tool_call_id": tc["id"], "result": result, "is_error": False}
        except Exception as exc:
            # step5e stop semantics: an unknown outcome must terminate the
            # conversation (needs_review) — it is NEVER stringified into a
            # tool message and fed back to the model, because the model would
            # keep reasoning past an effect whose result is not established.
            if _is_unknown_outcome_error(exc):
                raise _LoopStopError(
                    "needs_review",
                    str(exc),
                    action_ref=tool_context.get("invocation_id"),
                ) from exc
            logger.warning("Tool '%s' execution failed: %s", tc["name"], exc)
            return {"tool_call_id": tc["id"], "result": str(exc), "is_error": True}

    outcomes = await asyncio.gather(*(_execute_one(tc) for tc in tool_calls), return_exceptions=True)
    for outcome in outcomes:
        if isinstance(outcome, BaseException):
            raise outcome
    return [outcome for outcome in outcomes if isinstance(outcome, dict)]


async def _chat_with_tools(
    # TODO(event-sourced-state 1.3.19): this direct tool loop bypasses PregelRuntime and
    # therefore does NOT produce events in the engine log. Known boundary of log-as-truth
    # coverage. Long-term convergence: model this loop as an engine-internal subgraph
    # (1.3.18-style coordinator node) and pair with the waterfall middleware (1.3.5i E3).
    messages: list[dict[str, Any]],
    model: str,
    tools: list[dict[str, Any]],
    tool_registry: ToolRegistry,
    temperature: float | None,
    max_tokens: int | None,
    session_id: str | None = None,
    timeout: float | None = None,
    num_retries: int | None = None,
    model_service: Any = None,
    max_iterations: int = 5,
    access_policy: Any | None = None,
    tool_rules: list | None = None,
    approval_callback: Any | None = None,
    middleware_chains: dict | None = None,
    denial_tracker: Any | None = None,
    agent_id: Any | None = None,
    workspace_id: Any | None = None,
    cancel_check: Any | None = None,
    output_schema: dict | None = None,
) -> LLMResponse:
    """Run a non-streaming chat with a tool-calling loop.

    Iterates: the LLM proposes tool calls, the registry executes them, results
    are injected back into the conversation, and the LLM responds again. Stops
    when the LLM returns a final answer without tool calls.

    Raises:
        _LoopStop: on unknown tool outcome (needs_review), metered-budget
            refusal (budget_exhausted) or caller cancellation (cancelled).
            Unknown outcomes are never fed back to the model.

    Returns:
        The validated final LLM response. The iteration limit raises an explicit stop.
    """
    current_messages = list(messages)
    # step5e replay identity: the round counter is anchored to the persisted
    # history so a re-entry (restart/continuation) resumes the same logical
    # turn numbering instead of restarting from zero.
    if session_id is None:
        session_id = uuid.uuid4().hex
    current_messages = await _resume_pending_tool_turn(
        current_messages,
        tool_registry,
        session_id,
        cancel_check=cancel_check,
        access_policy=access_policy,
        tool_rules=tool_rules,
        approval_callback=approval_callback,
        middleware_chains=middleware_chains,
        denial_tracker=denial_tracker,
        agent_id=agent_id,
        workspace_id=workspace_id,
    )
    checked_model = (
        model_service
        if isinstance(model_service, _CheckedModelService)
        else _CheckedModelService(model_service or llm_service, cancel_check)
    )
    for _ in range(max_iterations):
        try:
            response = await checked_model.chat(
                messages=current_messages,
                model=model,
                tools=tools,
                temperature=temperature,
                max_tokens=max_tokens,
                timeout=timeout,
                num_retries=num_retries,
            )
        except BudgetRefusedError as exc:
            raise _LoopStopError("budget_exhausted", str(exc)) from exc
        if not response.tool_calls:
            if output_schema is not None:
                bound_messages = current_messages
                bound_response = response

                async def reinvoke(feedback: str, _messages=bound_messages, _response=bound_response) -> Any:
                    _messages.append({"role": "assistant", "content": _response.content})
                    _messages.append(
                        {
                            "role": "user",
                            "content": (_schema_feedback(feedback)),
                        }
                    )
                    return await checked_model.chat(
                        messages=_messages,
                        model=model,
                        tools=None,
                        temperature=temperature,
                        max_tokens=max_tokens,
                        timeout=timeout,
                        num_retries=num_retries,
                    )

                response = await _enforce_output_schema(response, output_schema, reinvoke)
            return response
        tool_calls = parse_tool_calls(response.tool_calls)
        tool_results = await _execute_tool_calls(
            tool_registry,
            tool_calls,
            session_id,
            turn_index=_count_tool_turns(current_messages),
            history_ref=_history_ref(current_messages),
            access_policy=access_policy,
            tool_rules=tool_rules,
            approval_callback=approval_callback,
            middleware_chains=middleware_chains,
            denial_tracker=denial_tracker,
            agent_id=agent_id,
            workspace_id=workspace_id,
        )
        # Append the assistant tool-call message so the tool results are
        # well-formed (a tool message must follow its assistant tool_calls).
        current_messages.append(
            {
                "role": "assistant",
                "content": response.content,
                "tool_calls": response.tool_calls,
            }
        )
        current_messages = inject_tool_results(current_messages, response.tool_calls, tool_results)
    raise _LoopStopError("iteration_limit", "tool loop reached its iteration limit")
