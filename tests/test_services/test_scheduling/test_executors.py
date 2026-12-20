"""Tests for scheduling executors — registry, agent, workflow."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.execution.scheduling.executors import (
    AgentExecutor,
    ExecutorRegistry,
    WorkflowExecutor,
    create_default_registry,
)
from hecate.models.agent import AgentModel
from hecate.models.task import TaskModel


def _session_factory(session: AsyncSession):
    """Build an ``async_session_factory`` stand-in yielding ``session``.

    The executors import ``hecate.core.database.async_session_factory``
    lazily inside ``execute()``, so patching the module attribute is enough
    to route their DB access at the test session (conftest ``db_session``).
    """

    @asynccontextmanager
    async def _factory() -> AsyncIterator[AsyncSession]:
        yield session

    return _factory


_FIRE_ONE = datetime(2026, 1, 1, 6, 0, tzinfo=UTC)
_FIRE_TWO = datetime(2026, 1, 2, 6, 0, tzinfo=UTC)


async def _durable_harness(tmp_path, db_session: AsyncSession, workspace_id: uuid.UUID) -> SimpleNamespace:
    """One sqlite file with app + durable tables, seeded tenant and dispatch agent.

    Mirrors the task-control harness: the async engine and the seam store
    share the file so submissions see their own rows.
    """

    from hecate_durable.storage import SqlDurableStore
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from hecate.core.composition.durable_platform import DurableSuite
    from hecate.models.agent_deployment import AccessMode, AgentDeploymentModel, BackendType
    from hecate.models.agent_principal import AgentPrincipalModel
    from hecate.models.agent_version import AgentVersionModel
    from hecate.models.organization import OrganizationModel
    from hecate.models.user import UserModel
    from hecate.models.workspace import WorkspaceModel
    from tests.conftest import Base

    del db_session  # the harness owns its own file-backed database
    db_file = tmp_path / "sched_dispatch.db"
    async_engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")

    @event.listens_for(async_engine.sync_engine, "connect")
    def _wal_async(dbapi_conn, _record):  # noqa: ANN001
        dbapi_conn.execute("PRAGMA journal_mode=WAL")

    store = SqlDurableStore(f"sqlite:///{db_file}", source="platform")
    store.create_schema()

    @event.listens_for(store.engine, "connect")
    def _wal_sync(dbapi_conn, _record):  # noqa: ANN001
        dbapi_conn.execute("PRAGMA journal_mode=WAL")

    async with async_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    suite = DurableSuite(store=store, recorder=store, ledger=store, backend="postgres", ledger_source="core")

    org_id, owner_id, agent_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    async with session_factory() as db:
        db.add(OrganizationModel(id=org_id, name="sched-org", slug=f"org-{org_id.hex[:12]}", owner_id=owner_id))
        db.add(WorkspaceModel(id=workspace_id, org_id=org_id, name="sched-ws", slug=f"ws-{workspace_id.hex[:12]}"))
        db.add(UserModel(id=owner_id, email="sched@example.com", hashed_password=uuid.uuid4().hex))
        # Plain-FK mappers flush alphabetically; tenant rows go first.
        await db.flush()
        db.add(AgentModel(id=agent_id, workspace_id=workspace_id, name="sched-dispatch-agent"))
        await db.flush()
        version = AgentVersionModel(
            agent_id=agent_id, version=1, config_snapshot={"model": "stub"}, content_hash="a" * 64
        )
        db.add(version)
        await db.flush()
        db.add(
            AgentPrincipalModel(
                id=agent_id,
                agent_id=agent_id,
                workspace_id=workspace_id,
                organization_id=org_id,
                owner_user_id=owner_id,
            )
        )
        db.add(
            AgentDeploymentModel(
                agent_id=agent_id,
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
        await db.commit()
    return SimpleNamespace(store=store, suite=suite, agent_id=agent_id, session_factory=session_factory)


@contextmanager
def _dispatch_patches(harness):
    """Route the submission's DB access and durable suite; queue-only dispatch.

    ``task_control._spawn_background`` is disabled so the durable worker
    fleet owns every dispatch — the scheduling process only submits.
    """

    import hecate.execution.task_control as task_control

    def _suite():
        return harness.suite

    with (
        patch("hecate.core.database.async_session_factory", harness.session_factory),
        patch("hecate.core.composition.durable_platform.get_durable_suite", _suite),
        patch.object(task_control, "_spawn_background", lambda coro: coro.close()),
    ):
        yield


class _StubLLMService:
    """Deterministic provider double at the llm_service seam."""

    def __init__(self, content: str = "scheduled reply") -> None:
        self.content = content
        self.chat_calls: list[dict] = []
        self.stream_calls: list[dict] = []

    async def chat(self, *, messages, model=None, tools=None, **_kwargs):
        self.chat_calls.append({"messages": list(messages), "model": model, "tools": tools})
        return SimpleNamespace(
            content=self.content,
            model=model or "stub-model",
            tool_calls=None,
            finish_reason="stop",
            usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        )

    async def chat_stream(self, *, messages, model=None, tools=None, **_kwargs):
        self.stream_calls.append({"messages": list(messages), "model": model, "tools": tools})
        yield {"content": self.content, "tool_calls": None}
        yield {"content": "", "finish_reason": "stop", "tool_calls": None}


class TestExecutorRegistry:
    def test_register_and_get(self) -> None:
        registry = ExecutorRegistry()
        executor = AgentExecutor()
        registry.register("agent", executor)
        assert registry.get("agent") is executor

    def test_get_unknown_type_returns_none(self) -> None:
        registry = ExecutorRegistry()
        assert registry.get("unknown") is None

    def test_registered_types(self) -> None:
        registry = create_default_registry()
        types = registry.registered_types
        assert "agent" in types
        assert "workflow" in types

    def test_create_default_registry(self) -> None:
        registry = create_default_registry()
        assert isinstance(registry.get("agent"), AgentExecutor)
        assert isinstance(registry.get("workflow"), WorkflowExecutor)


class TestAgentExecutor:
    async def test_missing_agent_id(self) -> None:
        executor = AgentExecutor()
        result = await executor.execute(uuid.uuid4(), {})
        assert result["status"] == "failed"
        assert "agent_id" in result["error"]

    async def test_runs_agent_via_entry_service(self, db_session: AsyncSession, default_workspace) -> None:
        """The executor delegates to the platform entry service: the run
        flows through the provider seam (no direct llm_service.chat call)
        and the execution is correlated to a registered Task."""
        import hecate_llm.service

        stub = _StubLLMService()
        agent = AgentModel(
            name="Sched Agent",
            persona="You are the scheduled agent.",
            workspace_id=uuid.uuid4(),  # differs from the task row: row context must win
            model_config_db={"model": "test-model"},
        )
        db_session.add(agent)
        await db_session.flush()
        row_workspace = default_workspace.id

        with (
            patch("hecate.core.database.async_session_factory", _session_factory(db_session)),
            patch.object(hecate_llm.service, "llm_service", stub),
        ):
            result = await AgentExecutor().execute(
                uuid.uuid4(),
                {"message": "hello"},
                workspace_id=row_workspace,
                agent_id=agent.id,
            )

        assert result["status"] == "success"
        assert result["result"] == "scheduled reply"
        # Execution went through the provider seam exactly once.
        invocations = stub.chat_calls + stub.stream_calls
        assert len(invocations) == 1
        assert invocations[0]["model"] == "test-model"
        # Task registered under the task-row workspace (authoritative source).
        tasks = (
            (await db_session.execute(select(TaskModel).where(TaskModel.workspace_id == row_workspace))).scalars().all()
        )
        assert len(tasks) == 1

    async def test_task_config_agent_id_fallback(self, db_session: AsyncSession) -> None:
        """Compat: without row-context args the task_config binding still runs."""
        import hecate_llm.service

        stub = _StubLLMService()
        agent = AgentModel(name="Fallback Agent", model_config_db={"model": "test-model"})
        db_session.add(agent)
        await db_session.flush()

        with (
            patch("hecate.core.database.async_session_factory", _session_factory(db_session)),
            patch.object(hecate_llm.service, "llm_service", stub),
        ):
            result = await AgentExecutor().execute(uuid.uuid4(), {"agent_id": str(agent.id), "message": "hi"})

        assert result["status"] == "success"
        assert result["result"] == "scheduled reply"

    async def test_unknown_agent_fails(self, db_session: AsyncSession) -> None:
        with patch("hecate.core.database.async_session_factory", _session_factory(db_session)):
            result = await AgentExecutor().execute(uuid.uuid4(), {"agent_id": str(uuid.uuid4())})
        assert result["status"] == "failed"
        assert "not found" in result["error"]

    async def test_llm_failure_is_reported(self, db_session: AsyncSession) -> None:
        import hecate_llm.service

        class _Broken:
            async def chat(self, **_kwargs):
                raise RuntimeError("llm down")

            async def chat_stream(self, **_kwargs):
                raise RuntimeError("llm down")
                yield  # pragma: no cover

        agent = AgentModel(name="Broken Agent", model_config_db={"model": "test-model"})
        db_session.add(agent)
        await db_session.flush()

        with (
            patch("hecate.core.database.async_session_factory", _session_factory(db_session)),
            patch.object(hecate_llm.service, "llm_service", _Broken()),
        ):
            result = await AgentExecutor().execute(uuid.uuid4(), {"agent_id": str(agent.id), "message": "hello"})
        assert result["status"] == "failed"
        assert "llm down" in result["error"]


class TestWorkflowExecutor:
    """M1-T2 graph retirement: pinned fixed processes or stable refusal."""

    async def test_unbound_graph_target_is_retired_not_dispatched(self) -> None:
        """Baseline-generated legacy rows refuse with the stable reason."""
        result = await WorkflowExecutor().execute(uuid.uuid4(), {"workflow_id": str(uuid.uuid4())})
        assert result["status"] == "failed"
        assert result["retired"] is True
        assert result["reason"] == "graph_workflow_retired"
        assert "graph_workflow_retired" in result["error"]

    async def test_empty_config_is_retired(self) -> None:
        result = await WorkflowExecutor().execute(uuid.uuid4(), {})
        assert result["status"] == "failed"
        assert result["retired"] is True
        assert result["reason"] == "graph_workflow_retired"

    async def test_malformed_binding_fails_closed(self) -> None:
        result = await WorkflowExecutor().execute(uuid.uuid4(), {"handler": {"name": "x", "version": 0, "digest": "d"}})
        assert result["status"] == "failed"
        assert result["reason"] == "handler_binding_unresolved"
        assert "retired" not in result

    async def test_unregistered_pinned_handler_fails_closed(self) -> None:
        result = await WorkflowExecutor().execute(
            uuid.uuid4(),
            {"handler": {"name": f"ghost-{uuid.uuid4().hex}", "version": 1, "digest": "deadbeef"}},
        )
        assert result["status"] == "failed"
        assert result["reason"] == "handler_binding_unresolved"

    async def test_pinned_fixed_process_submits_durable_trigger(
        self, db_session: AsyncSession, default_workspace, tmp_path
    ) -> None:
        """The pinned handler enters the durable Task/Run dispatch per trigger.

        The submission carries the pinned binding and a stable per-trigger
        idempotency key, and the durable worker fleet — not the scheduling
        process — executes it with the fenced SQL Action Ledger.
        """
        from hecate.execution.versioned_handlers import default_handler_registry

        name = f"greet-{uuid.uuid4().hex}"

        async def handler(inputs: dict[str, Any], context: Any) -> dict[str, str]:
            return {"content": f"hello {inputs['topic']}"}

        binding = default_handler_registry.register(name, 1, handler, digest="decl-v1")
        harness = await _durable_harness(tmp_path, db_session, default_workspace.id)
        task = await _scheduled_row(
            db_session,
            default_workspace.id,
            {"handler": {"name": name, "version": 1, "digest": binding.digest, "inputs": {"topic": "x"}}},
        )
        with _dispatch_patches(harness):
            result = await WorkflowExecutor().execute(
                task.id,
                dict(task.execution_config),
                workspace_id=default_workspace.id,
                agent_id=harness.agent_id,
                triggered_at=_FIRE_ONE,
            )
        assert result["status"] == "queued"
        assert result["submitted"] is True
        assert result["handler_binding"] == binding.to_dict()
        assert result["result"]["replayed"] is False
        submitted = harness.store.submission_for_key(f"schedule:{task.id}:{_FIRE_ONE.isoformat()}")
        assert submitted is not None

    @pytest.mark.parametrize(
        "retry_time", [_FIRE_ONE.replace(tzinfo=None), _FIRE_ONE.astimezone(timezone(timedelta(hours=8)))]
    )
    async def test_same_trigger_resubmit_is_idempotent(
        self, db_session: AsyncSession, default_workspace, tmp_path, retry_time: datetime
    ) -> None:
        """Re-submitting the same fire replays one task — one execution identity."""
        from hecate.execution.versioned_handlers import default_handler_registry

        name = f"retry-{uuid.uuid4().hex}"

        async def handler(inputs: dict[str, Any], context: Any) -> dict[str, str]:
            return {"content": "ok"}

        binding = default_handler_registry.register(name, 1, handler, digest="decl-v1")
        harness = await _durable_harness(tmp_path, db_session, default_workspace.id)
        task = await _scheduled_row(
            db_session,
            default_workspace.id,
            {"handler": {"name": name, "version": 1, "digest": binding.digest}},
        )
        with _dispatch_patches(harness):
            first = await WorkflowExecutor().execute(
                task.id,
                dict(task.execution_config),
                workspace_id=default_workspace.id,
                agent_id=harness.agent_id,
                triggered_at=_FIRE_ONE,
            )
            second = await WorkflowExecutor().execute(
                task.id,
                dict(task.execution_config),
                workspace_id=default_workspace.id,
                agent_id=harness.agent_id,
                triggered_at=retry_time,
            )
        assert first["result"]["replayed"] is False
        assert second["result"]["replayed"] is True
        assert second["result"]["task_ref"] == first["result"]["task_ref"]

    async def test_next_fire_submits_a_new_task(self, db_session: AsyncSession, default_workspace, tmp_path) -> None:
        """The next normal cron fire is a NEW trigger identity."""
        from hecate.execution.versioned_handlers import default_handler_registry

        name = f"cron-{uuid.uuid4().hex}"

        async def handler(inputs: dict[str, Any], context: Any) -> dict[str, str]:
            return {"content": "ok"}

        binding = default_handler_registry.register(name, 1, handler, digest="decl-v1")
        harness = await _durable_harness(tmp_path, db_session, default_workspace.id)
        task = await _scheduled_row(
            db_session,
            default_workspace.id,
            {"handler": {"name": name, "version": 1, "digest": binding.digest}},
        )
        with _dispatch_patches(harness):
            first = await WorkflowExecutor().execute(
                task.id,
                dict(task.execution_config),
                workspace_id=default_workspace.id,
                agent_id=harness.agent_id,
                triggered_at=_FIRE_ONE,
            )
            second = await WorkflowExecutor().execute(
                task.id,
                dict(task.execution_config),
                workspace_id=default_workspace.id,
                agent_id=harness.agent_id,
                triggered_at=_FIRE_TWO,
            )
        assert second["result"]["replayed"] is False
        assert second["result"]["task_ref"] != first["result"]["task_ref"]

    async def test_missing_dispatch_identity_fails_closed(self) -> None:
        """Without a confirmed tenant/agent binding nothing is submitted."""
        from hecate.execution.versioned_handlers import default_handler_registry

        name = f"unbound-{uuid.uuid4().hex}"

        async def handler(inputs: dict[str, Any], context: Any) -> dict[str, str]:
            return {"content": "ok"}

        binding = default_handler_registry.register(name, 1, handler, digest="decl-v1")
        result = await WorkflowExecutor().execute(
            uuid.uuid4(), {"handler": {"name": name, "version": 1, "digest": binding.digest}}
        )
        assert result["status"] == "failed"
        assert result["reason"] == "fixed_process_dispatch_identity_unconfirmed"

    async def test_fixed_process_rejects_the_in_memory_backend(self) -> None:
        """A scheduled trigger requires a store that can recover its receipts."""
        from hecate.execution.versioned_handlers import default_handler_registry

        async def handler(inputs: dict[str, Any], context: Any) -> dict[str, str]:
            return {"content": "ok"}

        name = f"stub-backend-{uuid.uuid4().hex}"
        binding = default_handler_registry.register(name, 1, handler, digest="decl-v1")
        with patch(
            "hecate.core.composition.durable_platform.get_durable_suite", return_value=SimpleNamespace(backend="stub")
        ):
            result = await WorkflowExecutor().execute(
                uuid.uuid4(),
                {"handler": {"name": name, "version": 1, "digest": binding.digest}},
                workspace_id=uuid.uuid4(),
                agent_id=uuid.uuid4(),
                triggered_at=_FIRE_ONE,
            )
        assert result["status"] == "failed"
        assert "HECATE_DURABLE_BACKEND=postgres" in result["error"]

    async def test_new_handler_version_never_rebinds_pinned_schedule(
        self, db_session: AsyncSession, default_workspace, tmp_path
    ) -> None:
        """Publishing v2 never re-binds a schedule pinned to v1."""
        from hecate.execution.versioned_handlers import default_handler_registry

        name = f"versioned-{uuid.uuid4().hex}"

        async def handler_v1(inputs: dict[str, Any], context: Any) -> dict[str, str]:
            return {"content": "v1"}

        async def handler_v2(inputs: dict[str, Any], context: Any) -> dict[str, str]:
            return {"content": "v2"}

        binding_v1 = default_handler_registry.register(name, 1, handler_v1, digest="decl-v1")
        default_handler_registry.register(name, 2, handler_v2, digest="decl-v2")
        harness = await _durable_harness(tmp_path, db_session, default_workspace.id)
        task = await _scheduled_row(
            db_session,
            default_workspace.id,
            {"handler": {"name": name, "version": 1, "digest": binding_v1.digest}},
        )
        with _dispatch_patches(harness):
            result = await WorkflowExecutor().execute(
                task.id,
                dict(task.execution_config),
                workspace_id=default_workspace.id,
                agent_id=harness.agent_id,
                triggered_at=_FIRE_ONE,
            )
        assert result["status"] == "queued"
        assert result["handler_binding"]["handler_version"] == 1


async def _scheduled_row(db_session: AsyncSession, workspace_id: uuid.UUID, config: dict[str, Any]):
    """A baseline-shaped scheduled row (graph-era targets and migrated pins alike)."""

    from hecate.models.scheduled_task import ScheduledTaskModel

    task = ScheduledTaskModel(
        org_id=uuid.uuid4(),
        workspace_id=workspace_id,
        name=f"sched-{uuid.uuid4().hex[:8]}",
        cron_expression="0 0 * * *",
        execution_config=config,
    )
    db_session.add(task)
    await db_session.flush()
    return task


async def test_scheduled_graph_target_refuses_uniformly_without_dispatch(db_session, default_workspace):
    """Foreign and nonexistent graph targets produce the same stable response, without dispatch.

    The graph tables are gone (M1-T3 / C): a schedule pointing at an arbitrary
    `workflow_id` UUID — bound or never-bound — is retired uniformly.
    """
    foreign_id = uuid.uuid4()
    with patch("hecate.execution.entry_service.EntryExecutionService") as entry:
        result = await WorkflowExecutor().execute(
            uuid.uuid4(), {"workflow_id": str(foreign_id)}, workspace_id=default_workspace.id
        )
    assert result["status"] == "failed"
    assert result["retired"] is True
    assert result["reason"] == "graph_workflow_retired"
    entry.assert_not_called()


async def test_agent_cron_trigger_deduplicates_across_restarts(tmp_path, db_session, default_workspace):
    harness = await _durable_harness(tmp_path, db_session, default_workspace.id)
    schedule_id = uuid.uuid4()
    with _dispatch_patches(harness):
        first = await AgentExecutor().execute(
            schedule_id,
            {"message": "inventory"},
            workspace_id=default_workspace.id,
            agent_id=harness.agent_id,
            triggered_at=_FIRE_ONE,
        )
        replay = await AgentExecutor().execute(
            schedule_id,
            {"message": "inventory"},
            workspace_id=default_workspace.id,
            agent_id=harness.agent_id,
            triggered_at=_FIRE_ONE,
        )
        later = await AgentExecutor().execute(
            schedule_id,
            {"message": "inventory"},
            workspace_id=default_workspace.id,
            agent_id=harness.agent_id,
            triggered_at=_FIRE_TWO,
        )
    assert first["submitted"] is True
    assert replay["durable"] == first["durable"]
    assert later["durable"] != first["durable"]
