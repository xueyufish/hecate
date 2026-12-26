"""Platform host driver for the Controller two-host baseline.

Drives the real platform controller-loop assembly: durable task dispatch
(``TaskControlService`` + ``DurableWorker`` + ``PlatformTaskDispatcher``),
the production runtime port with its governance facade, the durable action
ledger hook and the guardrail bundle assembled from seeded policy rows. Only
two seams are synthetic: the business tool registry (local synthetic data)
and the LLM gateway (the provider under test). Approval waits park through
the real ``ApprovalWaitSignal`` path and resume through the real
``ApprovalDecisionService`` after a full host reassembly over the same
persisted SQLite state.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import sqlite3
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from sqlalchemy import event as sqla_event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from hecate.core.database import Base
from tests.scenarios.baseline import controller_host_spec as spec


def _register_platform_models() -> None:
    """Import every model module the dispatch flow touches so create_all
    sees the full schema (standalone runs import no other test modules)."""

    import hecate.enterprise.governance_ledgers  # noqa: F401
    import hecate.execution.task_control  # noqa: F401
    import hecate.execution.task_dispatcher  # noqa: F401
    import hecate.execution.task_run_registry  # noqa: F401
    import hecate.models.approval  # noqa: F401
    import hecate.models.managed_delivery  # noqa: F401
    import hecate.models.quota  # noqa: F401
    import hecate.models.standalone_enrollment  # noqa: F401
    import hecate.models.tool_policy  # noqa: F401


WS = uuid.UUID("00000000-0000-0000-0000-0000000000b0")
ORG = uuid.UUID("00000000-0000-0000-0000-0000000000b2")
OWNER = uuid.UUID("00000000-0000-0000-0000-0000000000b3")
APPROVER = uuid.UUID("00000000-0000-0000-0000-0000000000b4")

TERMINAL_STATES = {"succeeded", "failed", "cancelled", "reconciliation_required"}
# Pre-registered per-case cap on the whole collection attempt (seconds).
CASE_TIME_BUDGET_SECONDS = 120.0


class _SyntheticRegistry:
    """Synthetic business boundary executed behind the real governance facade."""

    def __init__(self, case: str) -> None:
        self.case = case
        self.calls: list[dict[str, Any]] = []
        self.receipts: list[dict[str, Any]] = []
        self.side_effects = 0
        self.write_attempts = 0

    async def describe(self, name: str) -> dict[str, Any]:
        return {"parameters": spec.TOOL_SCHEMAS[name]}

    async def execute(self, name: str, args: dict, context: dict | None = None) -> Any:
        self.calls.append({"tool": name, "arguments": dict(args)})
        if name == spec.READ_TOOL:
            if self.case == "unknown_outcome":
                self.receipts.append(
                    {"tool": name, "arguments": dict(args), "status": "outcome_unknown", "content": None}
                )
                raise TimeoutError("synthetic lost read receipt")
            self.receipts.append(
                {"tool": name, "arguments": dict(args), "status": "succeeded", "content": dict(spec.MATERIAL)}
            )
            return dict(spec.MATERIAL)
        if name == spec.WRITE_TOOL:
            self.write_attempts += 1
            self.side_effects += 1
            self.receipts.append(
                {
                    "tool": name,
                    "arguments": dict(args),
                    "status": "succeeded",
                    "content": {"status": "ok", "update_id": spec.RECEIPT_ID},
                }
            )
            return {"status": "ok", "update_id": spec.RECEIPT_ID}
        raise ValueError("unsupported tool")


class _RecordingGateway:
    """The ``hecate_llm.service.llm_service`` seam: provider under recording.

    Exposes the provider's complete choice as one streamed delta in the
    LiteLLM chunk shape the production port consumes. Every round records
    the exact model input, the chosen tool calls, usage and latency; a
    provider failure keeps the rounds already collected.
    """

    def __init__(self, provider: Any) -> None:
        self.provider = provider
        self.phase = "initial"
        self.rounds: list[dict[str, Any]] = []

    async def chat_stream(self, **kwargs: Any):
        round_record: dict[str, Any] = {
            "index": len(self.rounds),
            "phase": self.phase,
            "input_messages": json.loads(json.dumps(kwargs.get("messages") or [], default=str)),
            "tools_enabled": bool(kwargs.get("tools")),
            "input_tools": json.loads(json.dumps(kwargs.get("tools") or [])),
        }
        started = time.monotonic()
        try:
            reply = await self.provider.complete(messages=kwargs.get("messages") or [], tools=kwargs.get("tools") or [])
        except (Exception, asyncio.CancelledError) as exc:
            # Case deadlines cancel an in-flight request. Preserve that
            # attempted round before propagating cancellation.
            self.rounds.append(
                {
                    **round_record,
                    "tool_calls": [],
                    "final": False,
                    "content": None,
                    "usage": None,
                    "error_type": type(exc).__name__,
                    "latency_ms": (time.monotonic() - started) * 1000,
                }
            )
            raise
        calls = reply.get("tool_calls") or []
        usage = reply.get("usage")
        self.rounds.append(
            {
                **round_record,
                "tool_calls": json.loads(json.dumps(calls, default=str)),
                "final": not calls,
                "latency_ms": (time.monotonic() - started) * 1000,
                "content": reply.get("content"),
                "usage": usage,
                "provider_model": reply.get("provider_model"),
            }
        )
        yield {
            "content": reply.get("content") or "",
            "tool_calls": [
                SimpleNamespace(
                    index=index,
                    id=call.get("id"),
                    type="function",
                    function=SimpleNamespace(
                        name=call.get("function", {}).get("name"),
                        arguments=_arguments_json(call.get("function", {}).get("arguments")),
                    ),
                )
                for index, call in enumerate(calls)
            ],
        }
        if usage:
            yield {"content": "", "usage": usage}


def _arguments_json(arguments: Any) -> str:
    """LiteLLM deltas carry arguments as a JSON string; normalize dicts."""

    if isinstance(arguments, str):
        return arguments
    return json.dumps(arguments or {}, ensure_ascii=False)


class _SeamPatch:
    """Patch the composition seams; keep the real runtime port and guardrails."""

    def __init__(
        self,
        registry: _SyntheticRegistry,
        gateway: _RecordingGateway,
        event_store: Any,
        *,
        tool_definitions: list[dict[str, Any]] | None = None,
    ) -> None:
        self._registry = registry
        self._tool_definitions = tool_definitions
        self._gateway = gateway
        self._event_store = event_store
        self._saved: dict[str, Any] = {}

    def patch(self) -> None:
        import hecate_llm.service as llm_service_module

        import hecate.core.composition.entry_assembly as entry_assembly

        self._saved = {
            "load_agent_tools": entry_assembly.load_agent_tools,
            "build_tool_registry": entry_assembly.build_tool_registry,
            "get_shared_event_store": entry_assembly.get_shared_event_store,
            "llm_service": llm_service_module.llm_service,
        }
        definitions = self._tool_definitions if self._tool_definitions is not None else spec.tool_definitions()

        async def _load_tools(db, tool_names, *, workspace_id=None):  # noqa: ANN001 — seam signature
            return definitions

        entry_assembly.load_agent_tools = _load_tools
        entry_assembly.build_tool_registry = lambda *args, **kwargs: self._registry
        entry_assembly.get_shared_event_store = lambda: self._event_store
        llm_service_module.llm_service = self._gateway

    def unpatch(self) -> None:
        import hecate_llm.service as llm_service_module

        import hecate.core.composition.entry_assembly as entry_assembly

        entry_assembly.load_agent_tools = self._saved["load_agent_tools"]
        entry_assembly.build_tool_registry = self._saved["build_tool_registry"]
        entry_assembly.get_shared_event_store = self._saved["get_shared_event_store"]
        llm_service_module.llm_service = self._saved["llm_service"]


class PlatformEnvironment:
    """One SQLite-backed platform assembly seeded for the baseline scenarios."""

    def __init__(self, root: Path, label: str) -> None:
        self.db_file = root / f"platform-{label}.db"
        raw = sqlite3.connect(self.db_file)
        # The sync durable engine and the async ORM engine share this file;
        # WAL must be switched once before any engine connection exists.
        raw.execute("PRAGMA journal_mode=WAL")
        raw.close()

        from hecate_durable.storage import SqlDurableStore

        from hecate.core.composition.durable_platform import DurableSuite

        self.store = SqlDurableStore(f"sqlite:///{self.db_file}", source="platform")
        self.store.create_schema()
        self._engine = create_async_engine(f"sqlite+aiosqlite:///{self.db_file}", connect_args={"timeout": 30})

        @sqla_event.listens_for(self._engine.sync_engine, "connect")
        def _busy(dbapi_conn, _record):  # noqa: ANN001 — SQLAlchemy listener signature
            dbapi_conn.execute("PRAGMA busy_timeout=30000")

        self.session_factory = async_sessionmaker(self._engine, class_=AsyncSession, expire_on_commit=False)
        self.suite = DurableSuite(
            store=self.store, recorder=self.store, ledger=self.store, backend="postgres", ledger_source="core"
        )
        self._seeded = False

    async def _seed(
        self,
        *,
        with_approval_rule: bool,
        persona: str | None = None,
        config_extra: dict[str, Any] | None = None,
        workspace_id: uuid.UUID = WS,
    ) -> uuid.UUID:
        """Seed org/workspace/users/agent plus the optional ASK policy row.

        ``config_extra`` adds frozen agent-version configuration (for
        example a host-declared field provenance profile); ``workspace_id``
        seeds a further isolated workspace in the same platform database.
        """

        from hecate.models.agent import AgentModel
        from hecate.models.agent_deployment import AccessMode, AgentDeploymentModel, BackendType
        from hecate.models.agent_principal import AgentPrincipalModel
        from hecate.models.agent_version import AgentVersionModel
        from hecate.models.organization import OrganizationModel
        from hecate.models.tool_policy import ToolPolicyRuleModel
        from hecate.models.user import UserModel
        from hecate.models.workspace import WorkspaceModel
        from hecate.models.workspace_member import WorkspaceMemberModel, WorkspaceRole

        _register_platform_models()
        async with self._engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        async with self.session_factory() as db:
            if not self._seeded:
                db.add(OrganizationModel(id=ORG, name="org", slug=f"org-{ORG.hex[:12]}", owner_id=OWNER))
                db.add(UserModel(id=OWNER, email="owner@example.com", hashed_password=uuid.uuid4().hex))
                db.add(UserModel(id=APPROVER, email="approver@example.com", hashed_password=uuid.uuid4().hex))
            db.add(WorkspaceModel(id=workspace_id, org_id=ORG, name="ws", slug=f"ws-{workspace_id.hex}"))
            db.add(WorkspaceMemberModel(user_id=OWNER, workspace_id=workspace_id, role=WorkspaceRole.EDITOR))
            agent = AgentModel(workspace_id=workspace_id, name="controller-host-baseline-agent")
            db.add(agent)
            await db.flush()
            version = AgentVersionModel(
                agent_id=agent.id,
                version=1,
                config_snapshot={
                    "model": "baseline",
                    "persona": persona if persona is not None else spec.SYSTEM_PROMPT,
                    "tools": [spec.READ_TOOL, spec.WRITE_TOOL],
                    "model_config": {"model": "baseline", "temperature": 0},
                    **(config_extra or {}),
                },
                content_hash="b" * 64,
            )
            db.add(version)
            await db.flush()
            db.add(
                AgentPrincipalModel(
                    id=agent.id,
                    agent_id=agent.id,
                    workspace_id=workspace_id,
                    organization_id=ORG,
                    owner_user_id=OWNER,
                    sponsor_bound_at=datetime.now(UTC),
                )
            )
            db.add(
                AgentDeploymentModel(
                    agent_id=agent.id,
                    agent_version_id=version.id,
                    workspace_id=workspace_id,
                    backend_type=BackendType.BUILTIN,
                    access_mode=AccessMode.IN_PROCESS,
                    issuer_domain="hecate",
                    capability_snapshot={},
                    axes_harness="hecate",
                    axes_environment="none",
                    axes_tool_execution="hecate_gateway",
                    is_default=True,
                )
            )
            if with_approval_rule:
                db.add(
                    ToolPolicyRuleModel(
                        workspace_id=workspace_id,
                        agent_id=None,
                        tool_pattern=spec.WRITE_TOOL,
                        action="ask",
                        priority=10,
                        arg_conditions={},
                    )
                )
            # The production governance refuses metered model calls for a
            # workspace without any quota row (fail closed); seed the real
            # quota the collection runs under so reserve/settle stay live.
            from hecate.models.quota import QuotaModel

            db.add(
                QuotaModel(
                    name="controller-host-baseline-quota",
                    resource_type="cost",
                    scope="workspace",
                    scope_id=workspace_id,
                    workspace_id=workspace_id,
                    limit_value=1000.0,
                    window_type="monthly",
                )
            )
            await db.commit()
            self._seeded = True
            return agent.id

    def make_worker(self) -> Any:
        from hecate_durable.worker import DurableWorker

        from hecate.execution.task_dispatcher import PlatformTaskDispatcher

        dispatcher = PlatformTaskDispatcher(self.store, self.session_factory)
        return DurableWorker(self.store, dispatcher, leases=self.store.leases)

    async def run_rows(self, task_id: uuid.UUID, workspace_id: uuid.UUID = WS) -> list[Any]:
        from hecate.execution.task_run_registry import TaskRunRegistry

        async with self.session_factory() as db:
            return list(await TaskRunRegistry(db).list_runs_for_task(task_id, workspace_id))

    async def close(self) -> None:
        await self._engine.dispose()
        self.store.dispose()


def _submit_payload(case: str) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "messages": [{"role": "user", "content": spec.USER_PROMPT}],
        "controller_loop": True,
        "controller": {"max_turns": 8},
        "output_schema": spec.OUTPUT_SCHEMA,
    }
    if case in ("approval_resume", "cancelled"):
        payload["approval_wait"] = True
    if case == "budget_exhausted":
        # The declared harness section exceeds the pinned context budget, so
        # the platform's context chain stops the turn before any model call.
        payload["harness"] = {"sections": [{"type": "instructions", "content": "x" * 40000}]}
    return payload


async def _wait_for_state(
    environment: PlatformEnvironment,
    task_id: uuid.UUID,
    targets: set[str],
    *,
    worker: Any | None = None,
    timeout: float = CASE_TIME_BUDGET_SECONDS,
) -> Any:
    from hecate_durable.contracts.references import BackendRef, RefKind

    t_ref = BackendRef(RefKind.TASK, "hecate", str(task_id))
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if worker is not None:
            await worker.reconcile()
        record = await asyncio.to_thread(environment.store.get_task_state, t_ref)
        if record is not None and record.lifecycle_state.value in targets:
            return record
        await asyncio.sleep(0.05)
    record = await asyncio.to_thread(environment.store.get_task_state, t_ref)
    raise TimeoutError(
        f"task never reached {sorted(targets)}; last={record.lifecycle_state.value if record else None}; "
        f"extra={json.dumps(record.extra, default=str)[:2000] if record else None}"
    )


async def _observation_base(
    environment: PlatformEnvironment,
    task_id: uuid.UUID,
    gateway: _RecordingGateway,
    registry: _SyntheticRegistry,
    started: float,
) -> dict[str, Any]:
    from hecate.execution.task_dispatcher import run_row_ref

    runs = await environment.run_rows(task_id)
    actions: list[dict[str, Any]] = []
    if runs:
        actions = await asyncio.to_thread(environment.store.list_run_actions, run_row_ref(runs[-1]))
    return {
        "task_id": str(task_id),
        "run_id": str(runs[-1].id) if runs else None,
        "run_count": len(runs),
        "rounds": list(gateway.rounds),
        "tool_calls": list(registry.calls),
        "tool_receipts": list(registry.receipts),
        "ledger_actions": [
            {
                "action_key": action.get("action_key") or (action.get("intent") or {}).get("action_key"),
                "arguments_digest": (action.get("intent") or {}).get("arguments_digest"),
                "side_effect_class": (action.get("intent") or {}).get("side_effect_class"),
                "pending_reconciliation": bool(action.get("pending_reconciliation")),
                "active_claim": bool(action.get("active_claim")),
            }
            for action in actions
        ],
        "latency_ms_total": (time.monotonic() - started) * 1000,
    }


DIAGNOSTIC_FIELDS = ("dispatch_attempts", "dispatch_starts", "last_error", "requeued_reason")
DIAGNOSTIC_VERSION = "controller-failure-diagnostics-1"
DIAGNOSTIC_TIMEOUT_SECONDS = 2.0


def exception_type(error: BaseException) -> str:
    """Return bounded exception metadata without its potentially secret text."""

    name = type(error).__name__
    return name if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,99}", name) else "Exception"


def collection_error(error: BaseException) -> str:
    """Describe a failed collection without copying provider or SQL bodies."""

    return f"{exception_type(error)}: collection failed"


def _empty_diagnostics(end_reason: str) -> dict[str, Any]:
    if end_reason not in {"terminal_state_observed", "case_deadline_exceeded", "collection_exception"}:
        end_reason = "collection_exception"
    return {
        "version": DIAGNOSTIC_VERSION,
        "end_reason": end_reason,
        "collection_error_type": None,
        "task_state": None,
        "last_run_id": None,
        "last_error_digest": None,
        "round_error_types": [],
        "diagnostic_error": None,
        "cleanup_stragglers": 0,
        "close_error": None,
        **{field: None for field in DIAGNOSTIC_FIELDS},
    }


async def read_task_diagnostics(
    environment: Any,
    task_uuid: uuid.UUID | None,
    end_reason: str,
    *,
    error: BaseException | None = None,
    cleanup_stragglers: int = 0,
) -> dict[str, Any]:
    """Read bounded, content-safe durable facts without masking case errors."""

    diagnostics = _empty_diagnostics(end_reason)
    diagnostics["collection_error_type"] = exception_type(error) if error is not None else None
    diagnostics["cleanup_stragglers"] = (
        cleanup_stragglers if type(cleanup_stragglers) is int and cleanup_stragglers >= 0 else 0
    )
    if task_uuid is None:
        diagnostics["diagnostic_error"] = "task identity unavailable"
        return diagnostics
    stage = "task state"
    try:
        from hecate_durable.contracts.references import BackendRef, RefKind

        async with asyncio.timeout(DIAGNOSTIC_TIMEOUT_SECONDS):
            t_ref = BackendRef(RefKind.TASK, "hecate", str(task_uuid))
            record = await asyncio.to_thread(environment.store.get_task_state, t_ref)
            if record is None:
                diagnostics["diagnostic_error"] = "task row not found"
                return diagnostics
            state = record.lifecycle_state.value
            diagnostics["task_state"] = (
                state if state in TERMINAL_STATES | {"queued", "running", "waiting_input", "waiting_approval"} else None
            )
            extra = record.extra or {}
            for field in ("dispatch_attempts", "dispatch_starts"):
                value = extra.get(field)
                diagnostics[field] = value if type(value) is int and value >= 0 else None
            last_error = extra.get("last_error")
            if isinstance(last_error, str):
                diagnostics["last_error"] = "redacted"
                diagnostics["last_error_digest"] = hashlib.sha256(last_error.encode("utf-8")).hexdigest()
            reason = extra.get("requeued_reason")
            diagnostics["requeued_reason"] = "dispatch lease expired" if reason == "dispatch lease expired" else None
            stage = "run rows"
            runs = await environment.run_rows(task_uuid)
            diagnostics["last_run_id"] = str(uuid.UUID(str(runs[-1].id))) if runs else None
        return diagnostics
    except Exception as exc:  # noqa: BLE001 — never mask the original failure
        diagnostics["diagnostic_error"] = f"{stage}: {exception_type(exc)}"
        return diagnostics


CASE_CLEANUP_JOIN_SECONDS = 5.0


async def _cancel_case_tasks(
    previous_tasks: set[asyncio.Task], *, join_seconds: float = CASE_CLEANUP_JOIN_SECONDS
) -> int:
    """Cancel this case's background tasks and join them within a bound.

    A child that ignores cancellation — or is stuck behind a starved
    default executor under heavy parallel collection — must not hang the
    driver past its own evidence deadlines: the join is bounded and the
    number of children still alive at the deadline is returned so callers
    record it as evidence. Survivors stay registered in
    ``_background_tasks``, so a later cleanup retries them.
    """

    from hecate.execution.task_control import _background_tasks

    pending = tuple(_background_tasks - previous_tasks)
    for task in pending:
        task.cancel()
    if not pending:
        return 0
    _done, alive = await asyncio.wait(pending, timeout=join_seconds)
    return len(alive)


def _record_cleanup_stragglers(observation: dict[str, Any], stragglers: int) -> None:
    """Fold a cleanup join's survivor count into the diagnostics block."""

    diagnostics = dict(observation.get("diagnostics") or {})
    diagnostics["cleanup_stragglers"] = diagnostics.get("cleanup_stragglers", 0) + stragglers
    observation["diagnostics"] = diagnostics


CASE_CLOSE_JOIN_SECONDS = 10.0


def _record_close_error(observation: dict[str, Any], error_type: str) -> None:
    """Fold a bounded-close outcome into the diagnostics block."""

    diagnostics = dict(observation.get("diagnostics") or {})
    diagnostics["close_error"] = error_type
    observation["diagnostics"] = diagnostics


async def _close_case_environment(environment: Any, observation: dict[str, Any]) -> None:
    """Bound the finally-path teardown of a finished case environment.

    The case deadline protects only the ``async with`` body, so a
    cancelled dispatch can leave the environment's engine teardown
    awaiting forever afterwards. Like the bounded cleanup join, the close
    runs as its own task joined by timeout: one that cannot finish —
    including a close that swallows cancellation, which ``wait_for``
    cannot rescue — is cancelled best-effort and recorded as evidence
    instead of hanging the driver past every evidence deadline.
    """

    close_task = asyncio.create_task(environment.close())
    await asyncio.wait({close_task}, timeout=CASE_CLOSE_JOIN_SECONDS)
    if close_task.done():
        error = close_task.exception()
        if error is not None:
            _record_close_error(observation, exception_type(error))
        return
    close_task.cancel()
    _record_close_error(observation, "TimeoutError")


def _refresh_recording(observation: dict[str, Any], gateway: _RecordingGateway, registry: Any) -> None:
    # Cancellation is recorded by the gateway during task cleanup. Snapshot
    # afterwards so every attempted call, including the in-flight one, survives.
    observation.update(
        rounds=list(gateway.rounds),
        model_calls=len(gateway.rounds),
        tool_calls=list(registry.calls),
        tool_receipts=list(registry.receipts),
        write_attempts=registry.write_attempts,
        side_effect_count=registry.side_effects,
        usage=_usage(gateway.rounds),
    )
    diagnostics = observation.get("diagnostics")
    if diagnostics is not None:
        diagnostics["round_error_types"] = [
            name
            for entry in gateway.rounds
            if isinstance(name := entry.get("error_type"), str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,99}", name)
        ]


def _fallback_observation(
    gateway: _RecordingGateway,
    registry: _SyntheticRegistry,
    started: float,
    error: Exception,
    *,
    task_id: str | None = None,
    run_id: str | None = None,
    diagnostics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The failure record: known identity, evidence and diagnostics survive
    the exception; only the delivery fields stay unknown."""

    diagnostics = diagnostics or _empty_diagnostics("collection_exception")
    diagnostics["collection_error_type"] = exception_type(error)
    return {
        "task_id": task_id,
        "run_id": run_id or diagnostics.get("last_run_id"),
        "run_count": None,
        "task_status": None,
        "final_content": None,
        "error_category": None,
        "error": None,
        "reconciliation_reason": None,
        "model_calls": len(gateway.rounds),
        "rounds": list(gateway.rounds),
        "tool_calls": list(registry.calls),
        "tool_receipts": list(registry.receipts),
        "ledger_actions": [],
        "write_attempts": registry.write_attempts,
        "side_effect_count": registry.side_effects,
        "approval": None,
        "rebuild": {"performed": False},
        "post_resume_model_input_has_receipt": None,
        "diagnostics": diagnostics,
        "latency_ms_total": (time.monotonic() - started) * 1000,
        "collection_error": collection_error(error),
    }


async def run_platform_case(case: str, provider: Any, root: Path) -> dict[str, Any]:
    """Run one baseline case through the real platform controller assembly."""

    from hecate_durable.contracts.durable import ControlCommandKind
    from hecate_runtime.eventstore import InMemoryEventStore

    environment_label = f"{case}-{uuid.uuid4().hex[:8]}"
    environment = PlatformEnvironment(root, environment_label)
    event_store = InMemoryEventStore()
    registry = _SyntheticRegistry(case)
    gateway = _RecordingGateway(provider)
    patch = _SeamPatch(registry, gateway, event_store)
    started = time.monotonic()
    observation: dict[str, Any] = {}
    task_id: uuid.UUID | None = None
    from hecate.execution.task_control import _background_tasks

    previous_tasks = set(_background_tasks)
    deadline = asyncio.timeout(CASE_TIME_BUDGET_SECONDS)
    try:
        async with deadline:
            patch.patch()
            worker = environment.make_worker()
            agent_id = await environment._seed(with_approval_rule=case in ("approval_resume", "cancelled"))
            payload = _submit_payload(case)
            async with environment.session_factory() as db:
                from hecate.execution.task_control import TaskControlService

                service = TaskControlService(
                    db,
                    store=environment.suite.store,
                    recorder=environment.suite.recorder,
                    backend="postgres",
                    ledger_source="core",
                    session_factory=environment.session_factory,
                    dispatcher=None,
                    worker=worker,
                )
                result = await service.submit(
                    workspace_id=WS,
                    user_id=OWNER,
                    goal="controller host baseline case",
                    agent_id=agent_id,
                    input=payload,
                )
            task_id = uuid.UUID(result.task_ref.id)

            if case in ("approval_resume", "cancelled"):
                record = await _wait_for_state(environment, task_id, {"waiting_approval"})
                wait = (record.extra or {}).get("wait") or {}
                contract = wait.get("contract_ref") or {}
                approval: dict[str, Any] = {
                    "parked": True,
                    "wait_token": wait.get("wait_token"),
                    "approval_ref": contract.get("approval_ref"),
                    "engine_session_id": contract.get("engine_session_id"),
                    "write_attempts_before_park": registry.write_attempts,
                    "decisions": [],
                }
                if case == "cancelled":
                    async with environment.session_factory() as db:
                        from hecate.execution.task_control import TaskControlService

                        control = TaskControlService(
                            db,
                            store=environment.suite.store,
                            recorder=environment.suite.recorder,
                            backend="postgres",
                            ledger_source="core",
                            session_factory=environment.session_factory,
                            dispatcher=None,
                            worker=worker,
                        )
                        issue = await control.issue_command(
                            workspace_id=WS,
                            task_id=task_id,
                            kind=ControlCommandKind.CANCEL,
                            issuer=str(OWNER),
                        )
                    approval["cancel_receipt"] = str(issue.detail)
                    record = await _wait_for_state(environment, task_id, TERMINAL_STATES)
                else:
                    # Reopen SQL state and drop the old in-memory event store so
                    # recovery cannot silently depend on the first assembly.
                    if await worker.drain(timeout=5):
                        raise RuntimeError("platform dispatch did not drain before host rebuild")
                    await environment.close()
                    environment = PlatformEnvironment(root, environment_label)
                    patch._event_store = InMemoryEventStore()
                    gateway.phase = "post_rebuild"
                    fresh_worker = environment.make_worker()
                    from hecate.execution.approval_decision import ApprovalDecisionService

                    async with environment.session_factory() as db:
                        decisions = ApprovalDecisionService(
                            db,
                            store=environment.suite.store,
                            recorder=environment.suite.recorder,
                            backend="postgres",
                            ledger_source="core",
                            session_factory=environment.session_factory,
                            worker=fresh_worker,
                        )
                        decision = await decisions.submit_decision(
                            WS,
                            task_id,
                            operation_id=str(uuid.uuid4()),
                            approval_ref=contract["approval_ref"],
                            decision="approve",
                            reason="baseline approval",
                            wait_token=wait["wait_token"],
                            expected_revision=record.revision,
                            decided_by=str(APPROVER),
                        )
                    approval["decisions"] = [
                        {"approved": True, "result": json.loads(json.dumps(decision, default=str))}
                    ]
                    record = await _wait_for_state(environment, task_id, TERMINAL_STATES, worker=fresh_worker)
                observation.update(await _observation_base(environment, task_id, gateway, registry, started))
                observation["approval"] = approval
                if case == "approval_resume":
                    observation["rebuild"] = {
                        "performed": True,
                        "scope": "in-process host reassembly over the persisted sqlite state",
                        "same_run": observation["run_count"] == 1 and observation["run_id"] == contract.get("run_id"),
                        "run_id": observation["run_id"],
                    }
                    post_resume_rounds = [r for r in observation["rounds"] if r.get("phase") == "post_rebuild"]
                    observation["post_resume_model_input_has_receipt"] = any(
                        spec.RECEIPT_ID in json.dumps(round.get("input_messages"), default=str)
                        for round in post_resume_rounds
                    )
                    observation["post_resume_model_input_has_read_receipt"] = any(
                        spec.has_read_receipt(round.get("input_messages") or []) for round in post_resume_rounds
                    )
                else:
                    observation["rebuild"] = {"performed": False}
                    observation["post_resume_model_input_has_receipt"] = None
            else:
                record = await _wait_for_state(environment, task_id, TERMINAL_STATES, worker=worker)
                observation.update(await _observation_base(environment, task_id, gateway, registry, started))
                observation["approval"] = None
                observation["rebuild"] = {"performed": False}
                observation["post_resume_model_input_has_receipt"] = None

            observation["task_status"] = record.lifecycle_state.value
            result_extra = (record.extra or {}).get("result") or {}
            observation["final_content"] = result_extra.get("content")
            observation["error_category"] = result_extra.get("error_category")
            observation["error"] = result_extra.get("error")
            observation["reconciliation_reason"] = (record.extra or {}).get("reconciliation_reason")
            observation["model_calls"] = len(gateway.rounds)
            observation["write_attempts"] = registry.write_attempts
            observation["side_effect_count"] = registry.side_effects
            observation["usage"] = _usage(gateway.rounds)
            observation["collection_error"] = None
        observation["diagnostics"] = await read_task_diagnostics(environment, task_id, "terminal_state_observed")
    except Exception as exc:  # noqa: BLE001 — the collection failure is the record
        # The known identity survives the failure; the durable-fact read is
        # best-effort and must not mask the original error.
        stragglers = await _cancel_case_tasks(previous_tasks)
        end_reason = "case_deadline_exceeded" if deadline.expired() else "collection_exception"
        diagnostics = await read_task_diagnostics(
            environment, task_id, end_reason, error=exc, cleanup_stragglers=stragglers
        )
        observation = _fallback_observation(
            gateway,
            registry,
            started,
            exc,
            task_id=str(task_id) if task_id is not None else None,
            run_id=observation.get("run_id"),
            diagnostics=diagnostics,
        )
        observation["usage"] = _usage(gateway.rounds)
    finally:
        stragglers = await _cancel_case_tasks(previous_tasks)
        _refresh_recording(observation, gateway, registry)
        _record_cleanup_stragglers(observation, stragglers)
        patch.unpatch()
        await _close_case_environment(environment, observation)
    return observation


def _usage(rounds: list[dict[str, Any]]) -> dict[str, Any]:
    totals = [
        round["usage"].get("total_tokens")
        for round in rounds
        if isinstance(round.get("usage"), dict) and isinstance(round["usage"].get("total_tokens"), int)
    ]
    measured = bool(rounds) and len(totals) == len(rounds)
    return {
        "source": "reported" if measured else "unverified",
        "token_total": sum(totals) if measured else None,
        "cost_amount": None,
        "currency": "USD",
        "price_version": "unverified",
    }
