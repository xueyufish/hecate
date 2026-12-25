"""Platform Deep Agents harness assembly and server-controlled migration (M2-T1c).

One production assembly path for the autonomous execution harness: the
existing ``DeepAgentsExecutionBackend`` in durable mode, composed from the
platform's real execution facts — the managed model callback from the shared
``RuntimePort``, the authorized tool surface, the frozen agent version's
system prompt, execution limits, the persistent harness checkpoint store,
the cross-process run-record store, the worker dispatch lease and the
``DurableGovernedActionGateway`` — so every migrated entry (durable task
dispatch and interactive entries) drives the same governed Deep Agents stack
through the unchanged ``AgentExecutionBackend`` contract.

Migration is server-controlled (task book §M2-T1c-1): a global setting
fallback plus the ``deepagents_harness_enabled`` feature flag with tenant
allowlist targeting, mirroring the chat engine rollout. Clients cannot name
a harness in task input; the gate reads platform facts only.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.contracts.execution.references import BackendRef, RefKind

logger = logging.getLogger(__name__)

HARNESS_FLAG_KEY = "deepagents_harness_enabled"
HARNESS_TYPE = "deepagents"
"""Platform-side harness binding marker persisted on the run snapshot."""

BINDING_SNAPSHOT_KEY = "harness_binding"


async def resolve_harness_enabled(db: AsyncSession | None, workspace_id: Any | None) -> bool:
    """Resolve the effective harness migration switch for one execution.

    The workspace feature-flag override wins when it targets tenants
    (``active`` + enabled + non-empty ``tenant_allowlist``); otherwise the
    global setting decides. Missing workspace context falls through to the
    global setting.
    """
    from hecate.core.config import settings

    if db is not None and workspace_id is not None:
        override = await _workspace_override(db, workspace_id)
        if override is not None:
            return override
    return bool(getattr(settings, "DEEPAGENTS_HARNESS_ENABLED", False))


async def _workspace_override(db: AsyncSession, workspace_id: Any) -> bool | None:
    """The workspace-level override from the feature-flag row (None = unset)."""
    from hecate.models.feature_flag import FeatureFlagModel

    row = await db.execute(select(FeatureFlagModel).where(FeatureFlagModel.key == HARNESS_FLAG_KEY))
    flag = row.scalar_one_or_none()
    if flag is None or flag.status != "active" or not flag.enabled:
        return None
    rules = flag.targeting_rules or {}
    allowlist = rules.get("tenant_allowlist")
    if allowlist:
        return str(workspace_id) in allowlist
    return True


def harness_sdk_version() -> str:
    """The installed Deep Agents SDK version frozen into run bindings."""
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("deepagents")
    except PackageNotFoundError:
        return "unknown"


@dataclass(frozen=True)
class HarnessBinding:
    """The frozen platform↔backend↔thread association of one harness run.

    Persisted on the platform run's execution snapshot BEFORE the first
    possible side effect and re-validated verbatim on every resume: the
    same JSON facts must reassemble byte-identically, so a version or
    configuration upgrade can never silently rebind an existing reasoning
    thread (配置冻结). Runtime objects (callbacks, bridges, stores) are
    excluded — only their durable identity participates.
    """

    platform_run_id: str
    harness_type: str = HARNESS_TYPE
    harness_sdk_version: str = ""
    adapter_version: str = ""
    agent_version: str = "unversioned"
    checkpoint_format_version: int = 1
    model: str = ""
    system_prompt: str = ""
    limits: dict[str, Any] = field(default_factory=dict)
    deadline: str = ""
    tool_names: tuple[str, ...] = ()
    thread_files: bool = False
    compaction: dict[str, Any] = field(default_factory=dict)
    checkpoint_store: bool = False
    gateway: bool = False
    offload_sink: bool = False
    model_options: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "platform_run_id": self.platform_run_id,
            "harness_type": self.harness_type,
            "harness_sdk_version": self.harness_sdk_version,
            "adapter_version": self.adapter_version,
            "agent_version": self.agent_version,
            "checkpoint_format_version": self.checkpoint_format_version,
            "model": self.model,
            "system_prompt": self.system_prompt,
            "limits": dict(self.limits),
            "deadline": self.deadline,
            "tool_names": sorted(self.tool_names),
            "thread_files": self.thread_files,
            "compaction": dict(self.compaction),
            "checkpoint_store": self.checkpoint_store,
            "gateway": self.gateway,
            "offload_sink": self.offload_sink,
            **({"model_options": dict(self.model_options)} if self.model_options is not None else {}),
        }

    def drift(self, recorded: dict[str, Any]) -> dict[str, Any]:
        """Per-field differences against a recorded binding dict."""
        current = self.to_dict()
        return {
            key: {"recorded": recorded.get(key), "attempted": current.get(key)}
            for key in current.keys() | ({"model_options"} if "model_options" in recorded else set())
            if recorded.get(key) != current.get(key)
        }


def task_has_committed_decisions(store: Any, controller_run_id: str | None) -> bool:
    """Whether the task's stable run already committed accepted decisions.

    The explicit compatibility rule for in-flight history (task book
    §M2-T1c-1 迁移策略): a task whose decision chain already exists keeps
    executing on its ORIGINAL controller chain — switching harnesses
    mid-task would replay inference under a different continuation, so
    only decision-free tasks may start on the harness.
    """
    if controller_run_id is None or not hasattr(store, "list_accepted_actions"):
        return False
    from hecate_durable.contracts.references import BackendRef, RefKind

    try:
        actions = store.list_accepted_actions(BackendRef(RefKind.RUN, "hecate", controller_run_id))
    except Exception:
        # An unreadable history must not enable a switch either: treat it
        # as committed so the dispatch converges to the original chain.
        return True
    return bool(actions)


def assemble_platform_harness(
    *,
    port: Any,
    model_config: dict[str, Any],
    effective_tools: list[dict[str, Any]],
    system_prompt: str,
    agent_version: str,
    limits: Any | None,
    store: Any,
    workspace_id: str,
    task_ref: BackendRef,
    controller_run: Any,
    lease: Any | None,
    policy: Any | None = None,
    approval_gate: Any | None = None,
    record_wait: Any | None = None,
    render_result: Any | None = None,
    tool_side_effects: dict[str, str] | None = None,
    tool_schemas: dict[str, dict[str, Any]] | None = None,
    input_refs: dict[str, Any] | None = None,
    adopt_original_run: Any | None = None,
    thread_files: bool = False,
    compaction: Any | None = None,
    offload: Any | None = None,
    offload_enabled: bool | None = None,
    offload_source_scopes: tuple[str, ...] = (),
    acknowledged_execution_ids: frozenset[str] | None = None,
    deadline: str | None = None,
    allow_timer_wait: bool = False,
    field_guard: Any | None = None,
    pre_approval_check: Any | None = None,
    tool_policy_rules: list[Any] | None = None,
    preflight: Any | None = None,
    no_progress: Any | None = None,
    continuation_digest: str | None = None,
    acceptance_digest: str | None = None,
    correction_authorized: Any | None = None,
    correction_should_cancel: Any | None = None,
    freeze_model_options: bool = False,
) -> dict[str, Any]:
    """Assemble the durable Deep Agents harness for ONE platform run.

    Reuses the delivered composition methods exclusively
    (``create_deepagents_backend`` / ``assemble_deepagents_config`` /
    ``build_offload_sink`` / ``DurableGovernedActionGateway``); production
    paths always run ``durable_mode=True`` with the persistent checkpoint
    and run-record stores, so cross-process resume and governed actions are
    structural, never opt-in.

    Returns ``{"backend", "config", "binding"}`` — the backend to submit
    through, the ``backend_config_ns["deepagents"]`` payload and the frozen
    :class:`HarnessBinding` facts to persist on the platform run snapshot
    before the first possible side effect.
    """
    from hecate_deepagents import ToolBridge, ToolDefinition
    from hecate_durable.storage.harness_checkpoints import (
        attach_harness_checkpoint_store,
        attach_harness_run_record_store,
    )

    from hecate.core.composition.deepagents import (
        assemble_deepagents_config,
        create_deepagents_backend,
    )
    from hecate.execution.harness_migration import PlatformHarnessActionGateway

    if store is None:
        raise ValueError("durable harness assembly requires a durable store")
    if lease is None:
        raise ValueError("durable harness assembly requires the task dispatch lease")
    holder = lease.holder

    definitions = [
        ToolDefinition(
            name=tool["function"]["name"],
            description=tool["function"].get("description", ""),
            parameters=tool["function"].get("parameters") or {"type": "object", "properties": {}},
        )
        for tool in effective_tools
        if isinstance(tool, dict) and isinstance(tool.get("function"), dict)
    ]
    bridge = ToolBridge(definitions, port.tool_execute) if definitions else None

    # Real side-effect classification rides every accepted action: the
    # timer wake validates the declaring receipt's readonly class against
    # the platform registry (never a blanket "unknown").
    if tool_side_effects is None and definitions:
        from hecate_runtime.tool_side_effects import classify

        tool_side_effects = {definition.name: classify(definition.name).value for definition in definitions}

    strategy_refs = {
        **({"no_progress_digest": no_progress.sha256} if no_progress is not None else {}),
        **(
            {"continuation_digest": continuation_digest, "acceptance_digest": acceptance_digest}
            if continuation_digest is not None
            else {}
        ),
    }
    gateway = PlatformHarnessActionGateway(
        store=store,
        task_ref=task_ref,
        run_ref=controller_run,
        holder=holder,
        lease=lease,
        policy=policy,
        approval_gate=approval_gate,
        record_wait=record_wait,
        tool_side_effects=tool_side_effects,
        tool_schemas=tool_schemas,
        input_refs={**(input_refs or {}), **strategy_refs},
        render_result=render_result,
        business_port=port,
        workspace_id=workspace_id,
        adopt_original_run=adopt_original_run,
        acknowledged_execution_ids=acknowledged_execution_ids,
        allow_timer_wait=allow_timer_wait,
        field_guard=field_guard,
        pre_approval_check=pre_approval_check,
        tool_policy_rules=tool_policy_rules,
        preflight=preflight,
    )
    checkpoint_store = attach_harness_checkpoint_store(store)
    run_record_store = attach_harness_run_record_store(store)
    backend = create_deepagents_backend(
        durable_mode=True,
        run_record_store=run_record_store,
        workspace_id=workspace_id,
    )
    offload_sink = None
    if offload_enabled is None or offload_enabled:
        # ``offload_enabled=False`` mirrors a binding frozen without a sink
        # (the interactive entry's assembly): the resume reassembles the
        # identical facts instead of upgrading when settings resolve one.
        offload_sink = build_platform_offload_sink(
            offload,
            workspace_id=workspace_id,
            task_id=str(task_ref.id),
            run_id=controller_run.run_id,
            source_scopes=offload_source_scopes,
            resource_tool=getattr(port, "is_resource_receipt_tool", None),
        )
    config = assemble_deepagents_config(
        port,
        model_config=model_config,
        tool_bridge=bridge,
        system_prompt=system_prompt,
        limits=limits,
        thread_files=thread_files,
        compaction=compaction,
        checkpoint_store=checkpoint_store,
        gateway=gateway,
        agent_version=agent_version,
        lease=lease,
        offload_sink=offload_sink,
    )
    if strategy_refs:
        config["model_config"].update(strategy_refs)
        config["synchronous_checkpoints"] = True
    if strategy_refs or freeze_model_options:
        configure_harness_accounting(
            config,
            port=port,
            store=store,
            task_ref=task_ref,
            controller_run=controller_run,
            lease=lease,
            limits=limits,
            no_progress=no_progress,
            deadline=deadline,
            correction_authorized=correction_authorized,
            correction_should_cancel=correction_should_cancel,
        )
    # Protected decisions read the prior step's durable source messages.
    if field_guard is not None:
        config["synchronous_checkpoints"] = True
    from hecate_deepagents.recovery import ADAPTER_VERSION, CHECKPOINT_FORMAT_VERSION

    # The binding freezes the ABSOLUTE deadline (never the recomputed
    # remaining seconds): every dispatch derives its own wall-clock timeout
    # from the frozen value, so a deadline-bearing resume assembles the
    # identical binding and enforces the ORIGINAL deadline.
    adapter_limits = limits
    limits_facts: dict[str, Any] = (
        {}
        if adapter_limits is None
        else {
            "max_model_calls": getattr(adapter_limits, "max_model_calls", None),
            "recursion_limit": getattr(adapter_limits, "recursion_limit", None),
        }
    )
    limits_facts.update(strategy_refs)
    compaction_facts = (
        {}
        if compaction is None
        else {
            "trigger_messages": getattr(compaction, "trigger_messages", None),
            "keep_messages": getattr(compaction, "keep_messages", None),
        }
    )
    from hecate.core.composition.runtime_port_adapter import _invoke_params

    binding = HarnessBinding(
        platform_run_id=controller_run.run_id,
        harness_sdk_version=harness_sdk_version(),
        adapter_version=ADAPTER_VERSION,
        agent_version=agent_version,
        checkpoint_format_version=CHECKPOINT_FORMAT_VERSION,
        model=str(model_config.get("model") or ""),
        model_options=_invoke_params(model_config) if freeze_model_options else None,
        system_prompt=system_prompt,
        limits=limits_facts,
        deadline=deadline or "",
        tool_names=tuple(sorted(definition.name for definition in definitions)),
        thread_files=bool(thread_files),
        compaction=compaction_facts,
        checkpoint_store=True,
        gateway=True,
        offload_sink=offload_sink is not None,
    )
    return {"backend": backend, "config": config, "binding": binding}


def configure_harness_accounting(
    config: dict[str, Any],
    *,
    port: Any,
    store: Any,
    task_ref: BackendRef,
    controller_run: Any,
    lease: Any,
    limits: Any,
    no_progress: Any | None = None,
    deadline: str | None = None,
    correction_authorized: Any | None = None,
    correction_should_cancel: Any | None = None,
) -> None:
    """Fence and accumulate host-admitted model calls and provider token usage."""
    import asyncio

    from hecate_deepagents.adapter import ModelCallLimitError
    from hecate_deepagents.model import CancelRequestedError, ModelAdmissionRefusedError
    from hecate_deepagents.tools import OutcomeUnknownBlockError
    from hecate_durable.harness_metrics import DurableHarnessMetrics
    from hecate_durable.harness_progress import DurableHarnessProgress
    from hecate_runtime.accepted_decision import DecisionStoreUnavailableError

    from hecate.core.composition.runtime_port_adapter import ModelBudgetAdmissionRefusedError

    progress = (
        DurableHarnessProgress(store=store, task_ref=task_ref, run_ref=controller_run, lease=lease, policy=no_progress)
        if no_progress is not None
        else None
    )
    host_stream = config["managed_stream"]
    metrics = DurableHarnessMetrics(store, task_ref)
    config["metrics"] = metrics
    config["budget_preview"] = getattr(port, "can_admit_model", None)
    config["correction_authorized"] = correction_authorized
    config["correction_should_cancel"] = correction_should_cancel
    from datetime import UTC, datetime

    deadline_at = datetime.fromisoformat(deadline) if deadline else None
    if deadline_at is not None and deadline_at.tzinfo is None:
        deadline_at = deadline_at.replace(tzinfo=UTC)

    async def check_live_model_admission() -> None:
        # Authorization may await storage. Re-read cancellation synchronously
        # afterwards so a command arriving during that await cannot pass.
        authorized = correction_authorized is None or await correction_authorized()
        if correction_should_cancel is not None and correction_should_cancel():
            raise CancelRequestedError("cancelled before governed model dispatch")
        if deadline_at is not None and datetime.now(UTC) >= deadline_at:
            raise CancelRequestedError("controller deadline exceeded")
        if not authorized:
            raise ModelAdmissionRefusedError("task authorization no longer permits correction")

    async def observation_check() -> None:
        try:
            if progress is not None:
                await asyncio.to_thread(progress.check)
        except DecisionStoreUnavailableError as exc:
            raise OutcomeUnknownBlockError(str(exc)) from exc

    if progress is not None:
        config["observation_check"] = observation_check

    async def finish_accounting_write(write: Callable[..., None], *args: Any) -> None:
        operation = asyncio.create_task(asyncio.to_thread(write, *args))
        cancellation: asyncio.CancelledError | None = None
        # A thread write can outlive cancellation of its caller. Finish it
        # under the dispatch fence before reporting cancellation upstream.
        while not operation.done():
            try:
                await asyncio.shield(operation)
            except asyncio.CancelledError as exc:
                cancellation = exc
        operation.result()
        if cancellation is not None:
            raise cancellation

    async def governed_stream(messages: list[dict], call_config: dict) -> Any:
        await check_live_model_admission()
        snapshot = await asyncio.to_thread(metrics.snapshot)
        calls, _, _ = snapshot
        if limits is not None and (calls or 0) >= limits.max_model_calls:
            raise ModelCallLimitError("controller max_turns model call limit reached")

        async def admitted() -> None:
            await check_live_model_admission()
            try:
                await finish_accounting_write(metrics.begin, messages, lease, snapshot)
                # Metrics are provisional until the final host/provider
                # admission check has returned. No await follows this
                # check in the RuntimePort before calling its provider.
                await check_live_model_admission()
            except BaseException:
                await finish_accounting_write(metrics.rollback_unissued, snapshot, lease)
                raise

        if config["budget_preview"] is not None:
            call_config = {**call_config, "_hecate_model_admitted": admitted}
        else:
            await admitted()
        usage = None
        try:
            async for chunk in host_stream(messages, call_config):
                if isinstance(chunk.get("usage"), dict):
                    usage = chunk["usage"]
                yield chunk
        except ModelBudgetAdmissionRefusedError as exc:
            raise ModelAdmissionRefusedError(str(exc)) from exc
        await asyncio.to_thread(metrics.record_usage, usage, lease)

    config["managed_stream"] = governed_stream


def build_platform_offload_storage(explicit: Any | None = None) -> Any | None:
    """The platform ObjectStorage boundary for harness offload, or ``None``.

    Deterministic in the platform settings (primary data storage used only
    when ``MINIO_URL`` is configured), so every process reassembles the
    same sink presence and the binding digest stays stable across resumes.
    An explicit boundary wins.
    """
    if explicit is not None:
        return explicit
    from hecate.core.config import settings

    if not getattr(settings, "MINIO_URL", ""):
        return None
    from hecate.core.storage.factory import LOGICAL_PRIMARY_DATA, create_object_storage

    try:
        return create_object_storage(LOGICAL_PRIMARY_DATA)
    except Exception:
        logger.warning("harness offload storage unavailable; large results stay inlined", exc_info=True)
        return None


def build_platform_offload_sink(
    offload: Any | None,
    *,
    workspace_id: str,
    task_id: str,
    run_id: str,
    source_scopes: tuple[str, ...] = (),
    resource_tool: Callable[[str], bool | Awaitable[bool]] | None = None,
) -> Any | None:
    """The governed offload sink over platform ObjectStorage, or ``None``.

    ``offload`` is the resolved platform storage boundary; ``None``
    disables the sink and the binding records that fact, so a resume
    reassembles the identical configuration (no silent upgrade in either
    direction).
    """
    storage = build_platform_offload_storage(offload)
    if storage is None:
        return None
    from hecate.core.composition.deepagents import build_offload_sink

    return build_offload_sink(
        storage,
        workspace_id=workspace_id,
        task_id=task_id,
        run_id=run_id,
        source_scopes=source_scopes,
        resource_tool=resource_tool,
    )


def backend_ref_of(controller_run: Any) -> BackendRef:
    """The durable run reference of a runtime :class:`RunRef`."""
    return BackendRef(RefKind.RUN, controller_run.issuer_domain, controller_run.run_id)
