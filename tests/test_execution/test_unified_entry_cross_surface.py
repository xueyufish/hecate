"""Run one governed write through the six public execution entry paths."""

from __future__ import annotations

import asyncio
import json
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from hecate_durable.worker import OutboxRelay
from hecate_runtime.eventstore import InMemoryEventStore
from hecate_runtime.session_state import InMemorySessionStateStore
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from hecate.channel.api import tasks as tasks_api
from hecate.channel.api.v1 import agents as agents_api
from hecate.contracts.execution.durable import TaskLifecycleState
from hecate.contracts.execution.references import BackendRef, RefKind
from hecate.core import database
from hecate.core.composition import durable_platform, entry_assembly
from hecate.core.config import settings
from hecate.core.deps import get_db
from hecate.enterprise.auth.token import create_access_token
from hecate.execution.event_relay import PlatformOutboxProjector
from hecate.execution.scheduling.executors import AgentExecutor
from hecate.execution.task_control import task_ref_of
from hecate.models.agent import AgentModel
from hecate.models.agent_principal import AgentPrincipalModel
from hecate.models.agent_version import AgentVersionModel
from hecate.models.quota import QuotaModel
from hecate.models.run import RunModel
from hecate.models.tool import ToolModel
from hecate.models.tool_policy import ToolPolicyModel
from hecate.models.workspace_member import WorkspaceRole
from hecate.tools.tool.builtin import BUILTIN_TOOL_DEFINITIONS, BuiltInToolExecutor
from tests.test_channel.test_chat_engine_g3_entry import _parse_sse, _StreamToolDelta
from tests.test_execution.conftest import HARNESS_ORG as ORG
from tests.test_execution.conftest import HARNESS_OWNER as OWNER
from tests.test_execution.conftest import HARNESS_WS as WS
from tests.test_execution.test_agent_child_run import (
    _add_agent,
    _children_of,
    _declaration_of,
    _submit_parent,
    _worker_of,
)

TOOL = "write_file"
ARGS = {"path": "reports/stock.txt", "content": "stock=3"}
PROMPT = "Save the stock report with stock=3"
RESULT = "report saved"


class StubReportProvider:
    """Produce a single write, then answer from its tool result."""

    @staticmethod
    def _response(messages, tools):
        named = {tool["function"]["name"] for tool in tools or []}
        if "delegate_agent" in named:
            callback = [m for m in messages if m.get("role") == "user" and "child_task_id" in str(m.get("content"))]
            if callback:
                result = json.loads(callback[-1]["content"])
                assert result["child_state"] == "succeeded"
                return json.loads(result["content"])["answer"], None, None
            if any(m.get("role") == "tool" for m in messages):
                raise AssertionError("parent model called before the verified child result")
            return None, "delegate_agent", {"alias": "worker", "input": {"task": PROMPT}}
        results = [m for m in messages if m.get("role") == "tool"]
        if results:
            assert RESULT in str(results[-1]["content"])
            return RESULT, None, None
        assert TOOL in named
        return None, TOOL, ARGS

    async def chat_stream(self, *, messages, model=None, tools=None, **kwargs):
        """Stream the deterministic provider response using the normal delta shape."""
        answer, name, args = self._response(messages, tools)
        if name:
            yield {
                "content": "",
                "tool_calls": [
                    _StreamToolDelta(
                        index=0,
                        id="report-call",
                        type="function",
                        function=SimpleNamespace(name=name, arguments=json.dumps(args)),
                    )
                ],
            }
        else:
            yield {"content": json.dumps({"answer": answer}), "tool_calls": None, "finish_reason": "stop"}
        yield {
            "content": None,
            "tool_calls": None,
            "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
        }

    async def chat(self, *, messages, model=None, tools=None, **kwargs):
        """Return the same provider response for a non-streaming model call."""
        answer, name, args = self._response(messages, tools)
        calls = (
            [{"id": "report-call", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]
            if name
            else None
        )
        return SimpleNamespace(
            content=json.dumps({"answer": answer}) if answer else "",
            model=model or "stub",
            tool_calls=calls,
            finish_reason="tool_calls" if name else "stop",
            usage={"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
        )


@pytest.fixture
async def report_entry(harness, monkeypatch):
    """Serve a seeded producer on the isolated harness."""
    async with report_entry_context(harness, monkeypatch) as entry:
        yield entry


@asynccontextmanager
async def report_entry_context(harness, monkeypatch, *, seed_producer=True):
    """Compose the real entry, durable worker and policy around an isolated store."""
    import hecate_llm.service as llm_module

    import hecate.channel.api.v1.chat as chat_module

    factory = harness["session_factory"]
    store = harness["store"]
    calls = []
    downstream = SimpleNamespace(lose_response=False)

    async def write_report(self, args):
        calls.append(dict(args))
        if downstream.lose_response:
            raise TimeoutError("report committed; downstream response lost")
        return RESULT

    monkeypatch.setattr(BuiltInToolExecutor, "_write_file", write_report)
    provider = StubReportProvider()
    monkeypatch.setattr(llm_module, "llm_service", provider)
    monkeypatch.setattr(chat_module, "llm_service", provider)
    monkeypatch.setattr(settings, "HECATE_DURABLE_BACKEND", "postgres")
    monkeypatch.setattr(settings, "DEEPAGENTS_HARNESS_ENABLED", True)
    monkeypatch.setattr(settings, "CHAT_TOOL_LOOP_ENGINE_ENABLED", True)
    monkeypatch.setattr(database, "async_session_factory", factory)
    monkeypatch.setattr("hecate.execution.task_control._spawn_background", lambda coro: coro.close())

    suite = durable_platform.DurableSuite(
        store=store, recorder=store, ledger=store, backend="postgres", ledger_source="core"
    )
    monkeypatch.setattr(durable_platform, "get_durable_suite", lambda: suite)
    monkeypatch.setattr(tasks_api, "get_durable_suite", lambda: suite)
    if seed_producer:
        async with factory() as db:
            agent = await db.get(AgentModel, harness["agent_id"])
            principal = await db.scalar(select(AgentPrincipalModel).where(AgentPrincipalModel.agent_id == agent.id))
            assert principal is not None
            principal.sponsor_bound_at = datetime.now(UTC)
            agent.tools = [TOOL]
            agent.model_config_db = {"model": "stub"}
            version = await db.scalar(select(AgentVersionModel).where(AgentVersionModel.agent_id == agent.id))
            version.config_snapshot = {"model": "stub", "tools": [TOOL]}
            db.add(
                QuotaModel(
                    name="Report cost",
                    resource_type="cost",
                    scope="workspace",
                    scope_id=WS,
                    workspace_id=WS,
                    limit_value=1000,
                    window_type="monthly",
                )
            )
            definition = BUILTIN_TOOL_DEFINITIONS[TOOL]
            db.add(
                ToolModel(
                    workspace_id=WS,
                    name=TOOL,
                    description=definition["description"],
                    parameters=definition["parameters"],
                    source="builtin",
                    risk_level=definition["risk_level"],
                )
            )
            db.add(ToolPolicyModel(workspace_id=WS, rule_action="allow", tool_pattern=TOOL))
            await db.commit()

    app = FastAPI()
    app.include_router(agents_api.router, prefix="/v1")
    app.include_router(tasks_api.router, prefix="/api")
    app.state.event_store = InMemoryEventStore()
    app.state.session_state_store = InMemorySessionStateStore()
    monkeypatch.setattr(entry_assembly, "_shared_event_store", app.state.event_store)
    monkeypatch.setattr(entry_assembly, "_shared_session_state_store", app.state.session_state_store)
    monkeypatch.setattr(entry_assembly, "_shared_registry_session_factory", factory)

    async def db_dependency():
        async with factory() as db:
            try:
                yield db
                await db.commit()
            except BaseException:
                await db.rollback()
                raise

    app.dependency_overrides[get_db] = db_dependency
    worker = _worker_of(harness)
    relay = OutboxRelay(store.session_factory, PlatformOutboxProjector(store, factory), relay_key="platform")
    token = create_access_token(OWNER, ORG, WS, WorkspaceRole.EDITOR.value)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver", headers={"Authorization": f"Bearer {token}"}
    ) as client:
        yield SimpleNamespace(client=client, worker=worker, relay=relay, calls=calls, downstream=downstream)


@pytest.mark.parametrize("surface", ["chat_sync", "chat_sse", "rest", "schedule", "event", "child"])
async def test_same_report_write_across_entries(harness, report_entry, surface):
    """All six entry paths execute the same downstream write once and return its result."""
    client, worker, calls = report_entry.client, report_entry.worker, report_entry.calls
    store = harness["store"]
    messages = [{"role": "user", "content": PROMPT}]
    if surface.startswith("chat_"):
        response = await client.post(
            f"/v1/agents/{harness['agent_id']}/chat/completions",
            json={"messages": messages, "stream": surface == "chat_sse"},
        )
        assert response.status_code == 200, response.text
        if surface == "chat_sse":
            frames = _parse_sse(response.text)
            assert "data: [DONE]" in response.text
            content = "".join(
                (choice.get("delta") or {}).get("content") or ""
                for frame in frames
                for choice in frame.get("choices", [])
            )
            correlation = next(frame["hecate_correlation"] for frame in frames if "hecate_correlation" in frame)
        else:
            payload = response.json()
            correlation = payload["hecate_correlation"]
            content = payload["choices"][0]["message"]["content"]
        assert correlation["status"] == "registered", correlation
        run_id = correlation["run_ref"]["id"]
        task_id = correlation["task_ref"]["id"]
    else:
        if surface == "child":
            target_id = await _add_agent(harness, "worker", tools=[TOOL])
            declaration = _declaration_of(harness, target_id, allowed_tools=[TOOL])
            parent = await _submit_parent(harness, declaration, messages=messages)
            assert await worker.dispatch_once(parent.task_ref)
            parent_state = await asyncio.to_thread(store.get_task_state, parent.task_ref)
            assert parent_state.lifecycle_state is TaskLifecycleState.WAITING_INPUT, parent_state.extra
            assert parent_state.extra["wait"]["wake_kind"] == "agent_child", parent_state.extra
            children = await asyncio.to_thread(_children_of, harness, parent.task_ref)
            assert len(children) == 1
            child_ref, stamp = children[0]
            contract = parent_state.extra["wait"]["contract_ref"]
            assert contract["child_task_ref"] == child_ref.to_dict()
            assert contract["call_id"] == stamp["call_id"]
            child_input = await asyncio.to_thread(store.get_task_input, child_ref)
            assert child_input["identity_chain"]["initiator"] == str(OWNER)
            assert child_input["agent_child_parent"]["allowed_tools"] == [TOOL]
            assert await worker.dispatch_once(child_ref)
            child_state = await asyncio.to_thread(store.get_task_state, child_ref)
            assert child_state.lifecycle_state is TaskLifecycleState.SUCCEEDED, child_state.extra
            child_result = child_state.extra["result"]["content"]
            assert json.loads(child_result) == {"answer": RESULT}
            parent_state = await asyncio.to_thread(store.get_task_state, parent.task_ref)
            assert parent_state.lifecycle_state is TaskLifecycleState.QUEUED, parent_state.extra
            revisions = await asyncio.to_thread(store.list_input_revisions, parent.task_ref)
            assert [revision["source"] for revision in revisions] == ["agent_child_result"]
            assert revisions[0]["content"]["content"] == child_result
            task_id, run_id = parent.task_ref.id, parent.run_ref.id
        elif surface == "schedule":
            schedule_id, triggered_at = uuid.uuid4(), datetime.now(UTC)
            executor = AgentExecutor()
            fired = await executor.execute(
                schedule_id,
                {"message": PROMPT},
                agent_id=harness["agent_id"],
                workspace_id=WS,
                triggered_at=triggered_at,
            )
            assert fired["status"] == "queued", fired
            task_id = fired["durable"]["task_ref"].split("/")[-1]
            run_id = fired["durable"]["run_ref"].split("/")[-1]
            replay = await executor.execute(
                schedule_id,
                {"message": PROMPT},
                agent_id=harness["agent_id"],
                workspace_id=WS,
                triggered_at=triggered_at,
            )
            assert replay["durable"] == fired["durable"]
        else:
            body = {
                "goal": PROMPT,
                "agent_id": str(harness["agent_id"]),
                "input": {"messages": messages, "controller_loop": True, "controller": {"max_turns": 8}},
            }
            path = "/api/tasks"
            if surface == "event":
                path += "/events"
                body.update(source="stock-report", event_id="daily-stock")
            else:
                body.update(idempotency_key="report-request", result_delivery="rest_inbox")
            response = await client.post(path, json=body)
            assert response.status_code == 201, response.text
            task_id, run_id = response.json()["task_id"], response.json()["run_id"]
            replay = await client.post(path, json=body)
            assert replay.status_code == 200, replay.text
            assert (replay.json()["task_id"], replay.json()["run_id"]) == (task_id, run_id)
        task_ref = task_ref_of(task_id)
        assert await worker.dispatch_once(task_ref)
        state = await asyncio.to_thread(store.get_task_state, task_ref)
        assert state.lifecycle_state is TaskLifecycleState.SUCCEEDED, state.extra
        content = state.extra["result"]["content"]
        if surface == "rest":
            assert await report_entry.relay.pump_once() > 0
            inbox = await client.get(f"/api/tasks/{task_id}/result-inbox")
            assert inbox.status_code == 200, inbox.text
            notifications = inbox.json()["notifications"]
            assert [note["type"] for note in notifications] == ["result_ready"]
            assert notifications[0]["run_id"] == run_id

    assert json.loads(content) == {"answer": RESULT}
    assert calls == [ARGS]
    ref = BackendRef(RefKind.RUN, "hecate", str(run_id))
    assert await asyncio.to_thread(store.task_for_run, ref) == task_ref_of(task_id)
    state = await asyncio.to_thread(store.get_task_state, task_ref_of(task_id))
    assert state.lifecycle_state is TaskLifecycleState.SUCCEEDED, state.extra
    async with harness["session_factory"]() as db:
        run = await db.get(RunModel, uuid.UUID(str(run_id)))
        assert run.workspace_id == WS and run.task_id == uuid.UUID(str(task_id))
    if surface == "child":
        ref = await asyncio.to_thread(store.run_for_task, child_ref)
    actions = await asyncio.to_thread(store.list_run_actions, ref)
    writes = [action for action in actions if (action.get("intent") or {}).get("action_name") == TOOL]
    assert len(writes) == 1, actions
    assert writes[0]["last_outcome"]["outcome"] == "succeeded", writes
    page = await asyncio.to_thread(store.read_events, ref)
    receipts = [
        event
        for event in page.events
        if event.payload.get("event_type") == "action_outcome"
        and event.payload.get("action_key") == writes[0]["action_key"]
    ]
    assert len(receipts) == 1
    assert receipts[0].run_ref == ref
    assert receipts[0].task_ref == (child_ref if surface == "child" else task_ref_of(task_id))
    assert receipts[0].payload["outcome"] == "succeeded"


@pytest.mark.parametrize("surface", ["chat_sync", "chat_sse", "rest"])
async def test_lost_report_receipt_requires_reconciliation(harness, report_entry, surface):
    """A committed external write with no reply cannot be reported or dispatched again."""
    report_entry.downstream.lose_response = True
    store = harness["store"]
    client = report_entry.client
    messages = [{"role": "user", "content": PROMPT}]
    if surface == "rest":
        response = await client.post(
            "/api/tasks",
            json={
                "goal": PROMPT,
                "agent_id": str(harness["agent_id"]),
                "input": {"messages": messages, "controller_loop": True, "controller": {"max_turns": 8}},
                "idempotency_key": "unknown-report-write",
            },
        )
        assert response.status_code == 201, response.text
        task_id, run_id = response.json()["task_id"], response.json()["run_id"]
        assert await report_entry.worker.dispatch_once(task_ref_of(task_id))
    else:
        response = await client.post(
            f"/v1/agents/{harness['agent_id']}/chat/completions",
            json={"messages": messages, "stream": surface == "chat_sse"},
        )
        if surface == "chat_sse":
            assert response.status_code == 200, response.text
            frames = _parse_sse(response.text)
            correlation = next(frame["hecate_correlation"] for frame in frames if "hecate_correlation" in frame)
            errors = [frame["error"] for frame in frames if "error" in frame]
            assert len(errors) == 1 and errors[0]["reason_category"] == "harness_governed_stop", frames
            assert "data: [DONE]" in response.text
        else:
            assert response.status_code == 409, response.text
            payload = response.json()
            assert payload["error"]["reason_category"] == "harness_governed_stop"
            correlation = payload.get("hecate_correlation") or payload["correlation"]
        task_id, run_id = correlation["task_ref"]["id"], correlation["run_ref"]["id"]

    task_ref = task_ref_of(task_id)
    run_ref = BackendRef(RefKind.RUN, "hecate", str(run_id))
    state = await asyncio.to_thread(store.get_task_state, task_ref)
    assert state.lifecycle_state is TaskLifecycleState.RECONCILIATION_REQUIRED, state.extra
    assert report_entry.calls == [ARGS]
    await _worker_of(harness).dispatch_once(task_ref)
    assert report_entry.calls == [ARGS]
    actions = await asyncio.to_thread(store.list_run_actions, run_ref)
    writes = [action for action in actions if (action.get("intent") or {}).get("action_name") == TOOL]
    assert len(writes) == 1 and writes[0]["pending_reconciliation"], actions
    assert await asyncio.to_thread(store.task_for_run, run_ref) == task_ref
    if surface.startswith("chat_"):
        async with harness["session_factory"]() as db:
            run = await db.get(RunModel, uuid.UUID(str(run_id)))
            assert run.projection["state"] == "reconciliation_required"
