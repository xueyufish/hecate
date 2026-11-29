"""Tests for scheduling executors — registry, agent, workflow."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.models.agent import AgentModel
from hecate.models.task import TaskModel
from hecate.ops.scheduling.executors import (
    AgentExecutor,
    ExecutorRegistry,
    WorkflowExecutor,
    create_default_registry,
)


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

    async def test_pinned_fixed_process_runs_handler(self, db_session: AsyncSession, default_workspace) -> None:
        """The pinned handler executes; the recorded binding facts travel to the run record."""
        from hecate.execution.versioned_handlers import default_handler_registry

        name = f"greet-{uuid.uuid4().hex}"

        async def handler(inputs: dict[str, Any], context: Any) -> dict[str, str]:
            return {"content": f"hello {inputs['topic']}"}

        binding = default_handler_registry.register(name, 1, handler, digest="decl-v1")
        task = await _scheduled_row(
            db_session,
            default_workspace.id,
            {"handler": {"name": name, "version": 1, "digest": binding.digest, "inputs": {"topic": "x"}}},
        )
        with patch("hecate.core.database.async_session_factory", _session_factory(db_session)):
            result = await WorkflowExecutor().execute(
                task.id, dict(task.execution_config), workspace_id=default_workspace.id
            )
        assert result["status"] == "success"
        assert result["result"]["content"] == "hello x"
        assert result["handler_binding"] == binding.to_dict()

    async def test_new_handler_version_never_rebinds_pinned_schedule(
        self, db_session: AsyncSession, default_workspace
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
        task = await _scheduled_row(
            db_session,
            default_workspace.id,
            {"handler": {"name": name, "version": 1, "digest": binding_v1.digest}},
        )
        with patch("hecate.core.database.async_session_factory", _session_factory(db_session)):
            result = await WorkflowExecutor().execute(
                task.id, dict(task.execution_config), workspace_id=default_workspace.id
            )
        assert result["status"] == "success"
        assert result["result"]["content"] == "v1"
        assert result["handler_binding"]["handler_version"] == 1

    async def test_handler_failure_maps_to_failed(self, db_session: AsyncSession, default_workspace) -> None:
        from hecate.execution.versioned_handlers import default_handler_registry

        name = f"broken-{uuid.uuid4().hex}"

        async def handler(inputs: dict[str, Any], context: Any) -> dict[str, str]:
            raise RuntimeError("entry exploded")

        binding = default_handler_registry.register(name, 1, handler, digest="decl-v1")
        task = await _scheduled_row(
            db_session,
            default_workspace.id,
            {"handler": {"name": name, "version": 1, "digest": binding.digest}},
        )
        with patch("hecate.core.database.async_session_factory", _session_factory(db_session)):
            result = await WorkflowExecutor().execute(
                task.id, dict(task.execution_config), workspace_id=default_workspace.id
            )
        assert result["status"] == "failed"
        assert "entry exploded" in result["error"]
        assert result["handler_binding"] == binding.to_dict()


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
    """Foreign and nonexistent graph targets produce the same stable response, without dispatch."""
    from hecate.models.workflow import WorkflowModel

    foreign = WorkflowModel(name="foreign private workflow", workspace_id=uuid.uuid4())
    db_session.add(foreign)
    await db_session.flush()
    with patch("hecate.execution.entry_service.EntryExecutionService") as entry:
        result = await WorkflowExecutor().execute(
            uuid.uuid4(), {"workflow_id": str(foreign.id)}, workspace_id=default_workspace.id
        )
    assert result["status"] == "failed"
    assert result["retired"] is True
    assert result["reason"] == "graph_workflow_retired"
    entry.assert_not_called()
