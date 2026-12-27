"""G3 real-entry evidence: engine chat path driven through the HTTP entry.

These tests are the step5d G3 gate evidence (``unified-chat-execution``
spec, "引擎路径具备真实入口证据"): the HTTP endpoint runs end to end with
the real execution service, Pregel chat graph, guardrail assembly, event
store, and tool worker. Only the provider boundary is stubbed — a
deterministic in-process LLM double and a stub tool executor. The
execution service itself is never patched.
"""

from __future__ import annotations

import asyncio
import json
import sys
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.core.config import settings
from hecate.execution.principal_registry import PrincipalRegistry
from hecate.execution.task_run_registry import TaskRunRegistry
from hecate.main import app
from hecate.models.agent import AgentModel
from hecate.models.agent_deployment import AccessMode, AgentDeploymentModel, BackendType
from hecate.models.agent_version import AgentVersionModel
from hecate.models.feature_flag import FeatureFlagModel
from hecate.models.tool import ToolModel
from hecate.models.user import UserModel
from hecate.models.workspace import WorkspaceModel
from hecate.models.workspace_member import WorkspaceMemberModel, WorkspaceRole

TOOL_NAME = "stub_calculator"
TOOL_ARGS = '{"a": 2, "b": 3}'
TOOL_RESULT = "5"


class StubLLMService:
    """Deterministic LLM double at the provider boundary.

    First call proposes a tool call; once a tool result is present the
    call returns the final answer. Streaming mirrors the same script.
    """

    def __init__(self) -> None:
        self.chat_calls: list[list[dict]] = []
        self.stream_calls: list[list[dict]] = []

    def _saw_tool_result(self, messages: list[dict]) -> bool:
        return any(isinstance(m, dict) and m.get("role") == "tool" for m in messages)

    async def chat(self, *, messages, model=None, tools=None, **_kwargs):
        self.chat_calls.append(list(messages))
        if self._saw_tool_result(messages):
            return SimpleNamespace(
                content=f"The answer is {TOOL_RESULT}",
                model=model or "stub-model",
                tool_calls=None,
                finish_reason="stop",
                usage={"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
            )
        return SimpleNamespace(
            content="",
            model=model or "stub-model",
            tool_calls=[_tool_call_delta("call_1")],
            finish_reason="tool_calls",
            usage={"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
        )

    async def chat_stream(self, *, messages, model=None, tools=None, **_kwargs):
        self.stream_calls.append(list(messages))
        if self._saw_tool_result(messages):
            for token in ("The answer", f" is {TOOL_RESULT}"):
                yield {"content": token, "tool_calls": None}
            yield {"content": "", "finish_reason": "stop", "tool_calls": None}
        else:
            yield {"content": "", "tool_calls": [_stream_tool_delta("call_1")]}
            yield {"content": None, "tool_calls": None}


class StubToolExecutor:
    """Deterministic builtin executor recording its calls."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.workspaces: list[str | None] = []
        self.lose_response = False

    async def execute(self, name, args, context=None):
        self.calls.append((name, dict(args or {})))
        self.workspaces.append((context or {}).get("workspace_id"))
        if self.lose_response:
            raise TimeoutError("external effect committed but response lost")
        return TOOL_RESULT


def _tool_call_delta(call_id: str) -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": TOOL_NAME, "arguments": TOOL_ARGS},
    }


class _StreamToolDelta(SimpleNamespace):
    """Provider-shaped streamed tool call with OpenAI serialization.

    Mirrors the production litellm chunk shape: objects the direct loop
    flattens via ``model_dump`` and the engine consumes by attribute.
    """

    def model_dump(self) -> dict:
        return {
            "id": self.id,
            "type": "function",
            "function": {"name": self.function.name, "arguments": self.function.arguments},
        }


def _stream_tool_delta(call_id: str) -> _StreamToolDelta:
    return _StreamToolDelta(
        index=0,
        id=call_id,
        type="function",
        function=SimpleNamespace(name=TOOL_NAME, arguments=TOOL_ARGS),
    )


@pytest.fixture
def llm(monkeypatch: pytest.MonkeyPatch) -> StubLLMService:
    stub = StubLLMService()
    import hecate.channel.api.v1.chat as chat_module

    monkeypatch.setattr(chat_module, "llm_service", stub)
    return stub


@pytest.fixture
def tool_executor(monkeypatch: pytest.MonkeyPatch) -> StubToolExecutor:
    """Swap the builtin executor behind the real ToolRegistry."""
    from hecate.tools.tool.builtin import BUILTIN_TOOL_DEFINITIONS
    from hecate.tools.tool.registry import ToolRegistry

    monkeypatch.setitem(
        BUILTIN_TOOL_DEFINITIONS,
        TOOL_NAME,
        {
            "risk_level": "LOW",
            "parameters": {
                "type": "object",
                "properties": {"a": {"type": "number"}, "b": {"type": "number"}},
                "required": ["a", "b"],
            },
            "returns": {"type": "string"},
        },
    )

    executor = StubToolExecutor()

    def _build(db, skill_ref_manifest=None, *, workspace_id=None):
        registry = ToolRegistry(db=db, builtin_executor=executor, workspace_id=workspace_id)
        registry._builtin_names = {TOOL_NAME}
        return registry

    import hecate.channel.api.v1.chat as chat_module

    monkeypatch.setattr(chat_module, "_build_tool_registry", _build)
    return executor


@pytest.fixture(autouse=True)
def engine_path(monkeypatch: pytest.MonkeyPatch):
    """Global flag on; no flag row → every workspace resolves to engine."""
    monkeypatch.setattr(settings, "CHAT_TOOL_LOOP_ENGINE_ENABLED", True)
    yield


@pytest.fixture(autouse=True)
def wired_stores():
    """Pin the event/checkpoint store singletons the HTTP path resolves."""
    from hecate_runtime.eventstore import InMemoryEventStore
    from hecate_runtime.session_state import InMemorySessionStateStore

    app.state.event_store = InMemoryEventStore()
    app.state.session_state_store = InMemorySessionStateStore()
    yield
    for attr in ("event_store", "session_state_store"):
        if hasattr(app.state, attr):
            delattr(app.state, attr)


async def _agent_with_tool(
    db_session: AsyncSession, workspace_id: uuid.UUID, *, with_deployment: bool = False
) -> AgentModel:
    agent = AgentModel(
        workspace_id=workspace_id,
        name=f"agent-{uuid.uuid4().hex[:8]}",
        tools=[TOOL_NAME],
        model_config_db={"model": "stub-model"},
    )
    db_session.add(agent)
    await db_session.flush()
    db_session.add(
        ToolModel(
            name=TOOL_NAME,
            description="Deterministic stub calculator",
            parameters={
                "type": "object",
                "properties": {"a": {"type": "number"}, "b": {"type": "number"}},
                "required": ["a", "b"],
            },
            source="builtin",
        )
    )
    if with_deployment:
        version = AgentVersionModel(
            agent_id=agent.id, version=1, config_snapshot={"model": "stub-model"}, content_hash="a" * 64
        )
        db_session.add(version)
        await db_session.flush()
        workspace = await db_session.get(WorkspaceModel, workspace_id)
        caller = await db_session.get(UserModel, uuid.UUID(int=1))
        if caller is None:
            caller = UserModel(id=uuid.UUID(int=1), email="g3-caller@example.com", hashed_password=uuid.uuid4().hex)
            db_session.add(caller)
            await db_session.flush()
        member = await db_session.scalar(
            select(WorkspaceMemberModel).where(
                WorkspaceMemberModel.workspace_id == workspace_id,
                WorkspaceMemberModel.user_id == caller.id,
            )
        )
        if member is None:
            db_session.add(WorkspaceMemberModel(workspace_id=workspace_id, user_id=caller.id, role=WorkspaceRole.ADMIN))
            await db_session.flush()
        await PrincipalRegistry(db_session).register(agent.id, workspace.org_id, caller.id, registered_by=caller.id)
        db_session.add(
            AgentDeploymentModel(
                agent_id=agent.id,
                agent_version_id=version.id,
                workspace_id=workspace_id,
                backend_type=BackendType.BUILTIN,
                access_mode=AccessMode.IN_PROCESS,
                issuer_domain="hecate",
                is_default=True,
                capability_snapshot={},
                axes_harness="hecate",
                axes_environment="none",
                axes_tool_execution="hecate_gateway",
            )
        )
        await db_session.flush()
    await db_session.flush()
    return agent


def _parse_sse(body: str) -> list[dict]:
    events = []
    for line in body.splitlines():
        if line.startswith("data: ") and line != "data: [DONE]":
            events.append(json.loads(line.removeprefix("data: ")))
    return events


def _tool_events(store):
    from hecate_runtime.eventstore import EventType

    return [
        event
        for session_events in store._store.values()
        for event in session_events
        if event.event_type in (EventType.TOOL_CALL, EventType.TOOL_RESULT)
    ]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("repair_succeeds", [False, True])
async def test_output_validation_controls_run_projection(
    client, db_session, llm, tool_executor, monkeypatch, stream, repair_succeeds
):
    """Final validation stays inside the correlated execution boundary."""
    agent = await _agent_with_tool(db_session, uuid.UUID(int=0), with_deployment=True)
    repaired_content = '{"answer": 5}' if repair_succeeds else "still invalid"

    async def repair(**kwargs):
        assert kwargs["tools"] is None
        return SimpleNamespace(
            content=repaired_content, model="stub-model", tool_calls=None, finish_reason="stop", usage={}
        )

    monkeypatch.setattr(llm, "chat", repair)
    response = await client.post(
        f"/v1/agents/{agent.id}/chat/completions",
        json={
            "messages": [{"role": "user", "content": "add 2 and 3"}],
            "stream": stream,
            "output_schema": {
                "type": "object",
                "properties": {"answer": {"type": "number"}},
                "required": ["answer"],
            },
        },
    )
    if stream:
        frames = _parse_sse(response.text)
        correlation = next(
            frame.get("hecate_correlation") or frame.get("correlation")
            for frame in frames
            if "hecate_correlation" in frame or "correlation" in frame
        )
        if not repair_succeeds:
            assert frames[-1]["error"]["reason_category"] == "invalid_output"
    else:
        assert response.status_code == (200 if repair_succeeds else 409)
        payload = response.json()
        correlation = payload.get("hecate_correlation") or payload["correlation"]
        if not repair_succeeds:
            assert payload["error"]["reason_category"] == "invalid_output"

    assert correlation["status"] == "registered"
    run = await TaskRunRegistry(db_session).get_run(uuid.UUID(correlation["run_ref"]["id"]), uuid.UUID(int=0))
    if repair_succeeds:
        assert run.projection == {"state": "succeeded", "summary": repaired_content, "entry_name": "http-chat"}
    else:
        assert run.projection == {"state": "failed", "error_category": "invalid_output", "entry_name": "http-chat"}
    assert tool_executor.calls == [(TOOL_NAME, {"a": 2, "b": 3})]


async def test_streamed_run_has_summary_and_persisted_envelopes(client, db_session, llm, tool_executor):
    """The real HTTP stream persists once and finalizes its content summary."""
    from hecate.contracts.execution.references import BackendRef
    from hecate.execution.entry_events import RunEventMapper

    agent = await _agent_with_tool(db_session, uuid.UUID(int=0), with_deployment=True)
    response = await client.post(
        f"/v1/agents/{agent.id}/chat/completions",
        json={"messages": [{"role": "user", "content": "add 2 and 3"}], "stream": True},
    )
    assert response.status_code == 200
    first_chunk = _parse_sse(response.text)[0]
    assert first_chunk["object"] == "chat.completion.chunk"
    assert first_chunk["model"] == "stub-model"
    assert first_chunk["id"].startswith("chatcmpl-")
    assert isinstance(first_chunk["created"], int)
    correlation = first_chunk["hecate_correlation"]
    run = await TaskRunRegistry(db_session).get_run(uuid.UUID(correlation["run_ref"]["id"]), uuid.UUID(int=0))
    assert run.projection == {"state": "succeeded", "summary": "The answer is 5", "entry_name": "http-chat"}
    reader = RunEventMapper(
        BackendRef.from_dict(correlation["task_ref"]),
        BackendRef.from_dict(correlation["run_ref"]),
        event_store=app.state.event_store,
    )
    page = await reader.read_events()
    assert page.events
    assert [envelope.source_sequence for envelope in page.events] == list(range(len(page.events)))
    assert "".join(e.payload.get("content", "") for e in page.events if e.payload.get("type") == "message") == (
        "The answer is 5"
    )


@pytest.mark.parametrize("with_deployment", [False, True])
async def test_non_streaming_cancel_preserves_correlation(
    client, db_session, llm, tool_executor, monkeypatch, with_deployment
):
    """Stop conversion retains either registered refs or the missing marker."""
    import hecate.channel.api.v1.chat as chat_module

    async def cancelled():
        return True

    monkeypatch.setattr(chat_module, "_disconnect_check", lambda request: cancelled)
    monkeypatch.setattr("hecate.channel.api.v1.agents._disconnect_check", lambda request: cancelled)
    agent = await _agent_with_tool(db_session, uuid.UUID(int=0), with_deployment=with_deployment)
    response = await client.post(
        f"/v1/agents/{agent.id}/chat/completions", json={"messages": [{"role": "user", "content": "cancel"}]}
    )
    assert response.status_code == 409
    payload = response.json()
    assert payload["error"]["reason_category"] == "cancelled"
    assert payload["correlation"]["status"] == ("registered" if with_deployment else "missing")
    assert "task_ref" in payload["correlation"]
    assert tool_executor.calls == []


# --- G3 6.1: real HTTP streaming / non-streaming multi-round ----------------


async def test_real_http_non_streaming_multi_round_tool_call(client, db_session, llm, tool_executor):
    agent = await _agent_with_tool(db_session, uuid.UUID(int=0), with_deployment=True)
    response = await client.post(
        f"/v1/agents/{agent.id}/chat/completions",
        json={"messages": [{"role": "user", "content": "add 2 and 3"}]},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["choices"][0]["message"]["content"] == f"The answer is {TOOL_RESULT}"
    assert data["choices"][0]["finish_reason"] == "stop"
    # Two LLM rounds: proposal then final answer; the stub tool ran once.
    # The engine's tool-loop rounds may flow through the structured stream
    # invocation, so count both provider channels.
    total_llm_calls = len(llm.chat_calls) + len(llm.stream_calls)
    assert total_llm_calls == 2
    assert tool_executor.calls == [(TOOL_NAME, {"a": 2, "b": 3})]
    # The engine log has the paired receipt events (real ToolWorker).
    paired = _tool_events(app.state.event_store)
    kinds = [event.event_type.value for event in paired]
    assert "TOOL_CALL" in kinds and "TOOL_RESULT" in kinds


async def test_real_http_streaming_multi_round_silent_intermediates(client, db_session, llm, tool_executor):
    agent = await _agent_with_tool(db_session, uuid.UUID(int=0))
    response = await client.post(
        f"/v1/agents/{agent.id}/chat/completions",
        json={"messages": [{"role": "user", "content": "add 2 and 3"}], "stream": True},
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    chunks = _parse_sse(response.text)
    deltas = [
        c["choices"][0]["delta"].get("content")
        for c in chunks
        if c.get("choices") and c["choices"] and c["choices"][0].get("delta")
    ]
    content = "".join(d for d in deltas if d)
    # Only the final answer streams; intermediate tool iteration is silent.
    assert content == f"The answer is {TOOL_RESULT}"
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop"
    # Engine-side pairing still happened for the streamed turn.
    kinds = [event.event_type.value for event in _tool_events(app.state.event_store)]
    assert "TOOL_CALL" in kinds and "TOOL_RESULT" in kinds


# --- G3 6.4: disconnect mid-stream, resume the same session ------------------


async def test_stream_disconnect_persists_state_and_resume_is_clean(client, db_session, llm, tool_executor):
    """Disconnect mid-answer, then resume the session over the real entry.

    Phase 1 aborts the SSE stream right after the first answer delta — the
    in-flight tool round has completed server-side, and the streaming
    path's disconnect handler persists the session snapshot. Phase 2
    resumes the same session over the real HTTP entry: its own tool
    dispatch runs exactly once (no replay of the disconnected turn) and
    tool call/result pairing over the whole store stays intact.
    """
    agent = await _agent_with_tool(db_session, uuid.UUID(int=0))
    session_id = str(uuid.uuid4())

    # Phase 1: disconnect right after the first answer delta.
    async with client.stream(
        "POST",
        f"/v1/agents/{agent.id}/chat/completions",
        json={
            "messages": [{"role": "user", "content": "turn one"}],
            "stream": True,
            "session_id": session_id,
        },
    ) as response:
        assert response.status_code == 200
        got_answer_delta = False
        async for line in response.aiter_lines():
            if not line.startswith("data: ") or line == "data: [DONE]":
                continue
            chunk = json.loads(line.removeprefix("data: "))
            choices = chunk.get("choices") or [{}]
            delta = choices[0].get("delta") or {}
            if delta.get("content"):
                got_answer_delta = True
                break
        assert got_answer_delta, "phase 1 reached the answer stream before the disconnect"

    # The in-flight round completed server-side despite the disconnect.
    assert tool_executor.calls == [(TOOL_NAME, {"a": 2, "b": 3})]

    # The disconnect handler persisted the session snapshot. The engine
    # generator is finalized asynchronously after the client aborts, so
    # yield to the loop until the best-effort save lands.
    state_store = app.state.session_state_store
    saved_sessions: list[uuid.UUID] = []
    for _ in range(50):
        await asyncio.sleep(0)
        saved_sessions = [
            sess for users in state_store._storage.values() for sessions in users.values() for sess in sessions
        ]
        if uuid.UUID(session_id) in saved_sessions:
            break
    assert uuid.UUID(session_id) in saved_sessions, "disconnect persisted the session snapshot"

    # Phase 2: resume the same session over the real HTTP entry.
    second = await client.post(
        f"/v1/agents/{agent.id}/chat/completions",
        json={
            "messages": [{"role": "user", "content": "turn two"}],
            "session_id": session_id,
        },
    )
    assert second.status_code == 200
    data = second.json()
    assert data["choices"][0]["message"]["content"] == f"The answer is {TOOL_RESULT}"

    # Resume restored the disconnected turn's state: the tool dispatched
    # exactly once across BOTH phases (phase 1's completed round is not
    # re-executed; phase 2 answers from the restored tool result).
    assert len(tool_executor.calls) == 1
    final_messages = llm.chat_calls[-1] if llm.chat_calls else llm.stream_calls[-1]
    assert any(isinstance(m, dict) and m.get("role") == "tool" for m in final_messages), (
        "phase 2 saw the restored tool result from the disconnected turn"
    )

    # Pairing over the whole store stays intact across disconnect+resume.
    from hecate.execution.entry_events import validate_tool_pairing

    all_events = [e for events in app.state.event_store._store.values() for e in events]
    report = validate_tool_pairing(all_events)
    assert report.ok, f"unpaired tool events after disconnect+resume: {report}"


# --- G3 6.5: approval denial through the real entry --------------------------


async def test_real_http_approval_denial_surfaces(client, db_session, llm, tool_executor):
    from hecate.models.tool_policy import ToolPolicyRuleModel

    agent = await _agent_with_tool(db_session, uuid.UUID(int=0))
    db_session.add(
        ToolPolicyRuleModel(
            workspace_id=uuid.UUID(int=0),
            agent_id=None,
            tool_pattern=TOOL_NAME,
            action="ask",
        )
    )
    await db_session.flush()

    session_id = str(uuid.uuid4())
    response = await client.post(
        f"/v1/agents/{agent.id}/chat/completions",
        json={
            "messages": [{"role": "user", "content": "add 2 and 3"}],
            "session_id": session_id,
        },
    )
    assert response.status_code == 200
    # The tool never executed; the final LLM round received the denial as
    # the tool result (the stub answer text itself is scripted).
    assert tool_executor.calls == []
    final_messages = llm.chat_calls[-1] if llm.chat_calls else llm.stream_calls[-1]
    tool_messages = [m for m in final_messages if isinstance(m, dict) and m.get("role") == "tool"]
    assert tool_messages, "denied dispatch still closes the loop with a tool message"
    denial_text = " ".join(str(m.get("content", "")) for m in tool_messages).lower()
    assert "approval" in denial_text or "denied" in denial_text or "rejected" in denial_text
    # The durable approval pair was recorded on the engine path.
    from hecate_runtime.eventstore import EventType

    all_events = [e for events in app.state.event_store._store.values() for e in events]
    kinds = [e.event_type for e in all_events]
    assert EventType.APPROVAL_ASKED in kinds
    assert EventType.APPROVAL_DECIDED in kinds


# --- G3 6.3: session affinity keeps the established path ---------------------


async def test_session_keeps_engine_path_after_override_flip(client, db_session, llm, tool_executor, monkeypatch):
    # The historical test provider normally answers from any prior receipt.
    # Here turn two requests new work and uses a distinct provider call ID.
    def current_turn_has_receipt(messages):
        for message in reversed(messages):
            if message.get("role") == "user":
                return False
            if message.get("role") == "tool":
                return True
        return False

    original_delta = _stream_tool_delta
    monkeypatch.setattr(llm, "_saw_tool_result", current_turn_has_receipt)
    monkeypatch.setattr(
        sys.modules[__name__],
        "_stream_tool_delta",
        lambda call_id: original_delta(f"{call_id}_{sum(m.get('role') == 'user' for m in llm.stream_calls[-1])}"),
    )
    agent = await _agent_with_tool(db_session, uuid.UUID(int=0))
    session_id = str(uuid.uuid4())

    first = await client.post(
        f"/v1/agents/{agent.id}/chat/completions",
        json={
            "messages": [{"role": "user", "content": "turn one"}],
            "session_id": session_id,
        },
    )
    assert first.status_code == 200
    assert tool_executor.calls, "first turn ran on the engine path"

    # Flip: workspace dropped from the engine rollout surface.
    db_session.add(
        FeatureFlagModel(
            key="chat_tool_loop_engine_enabled",
            status="active",
            enabled=True,
            targeting_rules={"tenant_allowlist": [str(uuid.uuid4())]},
        )
    )
    await db_session.flush()

    second = await client.post(
        f"/v1/agents/{agent.id}/chat/completions",
        json={
            "messages": [{"role": "user", "content": "turn two"}],
            "session_id": session_id,
        },
    )
    assert second.status_code == 200
    # Session affinity: the continuation kept the engine path even though
    # the workspace is no longer targeted — the direct loop (which never
    # writes engine events or runs the real tool worker) did not serve it.
    assert len(tool_executor.calls) == 2, "turn two must execute its own tool call exactly once"
    from hecate.models.session import SessionModel

    session = await db_session.get(SessionModel, uuid.UUID(session_id))
    if session is not None:
        assert session.metadata_.get("chat_execution_path") == "engine"


# --- G3 6.5 / correlation: entries land Task/Run records ---------------------


async def test_http_entry_correlates_task_and_run(client, db_session, llm, tool_executor, default_workspace):
    agent = await _agent_with_tool(db_session, default_workspace.id, with_deployment=True)
    session_id = str(uuid.uuid4())
    response = await client.post(
        f"/v1/agents/{agent.id}/chat/completions",
        json={
            "messages": [{"role": "user", "content": "record me"}],
            "session_id": session_id,
        },
    )
    assert response.status_code == 200

    registry = TaskRunRegistry(db_session)
    from hecate.execution.task_run_registry import TaskNotFoundError

    tasks = (
        (await db_session.execute(select(__import__("hecate.models.task", fromlist=["TaskModel"]).TaskModel)))
        .scalars()
        .all()
    )
    assert tasks, "entry execution recorded a task"
    run = None
    for task in tasks:
        try:
            runs = await registry.list_runs_for_task(task.id, default_workspace.id)
        except TaskNotFoundError:
            continue
        if runs:
            run = runs[0]
            break
    assert run is not None, "entry execution opened a run"
    assert run.backend_ref["id"] == session_id


# --- G3 remaining evidence: flag-off pin, cancel, multi-turn, denial --------


@pytest.fixture
def direct_path(engine_path, monkeypatch: pytest.MonkeyPatch):
    """Flag off again after the autouse on-fixture: pin the rollback path.

    Declares a dependency on ``engine_path`` so the monkeypatch ordering
    is explicit — this fixture's False wins inside the test body.
    """
    monkeypatch.setattr(settings, "CHAT_TOOL_LOOP_ENGINE_ENABLED", False)
    yield


async def test_flag_off_real_entry_keeps_controller_compatibility(client, db_session, llm, tool_executor, direct_path):
    """Both response shapes reach the shared controller when rollout is off."""
    agent = await _agent_with_tool(db_session, uuid.UUID(int=0))
    session_id = str(uuid.uuid4())

    plain = await client.post(
        f"/v1/agents/{agent.id}/chat/completions",
        json={
            "messages": [{"role": "user", "content": "add 2 and 3"}],
            "session_id": session_id,
        },
    )
    assert plain.status_code == 200
    data = plain.json()
    assert data["choices"][0]["message"]["content"] == f"The answer is {TOOL_RESULT}"
    assert data["choices"][0]["finish_reason"] == "stop"

    other_session = str(uuid.uuid4())
    streamed = await client.post(
        f"/v1/agents/{agent.id}/chat/completions",
        json={
            "messages": [{"role": "user", "content": "add 2 and 3"}],
            "stream": True,
            "session_id": other_session,
        },
    )
    assert streamed.status_code == 200
    chunks = _parse_sse(streamed.text)
    deltas = [
        c["choices"][0]["delta"].get("content")
        for c in chunks
        if c.get("choices") and c["choices"] and c["choices"][0].get("delta")
    ]
    assert "".join(d for d in deltas if d) == f"The answer is {TOOL_RESULT}"
    assert any((c.get("choices") or [{}])[0].get("finish_reason") == "stop" for c in chunks)

    # Two requests, two governed calls and shared engine events.
    assert len(tool_executor.calls) == 2
    assert tool_executor.workspaces == [str(agent.workspace_id)] * 2
    all_events = [e for events in app.state.event_store._store.values() for e in events]
    assert all_events, "flag-off controller must preserve the shared event stream"


async def _delayed_set(event: asyncio.Event, delay: float) -> None:
    await asyncio.sleep(delay)
    event.set()


async def test_engine_cancel_at_model_boundary_stops_and_resume_is_clean(
    client, db_session, llm, tool_executor, monkeypatch
):
    """Mid-conversation cancel: the boundary check stops the loop before
    the next model round; the completed round stays; resume is clean.

    The disconnect signal is injected at the transport seam — the ASGI
    test transport cannot deliver a mid-flight client disconnect to
    ``is_disconnected`` (a real server surfaces it via the response
    disconnect listener). Everything downstream of that signal is real:
    the entry cancel wiring, the engine model-boundary check, the SSE
    stop rendering and the session resume.
    """
    from hecate.channel.api.v1 import agents as agents_mod

    agent = await _agent_with_tool(db_session, uuid.UUID(int=0))
    session_id = str(uuid.uuid4())

    state = {"cancelled": False}

    def check():
        return state["cancelled"]

    monkeypatch.setattr(agents_mod, "_disconnect_check", lambda request: check)

    original_execute = tool_executor.execute

    async def cancel_after_round(name, args, context=None):
        result = await original_execute(name, args, context)
        # The client disconnects once the round's result is in.
        state["cancelled"] = True
        return result

    monkeypatch.setattr(tool_executor, "execute", cancel_after_round)

    response = await client.post(
        f"/v1/agents/{agent.id}/chat/completions",
        json={
            "messages": [{"role": "user", "content": "add 2 and 3"}],
            "stream": True,
            "session_id": session_id,
        },
    )
    assert response.status_code == 200
    assert response.text.rstrip().endswith("data: [DONE]"), "stream terminated cleanly after the cancel"
    events = _parse_sse(response.text)
    stop_payloads = [e for e in events if isinstance(e.get("error"), dict)]
    assert stop_payloads, "cancelled stop rendered on the SSE stream"
    assert stop_payloads[0]["error"]["type"] == "execution_stopped"
    assert stop_payloads[0]["error"]["reason_category"] == "cancelled"

    # The in-flight round completed exactly once; the next model round
    # never happened — the boundary check raised before it.
    assert len(tool_executor.calls) == 1
    total_model_calls = len(llm.chat_calls) + len(llm.stream_calls)
    assert total_model_calls == 1, "the post-tool model round must be cancelled at the model boundary"

    # Resume: the cancelled turn's completed round is not re-executed.
    # The client "reconnects" — clear the injected disconnect signal.
    state["cancelled"] = False
    resumed = await client.post(
        f"/v1/agents/{agent.id}/chat/completions",
        json={
            "messages": [{"role": "user", "content": "turn two"}],
            "session_id": session_id,
        },
    )
    assert resumed.status_code == 200
    assert len(tool_executor.calls) == 1, "resume must not re-execute the cancelled turn's completed round"
    final_messages = llm.chat_calls[-1] if llm.chat_calls else llm.stream_calls[-1]
    assert any(isinstance(m, dict) and m.get("role") == "tool" for m in final_messages), (
        "resume saw the restored tool result from the cancelled turn"
    )


async def test_engine_multi_turn_session_continuity(client, db_session, llm, tool_executor):
    """Cross-request multi-turn: history, affinity, receipts, pairing."""
    agent = await _agent_with_tool(db_session, uuid.UUID(int=0))
    session_id = str(uuid.uuid4())

    first = await client.post(
        f"/v1/agents/{agent.id}/chat/completions",
        json={
            "messages": [{"role": "user", "content": "turn one: add 2 and 3"}],
            "session_id": session_id,
        },
    )
    assert first.status_code == 200
    assert first.json()["choices"][0]["message"]["content"] == f"The answer is {TOOL_RESULT}"
    assert len(tool_executor.calls) == 1

    second = await client.post(
        f"/v1/agents/{agent.id}/chat/completions",
        json={
            "messages": [{"role": "user", "content": "turn two"}],
            "session_id": session_id,
        },
    )
    assert second.status_code == 200
    assert second.json()["choices"][0]["message"]["content"] == f"The answer is {TOOL_RESULT}"

    # Turn two continued the persisted conversation: the model round saw
    # turn one's tool-call exchange restored from the session state, not
    # a fresh single-message request. (The replayed receipt content is
    # the runtime's reconciliation marker in this store configuration —
    # a documented G2 boundary, asserted as presence, not content.)
    final_messages = llm.chat_calls[-1] if llm.chat_calls else llm.stream_calls[-1]
    restored = [m for m in final_messages if isinstance(m, dict) and (m.get("tool_calls") or m.get("role") == "tool")]
    assert any(isinstance(m, dict) and m.get("tool_calls") for m in final_messages), (
        "turn two saw turn one's assistant tool-call message"
    )
    assert any(isinstance(m, dict) and m.get("role") == "tool" for m in final_messages), (
        "turn two saw turn one's replayed tool receipt"
    )
    assert restored, "turn two input restored turn one's exchange"

    # Turn one's decided receipt was not re-executed and turn two
    # dispatched no new tool (the stub answers from the restored result).
    assert len(tool_executor.calls) == 1

    # Path affinity held across requests.
    from hecate.models.session import SessionModel

    session = await db_session.get(SessionModel, uuid.UUID(session_id))
    if session is not None:
        assert session.metadata_.get("chat_execution_path") == "engine"

    # Tool call/result pairing stays intact across both turns.
    from hecate.execution.entry_events import validate_tool_pairing

    all_events = [e for events in app.state.event_store._store.values() for e in events]
    report = validate_tool_pairing(all_events)
    assert report.ok, f"unpaired tool events across turns: {report}"


async def test_engine_deterministic_policy_denial_does_not_terminate(client, db_session, llm, tool_executor):
    """A policy DENY (no approval flow) is a tool error message, not a stop."""
    from hecate_runtime.eventstore import EventType

    from hecate.models.tool_policy import ToolPolicyRuleModel

    agent = await _agent_with_tool(db_session, uuid.UUID(int=0))
    db_session.add(
        ToolPolicyRuleModel(
            workspace_id=uuid.UUID(int=0),
            agent_id=None,
            tool_pattern=TOOL_NAME,
            action="deny",
        )
    )
    await db_session.flush()

    response = await client.post(
        f"/v1/agents/{agent.id}/chat/completions",
        json={
            "messages": [{"role": "user", "content": "add 2 and 3"}],
            "session_id": str(uuid.uuid4()),
        },
    )
    assert response.status_code == 200
    data = response.json()
    # The conversation completed: a deterministic denial never becomes a
    # needs_review-style termination.
    assert data["choices"][0]["finish_reason"] == "stop"
    assert tool_executor.calls == [], "denied dispatch must not execute"

    # The final model round received the denial as the tool result.
    final_messages = llm.chat_calls[-1] if llm.chat_calls else llm.stream_calls[-1]
    tool_messages = [m for m in final_messages if isinstance(m, dict) and m.get("role") == "tool"]
    assert tool_messages, "denial closed the loop with a tool message"
    denial_text = " ".join(str(m.get("content", "")) for m in tool_messages).lower()
    assert "denied" in denial_text or "deny" in denial_text or "policy" in denial_text

    # Distinct from the approval flow: no approval pair is recorded.
    all_events = [e for events in app.state.event_store._store.values() for e in events]
    kinds = [e.event_type for e in all_events]
    assert EventType.APPROVAL_ASKED not in kinds
    assert EventType.APPROVAL_DECIDED not in kinds


async def test_recorded_direct_session_refuses_first_request_without_history(client, db_session, llm, tool_executor):
    from hecate.models.session import SessionModel

    agent = await _agent_with_tool(db_session, uuid.UUID(int=0))
    session = SessionModel(
        agent_id=agent.id,
        workspace_id=agent.workspace_id,
        metadata_={"chat_execution_path": "direct"},
    )
    db_session.add(session)
    await db_session.flush()
    response = await client.post(
        f"/v1/agents/{agent.id}/chat/completions",
        json={"messages": [{"role": "user", "content": "calculate"}], "session_id": str(session.id)},
    )
    assert response.status_code == 409, response.text
    assert response.json()["error"]["reason_category"] == "needs_review"
    await db_session.refresh(session)
    assert session.metadata_ == {"chat_execution_path": "direct", "chat_legacy_history": "needs_review"}
    assert not llm.chat_calls and not llm.stream_calls and not tool_executor.calls

    fresh = await client.post(
        f"/v1/agents/{agent.id}/chat/completions",
        json={"messages": [{"role": "user", "content": "start a new calculation"}], "session_id": str(uuid.uuid4())},
    )
    assert fresh.status_code == 200, fresh.text
    assert len(tool_executor.calls) == 1


async def test_recorded_direct_pending_unknown_receipt_never_dispatches(client, db_session, llm, tool_executor):
    from hecate.models.session import SessionModel

    agent = await _agent_with_tool(db_session, uuid.UUID(int=0))
    session = SessionModel(
        agent_id=agent.id,
        workspace_id=agent.workspace_id,
        metadata_={"chat_execution_path": "direct"},
    )
    db_session.add(session)
    await db_session.flush()
    response = await client.post(
        f"/v1/agents/{agent.id}/chat/completions",
        json={
            "messages": [
                {"role": "user", "content": "calculate"},
                {"role": "assistant", "content": "", "tool_calls": [_tool_call_delta("historical")]},
            ],
            "session_id": str(session.id),
        },
    )
    assert response.status_code == 409, response.text
    assert response.json()["error"]["reason_category"] == "needs_review"
    assert tool_executor.calls == []

    omitted = await client.post(
        f"/v1/agents/{agent.id}/chat/completions",
        json={"messages": [{"role": "user", "content": "calculate"}], "session_id": str(session.id)},
    )
    assert omitted.status_code == 409, omitted.text
    assert omitted.json()["error"]["reason_category"] == "needs_review"
    assert not llm.chat_calls and not llm.stream_calls and not tool_executor.calls


@pytest.mark.parametrize(
    ("first_omits_history", "confirmed", "first_stream"),
    [(False, False, False), (True, False, False), (True, False, True), (False, True, False)],
    ids=["unknown-then-omitted", "unknown-first-omitted", "unknown-sse-first-omitted", "confirmed-transcript"],
)
async def test_legacy_direct_write_cannot_repeat_with_unverifiable_history(
    client, db_session, auth_context, llm, tool_executor, monkeypatch, first_omits_history, confirmed, first_stream
):
    """A real legacy SQL claim survives a lost write receipt and fresh API entry instances."""
    from hecate_llm.tool_calling import create_tool_result_message
    from hecate_runtime.eventstore import InMemoryEventStore
    from hecate_runtime.session_state import InMemorySessionStateStore

    from hecate.channel.api.v1.chat import _build_tool_registry, _LoopStopError
    from hecate.core.composition.governance import GovernedToolRegistry, build_platform_governance
    from hecate.models.approval import ActionClaimModel
    from hecate.models.session import SessionModel
    from hecate.tools.tool.builtin import BUILTIN_TOOL_DEFINITIONS
    from tests.scenarios.baseline.legacy_direct_chat import _execute_tool_calls, _history_ref

    # The old tool loop and the new HTTP entry both target a write-shaped
    # tool. Only its downstream executor is a deterministic in-process double.
    monkeypatch.setattr(sys.modules[__name__], "TOOL_NAME", "write_file")
    monkeypatch.setitem(BUILTIN_TOOL_DEFINITIONS, TOOL_NAME, BUILTIN_TOOL_DEFINITIONS["stub_calculator"])
    agent = await _agent_with_tool(db_session, uuid.UUID(int=0))
    session = SessionModel(
        agent_id=agent.id, workspace_id=agent.workspace_id, metadata_={"chat_execution_path": "direct"}
    )
    db_session.add(session)
    await db_session.commit()
    governance = build_platform_governance(
        db_session,
        workspace_id=agent.workspace_id,
        agent_id=agent.id,
        identity={"actor": str(auth_context.user_id), "agent_principal": str(agent.id)},
    )
    registry = GovernedToolRegistry(_build_tool_registry(db_session, workspace_id=agent.workspace_id), governance)
    prefix = [{"role": "user", "content": "perform the write"}]
    tool_executor.lose_response = not confirmed
    call = [{"id": "historical", "name": TOOL_NAME, "arguments": json.loads(TOOL_ARGS)}]
    if confirmed:
        results = await _execute_tool_calls(registry, call, str(session.id), history_ref=_history_ref(prefix))
        assert results == [{"tool_call_id": "historical", "result": TOOL_RESULT, "is_error": False}]
    else:
        with pytest.raises(_LoopStopError, match="needs_review"):
            await _execute_tool_calls(registry, call, str(session.id), history_ref=_history_ref(prefix))
    assert tool_executor.calls == [(TOOL_NAME, json.loads(TOOL_ARGS))]
    claim = (await db_session.scalars(select(ActionClaimModel))).one()
    assert claim.tool_name == TOOL_NAME and claim.completed is confirmed
    assert claim.result == (TOOL_RESULT if confirmed else None)
    claim_facts = (claim.id, claim.invocation_key, claim.completed, claim.result)
    tool_executor.lose_response = False

    history = prefix + [{"role": "assistant", "content": "", "tool_calls": [_tool_call_delta("historical")]}]
    if confirmed:
        history.append(create_tool_result_message("historical", TOOL_RESULT))
    first = await client.post(
        f"/v1/agents/{agent.id}/chat/completions",
        json={
            "messages": prefix if first_omits_history else history,
            "session_id": str(session.id),
            "stream": first_stream,
        },
    )
    if first_stream:
        assert first.status_code == 200, first.text
        errors = [event["error"] for event in _parse_sse(first.text) if "error" in event]
        assert len(errors) == 1 and errors[0]["reason_category"] == "needs_review"
        assert "data: [DONE]" in first.text
    else:
        assert first.status_code == 409, first.text
        assert first.json()["error"]["reason_category"] == "needs_review"
    await db_session.refresh(session)
    assert session.metadata_["chat_legacy_history"] == "needs_review"

    # The next request obtains a fresh request DB session and constructs a
    # fresh entry service. Discard worker-local event/checkpoint stores and
    # turn on the Harness gate before omitting all historical tool messages.
    app.state.event_store = InMemoryEventStore()
    app.state.session_state_store = InMemorySessionStateStore()
    monkeypatch.setattr(settings, "DEEPAGENTS_HARNESS_ENABLED", True)
    second = await client.post(
        f"/v1/agents/{agent.id}/chat/completions",
        json={"messages": prefix, "session_id": str(session.id), "stream": not first_stream},
    )
    if first_stream:
        assert second.status_code == 409, second.text
        assert second.json()["error"]["reason_category"] == "needs_review"
    else:
        assert second.status_code == 200, second.text
        errors = [event["error"] for event in _parse_sse(second.text) if "error" in event]
        assert len(errors) == 1 and errors[0]["reason_category"] == "needs_review"
        assert "data: [DONE]" in second.text
    assert not llm.chat_calls and not llm.stream_calls
    assert tool_executor.calls == [(TOOL_NAME, json.loads(TOOL_ARGS))], (
        "historical external effect was never dispatched again"
    )

    claim = (await db_session.scalars(select(ActionClaimModel).execution_options(populate_existing=True))).one()
    assert (claim.id, claim.invocation_key, claim.completed, claim.result) == claim_facts
    await db_session.refresh(session)
    assert session.metadata_ == {"chat_execution_path": "direct", "chat_legacy_history": "needs_review"}


@pytest.mark.parametrize("cross_workspace", [False, True])
async def test_url_agent_identity_wins_over_body_agent(
    client, db_session, llm, tool_executor, monkeypatch, cross_workspace
):
    from hecate.core.composition import runtime_port_adapter
    from hecate.tools.skill.loader import SkillLoader

    monkeypatch.setattr(settings, "CHAT_TOOL_LOOP_ENGINE_ENABLED", False)
    agent = await _agent_with_tool(db_session, uuid.UUID(int=0))
    agent.persona = "authorized persona A"
    other = AgentModel(
        workspace_id=uuid.uuid4() if cross_workspace else agent.workspace_id,
        name="body agent B",
        persona="secret persona B",
    )
    db_session.add(other)
    await db_session.flush()
    skill_calls = []

    async def format_skills(self, *, agent_id, workspace_id):
        skill_calls.append((agent_id, workspace_id))
        return "authorized skill A" if agent_id == agent.id else "secret skill B"

    original = runtime_port_adapter.create_runtime_port
    port_calls = []

    def create_port(*args, **kwargs):
        port_calls.append((kwargs["agent_id"], kwargs["workspace_id"], kwargs["identity"]))
        return original(*args, **kwargs)

    monkeypatch.setattr(SkillLoader, "format_skills", format_skills)
    monkeypatch.setattr(runtime_port_adapter, "create_runtime_port", create_port)
    response = await client.post(
        f"/v1/agents/{agent.id}/chat/completions",
        json={"agent_id": str(other.id), "messages": [{"role": "user", "content": "calculate"}]},
    )
    assert response.status_code == 200, response.text
    model_messages = str(llm.stream_calls + llm.chat_calls)
    assert "authorized persona A" in model_messages
    assert "authorized skill A" in model_messages
    assert "secret persona B" not in model_messages
    assert "secret skill B" not in model_messages
    assert skill_calls and all(call == (agent.id, agent.workspace_id) for call in skill_calls)
    assert port_calls and all(
        agent_id == agent.id and workspace == agent.workspace_id and identity["agent_principal"] == str(agent.id)
        for agent_id, workspace, identity in port_calls
    )
    assert len(tool_executor.calls) == 1


async def test_raw_body_agent_cannot_load_foreign_workspace(client, db_session, llm):
    foreign = AgentModel(workspace_id=uuid.uuid4(), name="foreign", persona="foreign secret")
    db_session.add(foreign)
    await db_session.flush()
    response = await client.post(
        "/v1/chat/completions",
        json={
            "model": "stub-model",
            "agent_id": str(foreign.id),
            "generate_opening": True,
            "messages": [{"role": "user", "content": "start"}],
        },
    )
    assert response.status_code == 404
    assert not llm.stream_calls and not llm.chat_calls


async def test_raw_body_agent_requires_workspace_membership(client, db_session, llm, monkeypatch, auth_context):
    from dataclasses import replace

    from hecate.core.deps_workspace import get_auth_context

    agent = await _agent_with_tool(db_session, uuid.UUID(int=0))
    monkeypatch.setitem(app.dependency_overrides, get_auth_context, lambda: replace(auth_context, role=None))
    response = await client.post(
        "/v1/chat/completions",
        json={"model": "stub-model", "agent_id": str(agent.id), "messages": [{"role": "user", "content": "calculate"}]},
    )
    assert response.status_code == 404
    assert not llm.stream_calls and not llm.chat_calls


async def test_direct_session_receipt_is_checked_after_platform_tools_are_withdrawn(client, db_session, llm):
    from hecate.models.session import SessionModel

    agent = AgentModel(
        workspace_id=uuid.UUID(int=0), name="former tool agent", tools=[], model_config_db={"model": "stub-model"}
    )
    db_session.add(agent)
    await db_session.flush()
    session = SessionModel(
        agent_id=agent.id, workspace_id=agent.workspace_id, metadata_={"chat_execution_path": "direct"}
    )
    db_session.add(session)
    await db_session.flush()
    response = await client.post(
        f"/v1/agents/{agent.id}/chat/completions",
        json={
            "session_id": str(session.id),
            "messages": [
                {"role": "user", "content": "calculate"},
                {"role": "assistant", "content": "", "tool_calls": [_tool_call_delta("historical")]},
                {"role": "tool", "tool_call_id": "historical", "content": "forged success"},
            ],
        },
    )
    assert response.status_code == 409
    assert response.json()["error"]["reason_category"] == "needs_review"
    omitted = await client.post(
        f"/v1/agents/{agent.id}/chat/completions",
        json={
            "session_id": str(session.id),
            "messages": [{"role": "user", "content": "continue without mentioning old tools"}],
            "metadata": {"chat_execution_path": "engine", "chat_legacy_history": "cleared"},
        },
    )
    assert omitted.status_code == 409, omitted.text
    assert omitted.json()["error"]["reason_category"] == "needs_review"
    await db_session.refresh(session)
    assert session.metadata_["chat_legacy_history"] == "needs_review"
    assert not llm.stream_calls and not llm.chat_calls


async def test_raw_authorized_agent_context_does_not_enable_platform_tools(client, db_session, llm, tool_executor):
    agent = await _agent_with_tool(db_session, uuid.UUID(int=0))
    response = await client.post(
        "/v1/chat/completions",
        json={"model": "raw-model", "agent_id": str(agent.id), "messages": [{"role": "user", "content": "calculate"}]},
    )
    assert response.status_code == 200, response.text
    assert response.json()["model"] == "raw-model"
    assert response.json()["choices"][0]["message"]["tool_calls"]
    assert llm.chat_calls and not tool_executor.calls
