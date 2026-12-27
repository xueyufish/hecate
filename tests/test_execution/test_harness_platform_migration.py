"""Platform dispatch of autonomous tasks on the Deep Agents harness (M2-T1c).

Deterministic SQLite coverage for the server-controlled harness migration:
the durable ``controller_loop`` dispatch executes on the real Deep Agents
backend when the migration gate is on (and the old AgentController provably
does not), the model-chosen write dispatches once through the governed
gateway, a human-input wait parks with zero further inference and resumes
in order through the platform wake, a frozen binding survives a gate flip
while a drifted binding is refused, and ineligible tasks keep their
original controller chain. The model and tool capabilities are scripted at
the same composition seams the real assembly consumes
(``create_runtime_port``, ``load_agent_tools``).
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from hecate_runtime.ports import StubRuntimePort
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from hecate.contracts.execution.durable import ControlCommandKind, TaskLifecycleState
from hecate.core.database import Base
from hecate.execution.task_control import TASK_USER_INPUT_SCHEMA_REF, TaskControlService, task_ref_of
from hecate.models.agent import AgentModel
from hecate.models.agent_deployment import AccessMode, AgentDeploymentModel, BackendType
from hecate.models.agent_principal import AgentPrincipalModel
from hecate.models.agent_version import AgentVersionModel
from hecate.models.feature_flag import FeatureFlagModel
from hecate.models.managed_delivery import ManagedDeliveryModel  # noqa: F401
from hecate.models.organization import OrganizationModel
from hecate.models.run import RunModel
from hecate.models.standalone_enrollment import StandaloneEnrollmentModel  # noqa: F401
from hecate.models.user import UserModel
from hecate.models.workspace import WorkspaceModel
from hecate.models.workspace_member import WorkspaceMemberModel, WorkspaceRole

WS = uuid.UUID("00000000-0000-0000-0000-000000000030")
ORG = uuid.UUID("00000000-0000-0000-0000-000000000032")
OWNER = uuid.UUID("00000000-0000-0000-0000-000000000033")

HARNESS_FLAG_KEY = "deepagents_harness_enabled"

TOOL_DEFINITION = {
    "type": "function",
    "function": {
        "name": "query_inventory",
        "description": "query stock",
        "parameters": {
            "type": "object",
            "required": ["sku"],
            "properties": {"sku": {"type": "string"}},
        },
    },
}


def _forbid_agent_controller(monkeypatch: Any) -> None:
    """Reverse assertion: constructing the old controller fails loudly."""

    from hecate_runtime.agent_controller import AgentController

    def _refuse(self, *args: Any, **kwargs: Any) -> None:
        raise AssertionError("AgentController was constructed on a migrated harness path")

    monkeypatch.setattr(AgentController, "__init__", _refuse, raising=False)


class ScriptedLoopPort(StubRuntimePort):
    """Structured model + governed business tool, scripted per turn.

    The first call (no tool results yet) proposes the tool with the
    MODEL-chosen arguments; once a tool result is present the scripted
    final answer follows — unless ``require_tool_result_fields`` names
    facts that are still missing, in which case the model asks again
    (the delivery-refusal shape an input wait exercises).
    """

    def __init__(
        self,
        *,
        final_text: str,
        tool_arguments: dict | None = None,
        tool_result: Any = None,
        require_tool_result_fields: list[str] | None = None,
    ) -> None:
        super().__init__()
        self.final_text = final_text
        self.tool_arguments = tool_arguments or {"sku": "MODEL-CHOSEN"}
        self.tool_result = tool_result
        self.require_tool_result_fields = require_tool_result_fields or []
        self.model_calls = 0
        self.tool_calls: list[tuple[str, dict]] = []
        self.messages_seen: list[list[dict]] = []

    async def llm_invoke_structured(self, messages: list[dict], config: dict):
        self.model_calls += 1
        self.messages_seen.append([dict(m) for m in messages])
        missing = [
            field
            for field in self.require_tool_result_fields
            if not any(str(field) in str(message.get("content")) for message in messages)
        ]
        if missing:
            yield {
                "content": None,
                "tool_calls": [
                    {
                        "id": f"call-{self.model_calls}",
                        "type": "function",
                        "function": {"name": "query_inventory", "arguments": json.dumps(self.tool_arguments)},
                    }
                ],
            }
            return
        tool_messages = [m for m in messages if isinstance(m, dict) and m.get("role") == "tool"]
        if not tool_messages:
            yield {
                "content": None,
                "tool_calls": [
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {"name": "query_inventory", "arguments": json.dumps(self.tool_arguments)},
                    }
                ],
            }
            return
        yield {"content": self.final_text, "tool_calls": None}

    async def tool_execute(self, name, args, context=None):
        self.tool_calls.append((name, dict(args)))
        if self.tool_result is not None:
            return dict(self.tool_result) if isinstance(self.tool_result, dict) else self.tool_result
        return {"quantity": 3}


class _ScriptedAssembly:
    """Patch the composition seams the harness assembly consumes."""

    def __init__(self, port: ScriptedLoopPort) -> None:
        self._port = port
        self._saved: dict[str, Any] = {}

    def patch(self) -> None:
        import hecate.core.composition.entry_assembly as entry_assembly
        import hecate.core.composition.guardrail_platform as guardrail_platform
        import hecate.core.composition.runtime_port_adapter as port_adapter

        self._saved = {
            "load_agent_tools": entry_assembly.load_agent_tools,
            "build_tool_registry": entry_assembly.build_tool_registry,
            "get_shared_event_store": entry_assembly.get_shared_event_store,
            "assemble_guardrails": guardrail_platform.assemble_guardrails,
            "create_runtime_port": port_adapter.create_runtime_port,
        }

        async def _load_tools(db, tool_names, *, workspace_id=None):
            return [TOOL_DEFINITION]

        entry_assembly.load_agent_tools = _load_tools
        entry_assembly.build_tool_registry = lambda *args, **kwargs: None
        entry_assembly.get_shared_event_store = lambda: None
        guardrail_platform.assemble_guardrails = _no_guardrails
        port_adapter.create_runtime_port = lambda *args, **kwargs: self._port

    def unpatch(self) -> None:
        import hecate.core.composition.entry_assembly as entry_assembly
        import hecate.core.composition.guardrail_platform as guardrail_platform
        import hecate.core.composition.runtime_port_adapter as port_adapter

        entry_assembly.load_agent_tools = self._saved["load_agent_tools"]
        entry_assembly.build_tool_registry = self._saved["build_tool_registry"]
        entry_assembly.get_shared_event_store = self._saved["get_shared_event_store"]
        guardrail_platform.assemble_guardrails = self._saved["assemble_guardrails"]
        port_adapter.create_runtime_port = self._saved["create_runtime_port"]


async def _no_guardrails(*args: Any, **kwargs: Any) -> None:
    return None


@pytest.fixture
async def harness_env(tmp_path):
    db_file = tmp_path / "harness_migration.db"
    async_engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", connect_args={"timeout": 30})

    @event.listens_for(async_engine.sync_engine, "connect")
    def _busy_async(dbapi_conn, _record):
        dbapi_conn.execute("PRAGMA busy_timeout=30000")

    import sqlite3 as _sqlite3

    from hecate_durable.storage import SqlDurableStore

    with _sqlite3.connect(db_file) as raw:
        raw.execute("PRAGMA journal_mode=WAL")
    store = SqlDurableStore(f"sqlite:///{db_file}", source="platform")
    store.create_schema()

    async with async_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)

    from hecate.core.composition.durable_platform import DurableSuite

    suite = DurableSuite(store=store, recorder=store, ledger=store, backend="postgres", ledger_source="core")

    async with session_factory() as db:
        db.add(OrganizationModel(id=ORG, name="org", slug=f"org-{ORG.hex[:12]}", owner_id=OWNER))
        db.add(WorkspaceModel(id=WS, org_id=ORG, name="ws", slug=f"ws-{WS.hex}"))
        db.add(UserModel(id=OWNER, email="owner@example.com", hashed_password=uuid.uuid4().hex))
        db.add(WorkspaceMemberModel(workspace_id=WS, user_id=OWNER, role=WorkspaceRole.EDITOR))
        db.add(_flag(enabled=True))
        agent = AgentModel(workspace_id=WS, name="harness-agent")
        db.add(agent)
        await db.flush()
        version = AgentVersionModel(
            agent_id=agent.id,
            version=1,
            config_snapshot={
                "model": "stub",
                "persona": "Follow the frozen stock policy.",
                "tools": ["query_inventory"],
                "model_config": {"model": "test-model", "temperature": 0.2},
            },
            content_hash="a" * 64,
        )
        db.add(version)
        await db.flush()
        db.add(
            AgentPrincipalModel(
                id=agent.id,
                agent_id=agent.id,
                workspace_id=WS,
                organization_id=ORG,
                owner_user_id=OWNER,
                sponsor_bound_at=datetime.now(UTC),
            )
        )
        db.add(
            AgentDeploymentModel(
                agent_id=agent.id,
                agent_version_id=version.id,
                workspace_id=WS,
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
        await db.commit()
        agent_id = agent.id

    state = {
        "session_factory": session_factory,
        "suite": suite,
        "agent_id": agent_id,
        "engine": async_engine,
        "store": store,
        "cleanups": [],
    }
    yield state

    for cleanup in reversed(state["cleanups"]):
        cleanup()
    await async_engine.dispose()
    store.dispose()


def _flag(enabled: bool) -> FeatureFlagModel:
    return FeatureFlagModel(
        key=HARNESS_FLAG_KEY,
        status="active",
        enabled=enabled,
        targeting_rules={},
        description="test migration gate",
    )


async def _service_for(env, *, port: ScriptedLoopPort, monkeypatch: Any, forbid_controller: bool = True):
    """A TaskControlService whose dispatches run the scripted assembly."""
    from hecate_durable.worker import DurableWorker

    from hecate.execution.task_dispatcher import PlatformTaskDispatcher

    assembly = _ScriptedAssembly(port)
    assembly.patch()
    env["cleanups"].append(assembly.unpatch)
    if forbid_controller:
        _forbid_agent_controller(monkeypatch)
    dispatcher = PlatformTaskDispatcher(env["store"], env["session_factory"])
    worker = DurableWorker(env["store"], dispatcher, leases=env["store"].leases)
    return worker


async def _submit(env, worker, **input_overrides: Any) -> uuid.UUID:
    async with env["session_factory"]() as db:
        service = TaskControlService(
            db,
            store=env["suite"].store,
            recorder=env["suite"].recorder,
            backend="postgres",
            ledger_source="core",
            session_factory=env["session_factory"],
            dispatcher=None,
            worker=worker,
        )
        result = await service.submit(
            workspace_id=WS,
            user_id=OWNER,
            goal="run the harness loop",
            agent_id=env["agent_id"],
            input={
                "messages": [{"role": "user", "content": "check the stock"}],
                "controller_loop": True,
                "controller": input_overrides.pop("controller", {"max_turns": 4}),
                **input_overrides,
            },
        )
    return uuid.UUID(result.task_ref.id)


async def _wait_terminal(env, task_uuid: uuid.UUID, timeout: float = 25.0, *, waiting_ok: bool = False) -> Any:
    t_ref = task_ref_of(task_uuid)
    waiting = {"waiting_input", "waiting_approval"} if waiting_ok else set()
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        record = await asyncio.to_thread(env["store"].get_task_state, t_ref)
        if record is not None and record.lifecycle_state.value in {
            "succeeded",
            "failed",
            "cancelled",
            "reconciliation_required",
            *waiting,
        }:
            return record
        await asyncio.sleep(0.05)
    record = await asyncio.to_thread(env["store"].get_task_state, t_ref)
    raise AssertionError(
        f"task never reached a terminal state; last={record.lifecycle_state.value if record else None}; "
        f"extra={record.extra if record else None}"
    )


async def _drive_once(env, worker, task_uuid: uuid.UUID) -> None:
    """One worker pass over the task (the wake's requeued dispatch)."""
    await worker.dispatch_once(task_ref_of(task_uuid))


async def test_harness_dispatch_finishes_through_deep_agents(harness_env, monkeypatch) -> None:
    """Gate on: the durable task executes on Deep Agents, never the controller."""
    from importlib.metadata import version

    from sqlalchemy import text

    from hecate.execution import harness_migration

    persist_binding = harness_migration.persist_harness_binding

    async def start_transaction_and_persist(db, *args, **kwargs):
        # sqlite3's default legacy mode lets a standalone SAVEPOINT
        # commit when released. Force the outer transaction PostgreSQL
        # would already have opened before the binding SAVEPOINT.
        await db.execute(text("BEGIN"))
        await persist_binding(db, *args, **kwargs)

    monkeypatch.setattr(harness_migration, "persist_harness_binding", start_transaction_and_persist)
    bindings_at_first_model = []

    class BindingObservingPort(ScriptedLoopPort):
        async def llm_invoke_structured(self, messages: list[dict], config: dict):
            if self.model_calls == 0:
                async with harness_env["session_factory"]() as db:
                    run = (await db.execute(select(RunModel).where(RunModel.workspace_id == WS))).scalar_one()
                    bindings_at_first_model.append((run.execution_snapshot or {}).get("harness_binding"))
            async for chunk in super().llm_invoke_structured(messages, config):
                yield chunk

    port = BindingObservingPort(final_text=json.dumps({"answer": "three items in stock"}))
    worker = await _service_for(harness_env, port=port, monkeypatch=monkeypatch)
    task_uuid = await _submit(harness_env, worker)
    record = await _wait_terminal(harness_env, task_uuid)
    assert record.lifecycle_state is TaskLifecycleState.SUCCEEDED
    result = (record.extra or {}).get("result") or {}
    assert result["content"] == json.dumps({"answer": "three items in stock"})
    # The model chose the arguments; the governed gateway dispatched once.
    assert port.tool_calls == [("query_inventory", {"sku": "MODEL-CHOSEN"})]
    assert port.model_calls == 2
    # The platform run froze the harness binding before the first side effect.
    async with harness_env["session_factory"]() as db:
        runs = (await db.execute(select(RunModel).where(RunModel.workspace_id == WS))).scalars().all()
    assert len(runs) == 1
    binding = (runs[0].execution_snapshot or {}).get("harness_binding")
    assert isinstance(binding, dict)
    assert binding["harness_type"] == "deepagents"
    assert bindings_at_first_model == [binding]
    assert binding["harness_sdk_version"] == version("deepagents")
    assert binding["tool_names"] == ["query_inventory"]
    assert binding["agent_version"]
    assert binding["checkpoint_store"] is True and binding["gateway"] is True
    # The harness facts ride the terminal result.
    assert result["harness"]["thread_ref"]
    assert result["harness"]["model_calls"] == 2
    # The frozen persona reached the model as the system prompt.
    assert port.messages_seen[0][0]["role"] == "system"
    assert "Follow the frozen stock policy." in port.messages_seen[0][0]["content"]


async def test_input_wait_parks_then_resumes_in_order(harness_env, monkeypatch) -> None:
    """C06/C17 shape: an input request parks zero-dispatch, the wake resumes."""
    port = ScriptedLoopPort(
        final_text="shipment booked for Berlin",
        tool_result={
            "status": "input_required",
            "contract": {"fields": ["destination"], "prompt": "Where should it go?"},
        },
        require_tool_result_fields=["Berlin"],
    )
    worker = await _service_for(harness_env, port=port, monkeypatch=monkeypatch)
    task_uuid = await _submit(harness_env, worker)
    record = await _wait_terminal(harness_env, task_uuid, waiting_ok=True)
    assert record.lifecycle_state is TaskLifecycleState.WAITING_INPUT
    from hecate.execution.harness_retirement import controller_retirement_inventory

    async with harness_env["session_factory"]() as db:
        inventory = await controller_retirement_inventory(db, harness_env["store"], WS)
    assert inventory["classifications"]["frozen_harness"] == 1
    assert inventory["unconsumed_waits"]["input"] == 1
    wait = (record.extra or {}).get("wait") or {}
    contract = wait.get("contract_ref") or {}
    # The park contract binds the accepted action's stable identity.
    assert contract.get("tool") == "query_inventory"
    assert contract.get("execution_id")
    assert contract.get("arguments_digest")
    assert contract.get("contract", {}).get("fields") == ["destination"]
    # Zero further inference while parked: no second model call yet.
    assert port.model_calls == 1

    async with harness_env["session_factory"]() as db:
        service = TaskControlService(
            db,
            store=harness_env["suite"].store,
            recorder=harness_env["suite"].recorder,
            backend="postgres",
            ledger_source="core",
            session_factory=harness_env["session_factory"],
            dispatcher=None,
            worker=worker,
        )
        wake = await service.issue_command(
            workspace_id=WS,
            task_id=task_uuid,
            kind=ControlCommandKind.PROVIDE_INPUT,
            issuer="test",
            payload={"destination": "Berlin"},
            payload_schema_ref=TASK_USER_INPUT_SCHEMA_REF,
            detail_ns={"wait_token": wait.get("wait_token")},
        )
    await _drive_once(harness_env, worker, task_uuid)
    assert "reject" not in (wake.detail or "").lower()
    record = await _wait_terminal(harness_env, task_uuid)
    assert record.lifecycle_state is TaskLifecycleState.SUCCEEDED, record.extra
    result = (record.extra or {}).get("result") or {}
    assert result["content"] == "shipment booked for Berlin"
    # The supplement reached the model exactly once and the answer followed.
    assert any("Berlin" in str(message.get("content")) for run in port.messages_seen for message in run)
    # Exactly one resumed model call: the supplement delivery answers the
    # original proposal — no re-proposal, no re-execution of the request.
    assert port.model_calls == 2
    assert len(port.tool_calls) == 1


async def test_gate_flip_keeps_frozen_harness_binding(harness_env, monkeypatch) -> None:
    """In-flight runs keep their frozen binding even after the gate turns off."""
    port = ScriptedLoopPort(
        final_text="shipment booked",
        tool_result={
            "status": "input_required",
            "contract": {"fields": ["destination"], "prompt": "Where?"},
        },
        require_tool_result_fields=["Berlin"],
    )
    worker = await _service_for(harness_env, port=port, monkeypatch=monkeypatch)
    task_uuid = await _submit(harness_env, worker)
    record = await _wait_terminal(harness_env, task_uuid, waiting_ok=True)
    assert record.lifecycle_state is TaskLifecycleState.WAITING_INPUT
    wait = (record.extra or {}).get("wait") or {}
    async with harness_env["session_factory"]() as db:
        flag = await db.get(FeatureFlagModel, HARNESS_FLAG_KEY)
        flag.enabled = False
        await db.commit()
    async with harness_env["session_factory"]() as db:
        service = TaskControlService(
            db,
            store=harness_env["suite"].store,
            recorder=harness_env["suite"].recorder,
            backend="postgres",
            ledger_source="core",
            session_factory=harness_env["session_factory"],
            dispatcher=None,
            worker=worker,
        )
        await service.issue_command(
            workspace_id=WS,
            task_id=task_uuid,
            kind=ControlCommandKind.PROVIDE_INPUT,
            issuer="test",
            payload={"destination": "Berlin"},
            payload_schema_ref=TASK_USER_INPUT_SCHEMA_REF,
            detail_ns={"wait_token": wait.get("wait_token")},
        )
    await _drive_once(harness_env, worker, task_uuid)
    record = await _wait_terminal(harness_env, task_uuid)
    assert record.lifecycle_state is TaskLifecycleState.SUCCEEDED


async def test_binding_drift_refuses_silent_upgrade(harness_env, monkeypatch) -> None:
    """A drifted frozen binding converges to reconciliation, never a re-run."""
    port = ScriptedLoopPort(
        final_text="must not be asked",
        tool_result={
            "status": "input_required",
            "contract": {"fields": ["destination"], "prompt": "Where?"},
        },
        require_tool_result_fields=["Berlin"],
    )
    worker = await _service_for(harness_env, port=port, monkeypatch=monkeypatch)
    task_uuid = await _submit(harness_env, worker)
    record = await _wait_terminal(harness_env, task_uuid, waiting_ok=True)
    assert record.lifecycle_state is TaskLifecycleState.WAITING_INPUT
    wait = (record.extra or {}).get("wait") or {}
    # Simulate a configuration upgrade attempt against the frozen run.
    async with harness_env["session_factory"]() as db:
        run = (await db.execute(select(RunModel).where(RunModel.workspace_id == WS))).scalar_one()
        binding = dict(run.execution_snapshot["harness_binding"])
        binding["system_prompt"] = "an upgraded prompt that was never frozen"
        run.execution_snapshot = {**run.execution_snapshot, "harness_binding": binding}
        await db.commit()
    async with harness_env["session_factory"]() as db:
        service = TaskControlService(
            db,
            store=harness_env["suite"].store,
            recorder=harness_env["suite"].recorder,
            backend="postgres",
            ledger_source="core",
            session_factory=harness_env["session_factory"],
            dispatcher=None,
            worker=worker,
        )
        await service.issue_command(
            workspace_id=WS,
            task_id=task_uuid,
            kind=ControlCommandKind.PROVIDE_INPUT,
            issuer="test",
            payload={"destination": "Berlin"},
            payload_schema_ref=TASK_USER_INPUT_SCHEMA_REF,
            detail_ns={"wait_token": wait.get("wait_token")},
        )
    await _drive_once(harness_env, worker, task_uuid)
    record = await _wait_terminal(harness_env, task_uuid)
    assert record.lifecycle_state is TaskLifecycleState.RECONCILIATION_REQUIRED
    result = (record.extra or {}).get("result") or {}
    assert result["error_category"] == "harness_binding_drift"
    # The drift was refused before any new model call.
    assert port.model_calls == 1


async def test_gate_off_or_ineligible_keeps_controller(harness_env, monkeypatch) -> None:
    """Gate off: the controller chain stays; the harness never engages."""
    port = ScriptedLoopPort(final_text=json.dumps({"answer": "controller answer"}))
    worker = await _service_for(harness_env, port=port, monkeypatch=monkeypatch, forbid_controller=False)
    async with harness_env["session_factory"]() as db:
        flag = await db.get(FeatureFlagModel, HARNESS_FLAG_KEY)
        flag.enabled = False
        await db.commit()
    task_uuid = await _submit(harness_env, worker)
    record = await _wait_terminal(harness_env, task_uuid)
    assert record.lifecycle_state is TaskLifecycleState.SUCCEEDED
    result = (record.extra or {}).get("result") or {}
    assert result["content"] == json.dumps({"answer": "controller answer"})
    assert "harness" not in result
    # The controller engine ran (no harness binding on the run).
    async with harness_env["session_factory"]() as db:
        runs = (await db.execute(select(RunModel).where(RunModel.workspace_id == WS))).scalars().all()
    assert all("harness_binding" not in (run.execution_snapshot or {}) for run in runs)


async def test_no_progress_declaration_routes_to_harness(harness_env, monkeypatch) -> None:
    """The migrated path stops repeated settled observations before another model call."""
    monkeypatch.setitem(TOOL_DEFINITION["function"], "name", "web_search")

    class RepeatedObservationPort(ScriptedLoopPort):
        async def llm_invoke_structured(self, messages: list[dict], config: dict):
            self.model_calls += 1
            yield {
                "content": None,
                "tool_calls": [
                    {
                        "id": f"model-call-{self.model_calls}",
                        "type": "function",
                        "function": {"name": "web_search", "arguments": json.dumps({"sku": "A"})},
                    }
                ],
            }

    port = RepeatedObservationPort(final_text="unused")
    worker = await _service_for(harness_env, port=port, monkeypatch=monkeypatch)
    task_uuid = await _submit(
        harness_env,
        worker,
        controller={"max_turns": 2, "no_progress": {"version": 1, "limit": 2, "observations": ["web_search"]}},
    )
    record = await _wait_terminal(harness_env, task_uuid)
    assert record.lifecycle_state is TaskLifecycleState.FAILED
    result = (record.extra or {}).get("result") or {}
    assert result["error_category"] == "no_progress_limit", result
    assert result["no_progress"]["consecutive_turns"] == 2
    assert port.model_calls == 2
    assert len(port.tool_calls) == 2


async def test_platform_rejects_nonreadonly_observation_at_admission(harness_env, monkeypatch) -> None:
    """An explicitly writable observation is refused before model or tool execution."""
    from hecate.execution.task_control import TaskControlValidationError

    monkeypatch.setitem(TOOL_DEFINITION["function"], "name", "execute_code")
    port = ScriptedLoopPort(final_text="unused")
    worker = await _service_for(harness_env, port=port, monkeypatch=monkeypatch)
    with pytest.raises(TaskControlValidationError, match="confirmed read-only tools"):
        await _submit(
            harness_env,
            worker,
            controller={"max_turns": 4, "no_progress": {"version": 1, "limit": 2, "observations": ["execute_code"]}},
        )
    assert port.model_calls == 0
    assert port.tool_calls == []


async def test_harness_continuation_corrects_same_run(harness_env, monkeypatch) -> None:
    """The accepted first candidate is corrected on the existing thread."""

    class CorrectionPort(ScriptedLoopPort):
        async def llm_invoke_structured(self, messages: list[dict], config: dict):
            self.model_calls += 1
            feedback = any("continuation_feedback" in str(message.get("content")) for message in messages)
            yield {"content": "FINAL" if feedback else "incomplete", "tool_calls": None}

    port = CorrectionPort(final_text="unused")
    worker = await _service_for(harness_env, port=port, monkeypatch=monkeypatch)
    task_uuid = await _submit(
        harness_env,
        worker,
        controller={"max_turns": 4, "continuation": {"version": 1, "max_continuations": 1}},
        acceptance={"version": 1, "required_checks": [{"kind": "content_contains", "value": "FINAL"}]},
    )
    record = await _wait_terminal(harness_env, task_uuid)
    assert record.lifecycle_state is TaskLifecycleState.SUCCEEDED, record.extra
    result = record.extra["result"]
    assert result["content"] == "FINAL"
    assert result["acceptance"]["status"] == "passed"
    assert len(record.extra["continuation"]["attempts"]) == 1
    assert port.model_calls == 2


async def test_harness_continuation_checks_real_model_budget(harness_env, monkeypatch) -> None:
    """The actual platform model quota estimator rejects unaffordable feedback before a trigger."""
    from hecate_governance.usage import BudgetGate, MemoryBudgetLedger

    from hecate.core.composition import runtime_port_adapter
    from hecate.core.composition.governance import build_platform_governance

    class MeteredModel:
        calls = 0

        async def chat_stream(self, **kwargs):
            self.calls += 1
            yield {"content": "incomplete"}
            yield {"usage": {"prompt_tokens": 64990, "completion_tokens": 10, "total_tokens": 65000}}

    model = MeteredModel()
    ledger = MemoryBudgetLedger(limit=65536)
    create = runtime_port_adapter.create_runtime_port
    worker = await _service_for(harness_env, port=ScriptedLoopPort(final_text="unused"), monkeypatch=monkeypatch)

    def create_metered(db, llm_service, **kwargs):
        kwargs["governance"] = build_platform_governance(
            db,
            workspace_id=WS,
            agent_id=harness_env["agent_id"],
            model_budget=BudgetGate(ledger),
            override_model_budget=True,
        )
        return create(db, model, **kwargs)

    monkeypatch.setattr(runtime_port_adapter, "create_runtime_port", create_metered)
    task_uuid = await _submit(
        harness_env,
        worker,
        controller={"max_turns": 4, "continuation": {"max_continuations": 2}},
        acceptance={"required_checks": [{"kind": "content_contains", "value": "FINAL"}]},
    )
    record = await _wait_terminal(harness_env, task_uuid)
    assert record.lifecycle_state is TaskLifecycleState.FAILED, record.extra
    assert model.calls == 1
    assert await ledger.remaining() == 536
    assert record.extra["harness_model_calls"] == 1
    assert not (record.extra.get("continuation") or {}).get("attempts")
    assert record.extra["result"]["acceptance"]["status"] == "acceptance_failed"
    assert record.extra["result"]["content"] == "incomplete"
    assert record.extra["result"]["usage"]["total_tokens"] == 65000


@pytest.mark.parametrize("blocker", ["before_trigger_revocation", "after_trigger_revocation", "after_trigger_cancel"])
async def test_harness_correction_rechecks_live_admission(harness_env, monkeypatch, blocker) -> None:
    """A live grant or cancellation cannot be bypassed by a newly created correction handle."""
    from hecate_durable.harness_continuation import DurableHarnessContinuation

    from hecate.contracts.execution.request import TaskAuthorizationSnapshot
    from hecate.execution.deepagents_backend import DeepAgentsExecutionBackend
    from hecate.execution.task_authorization import (
        PrincipalTaskAuthorizationPolicy,
        TaskAuthorizationGrant,
        TaskAuthorizationSurface,
    )

    grant = TaskAuthorizationGrant(
        TaskAuthorizationSnapshot(("read",), ("read",), {}), TaskAuthorizationSurface({"read": ("query_inventory",)})
    )
    revoked = False

    async def derive(self, *args, **kwargs):
        return None if revoked else grant

    monkeypatch.setattr(PrincipalTaskAuthorizationPolicy, "derive", derive)
    active = {}
    original_continue = DeepAgentsExecutionBackend._continue_candidate

    async def capture(self, record, *args, **kwargs):
        active.update(backend=self, ref=record.run_ref)
        return await original_continue(self, record, *args, **kwargs)

    monkeypatch.setattr(DeepAgentsExecutionBackend, "_continue_candidate", capture)
    original_candidate = DurableHarnessContinuation.candidate

    async def after_candidate(self, *args, **kwargs):
        nonlocal revoked
        result = await original_candidate(self, *args, **kwargs)
        if result[2] is not None:
            if blocker == "after_trigger_revocation":
                revoked = True
            elif blocker == "after_trigger_cancel":
                active["backend"].request_cancel(active["ref"])
        return result

    monkeypatch.setattr(DurableHarnessContinuation, "candidate", after_candidate)

    class CorrectionPort(ScriptedLoopPort):
        async def llm_invoke_structured(self, messages, config):
            nonlocal revoked
            self.model_calls += 1
            if blocker == "before_trigger_revocation":
                revoked = True
            yield {"content": "incomplete", "tool_calls": None}

    port = CorrectionPort(final_text="unused")
    worker = await _service_for(harness_env, port=port, monkeypatch=monkeypatch)
    task_uuid = await _submit(
        harness_env,
        worker,
        controller={"max_turns": 4, "continuation": {"max_continuations": 2}},
        acceptance={"required_checks": [{"kind": "content_contains", "value": "FINAL"}]},
    )
    record = await _wait_terminal(harness_env, task_uuid)
    assert port.model_calls == 1, record.extra
    attempts = (record.extra.get("continuation") or {}).get("attempts", [])
    assert len(attempts) == (0 if blocker == "before_trigger_revocation" else 1)
    if blocker == "after_trigger_cancel":
        assert record.lifecycle_state is TaskLifecycleState.CANCELLED
    else:
        assert record.lifecycle_state is TaskLifecycleState.FAILED, record.extra
        assert record.extra["result"]["acceptance"]["status"] == "acceptance_failed"


async def test_cancel_waits_for_unissued_model_accounting_rollback(harness_env, monkeypatch) -> None:
    """Cancellation cannot finish while the provisional model count is still durable."""
    from threading import Event

    from hecate_durable.harness_metrics import DurableHarnessMetrics

    from hecate.core.composition.harness import configure_harness_accounting

    store = harness_env["store"]
    task_ref = task_ref_of(uuid.uuid4())
    store.apply_task_state(task_ref, TaskLifecycleState.QUEUED, extra_update={"harness_model_calls": 1})
    loop = asyncio.get_running_loop()
    rollback_started = asyncio.Event()
    rollback_finished = asyncio.Event()
    release_rollback = Event()
    rollback = DurableHarnessMetrics.rollback_unissued

    def pause_rollback(metrics, snapshot, lease):
        loop.call_soon_threadsafe(rollback_started.set)
        try:
            assert release_rollback.wait(timeout=10)
            rollback(metrics, snapshot, lease)
        finally:
            loop.call_soon_threadsafe(rollback_finished.set)

    async def host_stream(messages, config):
        pytest.fail("an unissued model call must never reach the host stream")
        yield {}

    monkeypatch.setattr(DurableHarnessMetrics, "rollback_unissued", pause_rollback)
    config = {"managed_stream": host_stream}
    configure_harness_accounting(
        config,
        port=StubRuntimePort(),
        store=store,
        task_ref=task_ref,
        controller_run=None,
        lease=None,
        limits=None,
        correction_should_cancel=lambda: store.get_task_state(task_ref).extra["harness_model_calls"] == 2,
    )

    invocation = asyncio.create_task(anext(config["managed_stream"]([], {})))
    try:
        await asyncio.wait_for(rollback_started.wait(), timeout=5)
        for _ in range(2):
            assert invocation.cancel()
            await asyncio.sleep(0)
            assert not invocation.done()
    finally:
        release_rollback.set()
        with pytest.raises(asyncio.CancelledError):
            await invocation
        await asyncio.wait_for(rollback_finished.wait(), timeout=5)

    assert store.get_task_state(task_ref).extra["harness_model_calls"] == 1


@pytest.mark.parametrize("blocker", ["durable_cancel", "authorization"])
async def test_platform_final_provider_gate_after_accounting(harness_env, monkeypatch, blocker) -> None:
    """The real RuntimePort cannot send correction after a cross-worker cancel or revoked grant during accounting."""
    from datetime import UTC, datetime

    from hecate_durable.contracts.durable import CommandState, ControlCommandRecord
    from hecate_durable.harness_metrics import DurableHarnessMetrics
    from hecate_durable.storage import SqlDurableStore
    from hecate_governance.usage import BudgetGate, MemoryBudgetLedger

    from hecate.contracts.execution.request import TaskAuthorizationSnapshot
    from hecate.core.composition import runtime_port_adapter
    from hecate.core.composition.governance import build_platform_governance
    from hecate.execution.task_authorization import (
        PrincipalTaskAuthorizationPolicy,
        TaskAuthorizationGrant,
        TaskAuthorizationSurface,
    )

    grant = TaskAuthorizationGrant(
        TaskAuthorizationSnapshot(("read",), ("read",), {}), TaskAuthorizationSurface({"read": ("query_inventory",)})
    )
    revoked = False

    async def derive(self, *args, **kwargs):
        return None if revoked else grant

    monkeypatch.setattr(PrincipalTaskAuthorizationPolicy, "derive", derive)

    class MeteredModel:
        calls = 0

        async def chat_stream(self, **kwargs):
            self.calls += 1
            yield {"content": "incomplete"}
            yield {"usage": {"prompt_tokens": 90, "completion_tokens": 10, "total_tokens": 100}}

    model = MeteredModel()
    ledger = MemoryBudgetLedger(limit=65536)
    create = runtime_port_adapter.create_runtime_port
    worker = await _service_for(harness_env, port=ScriptedLoopPort(final_text="unused"), monkeypatch=monkeypatch)

    def create_metered(db, llm_service, **kwargs):
        kwargs["governance"] = build_platform_governance(
            db,
            workspace_id=WS,
            agent_id=harness_env["agent_id"],
            model_budget=BudgetGate(ledger),
            override_model_budget=True,
        )
        return create(db, model, **kwargs)

    monkeypatch.setattr(runtime_port_adapter, "create_runtime_port", create_metered)
    begin = DurableHarnessMetrics.begin
    cancel_id = f"other-worker-{uuid.uuid4()}"
    blocked = False
    other = SqlDurableStore(str(harness_env["store"].engine.url))

    def block_after_begin(metrics, *args, **kwargs):
        nonlocal blocked, revoked
        begin(metrics, *args, **kwargs)
        if metrics.snapshot()[0] == 2 and not blocked:
            blocked = True
            if blocker == "durable_cancel":
                other.record(
                    ControlCommandRecord(
                        command_id=cancel_id,
                        kind=ControlCommandKind.CANCEL,
                        issuer="test",
                        task_ref=metrics.task_ref,
                        run_ref=other.run_for_task(metrics.task_ref),
                        issued_at=datetime.now(UTC).isoformat(),
                        state=CommandState.REQUESTED,
                        extra={"workspace_id": str(WS)},
                    )
                )
            else:
                revoked = True

    monkeypatch.setattr(DurableHarnessMetrics, "begin", block_after_begin)
    try:
        task_uuid = await _submit(
            harness_env,
            worker,
            controller={"max_turns": 4, "continuation": {"max_continuations": 2}},
            acceptance={"required_checks": [{"kind": "content_contains", "value": "FINAL"}]},
        )
        record = await _wait_terminal(harness_env, task_uuid)
        assert blocked
        assert model.calls == 1, record.extra
        assert record.extra["harness_model_calls"] == 1
        assert record.extra["harness_model_usage"]["total_tokens"] == 100
        assert len(record.extra["continuation"]["attempts"]) == 1
        assert await ledger.remaining() == 65436
        if blocker == "durable_cancel":
            assert record.lifecycle_state is TaskLifecycleState.CANCELLED, record.extra
            assert other.get(cancel_id).state is CommandState.APPLIED
        else:
            assert record.lifecycle_state is TaskLifecycleState.FAILED, record.extra
            assert record.extra["result"]["content"] == "incomplete"
            assert record.extra["result"]["acceptance"]["status"] == "acceptance_failed"
    finally:
        other.dispose()


async def test_harness_uses_task_access_policy_before_tool_dispatch(harness_env, monkeypatch) -> None:
    """A refusal from the platform task policy suppresses the business call."""
    from hecate_runtime.tool_access import AccessDecision

    from hecate.execution.task_dispatcher import PlatformTaskDispatcher

    evaluated = []

    class DenyInventoryPolicy:
        def evaluate(self, tool_meta, rules, context, arguments):
            evaluated.append((tool_meta["name"], context["workspace_id"], arguments))
            return AccessDecision.DENY

    async def deny_inventory(self, db, context, snapshot, inner):
        return DenyInventoryPolicy()

    monkeypatch.setattr(PlatformTaskDispatcher, "_authorized_access_policy", deny_inventory)
    port = ScriptedLoopPort(final_text="inventory result")
    worker = await _service_for(harness_env, port=port, monkeypatch=monkeypatch)
    task_uuid = await _submit(harness_env, worker)
    await _wait_terminal(harness_env, task_uuid)
    assert evaluated
    assert set(tool for tool, _, _ in evaluated) == {"query_inventory"}
    assert all(workspace_id == str(WS) for _, workspace_id, _ in evaluated)
    assert port.tool_calls == []


async def test_cancel_running_harness_task_stops_inference_and_applies_command(harness_env, monkeypatch) -> None:
    """A real TaskControlService cancel reaches an active SDK model stream."""
    started = asyncio.Event()
    stopped = asyncio.Event()
    wait_for_cancel = asyncio.Event()

    class BlockingModelPort(ScriptedLoopPort):
        async def llm_invoke_structured(self, messages: list[dict], config: dict):
            started.set()
            try:
                await wait_for_cancel.wait()
                async for chunk in super().llm_invoke_structured(messages, config):
                    yield chunk
            finally:
                stopped.set()

    port = BlockingModelPort(final_text="no answer after cancellation")
    worker = await _service_for(harness_env, port=port, monkeypatch=monkeypatch)
    task_uuid = await _submit(harness_env, worker)
    try:
        await asyncio.wait_for(started.wait(), timeout=8)
        async with harness_env["session_factory"]() as db:
            service = TaskControlService(
                db,
                store=harness_env["store"],
                recorder=harness_env["store"],
                backend="postgres",
                ledger_source="core",
                session_factory=harness_env["session_factory"],
                worker=worker,
            )
            command = await service.issue_command(
                workspace_id=WS, task_id=task_uuid, kind=ControlCommandKind.CANCEL, issuer="test"
            )
        record = await _wait_terminal(harness_env, task_uuid, timeout=8)
        assert record.lifecycle_state is TaskLifecycleState.CANCELLED
        assert stopped.is_set()
        applied = await asyncio.to_thread(harness_env["store"].get, command.record.command_id)
        assert applied.state.value == "applied"
        assert port.tool_calls == []
    finally:
        wait_for_cancel.set()


@pytest.mark.parametrize("variant", ["valid", "wrong-tool", "wrong-call", "legacy-shape", "acknowledged"])
async def test_harness_child_wait_requires_accepting_action_identity(harness_env, variant) -> None:
    """Only the verified delegate action's own acceptance can park a parent."""
    from hecate_durable.storage.lease import task_dispatch_lease_key
    from hecate_runtime.accepted_action_step import AcceptedActionOutcome
    from hecate_runtime.accepted_decision import AcceptedAction, RunRef

    from hecate.contracts.execution.references import BackendRef, RefKind
    from hecate.execution.agent_child import DELEGATE_AGENT_TOOL_NAME
    from hecate.execution.harness_migration import HARNESS_CHILD_WAIT_KIND, PlatformHarnessActionGateway

    task_id, run_id = str(uuid.uuid4()), str(uuid.uuid4())
    task_ref = BackendRef(RefKind.TASK, "hecate", task_id)
    store = harness_env["store"]
    lease = store.leases.acquire(task_dispatch_lease_key("hecate", task_id), "unit-probe", 60)
    assert lease is not None
    gateway = PlatformHarnessActionGateway(
        store=store,
        task_ref=task_ref,
        run_ref=RunRef("hecate", run_id),
        holder=lease.holder,
        lease=lease,
        business_port=StubRuntimePort(),
        acknowledged_execution_ids=frozenset({"execution"}) if variant == "acknowledged" else frozenset(),
    )
    call = {
        "call_id": "forged" if variant == "wrong-call" else "execution",
        "alias": "worker",
        "child_task_ref": BackendRef(RefKind.TASK, "hecate", str(uuid.uuid4())).to_dict(),
        "target": {"agent_id": str(uuid.uuid4())},
        "input_digest": "input-digest",
    }
    result = {"status": "agent_child_accepted", "call": call}
    if variant == "legacy-shape":
        result = {"agent_child_acceptance": call}
    action = AcceptedAction(
        action_key="action",
        tool="query_inventory" if variant == "wrong-tool" else DELEGATE_AGENT_TOOL_NAME,
        arguments={"alias": "worker", "input": {}},
    )
    outcome = AcceptedActionOutcome(status="succeeded", execution_id="execution", result=result)
    wait = gateway._platform_wait_payload(action, outcome)
    if variant == "valid":
        assert wait is not None and wait["wait_kind"] == HARNESS_CHILD_WAIT_KIND and wait["call"] == call
    else:
        assert wait is None


async def test_platform_offload_keeps_resource_receipts_out_of_generic_storage(monkeypatch):
    from hecate.core.composition.harness import build_platform_offload_sink
    from hecate.core.config import settings
    from hecate.core.storage.memory import InMemoryObjectStorage

    monkeypatch.setattr(settings, "GATEWAY_RESOURCE_GRANTS", {"resource_lookup": []})
    storage = InMemoryObjectStorage()
    sink = build_platform_offload_sink(storage, workspace_id="workspace", task_id="task", run_id="run")
    assert sink is not None
    large_result = "synthetic-result" * 1250
    protected_tools = ("resource_lookup", "records__lookup", "execute_skill_script")
    for tool in protected_tools:
        assert await sink(tool, {}, "small result") == "small result"
        assert await sink(tool, {}, large_result) == "[protected tool result exceeds the inline release limit]"
    assert await storage.list_objects() == []

    ordinary_reference = await sink("ordinary_tool", {}, large_result)
    assert "object_ref" in ordinary_reference
    assert len(await storage.list_objects()) == 2


async def test_platform_offload_uses_registry_classification_for_external_receipts():
    from hecate.core.composition.deepagents import build_offload_sink
    from hecate.core.composition.governance import build_platform_governance
    from hecate.core.composition.runtime_port_adapter import create_runtime_port
    from hecate.core.storage.memory import InMemoryObjectStorage

    async def describe(name: str) -> dict:
        return {"source": "rest" if name == "external_tool" else "builtin"}

    port = create_runtime_port(None, None, governance=build_platform_governance(None, metadata_lookup=describe))
    storage = InMemoryObjectStorage()
    sink = build_offload_sink(
        storage,
        workspace_id="workspace",
        task_id="task",
        run_id="run",
        threshold_bytes=8,
        resource_tool=port.is_resource_receipt_tool,
    )
    assert "inline release limit" in await sink("external_tool", {}, "synthetic external receipt")
    assert await storage.list_objects() == []
    assert "object_ref" in await sink("host__tool", {}, "synthetic internal receipt")


async def test_platform_offload_refuses_legacy_metadata_before_reading_result_body():
    from hecate_deepagents.offload import OffloadAccessDeniedError

    from hecate.core.composition.deepagents import build_run_offload_read_tool
    from hecate.core.composition.harness import build_platform_offload_sink
    from hecate.core.storage.memory import InMemoryObjectStorage

    storage = InMemoryObjectStorage()
    scope = {"workspace_id": "workspace", "task_id": "task", "run_id": "run"}
    sink = build_platform_offload_sink(storage, **scope)
    assert sink is not None
    reference = json.loads(await sink("ordinary_tool", {}, "result" * 4000))
    object_ref = reference["object_ref"]

    async def resolve_scopes():
        return []

    reader = build_run_offload_read_tool(storage, **scope, resolve_scopes=resolve_scopes)
    assert len((await reader.execute("read_offloaded_result", {"reference": reference}))["content"]) == 1000

    await storage.upload(f"{object_ref}.meta.json", json.dumps(reference).encode())
    await storage.delete(object_ref)
    with pytest.raises(OffloadAccessDeniedError, match="trusted receipt release classification"):
        await reader.execute("read_offloaded_result", {"reference": {**reference, "receipt_release": "ordinary/v1"}})
