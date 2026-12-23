"""Interactive entry execution on the Deep Agents harness (M2-T1c-2).

The tool-driven chat entry engine behind ``EntryExecutionService``: the
same observable contract as ``ControllerEntryEngine`` (non-streaming
response dict, streaming message/values chunks, session-state persistence,
engine-event envelopes), with the reasoning loop running on the Deep
Agents execution backend through the unchanged ``AgentExecutionBackend``
contract. Tool calls keep the entry's governed pipeline — the bridge
executor is the shared ``ToolCallExecutor`` over the entry's port, so
access policy, approval callbacks, tool rules, middleware chains and the
action ledger semantics are the entry assembly's, never the harness's.

Model passthrough (no tools) never enters this engine: the entry service
keeps the controller engine for plain conversations.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import uuid
from collections.abc import AsyncIterator
from functools import partial
from typing import Any

from anyio import CancelScope
from hecate_runtime.errors import ApprovalWaitSignal, ExecutionStoppedError

from hecate.contracts.execution.durable import TaskLifecycleState as LifecycleState
from hecate.contracts.execution.events import EventKind
from hecate.contracts.execution.references import BackendRef, RefKind
from hecate.contracts.execution.request import ExecutionRequest, TraceCorrelation
from hecate.core.composition.deepagents import assemble_deepagents_config, create_deepagents_backend


def bridge_for(effective_tools: list[dict[str, Any]], port: Any) -> Any:
    """The authorized tool bridge over the port's governed dispatch."""
    from hecate_deepagents.tools import ToolBridge, ToolDefinition

    definitions = [
        ToolDefinition(
            name=tool["function"]["name"],
            description=tool["function"].get("description", ""),
            parameters=tool["function"].get("parameters") or {"type": "object", "properties": {}},
        )
        for tool in effective_tools
        if isinstance(tool, dict) and isinstance(tool.get("function"), dict)
    ]
    return ToolBridge(definitions, port.tool_execute) if definitions else None


def _entry_binding(
    *,
    platform_run_id: str,
    model: str,
    system_prompt: str,
    tool_names: list[str],
    agent_version: str,
    limits: Any,
    model_options: dict[str, Any] | None = None,
) -> Any:
    """The frozen interactive harness binding for the platform run.

    The limits facts mirror the platform assembly's exact shape, so the
    takeover rebuild drifts only when a real configuration fact changed.
    """
    from hecate_deepagents.recovery import ADAPTER_VERSION, CHECKPOINT_FORMAT_VERSION

    from hecate.core.composition.harness import HarnessBinding, harness_sdk_version

    return HarnessBinding(
        platform_run_id=platform_run_id,
        harness_sdk_version=harness_sdk_version(),
        adapter_version=ADAPTER_VERSION,
        agent_version=agent_version,
        checkpoint_format_version=CHECKPOINT_FORMAT_VERSION,
        model=model,
        model_options=model_options,
        system_prompt=system_prompt,
        limits={
            "max_model_calls": getattr(limits, "max_model_calls", None),
            "recursion_limit": getattr(limits, "recursion_limit", None),
        },
        tool_names=tuple(sorted(tool_names)),
        checkpoint_store=True,
        gateway=True,
    )


logger = logging.getLogger(__name__)

_TERMINAL_STATES = frozenset({"succeeded", "failed", "cancelled", "paused", "unknown"})


class _ConversationTee:
    """The session-state helper's conversation view over harness events."""

    def __init__(self) -> None:
        self.last_model_messages: list[dict[str, Any]] | None = None
        self.turn_messages: list[dict[str, Any]] = []


def _synthesize_exchange(
    events: list[dict[str, Any]], final_text: str
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Rebuild the model-visible exchange from normalized harness events.

    Tool proposals become assistant ``tool_calls`` messages and their
    results the paired ``tool`` messages, in causal order; the streamed
    text deltas join the proposal they preceded. The controller engine's
    session persistence consumes the same shapes.
    """
    exchange: list[dict[str, Any]] = []
    pending_text = ""
    for event in events:
        kind = event.get("type") or (event.get("payload") or {}).get("type")
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else event
        if kind == "text_delta":
            pending_text += str(payload.get("text") or "")
            continue
        if kind == "tool_proposal":
            calls = payload.get("calls") or []
            if calls:
                exchange.append(
                    {
                        "role": "assistant",
                        "content": pending_text,
                        "tool_calls": [
                            {
                                "id": call.get("id"),
                                "type": "function",
                                "function": {
                                    "name": call.get("name"),
                                    "arguments": json.dumps(call.get("arguments") or {}, ensure_ascii=False),
                                },
                            }
                            for call in calls
                            if isinstance(call, dict)
                        ],
                    }
                )
            pending_text = ""
            continue
        if kind == "tool_result":
            exchange.append(
                {
                    "role": "tool",
                    "tool_call_id": payload.get("tool_call_id"),
                    "content": payload.get("content"),
                    "is_error": bool(payload.get("is_error")),
                }
            )
    if answer := final_text or pending_text:
        exchange.append({"role": "assistant", "content": answer})
    conversation = [message for message in exchange if message.get("role") != "assistant" or message.get("tool_calls")]
    return exchange, conversation


class HarnessEntryEngine:
    """The Deep Agents entry engine behind the entry execution contract."""

    def __init__(
        self,
        port: Any,
        db: Any = None,
        pre_tool_hook: Any = None,
        post_tool_hook: Any = None,
        checkpoint_store: Any = None,
        event_store: Any = None,
        access_policy: Any = None,
        approval_callback: Any = None,
        tool_policy_rules: list | None = None,
        middleware_chains: dict | None = None,
        denial_tracker: Any = None,
        registry_session_factory: Any = None,
        **_: Any,
    ) -> None:
        self._port = port
        self._db = db
        self._registry_session_factory = registry_session_factory
        self._checkpoint_store = checkpoint_store
        self._event_store = event_store
        self._access_policy = access_policy
        self._approval_callback = approval_callback
        self._tool_policy_rules = tool_policy_rules
        self._middleware_chains = middleware_chains
        self._denial_tracker = denial_tracker
        # The controller engine instance owns the session-state contract
        # (history restore, snapshot persist, session-log receipts); the
        # harness engine reuses it so both paths persist identical shapes.
        from hecate.execution.controller_entry import ControllerEntryEngine

        self._state = ControllerEntryEngine(
            port,
            db=db,
            pre_tool_hook=pre_tool_hook,
            post_tool_hook=post_tool_hook,
            checkpoint_store=checkpoint_store,
            event_store=event_store,
            access_policy=access_policy,
            approval_callback=approval_callback,
            tool_policy_rules=tool_policy_rules,
            middleware_chains=middleware_chains,
            denial_tracker=denial_tracker,
        )
        self._executor = self._build_executor()

    def _build_executor(self) -> Any:
        from hecate_runtime.tool_call_executor import ToolCallExecutor

        from hecate.execution.controller_entry import port_pre_approval_check

        return ToolCallExecutor(
            port=self._port,
            pre_tool_hook=getattr(self._state, "_pre_tool_hook", None),
            post_tool_hook=getattr(self._state, "_post_tool_hook", None),
            access_policy=self._access_policy,
            approval_callback=self._approval_callback,
            pre_approval_check=port_pre_approval_check(self._port),
            tool_rules=self._tool_policy_rules,
            middleware_chains=self._middleware_chains,
            denial_tracker=self._denial_tracker,
            event_store=self._event_store,
        )

    async def _dispatch_tool(self, name: str, arguments: dict[str, Any], *, session_uuid: uuid.UUID) -> Any:
        """One governed business dispatch (the entry assembly's pipeline)."""
        result = await self._executor.execute_call(
            {
                "id": f"harness-{name}-{uuid.uuid4().hex[:8]}",
                "function": {"name": name, "arguments": arguments},
            },
            context={"session_id": str(session_uuid)},
            node_id="harness-entry",
        )
        content = result.get("content") if isinstance(result, dict) else None
        if isinstance(content, str):
            try:
                return json.loads(content)
            except ValueError:
                return content
        return content

    async def execute(
        self,
        *,
        messages: list[dict] | None = None,
        model: str = "gpt-4o",
        system_prompt: str = "You are a helpful assistant.",
        tools: list[dict] | None = None,
        stream: bool = False,
        session_id: str | uuid.UUID | None = None,
        agent_id: str | uuid.UUID | None = None,
        user_id: str | uuid.UUID | None = None,
        agent_persona: str | None = None,
        max_iterations: int = 10,
        workspace_id: uuid.UUID | None = None,
        agent_version: int | None = None,
        skill_ref_manifest: list[dict[str, Any]] | None = None,
        resume_interrupted: bool = False,
        run_ref: dict[str, str] | None = None,
        execution_context: dict[str, Any] | None = None,
        model_options: dict[str, Any] | None = None,
        output_schema: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any] | AsyncIterator[dict[str, Any]]:
        """Execute one entry run on the Deep Agents harness."""
        if output_schema is not None and stream:
            raise ValueError("structured harness output requires buffered delivery")
        # Retired graph-only modes and features refuse exactly like the
        # controller engine — the admission contract is engine-independent.
        self._state._refuse_retired(
            kwargs.get("agent_mode", "chat"),
            kwargs.get("kb_ids"),
            kwargs.get("citation_provenance"),
            kwargs.get("grounding_scoring"),
            kwargs.get("enable_suggestions", False),
            kwargs.get("generate_opening", False),
        )
        if kwargs.get("input_data") is not None:
            raise ValueError("input_data requires workflow mode and a channel mapping")
        session_uuid = session_id if isinstance(session_id, uuid.UUID) else uuid.UUID(str(session_id or uuid.uuid4()))
        from hecate.core.composition.runtime_port_adapter import _invoke_params

        # A structured run always freezes its managed model options, even
        # when the caller uses defaults, so recovery reassembles accounting.
        if output_schema is not None and model_options is None:
            model_options = {}
        model_options = _invoke_params(model_options) if model_options is not None else None
        messages = messages or []
        if not resume_interrupted:
            messages = await self._state._restore_chat_history(
                session_uuid, messages, user_id=user_id, agent_id=agent_id
            )
        system_prompt = await self._state._resolve_system_prompt(
            system_prompt, agent_id, agent_version, skill_ref_manifest, agent_persona
        )
        effective_tools = [
            tool for tool in (tools or []) if isinstance(tool, dict) and isinstance(tool.get("function"), dict)
        ]
        from hecate_deepagents import ExecutionLimits
        from hecate_deepagents.tools import ToolBridge, ToolDefinition

        definitions = [
            ToolDefinition(
                name=tool["function"]["name"],
                description=tool["function"].get("description", ""),
                parameters=tool["function"].get("parameters") or {"type": "object", "properties": {}},
            )
            for tool in effective_tools
        ]
        dispatch_tool = partial(self._dispatch_tool, session_uuid=session_uuid)
        bridge = ToolBridge(definitions, dispatch_tool) if definitions else None
        limits = ExecutionLimits(max_model_calls=max_iterations or 10)
        identity = (
            run_ref
            if run_ref is not None
            else {
                "issuer_domain": "hecate-entry",
                "run_id": str(session_uuid),
            }
        )

        # M2-T1c: durable interactive governance. When durable governance is
        # required (production PostgreSQL backend, explicit durable store, or
        # require_durable=True), missing storage, missing Task/Run binding,
        # missing lease, or assembly failure MUST fail closed rather than
        # silently degrading to the non-durable in-process backend. Dev/test
        # stub mode keeps the non-durable preview path.
        durable_required = bool(definitions) and self._is_durable_required(kwargs)
        durable = await self._resolve_durable_boundary(kwargs)
        durable_store = durable["store"] if durable is not None else None
        platform_run_id = kwargs.get("platform_run_id")
        platform_task_id = kwargs.get("platform_task_id")
        if durable_required:
            missing: list[str] = []
            if durable_store is None:
                missing.append("durable_store")
            if not platform_task_id:
                missing.append("platform_task_id")
            if not platform_run_id:
                missing.append("platform_run_id")
            if workspace_id is None:
                missing.append("workspace_id")
            if self._db is None:
                missing.append("db_session")
            if missing:
                corr_reason = kwargs.get("correlation_reason")
                suffix = f" (correlation: {corr_reason})" if corr_reason else ""
                raise ExecutionStoppedError(
                    "durable_run_binding_missing",
                    f"durable harness governance requires {', '.join(missing)}{suffix}",
                )
        use_durable = (
            bool(definitions)
            and durable is not None
            and bool(platform_run_id)
            and bool(platform_task_id)
            and workspace_id is not None
            and self._db is not None
        )
        if use_durable:
            backend, config = await self._assemble_durable(
                durable,
                workspace_id=workspace_id,
                platform_task_id=str(platform_task_id),
                platform_run_id=str(platform_run_id),
                session_uuid=session_uuid,
                user_id=user_id,
                agent_id=agent_id,
                model=model,
                model_options=model_options,
                system_prompt=system_prompt,
                messages=messages,
                effective_tools=effective_tools,
                limits=limits,
                agent_version=agent_version,
                output_schema=output_schema,
            )
        else:
            config = assemble_deepagents_config(
                self._port,
                model_config={"model": model, **(model_options or {})},
                tool_bridge=bridge,
                system_prompt=system_prompt,
                limits=limits,
            )
            backend = create_deepagents_backend()
        request = ExecutionRequest(
            contract_version="0.1",
            # The durable branch anchors the PLATFORM Task/Run identity: the
            # durable record's lease assertion (task_dispatch_lease_key of
            # the correlated task) and the gateway's references all
            # validate against it — a session-scoped identity would fail
            # the durable save.
            task_ref=(
                BackendRef(RefKind.TASK, "hecate", str(platform_task_id))
                if use_durable
                else BackendRef(RefKind.TASK, "hecate-entry", str(session_uuid))
            ),
            run_ref=(
                BackendRef(RefKind.RUN, "hecate", str(platform_run_id))
                if use_durable
                else BackendRef(RefKind.RUN, "hecate-entry", str(session_uuid))
            ),
            deployment_ref=BackendRef(RefKind.DEPLOYMENT, "hecate-entry", str(workspace_id or session_uuid)),
            authorization_ref=BackendRef(RefKind.AUTHORIZATION, "hecate-entry", str(session_uuid)),
            input={"messages": messages, **({"output_schema": output_schema} if output_schema is not None else {})},
            idempotency_key=(
                f"harness-entry:{workspace_id}:{platform_run_id}"
                if use_durable
                else f"entry:{identity.get('issuer_domain')}:{identity.get('run_id')}"
            ),
            trace_correlation=TraceCorrelation(trace_id=str(session_uuid)),
            backend_config_ns={"deepagents": config},
        )
        lease = config.get("lease") if use_durable else None
        try:
            receipt = backend.submit(request)
        except BaseException:
            if lease is not None:
                with CancelScope(shield=True), contextlib.suppress(Exception):
                    await asyncio.to_thread(
                        durable_store.leases.release,
                        lease.lease_key,
                        lease.holder,
                        fencing_token=lease.fencing_token,
                    )
            raise
        wrap_up = None
        heartbeat = None
        if lease is not None:
            entry_task_ref = BackendRef(RefKind.TASK, "hecate", str(platform_task_id))

            async def heartbeat() -> None:
                renewed = await asyncio.to_thread(
                    durable_store.leases.renew, lease.lease_key, lease.holder, 900, fencing_token=lease.fencing_token
                )
                if renewed is None:
                    raise RuntimeError("interactive harness lost its dispatch lease")

            settling = False

            async def wrap_up(state: LifecycleState, result_payload: dict[str, Any]) -> None:
                """Settle the Task under its original fence and release only that lease generation."""
                nonlocal settling
                if settling:
                    return
                settling = True
                with CancelScope(shield=True):
                    try:
                        from hecate.execution.entry_usage import provider_usage

                        status = backend.get_run(receipt.run_ref)
                        if status.state.value in ("pending", "running"):
                            backend.request_cancel(receipt.run_ref)
                            state = LifecycleState.RECONCILIATION_REQUIRED
                            result_payload = {
                                "status": "unknown",
                                "content": "",
                                "error_category": "harness_entry_unresolved",
                            }
                        elif status.state.value == "succeeded":
                            state = LifecycleState.SUCCEEDED
                            result_payload = {
                                "status": "succeeded",
                                "content": status.detail_ns.get("final_text") or "",
                            }
                        elif status.state.value == "failed":
                            from hecate.execution.harness_migration import harness_failed_outcome

                            result_payload = harness_failed_outcome(status.detail_ns)
                            state = (
                                LifecycleState.RECONCILIATION_REQUIRED
                                if result_payload["status"] == "awaiting_reconciliation"
                                else LifecycleState.FAILED
                            )
                        elif status.state.value == "cancelled":
                            state = LifecycleState.CANCELLED
                            result_payload = {"status": "cancelled", "content": ""}
                        elif status.state.value == "unknown":
                            state = LifecycleState.RECONCILIATION_REQUIRED
                            result_payload = {
                                "status": "awaiting_reconciliation",
                                "content": "",
                                "error_category": "harness_entry_unresolved",
                            }
                        if state in {
                            LifecycleState.SUCCEEDED,
                            LifecycleState.FAILED,
                            LifecycleState.CANCELLED,
                            LifecycleState.RECONCILIATION_REQUIRED,
                        }:
                            usage = provider_usage(status.detail_ns.get("usage"))
                            if usage:
                                result_payload["usage"] = usage
                        extra_update: dict[str, Any] = {"result": result_payload}
                        wait_error = None
                        if state is LifecycleState.WAITING_APPROVAL:
                            # The platform contract: an approval pause parks
                            # under a PENDING authority binding with the wait
                            # contract the decision surface reads
                            # (contract_ref / wait_token) — never a
                            # result-only park. Minting failure fails the
                            # task: a protected action must never wait
                            # unbound.
                            contract = await self._mint_entry_approval_wait(
                                platform_task_id=str(platform_task_id),
                                user_id=user_id,
                                agent_id=agent_id,
                                wait=dict(result_payload.get("wait") or {}),
                            )
                            if contract is None:
                                state = LifecycleState.FAILED
                                wait_error = ExecutionStoppedError(
                                    "approval_wait_persistence_failed", "approval authority is unavailable"
                                )
                                result_payload = {
                                    "status": "failed",
                                    "content": "",
                                    "error": wait_error.detail,
                                    "error_category": wait_error.reason_category,
                                }
                                extra_update["result"] = result_payload
                            else:
                                extra_update["wait"] = contract
                        await asyncio.to_thread(
                            durable_store.apply_task_state,
                            entry_task_ref,
                            state,
                            lease=lease,
                            extra_update=extra_update,
                            **(
                                {"terminal_payload": {**result_payload, "entry_output": True}}
                                if output_schema is not None
                                and state in {LifecycleState.SUCCEEDED, LifecycleState.FAILED, LifecycleState.CANCELLED}
                                else {}
                            ),
                        )
                        if wait_error is not None:
                            raise wait_error
                        if output_schema is not None and status.state.value in ("pending", "running"):
                            raise ExecutionStoppedError(
                                "harness_entry_unresolved", "structured execution cancellation could not be confirmed"
                            )
                    finally:
                        await asyncio.to_thread(
                            durable_store.leases.release,
                            lease.lease_key,
                            lease.holder,
                            fencing_token=lease.fencing_token,
                        )

        if stream:
            return self._stream(
                backend,
                receipt.run_ref,
                session_uuid,
                messages,
                user_id=user_id,
                agent_id=agent_id,
                wrap_up=wrap_up,
                heartbeat=heartbeat,
                durable=durable_store,
                lease=lease,
            )
        return await self._run_to_completion(
            backend,
            receipt.run_ref,
            model,
            session_uuid,
            messages,
            user_id=user_id,
            agent_id=agent_id,
            wrap_up=wrap_up,
            heartbeat=heartbeat,
            durable=durable_store,
            lease=lease,
            require_terminal_commit=output_schema is not None,
        )

    def _is_durable_required(self, kwargs: dict[str, Any]) -> bool:
        """Whether this interactive harness run MUST execute under durable governance.

        Durable governance is mandatory whenever the platform is configured
        for a non-stub durable backend (e.g. ``postgres``), an explicit
        durable store was injected, the caller opted into ``require_durable``,
        or the active process-wide durable suite is already bound to
        ``postgres``. Only explicit stub/preview mode may use the non-durable
        in-process backend.
        """
        if kwargs.get("_harness_durable_store") is not None or kwargs.get("require_durable") is True:
            return True
        from hecate.core.composition.durable_platform import POSTGRES_BACKEND, STUB_BACKEND, get_durable_suite
        from hecate.core.config import settings

        configured = getattr(settings, "HECATE_DURABLE_BACKEND", STUB_BACKEND) or STUB_BACKEND
        if configured != STUB_BACKEND:
            return True
        try:
            suite = get_durable_suite()
            return suite.backend == POSTGRES_BACKEND
        except Exception:  # noqa: BLE001 — non-stub errors already returned True above
            return False

    async def _resolve_durable_boundary(self, kwargs: dict[str, Any]) -> dict[str, Any] | None:
        """The durable store for interactive governance, or ``None`` in preview mode.

        When durable governance is required (non-stub backend, explicit
        injected store, or ``require_durable=True``), any resolution failure
        or missing store raises :class:`ExecutionStoppedError` instead of
        silently falling back to the non-durable in-process backend.
        """
        injected = kwargs.get("_harness_durable_store")
        if injected is not None:
            return {"store": injected}
        required = self._is_durable_required(kwargs)
        try:
            from hecate.core.composition.durable_platform import POSTGRES_BACKEND, get_durable_suite

            suite = get_durable_suite()
        except Exception as exc:  # noqa: BLE001 — fail closed when durable is required
            if required:
                logger.error("interactive harness durable boundary resolution failed", exc_info=True)
                raise ExecutionStoppedError(
                    "durable_governance_unavailable",
                    f"durable governance storage is unavailable: {exc}",
                ) from exc
            return None
        if suite.backend == POSTGRES_BACKEND and getattr(suite, "store", None) is not None:
            return {"store": suite.store}
        if required:
            raise ExecutionStoppedError(
                "durable_governance_unavailable",
                f"durable governance requires a postgres durable store (resolved backend={suite.backend!r})",
            )
        return None

    async def _mint_entry_approval_wait(
        self,
        *,
        platform_task_id: str,
        user_id: Any,
        agent_id: Any,
        wait: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Park an interactive approval pause under the platform contract.

        Mirrors the dispatch park: a PENDING authority binding is minted on
        the approval ledger, and the task wait carries the contract the
        decision surface reads (``contract_ref`` / ``wait_token``), so a
        platform decision can wake the ORIGINAL task and the governed
        gateway arbitrates the answered action at resume. Returns ``None``
        when the authority cannot be recorded — the caller fails the task
        closed instead of parking a protected action unbound.
        """
        from datetime import UTC, datetime, timedelta

        from hecate.execution.approval_wait import DEFAULT_PARK_TTL_MINUTES, mint_pending_approval_binding

        db = self._db
        if db is None or not isinstance(platform_task_id, str) or not platform_task_id:
            return None
        tool_name = str(wait.get("tool_name") or wait.get("tool") or "")
        arguments = dict(wait.get("arguments") or {})
        if not tool_name:
            return None
        try:
            from hecate.enterprise.approval_wait_ledger import task_approval_ledger

            ledger = task_approval_ledger(db)
            if ledger is None:
                return None
            try:
                task_uuid = uuid.UUID(platform_task_id)
            except ValueError:
                return None
            actor = str(user_id) if user_id is not None else f"agent:{agent_id}"
            ref, binding = mint_pending_approval_binding(
                ledger,
                task_id=task_uuid,
                actor=actor,
                agent_principal=str(agent_id) if agent_id is not None else "",
                tool_name=tool_name,
                arguments=arguments,
            )
            await ledger.save(binding)
            await db.commit()
        except Exception:  # noqa: BLE001 — the park must fail closed, never half-bound
            logger.warning("interactive harness approval binding mint failed", exc_info=True)
            return None
        expires_at = (datetime.now(UTC) + timedelta(minutes=DEFAULT_PARK_TTL_MINUTES)).isoformat()
        return {
            "wake_kind": "resume",
            "contract_ref": {
                "approval_ref": ref,
                "tool_name": tool_name,
                "arguments_digest": binding.arguments_digest,
                "principal_fingerprint": binding.principal_fingerprint,
                "target_resources": list(binding.target_resources),
                "task_scope": binding.task_scope,
                "invocation_id": wait.get("execution_id") or wait.get("invocation_id"),
                "risk_level": wait.get("risk_level"),
            },
            "wait_token": uuid.uuid4().hex,
            "wait_expires_at": expires_at,
            "consumed": False,
        }

    async def _assemble_durable(
        self,
        durable: dict[str, Any],
        *,
        workspace_id: uuid.UUID,
        platform_task_id: str,
        platform_run_id: str,
        session_uuid: uuid.UUID,
        user_id: Any,
        agent_id: Any,
        model: str,
        model_options: dict[str, Any] | None,
        system_prompt: str,
        messages: list[dict[str, Any]],
        effective_tools: list[dict[str, Any]],
        limits: Any,
        agent_version: int | None,
        output_schema: dict[str, Any] | None = None,
    ) -> tuple[Any, dict[str, Any]]:
        """Assemble the durable harness for one interactive conversation run.

        The request carries the PLATFORM Task/Run identity (the correlated
        registry rows) — the durable record's lease assertion and the
        gateway's references all anchor that same identity. The
        entry-scoped dispatch lease uses the standard lease-key shape, so
        fencing and takeover semantics are the platform's own. The
        binding freezes on the platform Run before the first possible
        side effect, and the governed gateway inherits the entry's tool
        rules and approval callback.
        """
        from hecate_durable.contracts.durable import IdempotencyKey
        from hecate_durable.contracts.references import BackendRef as DurableBackendRef
        from hecate_durable.contracts.references import RefKind as DurableRefKind
        from hecate_durable.storage.harness_checkpoints import (
            attach_harness_checkpoint_store,
            attach_harness_run_record_store,
        )
        from hecate_durable.storage.lease import task_dispatch_lease_key
        from hecate_runtime.accepted_decision import RunRef as RuntimeRunRef
        from hecate_runtime.tool_access import AccessDecision, ToolAccessPolicy
        from sqlalchemy import select

        from hecate.core.composition.harness import configure_harness_accounting, task_has_committed_decisions
        from hecate.execution.controller_entry import port_pre_approval_check, port_preflight
        from hecate.execution.harness_migration import (
            PlatformHarnessActionGateway,
            load_harness_binding,
            persist_harness_binding,
        )
        from hecate.models.tool import ToolModel
        from hecate.tools.tool.builtin import BUILTIN_TOOL_DEFINITIONS

        store = durable["store"]
        existing_binding = await load_harness_binding(
            self._db,
            platform_run_id,
            workspace_id,
            registry_session_factory=self._registry_session_factory,
        )
        if existing_binding is None and task_has_committed_decisions(store, platform_run_id):
            raise ExecutionStoppedError(
                "execution_mechanism_switch_blocked",
                "cannot switch a run with committed decisions or side effects onto the Deep Agents harness",
            )
        task_ref = DurableBackendRef(DurableRefKind.TASK, "hecate", platform_task_id)
        run_backend_ref = DurableBackendRef(DurableRefKind.RUN, "hecate", platform_run_id)
        controller_run = RuntimeRunRef(issuer_domain="hecate", run_id=platform_run_id)
        holder = f"entry:{uuid.uuid4()}"
        lease_key = task_dispatch_lease_key("hecate", platform_task_id)
        try:
            lease = store.leases.acquire(lease_key, holder=holder, ttl_seconds=900)
        except Exception as exc:  # noqa: BLE001 — fail closed on lease store error
            raise ExecutionStoppedError(
                "durable_lease_unavailable",
                f"interactive harness could not acquire its entry dispatch lease: {exc}",
            ) from exc
        if lease is None:
            raise ExecutionStoppedError(
                "durable_lease_unavailable",
                "interactive harness could not acquire its entry dispatch lease",
            )
        try:
            # Re-read under the acquired fence. Historical bindings have no
            # options and may continue only with their original default config.
            existing_binding = await load_harness_binding(
                self._db,
                platform_run_id,
                workspace_id,
                registry_session_factory=self._registry_session_factory,
            )
            if existing_binding is not None and "model_options" not in existing_binding and not model_options:
                model_options = None
            tool_names = [tool["function"]["name"] for tool in effective_tools]
            binding = _entry_binding(
                platform_run_id=platform_run_id,
                model=model,
                model_options=model_options,
                system_prompt=system_prompt,
                tool_names=tool_names,
                agent_version=f"entry:{agent_version or 0}",
                limits=limits,
            )
            if existing_binding is not None and binding.drift(existing_binding):
                raise ExecutionStoppedError(
                    "harness_binding_drift", "interactive harness configuration differs from its frozen Run binding"
                )
            if output_schema is not None:
                from hecate.core.output_schema import check_persistable_output_schema

                try:
                    check_persistable_output_schema(output_schema)
                except ValueError as exc:
                    raise ExecutionStoppedError("invalid_output_schema", str(exc)) from exc

            idempotency_key = f"harness-entry:{workspace_id}:{platform_run_id}"
            store.submit_task(
                key=IdempotencyKey(
                    key=idempotency_key,
                    subject=str(user_id) if user_id else f"entry:{session_uuid}",
                    workspace=str(workspace_id),
                    request_digest="0" * 32,
                ),
                task_ref=task_ref,
                run_ref=run_backend_ref,
                # Full dispatch attribution AND the entry-ownership marker: a
                # well-formed payload lets the generic dispatcher reconcile the
                # task from the harness record instead of failing attribution,
                # and the marker tells it the entry drives execution so the
                # completed/paused interactive run is never re-executed.
                input_payload={
                    "messages": messages,
                    "workspace_id": str(workspace_id),
                    "agent_id": str(agent_id) if agent_id is not None else "",
                    "user_id": str(user_id) if user_id is not None else None,
                    "goal": "interactive harness conversation",
                    "harness_entry_owned": True,
                    "harness_idempotency_key": idempotency_key,
                    **({"output_schema": output_schema} if output_schema is not None else {}),
                },
            )
            # The entry task starts RUNNING under the entry's lease — the
            # generic durable worker only reclaims it after this lease dies
            # (stale-running recovery), at which point the dispatcher
            # reconciles from the harness record instead of re-executing.
            store.apply_task_state(
                task_ref,
                LifecycleState.RUNNING,
                expected_revision=0,
                lease=lease,
                input_payload={
                    "messages": messages,
                    "workspace_id": str(workspace_id),
                    "agent_id": str(agent_id) if agent_id is not None else "",
                    "user_id": str(user_id) if user_id is not None else None,
                    "goal": "interactive harness conversation",
                    "harness_entry_owned": True,
                    "harness_idempotency_key": idempotency_key,
                    **({"output_schema": output_schema} if output_schema is not None else {}),
                },
            )

            workspace_names = [name for name in tool_names if name not in BUILTIN_TOOL_DEFINITIONS]
            tool_metadata = {
                name: BUILTIN_TOOL_DEFINITIONS[name] for name in tool_names if name in BUILTIN_TOOL_DEFINITIONS
            }
            if workspace_names:
                tools = await self._db.scalars(
                    select(ToolModel).where(
                        ToolModel.workspace_id == workspace_id, ToolModel.name.in_(workspace_names), ~ToolModel.deleted
                    )
                )
                for tool_row in tools:
                    tool_metadata[tool_row.name] = {
                        "risk_level": tool_row.risk_level,
                        "approval_required": tool_row.approval_required,
                        "sandbox_enabled": tool_row.sandbox_enabled,
                    }

            policy_engine = self._access_policy or ToolAccessPolicy()
            rules = list(self._tool_policy_rules or [])
            approval_callback = self._approval_callback
            policy_context = {
                "workspace_id": str(workspace_id),
                "task_id": platform_task_id,
                "run_id": platform_run_id,
                "session_id": str(session_uuid),
                "user_id": str(user_id) if user_id is not None else None,
            }

            async def policy(tool: str, arguments: dict[str, Any], action_key: str) -> str:
                metadata = tool_metadata.get(tool, {})
                decision = policy_engine.evaluate(
                    {
                        "name": tool,
                        "risk_level": str(metadata.get("risk_level") or "low").lower(),
                        "approval_required": metadata.get("approval_required", False),
                        "sandbox_enabled": metadata.get("sandbox_enabled", False),
                    },
                    rules,
                    {**policy_context, "tool_name": tool, "action_key": action_key},
                    arguments,
                )
                if decision == AccessDecision.DENY:
                    return "deny"
                if decision is AccessDecision.REQUIRE_APPROVAL:
                    return "ask"
                return "allow"

            pending_facts: dict[str, dict[str, Any]] = {}

            async def _record_entry_wait(wait: dict[str, Any]) -> None:
                """Journal the gateway's wait payload (the drain reads the run
                record's own copy; the recorder itself is the pause enabler)."""
                pending_facts.update({str(wait.get("execution_id") or ""): dict(wait)})

            async def approval_gate(action_view: dict[str, Any]) -> str:
                if action_view["policy"] == "allow":
                    return "approved"
                tool = action_view["tool"]
                if approval_callback is None:
                    return "pending"
                try:
                    decision = await approval_callback.request_approval(
                        tool_name=tool,
                        arguments=action_view["arguments"],
                        risk_level=str(tool_metadata.get(tool, {}).get("risk_level") or "low").lower(),
                        context={
                            **policy_context,
                            "action_key": action_view["action_key"],
                            "invocation_id": action_view["execution_id"],
                        },
                    )
                except ApprovalWaitSignal:
                    # The callback declined a synchronous answer: park the
                    # action PENDING so the gateway pauses the run with its
                    # wait payload — the payload carries the tool and raw
                    # arguments the park needs, and the paused drain turns it
                    # into the platform wait contract.
                    return "pending"
                # The guardrail bundle can supply a callback that only audits
                # the absence of a synchronous answerer. Explicit denials and
                # callback failures still terminate the action.
                if not decision.approved and decision.reason == "no_answerer_placeholder":
                    return "pending"
                return "approved" if decision.approved else "denied"

            gateway = PlatformHarnessActionGateway(
                store=store,
                task_ref=task_ref,
                run_ref=controller_run,
                holder=lease.holder,
                lease=lease,
                policy=policy,
                approval_gate=approval_gate,
                # M2-T3: the boundary's authoritative pre-approval evaluation
                # is consulted before the approval gate so an input request,
                # provenance refusal or any hard denial never asks a human to
                # approve it.
                pre_approval_check=port_pre_approval_check(self._port),
                preflight=port_preflight(self._port),
                tool_policy_rules=list(self._tool_policy_rules or ()),
                # The gateway journals every wait payload before pausing; the
                # paused drain reads the authoritative payload (tool and raw
                # arguments included) from the run record's detail and turns
                # it into the platform wait contract.
                record_wait=_record_entry_wait,
                business_port=self._port,
                workspace_id=str(workspace_id),
            )
            backend = create_deepagents_backend(
                durable_mode=True,
                run_record_store=attach_harness_run_record_store(store),
                workspace_id=str(workspace_id),
            )
            config = assemble_deepagents_config(
                self._port,
                model_config={"model": model, **(model_options or {})},
                tool_bridge=bridge_for(effective_tools, self._port),
                system_prompt=system_prompt,
                limits=limits,
                checkpoint_store=attach_harness_checkpoint_store(store),
                gateway=gateway,
                agent_version=f"entry:{agent_version or 0}",
                lease=lease,
            )
            if model_options is not None:
                configure_harness_accounting(
                    config,
                    port=self._port,
                    store=store,
                    task_ref=task_ref,
                    controller_run=controller_run,
                    lease=lease,
                    limits=limits,
                )
            await persist_harness_binding(
                self._db,
                platform_run_id,
                workspace_id,
                binding,
                registry_session_factory=self._registry_session_factory,
            )
            return backend, config
        except BaseException as exc:
            with CancelScope(shield=True), contextlib.suppress(Exception):
                await asyncio.to_thread(
                    store.leases.release,
                    lease.lease_key,
                    lease.holder,
                    fencing_token=lease.fencing_token,
                )
            if isinstance(exc, (ExecutionStoppedError, asyncio.CancelledError)):
                raise
            raise ExecutionStoppedError(
                "durable_assembly_failed",
                f"interactive durable harness assembly failed: {exc}",
            ) from exc

    async def _drain(
        self,
        backend: Any,
        run_ref: Any,
        *,
        stream: bool,
        durable: Any | None = None,
        heartbeat: Any | None = None,
        wrap_up: Any | None = None,
        lease: Any | None = None,
    ) -> AsyncIterator[tuple[str, Any]]:
        """Collect events until the run reaches a terminal state.

        A durable entry saves a bounded tail with its current event position.
        A paused approval parks the durable
        task (zero dispatch — the gateway never dispatched an unanswered
        action) and surfaces :class:`ApprovalWaitSignal` to the caller.
        """
        final_text = ""
        events: list[dict[str, Any]] = []
        cursor: str | None = None
        record_key = getattr(run_ref, "id", "")
        records = None
        if durable is not None:
            from hecate_durable.storage.harness_checkpoints import attach_harness_run_record_store

            records = attach_harness_run_record_store(durable)
            persisted = records.load_by_run_id_sync(record_key) or {}
            tail_def = (persisted.get("detail") or {}).get("event_tail") or {}
            tail = tail_def.get("events") or []
            if tail:
                events.extend(tail)
                # The bounded tail ends immediately before this absolute cursor.
                cursor = str(tail_def.get("cursor") or 0)
        deadline = asyncio.get_running_loop().time() + 900.0
        last_heartbeat = asyncio.get_running_loop().time()
        while True:
            status = backend.get_run(run_ref)
            page = backend.read_events(run_ref, cursor)
            cursor = page.next_cursor
            new_events = [env.payload for env in page.events if env.kind is not EventKind.GAP]
            events.extend(new_events)
            if records is not None and lease is not None and new_events:
                await asyncio.to_thread(
                    records.save_event_tail, record_key, events, next_cursor=int(cursor or 0), lease=lease
                )
            if stream:
                for payload in new_events:
                    if payload.get("type") == "text_delta" and payload.get("text"):
                        yield ("delta", payload["text"])
            now = asyncio.get_running_loop().time()
            if heartbeat is not None and now - last_heartbeat > 60.0:
                last_heartbeat = now
                await heartbeat()
            if status.state.value in _TERMINAL_STATES and not page.has_more:
                if status.state.value == "succeeded":
                    final_text = status.detail_ns.get("final_text") or ""
                elif status.state.value == "failed":
                    from hecate.execution.harness_migration import harness_failed_outcome

                    outcome = harness_failed_outcome(status.detail_ns)
                    if outcome["status"] == "awaiting_reconciliation":
                        raise ExecutionStoppedError(outcome["error_category"], outcome["error"])
                    if outcome["error_category"] in {
                        "invalid_output",
                        "budget_exhausted",
                        "iteration_limit",
                        "execution_timeout",
                    }:
                        error = ExecutionStoppedError(outcome["error_category"], outcome["error"])
                        error.engine_events = events
                        raise error
                    raise RuntimeError(outcome["error"])
                elif status.state.value == "cancelled":
                    raise asyncio.CancelledError("harness execution cancelled")
                elif status.state.value == "paused":
                    wait = dict(status.detail_ns.get("wait") or {})
                    if wrap_up is not None:
                        await wrap_up(
                            LifecycleState.WAITING_APPROVAL,
                            {
                                "status": "waiting_approval",
                                "content": "",
                                "error_category": "waiting_approval",
                                "wait": dict(wait),
                            },
                        )
                    raise ApprovalWaitSignal(
                        tool_name=str(wait.get("tool_name") or wait.get("tool") or ""),
                        arguments=dict(wait.get("arguments") or {}),
                        context={"invocation_id": wait.get("execution_id"), "harness_wait": dict(wait)},
                    )
                else:
                    raise ExecutionStoppedError("harness_entry_unresolved", "harness execution outcome is unknown")
                break
            if asyncio.get_running_loop().time() >= deadline:
                raise RuntimeError("harness execution did not finish within the dispatch window")
            await asyncio.sleep(0.02)
        from hecate.execution.entry_usage import provider_usage

        yield (
            "done",
            {"final_text": final_text, "events": events, "usage": provider_usage(status.detail_ns.get("usage"))},
        )

    async def _run_to_completion(
        self,
        backend: Any,
        run_ref: Any,
        model: str,
        session_uuid: uuid.UUID,
        messages: list[dict[str, Any]],
        *,
        user_id: Any,
        agent_id: Any,
        wrap_up: Any | None = None,
        heartbeat: Any | None = None,
        durable: Any | None = None,
        lease: Any | None = None,
        require_terminal_commit: bool = False,
    ) -> dict[str, Any]:
        final_text = ""
        events: list[dict[str, Any]] = []
        terminal_state = LifecycleState.RECONCILIATION_REQUIRED
        terminal_result: dict[str, Any] = {"status": "unknown", "content": ""}
        try:
            async for kind, item in self._drain(
                backend, run_ref, stream=False, durable=durable, heartbeat=heartbeat, wrap_up=wrap_up, lease=lease
            ):
                if kind == "done":
                    final_text = item["final_text"]
                    events = item["events"]
                    terminal_state = LifecycleState.SUCCEEDED
                    terminal_result = {"status": "succeeded", "content": final_text, "usage": item["usage"]}
        except ApprovalWaitSignal:
            wrap_up = None  # The drain already settled the wait and released its lease.
            raise
        except Exception as exc:
            terminal_state = LifecycleState.FAILED
            terminal_result = {
                "status": "failed",
                "content": final_text,
                "error": str(exc),
                "error_category": "harness_execution_failed",
            }
            raise
        finally:
            await self._persist(
                backend, run_ref, session_uuid, messages, events, final_text, user_id=user_id, agent_id=agent_id
            )
            if wrap_up is not None:
                try:
                    await wrap_up(terminal_state, terminal_result)
                except Exception as exc:
                    if require_terminal_commit:
                        if isinstance(exc, ExecutionStoppedError):
                            raise
                        raise ExecutionStoppedError(
                            "harness_entry_unresolved", "structured output terminal commit could not be confirmed"
                        ) from exc
                    logger.warning("interactive harness close failed", exc_info=True)
        result: dict[str, Any] = {
            "content": final_text,
            "model": model,
            "usage": terminal_result.get("usage", {}),
            "finish_reason": "stop",
        }
        from hecate.core.output_artifacts import declared_output_artifacts

        exchange, _ = _synthesize_exchange(events, final_text)
        declared = declared_output_artifacts({"messages": exchange})
        if declared is not None:
            result["declared_artifacts"] = declared
        result["_engine_events"] = self._engine_events(events, final_text)
        return result

    async def _stream(
        self,
        backend: Any,
        run_ref: Any,
        session_uuid: uuid.UUID,
        messages: list[dict[str, Any]],
        *,
        user_id: Any,
        agent_id: Any,
        wrap_up: Any | None = None,
        heartbeat: Any | None = None,
        durable: Any | None = None,
        lease: Any | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        final_text = ""
        events: list[dict[str, Any]] = []
        terminal_state = LifecycleState.RECONCILIATION_REQUIRED
        terminal_result: dict[str, Any] = {"status": "unknown", "content": ""}
        try:
            async for kind, item in self._drain(
                backend, run_ref, stream=True, durable=durable, heartbeat=heartbeat, wrap_up=wrap_up, lease=lease
            ):
                if kind == "delta":
                    yield {"type": "message", "content": item}
                elif kind == "done":
                    final_text = item["final_text"]
                    events = item["events"]
                    terminal_state = LifecycleState.SUCCEEDED
                    terminal_result = {"status": "succeeded", "content": final_text, "usage": item["usage"]}
            exchange, _ = _synthesize_exchange(events, final_text)
            state: dict[str, Any] = {"messages": exchange}
            if terminal_result.get("usage"):
                state["usage"] = terminal_result["usage"]
            from hecate.core.output_artifacts import declared_output_artifacts

            declared = declared_output_artifacts({"messages": exchange})
            if declared is not None:
                state["declared_artifacts"] = declared
            yield {"type": "values", "state": state}
        except ApprovalWaitSignal:
            wrap_up = None  # The drain already settled the wait and released its lease.
            raise
        except Exception as exc:
            terminal_state = LifecycleState.FAILED
            terminal_result = {
                "status": "failed",
                "content": final_text,
                "error": str(exc),
                "error_category": "harness_execution_failed",
            }
            raise
        finally:
            await self._persist(
                backend, run_ref, session_uuid, messages, events, final_text, user_id=user_id, agent_id=agent_id
            )
            if wrap_up is not None:
                try:
                    await wrap_up(terminal_state, terminal_result)
                except Exception:
                    logger.warning("interactive harness close failed", exc_info=True)

    def _engine_events(self, events: list[dict[str, Any]], final_text: str) -> list[dict[str, Any]]:
        """The entry service's envelope view: normalized harness events."""
        mapped = [dict(event) for event in events if isinstance(event, dict)]
        mapped.append({"type": "controller/final_answer", "outcome": {"state": "succeeded", "final_text": final_text}})
        return mapped

    async def _persist(
        self,
        backend: Any,
        run_ref: Any,
        session_uuid: uuid.UUID,
        messages: list[dict[str, Any]],
        events: list[dict[str, Any]],
        final_text: str,
        *,
        user_id: Any,
        agent_id: Any,
    ) -> None:
        """Persist the session snapshot and receipts (shielded teardown)."""
        with CancelScope(shield=True):
            with contextlib.suppress(Exception, asyncio.CancelledError):
                # Read the complete event stream even when the consumer
                # tore down early: the session contract covers the whole
                # exchange that actually happened.
                if not events:
                    page = None
                    cursor: str | None = None
                    with contextlib.suppress(Exception):
                        while page is None or page.has_more:
                            page = backend.read_events(run_ref, cursor)
                            cursor = page.next_cursor
                            events.extend(env.payload for env in page.events)
                _, tool_turns = _synthesize_exchange(events, final_text)
                tee = _ConversationTee()
                tee.last_model_messages = [*messages, *tool_turns]
                tee.turn_messages = tool_turns
                await self._state._persist_chat_state(session_uuid, tee, final_text, user_id=user_id, agent_id=agent_id)
