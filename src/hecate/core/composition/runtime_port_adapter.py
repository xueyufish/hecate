"""Factory for creating RuntimePort adapters for production use.

Creates a concrete RuntimePort that wires engine calls to actual service
implementations (LLMService, tool execution, knowledge bases, etc.).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing
from dataclasses import dataclass
from inspect import iscoroutinefunction
from typing import TYPE_CHECKING, Any
from uuid import UUID

from hecate_runtime.ports import RuntimePort, SpanContext
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.core.composition.agent_execution_port import AgentExecutionPort
from hecate.core.composition.governance import BudgetRefusedError, PlatformGovernance, supports_sandbox_dispatch
from hecate.ops.span_adapter import (
    create_otel_span,
    end_otel_span,
)

if TYPE_CHECKING:
    from hecate.tools.gateway.authz import CallerIdentity
    from hecate.tools.gateway.connector import ConnectorGrant
    from hecate.tools.gateway.federation import FederatedCatalog

logger = logging.getLogger(__name__)

# Module-level holder for quota service — set during app startup
_quota_service_factory: Any = None

# Whitelisted call parameters forwarded from the agent model config to the
# LLM service — keeps arbitrary config keys out of the provider call.
_INVOKE_PARAM_KEYS = ("temperature", "max_tokens", "timeout", "num_retries")

_COST_PER_TOKEN = 0.00001


def _invoke_params(config: dict) -> dict[str, Any]:
    """Build the forwarded call kwargs from the agent model config."""
    return {key: config[key] for key in _INVOKE_PARAM_KEYS if config.get(key) is not None}


def _estimate_usage(messages: list[dict], output: str) -> dict[str, Any]:
    """Deterministic chunk-invariant token estimate for streams without
    provider usage: input and output are each measured once from their
    full text (never per-chunk, which silently rounds small chunks down
    to zero)."""
    input_chars = sum(len(str(m.get("content") or "")) for m in messages)
    prompt_tokens = -(-input_chars // 4)
    completion_tokens = -(-len(output) // 4)
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
        "estimated": True,
    }


def set_quota_service_factory(factory: Any) -> None:
    """Register the QuotaService factory for cost recording."""
    global _quota_service_factory
    _quota_service_factory = factory


class ModelBudgetAdmissionRefusedError(BudgetRefusedError):
    """The actual budget reservation failed before dispatch; no provider request was issued."""


@dataclass
class ManagedSkillExecution:
    """Host-owned execution facts for one managed Skill dispatch."""

    entered: bool = False
    exit_code: int | None = None


class _SkillSandboxDispatch:
    def __init__(
        self, registry: Any, bind_receipt: Callable[[], Awaitable[None]], execution: ManagedSkillExecution
    ) -> None:
        self._registry = registry
        self._bind_receipt = bind_receipt
        self._execution = execution

    async def describe(self, name: str) -> dict:
        return await self._registry.describe(name)

    async def execute_sandbox(self, name: str, arguments: dict, context: dict | None = None) -> Any:
        await self._bind_receipt()
        self._execution.entered = True
        result = await self._registry.execute_sandbox(name, arguments, context)
        if isinstance(result, dict) and result.get("timed_out") is False:
            exit_code = result.get("exit_code")
            if type(exit_code) is int and exit_code >= 0:
                self._execution.exit_code = exit_code
        return result


class _ProductionRuntimePort(RuntimePort):
    """Production RuntimePort adapter wiring engine calls to actual services.

    Delegates LLM calls to LLMService, tool calls to the tool registry,
    and knowledge queries to the knowledge base service.
    """

    def __init__(
        self,
        db: AsyncSession,
        llm_service: Any,
        tool_registry: Any = None,
        workspace_id: UUID | None = None,
        agent_id: UUID | None = None,
        pre_hook: Any = None,
        post_hook: Any = None,
        context_engine: Any = None,
        governance: Any = None,
        identity: dict[str, Any] | None = None,
        skill_bundle_resolver: Callable[[dict[str, Any]], Awaitable[Any]] | None = None,
        execution_check: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._db = db
        self._llm_service = llm_service
        self._tool_registry = tool_registry
        self._workspace_id = workspace_id
        self._agent_id = agent_id
        self._pre_hook = pre_hook
        self._post_hook = post_hook
        self._context_engine = context_engine
        self._governance = governance
        # M2-T3: the port's governance facade reads the registry's trusted
        # tool facts before any layer judges (also at the executor's
        # pre-approval evaluation, which runs before the port is reached),
        # and its dispatches can enter the kernel's sandbox route.
        if isinstance(governance, PlatformGovernance):
            describe = getattr(tool_registry, "describe", None)
            if governance.metadata_lookup is None and callable(describe):
                governance = governance.with_metadata_lookup(describe)
            self._governance = governance.with_sandbox_route(
                lambda name: supports_sandbox_dispatch(tool_registry, name)
            ).with_resource_receipt_check(self._authorize_resource_receipt)
        # M1-T5a: the verified entry identity rides the port so reads at
        # this boundary (evidence_query) can filter by the caller's
        # currently granted source scopes.
        self._identity = identity
        self._skill_bundle_resolver = skill_bundle_resolver
        self._execution_check = execution_check
        self._skill_gateway_receipts: dict[str, list[tuple[str, dict, dict]]] = {}
        self._resource_receipt_tools: set[str] = set()

    async def tool_execute_sandbox(self, name: str, args: dict, context: dict[str, Any] | None = None) -> Any:
        """Authorize and dispatch using the registry's concrete sandbox outlet."""
        if self._execution_check is not None:
            await self._execution_check()
        if self._tool_registry is None or not isinstance(self._governance, PlatformGovernance):
            raise RuntimeError("sandbox dispatch requires platform governance and a tool registry")
        if name == "execute_skill_script":
            from hecate_sandbox.sandbox.skill import ApprovedSkillBundle

            context = dict(context or {})
            context.pop("_skill_gateway", None)
            observer = context.pop("_managed_skill_execution", None)
            execution = observer if isinstance(observer, ManagedSkillExecution) else ManagedSkillExecution()
            if self._skill_bundle_resolver is not None:
                identity = self._identity or {}
                if not (identity.get("task_ref") and identity.get("run_ref") and context.get("invocation_id")):
                    raise PermissionError("Skill script requires an authoritative Task, Run and action")
                context["_approved_skill_bundle"] = await self._skill_bundle_resolver(args)
            governance = self._governance
            context.setdefault("invocation_id", governance.invocation_key(name, args, context))
            action_key = governance._claim_key(name, args, context)
            sequence = 0
            child_receipts: list[tuple[str, dict, dict]] = []

            async def skill_gateway(tool_name: str, arguments: dict, parent: dict) -> Any:
                # A nested read owns a separate action. Carry only server-owned
                # scope inputs, never the parent's dispatch or approval authority.
                child = {
                    key: parent[key]
                    for key in ("task_id", "run_id", "session_id", "log_session_id", "tool_policy_rules")
                    if key in parent
                }
                nonlocal sequence
                sequence += 1
                child["invocation_id"] = f"{parent['invocation_id']}:skill:{sequence}"
                result = await self._execute_controlled_read(governance, tool_name, arguments, child)
                child_receipts.append((tool_name, dict(arguments), child))
                return result

            context["_skill_gateway"] = skill_gateway
            bundle = context.get("_approved_skill_bundle")
            if not isinstance(bundle, ApprovedSkillBundle):
                raise PermissionError("Skill script requires an approved bundle")
            uses_gateway = bool(bundle.gateway_tools)

            async def bind_receipt() -> None:
                await governance.bind_resource_receipt(action_key, name, args, {"skill_gateway": uses_gateway})

            dispatch = _SkillSandboxDispatch(self._tool_registry, bind_receipt, execution)
            result = await governance.execute_tool(dispatch, name, args, context, sandbox_only=True)
            if execution.entered and uses_gateway:
                self._skill_gateway_receipts[action_key] = child_receipts
            if not await self.authorize_tool_receipt(name, args, context):
                raise PermissionError("Skill receipt withheld by current resource authorization")
            # A direct replay must never disclose a Gateway-derived result.
            if uses_gateway and not execution.entered:
                raise PermissionError("Previously released Gateway data cannot be replayed as Skill output")
            return result
        return await self._governance.execute_tool(self._tool_registry, name, args, context, sandbox_only=True)

    async def llm_invoke(self, messages: list[dict], config: dict) -> AsyncGenerator[str, None]:
        """Invoke LLM via LLMService in streaming mode.

        After streaming completes, records cost against quotas — provider
        usage when the stream carried it, a chunk-invariant estimate marked
        ``estimated`` otherwise.
        """
        model = config.get("model", "gpt-4o")
        tools = config.get("tools")

        model_invocation = await self._begin_model_budget(messages, config)
        content_parts: list[str] = []
        usage: dict[str, Any] | None = None
        try:
            async with aclosing(
                self._llm_service.chat_stream(
                    messages=messages,
                    model=model,
                    tools=tools,
                    **_invoke_params(config),
                )
            ) as stream:
                async for chunk in stream:
                    if chunk.get("usage"):
                        usage = chunk["usage"]
                        continue
                    content = chunk.get("content", "") or ""
                    if content:
                        content_parts.append(content)
                        yield content
        except BaseException:
            await self._hold_model_budget_unknown(model_invocation)
            raise
        await self._record_cost(model, messages, "".join(content_parts), usage)
        await self._settle_model_budget(model_invocation, messages, "".join(content_parts), usage)

    async def llm_invoke_structured(
        self,
        messages: list[dict],
        config: dict,
    ) -> AsyncGenerator[dict[str, Any], None]:
        """Structured LLM invocation exposing tool_calls for the engine tool loop.

        Streams ``{"content": token, "tool_calls": None}`` chunks during streaming
        and accumulates LiteLLM's per-chunk tool_call deltas (keyed by ``index``)
        into complete tool_calls. Yields a final chunk
        ``{"content": None, "tool_calls": <list>, "finish_reason": <str|None>}``
        carrying the assembled calls and the provider end state (``tool_calls``
        is ``None`` when the LLM did not request any tools). The terminal usage
        chunk, when present, carries the same ``finish_reason`` value.

        Args:
            messages: Conversation messages for the LLM.
            config: Provider-specific configuration; ``model`` and ``tools`` are read.

        Yields:
            Structured chunks dict per stream iteration; the final chunk carries
            the accumulated ``tool_calls`` (or ``None``) and ``finish_reason``.
        """
        model = config.get("model", "gpt-4o")
        tools = config.get("tools")

        tool_call_acc: dict[int, dict[str, Any]] = {}
        content_parts: list[str] = []
        usage: dict[str, Any] | None = None
        finish_reason: str | None = None
        _facts_invocation = f"decision:{uuid.uuid4()}"
        model_invocation = await self._begin_model_budget(messages, config)
        admitted = config.get("_hecate_model_admitted")
        if admitted is not None:
            try:
                await admitted()
            except BaseException as exc:
                if model_invocation is not None and isinstance(self._governance, PlatformGovernance):
                    from hecate_governance.usage import ReleaseStatus

                    ledger = self._governance._model_budget._ledger
                    released = await ledger.release(model_invocation)
                    if released not in (ReleaseStatus.RELEASED, ReleaseStatus.NO_RESERVATION):
                        raise BudgetRefusedError("unissued model reservation could not be released") from exc
                raise

        try:
            async with aclosing(
                self._llm_service.chat_stream(
                    messages=messages,
                    model=model,
                    tools=tools,
                    **_invoke_params(config),
                )
            ) as stream:
                async for chunk in stream:
                    chunk_finish = chunk.get("finish_reason")
                    if chunk_finish:
                        finish_reason = chunk_finish
                    if chunk.get("usage"):
                        usage = chunk["usage"]
                        continue
                    content = chunk.get("content") or ""
                    if content:
                        content_parts.append(content)
                        yield {"content": content, "tool_calls": None}

                    delta_tool_calls = chunk.get("tool_calls")
                    if delta_tool_calls:
                        for tc in delta_tool_calls:
                            idx = getattr(tc, "index", 0) or 0
                            entry = tool_call_acc.setdefault(
                                idx,
                                {"id": None, "type": "function", "function": {"name": "", "arguments": ""}},
                            )
                            tc_id = getattr(tc, "id", None)
                            if tc_id:
                                entry["id"] = tc_id
                            tc_type = getattr(tc, "type", None)
                            if tc_type:
                                entry["type"] = tc_type
                            fn = getattr(tc, "function", None)
                            if fn is not None:
                                fn_name = getattr(fn, "name", None)
                                if fn_name:
                                    entry["function"]["name"] = (entry["function"].get("name") or "") + fn_name
                                fn_args = getattr(fn, "arguments", None)
                                if fn_args:
                                    entry["function"]["arguments"] = (
                                        entry["function"].get("arguments") or ""
                                    ) + fn_args
        except BaseException:
            await self._hold_model_budget_unknown(model_invocation)
            raise

        final_tool_calls: list[dict[str, Any]] | None = None
        if tool_call_acc:
            final_tool_calls = [tool_call_acc[k] for k in sorted(tool_call_acc.keys())]

        await self._record_cost(model, messages, "".join(content_parts), usage)
        await self._settle_model_budget(model_invocation, messages, "".join(content_parts), usage)

        if usage:
            # Terminal usage chunk — surfaced for consumers that account for
            # cost themselves (mirrors chat_stream's terminal chunk).
            yield {"content": None, "tool_calls": None, "usage": usage, "finish_reason": finish_reason}

        yield {"content": None, "tool_calls": final_tool_calls, "finish_reason": finish_reason}

        if final_tool_calls and self._governance is not None:
            # step7 2.6: record the model's proposed tool calls as observable
            # facts (digests only, no hidden reasoning) for diagnostics.
            self._record_tool_candidates(_facts_invocation, final_tool_calls)

    def _record_tool_candidates(self, invocation_id: str, tool_calls: list[dict[str, Any]]) -> None:
        """Emit one candidate-facts record for the model's decision point."""
        import hashlib
        import json as _json

        candidates = []
        for call in tool_calls:
            fn = call.get("function") or {}
            raw = fn.get("arguments", "")
            try:
                parsed = _json.loads(raw) if isinstance(raw, str) else (raw or {})
                digest = _json.dumps(parsed, sort_keys=True, separators=(",", ":"))
                digest = hashlib.sha256(digest.encode("utf-8")).hexdigest()
            except Exception:  # noqa: BLE001 — facts must never break the stream
                digest = hashlib.sha256(str(raw).encode("utf-8")).hexdigest()
            candidates.append({"tool_name": str(fn.get("name", "")), "arguments_digest": digest})
        try:
            self._governance.record_tool_facts(invocation_id=invocation_id, candidates=candidates)
        except Exception:  # noqa: BLE001 — facts are diagnostics, never fatal
            logger.debug("tool facts recording failed", exc_info=True)

    async def can_admit_model(self, messages: list[dict], config: dict) -> bool:
        """Check current budget headroom for a prospective model call, using the normal reservation estimate."""
        gov = self._governance if isinstance(self._governance, PlatformGovernance) else None
        if gov is None or gov._model_budget is None:
            return True
        from hecate.ops.budget_reservations import QuotaBudgetLedger

        ledger = gov._model_budget._ledger
        units = self._model_reservation_units(messages, config)
        try:
            if isinstance(ledger, QuotaBudgetLedger):
                return await ledger.can_reserve_units(units)
            return await ledger.remaining() >= units
        except Exception:  # noqa: BLE001 — unreadable budget cannot authorize correction
            return False

    @staticmethod
    def _model_reservation_units(messages: list[dict], config: dict) -> int:
        return _estimate_usage(messages, "")["total_tokens"] + int(config.get("max_tokens") or 4096)

    async def _begin_model_budget(self, messages: list[dict], config: dict) -> str | None:
        """Reserve budget for one metered model call (None = unmetered)."""
        gov = self._governance if isinstance(self._governance, PlatformGovernance) else None
        if gov is None or gov._model_budget is None:  # noqa: SLF001
            return None
        try:
            return await gov.begin_model_call(estimated_units=self._model_reservation_units(messages, config))
        except BudgetRefusedError as exc:
            raise ModelBudgetAdmissionRefusedError(str(exc)) from exc

    async def _settle_model_budget(
        self,
        invocation_id: str | None,
        messages: list[dict],
        output: str,
        usage: dict[str, Any] | None,
    ) -> None:
        if invocation_id is None:
            return
        gov = self._governance if isinstance(self._governance, PlatformGovernance) else None
        if gov is None:
            return
        if usage:
            units = int(usage.get("prompt_tokens", 0)) + int(usage.get("completion_tokens", 0))
            status = "estimated" if usage.get("estimated") else "actual"
        else:
            estimated = _estimate_usage(messages, output)
            units = int(estimated.get("prompt_tokens", 0)) + int(estimated.get("completion_tokens", 0))
            status = "estimated"
        await gov.settle_model_call(invocation_id, units=units, status=status)

    async def _hold_model_budget_unknown(self, invocation_id: str | None) -> None:
        if invocation_id is None:
            return
        gov = self._governance if isinstance(self._governance, PlatformGovernance) else None
        if gov is None:
            return
        await gov.hold_model_call_unknown(invocation_id)

    async def _record_cost(self, model: str, messages: list[dict], output: str, usage: dict[str, Any] | None) -> None:
        """Record cost usage against quotas after LLM invocation.

        Uses the provider usage when the stream carried it; otherwise falls
        back to a chunk-invariant estimate (logged with ``estimated``).
        """
        resolved = dict(usage) if usage else _estimate_usage(messages, output)
        prompt = resolved.get("prompt_tokens", 0) or 0
        completion = resolved.get("completion_tokens", 0) or 0
        total = prompt + completion
        if resolved.get("estimated"):
            logger.info(
                "LLM cost recorded from estimate (provider usage unavailable): model=%s tokens=%d",
                model,
                total,
            )
        if isinstance(self._governance, PlatformGovernance) and self._governance._model_budget is not None:
            return
        if _quota_service_factory is None or total == 0:
            return
        try:
            service = _quota_service_factory(self._db, self._workspace_id)
            cost_estimate = total * _COST_PER_TOKEN

            if self._workspace_id:
                await service.record_usage(
                    resource_type="cost",
                    scope="workspace",
                    scope_id=self._workspace_id,
                    window_type="monthly",
                    amount=cost_estimate,
                )
            if self._agent_id:
                await service.record_usage(
                    resource_type="cost",
                    scope="agent",
                    scope_id=self._agent_id,
                    window_type="monthly",
                    amount=cost_estimate,
                )
        except Exception:
            logger.debug("Cost recording skipped")

    async def tool_execute(self, name: str, args: dict, context: dict | None = None) -> Any:
        """Execute a tool by name via ToolRegistry.

        Every call is judged by the governance service first (safety floor +
        policy, per call, no result caching). An assembly without a governance
        service is refused outright — no context-free executor path exists.
        Denials raise :class:`GovernanceDeniedError`, which the runtime
        ToolWorker converts into an error tool result.

        Args:
            name: The registered tool name.
            args: Keyword arguments to pass to the tool.
            context: Optional execution context.

        Returns:
            The tool's return value.
        """
        if self._execution_check is not None:
            await self._execution_check()
        if self._tool_registry is None:
            raise RuntimeError("ToolRegistry not configured in RuntimePort")
        if self._governance is None:
            raise RuntimeError("governance service not configured; refusing context-free tool execution")
        if name == "memory_search" and self._identity is not None:
            resolver = self._identity.get("resolve_source_scopes")
            if callable(resolver):
                context = {**(context or {}), "resolve_source_scopes": resolver}
        if name == "execute_skill_script":
            return await self.tool_execute_sandbox(name, args, context)
        if isinstance(self._governance, PlatformGovernance):
            from hecate.tools.gateway.connector import is_controlled_connector

            if is_controlled_connector(name):
                return await self._execute_controlled_read(self._governance, name, args, context)
            return await self._governance.execute_tool(self._tool_registry, name, args, context)
        decision = await self._governance.authorize_tool_call(name=name, arguments=args, context=context)
        if not decision.allowed:
            from hecate.core.composition.governance import GovernanceDeniedError

            raise GovernanceDeniedError(decision.reason)
        return await self._tool_registry.execute(name, args, context)

    async def _resolve_runtime_connector(
        self, governance: PlatformGovernance, name: str, arguments: dict
    ) -> tuple[CallerIdentity, ConnectorGrant, FederatedCatalog]:
        from fnmatch import fnmatchcase

        from hecate.contracts.execution.request import TaskAuthorizationSnapshot
        from hecate.core.database import async_session_factory
        from hecate.execution.task_authorization import TaskAuthorizationSurface, check_task_action_authorization
        from hecate.tools.api.mcp import get_mcp_manager
        from hecate.tools.gateway.authz import CallerIdentity
        from hecate.tools.gateway.connector import connector_grant
        from hecate.tools.gateway.federation import FederatedCatalog
        from hecate.tools.policy.environment import SERVER_ENVIRONMENT, EnvironmentTier

        if self._workspace_id is None or self._identity is None or not self._identity.get("actor"):
            raise PermissionError("Controlled connector requires a bound runtime principal")
        task_ceiling = governance.task_ceiling_basis()
        if (
            task_ceiling is None
            or governance.evidence_writer is None
            or governance._environment.tier is not EnvironmentTier.SERVER
        ):
            raise PermissionError("Controlled connector requires task authorization and authoritative evidence")

        principal = governance.claim_principal()
        workspace = str(self._workspace_id)
        identity = CallerIdentity(
            workspace_id=workspace,
            scope="workspace",
            authenticated=True,
            actor=principal.actor,
            agent_principal=principal.agent_principal,
            on_behalf_of=principal.on_behalf_of,
            delegation_id=principal.delegation_id,
            deployment_id=principal.deployment_id,
            data_domains=principal.domains,
        )
        grant = connector_grant(name, arguments, identity, SERVER_ENVIRONMENT)
        if grant is None or grant.action != "read" or grant.token_exchange is not None:
            raise PermissionError("Runtime connectors require a task-bound T0 read grant without token exchange")
        surface = TaskAuthorizationSurface.from_dict(
            {
                "scope_tool_patterns": task_ceiling["scope_tool_patterns"],
                "destination_arg_keys": ["destination"],
            }
        )
        if not any(
            fnmatchcase(name, pattern) for patterns in surface.scope_tool_patterns.values() for pattern in patterns
        ):
            raise PermissionError("Connector operation is missing from the task authorization surface")
        snapshot = TaskAuthorizationSnapshot.from_dict(
            {
                "max_grantable_scope": task_ceiling["max_grantable_scope"],
                "source_scopes": task_ceiling["source_scopes"],
                "egress_policy": task_ceiling["egress_policy"],
            }
        )
        denial = check_task_action_authorization(snapshot, surface, name, {"destination": grant.destination})
        if denial is not None:
            raise PermissionError(denial.reason)
        catalog = FederatedCatalog(async_session_factory, get_mcp_manager())
        await catalog.verify_connector_target(name, grant)
        return identity, grant, catalog

    async def _authorize_bound_connector_receipt(
        self, governance: PlatformGovernance, name: str, arguments: dict, context: dict, action_key: str
    ) -> ConnectorGrant:
        from hecate_governance.claims import identity_matches
        from hecate_runtime.action_ledger import tool_arguments_digest

        from hecate.tools.gateway.connector import connector_grant
        from hecate.tools.policy.environment import SERVER_ENVIRONMENT

        record = await governance.resource_receipt(action_key)
        identity, grant, _ = await self._resolve_runtime_connector(governance, name, arguments)
        if (
            record is None
            or not (record.completed and record.succeeded)
            or not identity_matches(
                record, name, tool_arguments_digest(arguments), governance.claim_principal().fingerprint()
            )
            or record.result != grant.receipt_basis()
        ):
            raise PermissionError("Connector receipt does not match the current resource and field binding")
        verdict = await governance.preflight(name, arguments, context, receipt_only=True)
        if not verdict.allowed:
            raise PermissionError("Connector receipt refused by current platform policy")
        if connector_grant(name, arguments, identity, SERVER_ENVIRONMENT) != grant:
            raise PermissionError("Connector grant changed during receipt authorization")
        self._resource_receipt_tools.add(name)
        return grant

    async def is_resource_receipt_tool(self, name: str) -> bool:
        """Keep externally bound results out of storage that only checks source scopes."""
        from hecate.tools.gateway.connector import is_controlled_connector

        if name in self._resource_receipt_tools or is_controlled_connector(name) or name == "execute_skill_script":
            return True
        describe = getattr(self._governance, "metadata_lookup", None)
        if describe is None:
            return True
        try:
            metadata = await describe(name)
        except (PermissionError, ValueError, RuntimeError):
            return True
        source = metadata.get("source")
        return not self._ordinary_receipt_source(name, source)

    def _ordinary_receipt_source(self, name: str, source: str | None) -> bool:
        if source is not None:
            return source in {"builtin", "custom"}
        # Legacy host registries may omit source metadata. An external
        # registry or an ambiguous federated name still needs evidence.
        lookup = getattr(self._tool_registry, "external_receipt_binding", None)
        return "__" not in name and not iscoroutinefunction(lookup)

    async def authorize_tool_receipt(self, name: str, arguments: dict, context: dict) -> bool:
        """Check current authority before a host returns a recorded tool result."""
        from hecate.tools.gateway.connector import is_controlled_connector

        governance = self._governance
        if not isinstance(governance, PlatformGovernance):
            return not is_controlled_connector(name) and name != "execute_skill_script"
        action_key = governance._claim_key(name, arguments, context)
        return await self._authorize_resource_receipt(governance, action_key, name, arguments, context)

    async def _authorize_resource_receipt(
        self, governance: PlatformGovernance, action_key: str, name: str, arguments: dict, context: dict
    ) -> bool:
        from hecate_governance.claims import identity_matches
        from hecate_runtime.action_ledger import tool_arguments_digest

        from hecate.tools.gateway.connector import is_controlled_connector
        from hecate.tools.gateway.errors import GatewayError

        try:
            record = await governance.resource_receipt(action_key)
            if name == "execute_skill_script":
                if (
                    record is None
                    or not (record.completed and record.succeeded)
                    or not identity_matches(
                        record, name, tool_arguments_digest(arguments), governance.claim_principal().fingerprint()
                    )
                ):
                    raise PermissionError("Skill receipt has no verified original execution binding")
                if record.result == {"skill_gateway": True}:
                    children = self._skill_gateway_receipts.get(action_key)
                    if children is None:
                        raise PermissionError("Gateway-derived Skill receipt has no live release evidence")
                    for tool, child_arguments, child_context in children:
                        child_key = governance._claim_key(tool, child_arguments, child_context)
                        await self._authorize_bound_connector_receipt(
                            governance, tool, child_arguments, child_context, child_key
                        )
                elif record.result != {"skill_gateway": False}:
                    raise PermissionError("Skill receipt resource binding is invalid")
                verdict = await governance.preflight(name, arguments, context, receipt_only=True)
                if not verdict.allowed:
                    raise PermissionError("Skill receipt refused by current platform policy")
                return True
            if is_controlled_connector(name):
                await self._authorize_bound_connector_receipt(governance, name, arguments, context, action_key)
                return True
            if record is None:
                describe = governance.metadata_lookup
                source = (await describe(name)).get("source") if describe is not None else None
                if self._ordinary_receipt_source(name, source):
                    return True
                raise PermissionError("External receipt has no verified original execution binding")
            basis = record.result
            if (
                not (record.completed and record.succeeded)
                or not identity_matches(
                    record, name, tool_arguments_digest(arguments), governance.claim_principal().fingerprint()
                )
                or not isinstance(basis, dict)
            ):
                raise PermissionError("Receipt does not match its original action and principal")
            if "registry_route" in basis:
                lookup = getattr(self._tool_registry, "external_receipt_binding", None)
                route = await lookup(name) if iscoroutinefunction(lookup) else None
                if route is None or basis != governance.registry_receipt_basis(route):
                    raise PermissionError("Registry route changed since execution")
            elif "rest_write_refusal" in basis:
                if basis != governance.rest_write_refusal_basis():
                    raise PermissionError("REST write refusal does not match its original profile")
            else:
                raise PermissionError("Resource receipt no longer has an active connector grant")
            if not (await governance.preflight(name, arguments, context, receipt_only=True)).allowed:
                raise PermissionError("Receipt refused by current platform policy")
        except (GatewayError, PermissionError, ValueError, RuntimeError) as exc:
            logger.info("runtime receipt withheld: tool=%s invocation=%s reason=%s", name, action_key, exc)
            return False
        return True

    async def _execute_controlled_read(
        self, governance: PlatformGovernance, name: str, arguments: dict, context: dict | None
    ) -> Any:
        from hecate.tools.gateway.connector import ConnectorDispatch, connector_grant, identity_headers
        from hecate.tools.policy.environment import SERVER_ENVIRONMENT

        context = dict(context or {})
        context.setdefault("invocation_id", governance.invocation_key(name, arguments, context))
        action_key = governance._claim_key(name, arguments, context)
        identity, grant, catalog = await self._resolve_runtime_connector(governance, name, arguments)

        async def dispatch(tool_name: str, args: dict, _context: dict | None) -> Any:
            if connector_grant(tool_name, args, identity, SERVER_ENVIRONMENT) != grant:
                raise PermissionError("Connector grant changed before runtime dispatch")
            await governance.bind_resource_receipt(action_key, tool_name, args, grant.receipt_basis())
            if self._execution_check is not None:
                await self._execution_check()
            return await catalog.call_federated_tool(
                tool_name, args, identity.workspace_id, False, identity_headers(identity), grant=grant
            )

        metadata = await self._tool_registry.describe(name)
        result = await governance.execute_tool(
            ConnectorDispatch(dispatch),
            name,
            arguments,
            {**(context or {}), "tool_metadata": metadata, "tool_side_effect": "read"},
        )
        current_grant = await self._authorize_bound_connector_receipt(governance, name, arguments, context, action_key)
        return current_grant.release(result)

    async def knowledge_query(self, query: str, kb_ids: list[UUID]) -> list[dict]:
        """Query knowledge bases via knowledge_base_service.

        Args:
            query: The search query string.
            kb_ids: UUIDs of the knowledge bases to search.

        Returns:
            A list of document chunk dicts.
        """

        port = AgentExecutionPort(self._db)
        return await port.knowledge_query(query, kb_ids)

    async def checkpoint_save(self, state: dict) -> UUID:
        """Save checkpoint via CheckpointStore."""
        return uuid.uuid4()

    async def checkpoint_load(self, checkpoint_id: UUID) -> dict:
        """Load checkpoint via CheckpointStore."""
        return {}

    async def conversation_load(self, session_id: UUID) -> list[dict]:
        """Load conversation history for a session."""
        return []

    async def conversation_save(self, session_id: UUID, messages: list[dict]) -> None:
        """Persist conversation messages for a session."""
        pass

    async def create_span(
        self,
        name: str,
        parent_id: str | None = None,
        attributes: dict[str, Any] | None = None,
    ) -> SpanContext | None:
        """Create an observability span via the shared OTel adapter."""
        return create_otel_span(name, parent_id=parent_id, attributes=attributes)

    async def end_span(
        self,
        span_id: str,
        output_data: dict[str, Any] | None = None,
        usage: dict[str, int] | None = None,
    ) -> None:
        """End an observability span via the shared OTel adapter."""
        end_otel_span(span_id, output_data=output_data, usage=usage)

    async def agent_execute(
        self,
        agent_id: UUID,
        messages: list[dict],
        channel_snapshot: dict,
        context: dict | None = None,
        agent_definition: Any | None = None,
    ) -> dict:
        """Execute an agent by ID via AgentExecutionPort.

        Args:
            agent_id: UUID of the agent to execute.
            messages: Conversation messages from parent graph.
            channel_snapshot: Read-only channel state snapshot.
            context: Optional execution context.
            agent_definition: Optional AgentDefinition for per-invocation overrides.

        Returns:
            Dict with response, usage, and optionally tool_calls.
        """

        port = AgentExecutionPort(
            self._db,
            pre_hook=self._pre_hook,
            post_hook=self._post_hook,
            context_engine=self._context_engine,
        )
        return await port.agent_execute(agent_id, messages, channel_snapshot, context, agent_definition)

    async def context_assemble(
        self,
        messages: list[dict],
        tools: list[dict] | None,
        session_id: UUID,
        model: str = "gpt-4o",
    ) -> dict:
        """Assemble context with provider-specific shaping (4.11).

        Applies the shaping strategy resolved from the model name so each
        provider receives a conversation shape it accepts (system-message
        consolidation for Claude, orphan tool-message dropping for OpenAI).
        """
        from hecate_runtime.context_shaping import shape_context

        shaped_messages, shaped_tools, strategy = shape_context(messages, tools, model)
        return {
            "messages": shaped_messages,
            "tools": shaped_tools,
            "metadata": {"shaping_strategy": strategy},
        }

    async def evidence_query(
        self,
        session_id: UUID,
        min_importance: float | None = None,
        limit: int = 100,
    ) -> list[dict]:
        """Query persisted evidence records for a session (4.8).

        M1-T5a: evidence rows carry their source scopes in ``provenance``;
        rows whose scopes the port identity's currently granted scopes do
        not fully cover are withheld before any content is returned —
        revocation hides the evidence at the next read.
        """
        from sqlalchemy import select

        from hecate.models.evidence import EvidenceModel

        identity = self._identity if isinstance(self._identity, dict) else {}
        allowed_source_scopes: set[str] | None
        resolver = identity.get("resolve_source_scopes")
        if callable(resolver):
            # M1-T5a: resolve the VERIFIED calling principal's scopes live at
            # every read — same-agent principals are distinguished and a
            # mid-run revocation reaches the next query.
            resolved = await resolver()
            allowed_source_scopes = {str(scope) for scope in resolved} if isinstance(resolved, list) else None
        else:
            raw_scopes = identity.get("allowed_source_scopes")
            allowed_source_scopes = {str(scope) for scope in raw_scopes} if isinstance(raw_scopes, list) else None

        stmt = select(EvidenceModel).where(EvidenceModel.session_id == session_id, ~EvidenceModel.deleted)
        if self._workspace_id is not None:
            stmt = stmt.where(EvidenceModel.workspace_id == self._workspace_id)
        if min_importance is not None:
            stmt = stmt.where(EvidenceModel.importance >= min_importance)
        stmt = stmt.order_by(EvidenceModel.created_at.desc()).limit(limit)
        rows = (await self._db.execute(stmt)).scalars().all()
        return [
            {
                "id": str(row.id),
                "session_id": str(row.session_id),
                "tool_name": row.tool_name,
                "tool_arguments": row.tool_arguments,
                "raw_content": row.raw_content,
                "normalized_content": row.normalized_content,
                "is_error": row.is_error,
                "importance": row.importance,
                "source_type": row.source_type,
                "provenance": row.provenance,
                "created_at": row.created_at.isoformat() if row.created_at else None,
            }
            for row in rows
            if self._evidence_visible(row, allowed_source_scopes)
        ]

    @staticmethod
    def _evidence_visible(row: Any, allowed_source_scopes: set[str] | None) -> bool:
        """Fail-closed source-scope visibility for one evidence row.

        Unclassified rows (no provenance scopes) stay visible; classified
        rows require every source scope to be among the caller's granted
        scopes. When the port carries no identity scopes at all, classified
        rows are hidden — evidence that derives from restricted sources is
        never returned to a caller without the grant.
        """
        provenance = row.provenance
        if provenance is None:
            return True
        if not isinstance(provenance, dict):
            return False
        item_scopes = provenance.get("source_scopes", [])
        if not isinstance(item_scopes, list) or any(
            not isinstance(scope, str) or not scope.strip() for scope in item_scopes
        ):
            return False
        return not item_scopes or set(item_scopes) <= (allowed_source_scopes or set())


def create_runtime_port(
    db: AsyncSession,
    llm_service: Any,
    tool_registry: Any = None,
    pre_hook: Any = None,
    post_hook: Any = None,
    context_engine: Any = None,
    workspace_id: UUID | None = None,
    agent_id: UUID | None = None,
    identity: dict[str, Any] | None = None,
    governance: Any = None,
    skill_bundle_resolver: Callable[[dict[str, Any]], Awaitable[Any]] | None = None,
    execution_check: Callable[[], Awaitable[None]] | None = None,
) -> RuntimePort:
    """Create a production RuntimePort adapter.

    Args:
        db: Database session for service lookups.
        llm_service: The LLMService instance for LLM invocations.
        tool_registry: Optional ToolRegistry for tool execution.
        pre_hook: Optional PreLLMHook for input safety checks.
        post_hook: Optional PostLLMHook for output safety checks.
        context_engine: Optional ContextEngine for message selection/compression.
        workspace_id: Optional workspace scope for the executing session.
        agent_id: Optional agent scope (drives principal revocation checks).
        identity: Optional verified entry identity (``actor``, ``agent_principal``,
            ``on_behalf_of``, ``delegation_id``, ``data_domains``,
            ``deployment_id``) attributed to tool calls.
        skill_bundle_resolver: Optional server-owned resolver for the frozen Task's Skill scripts.
        execution_check: Optional live authority check at tool dispatch boundaries.
        governance: Optional pre-built governance facade; when omitted the
            platform default is assembled from settings (mode ``audit``).

    Returns:
        A concrete RuntimePort wired to production services.
    """
    if governance is None:
        from hecate.core.composition.governance import build_platform_governance

        governance = build_platform_governance(db, agent_id=agent_id, identity=identity, workspace_id=workspace_id)
    elif isinstance(governance, PlatformGovernance) and identity is not None:
        governance = governance.with_identity(identity, workspace_id)
    return _ProductionRuntimePort(
        db=db,
        llm_service=llm_service,
        tool_registry=tool_registry,
        workspace_id=workspace_id,
        agent_id=agent_id,
        pre_hook=pre_hook,
        post_hook=post_hook,
        context_engine=context_engine,
        governance=governance,
        identity=identity,
        skill_bundle_resolver=skill_bundle_resolver,
        execution_check=execution_check,
    )
