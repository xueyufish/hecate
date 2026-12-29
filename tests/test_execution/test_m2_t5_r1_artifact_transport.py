"""Exercise the S02 reference through the real entry and durable task seams."""

from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy import select

from hecate.contracts.execution.durable import TaskLifecycleState
from hecate.core.composition.evidence_source import workspace_evidence_source
from hecate.core.config import settings
from hecate.execution.task_control import task_ref_of
from hecate.models.agent import AgentModel
from hecate.models.agent_principal import AgentPrincipalModel
from hecate.models.evidence import EvidenceModel
from hecate.models.run import RunModel
from hecate.models.tool import ToolModel
from hecate.tools.tool.builtin import BuiltInToolExecutor
from tests.test_channel.test_chat_engine_g3_entry import _parse_sse
from tests.test_execution.conftest import HARNESS_WS as WS
from tests.test_execution.test_agent_child_run import (
    _add_agent,
    _AgentChildLLM,
    _children_of,
    _declaration_of,
    _submit_parent,
    _worker_of,
)
from tests.test_execution.test_unified_entry_cross_surface import RESULT, StubReportProvider
from tests.test_execution.test_unified_entry_cross_surface import report_entry as report_entry

SELECTED = "s02-selected-quantity"
DISTRACTOR = "s02-unrequested-quantity"
RAW = "s02-private-original"
READ = "Read the requested reference"


@pytest.fixture
async def artifact_sample(harness, report_entry, monkeypatch):
    """Two same-tenant evidence rows with the same source authorization and distinct data."""
    monkeypatch.setattr(settings, "DEEPAGENTS_HARNESS_ENABLED", False)
    async with harness["session_factory"]() as db:
        selected = EvidenceModel(
            session_id=uuid.uuid4(),
            workspace_id=WS,
            tool_name="stock",
            normalized_content={"quantity": SELECTED, "internal_note": RAW},
            raw_content=RAW,
            provenance={"source_scopes": ["stock:read"], "artifact_release_fields": ["quantity"]},
        )
        distractor = EvidenceModel(
            session_id=uuid.uuid4(),
            workspace_id=WS,
            tool_name="stock",
            normalized_content={"quantity": DISTRACTOR},
            raw_content=DISTRACTOR,
            provenance={"source_scopes": ["stock:read"], "artifact_release_fields": ["quantity"]},
        )
        db.add_all([selected, distractor])
        await db.commit()

    reference = {"kind": "artifact", "issuer_domain": "hecate", "id": str(selected.id)}

    other_ref = {**reference, "id": str(distractor.id)}

    async def produce(self, args):
        report_entry.calls.append(dict(args))
        return json.dumps({"message": RESULT, "declared_artifacts": [reference, other_ref]})

    monkeypatch.setattr(BuiltInToolExecutor, "_write_file", produce)
    return reference, other_ref


def _messages(content):
    return [{"role": "user", "content": content}]


def _chat_run(response, stream):
    assert response.status_code == 200, response.text
    if stream:
        correlation = next(
            chunk["hecate_correlation"] for chunk in _parse_sse(response.text) if "hecate_correlation" in chunk
        )
    else:
        correlation = response.json()["hecate_correlation"]
    return uuid.UUID(correlation["run_ref"]["id"])


async def _chat_produce(harness, report_entry, reference, *, stream=False):
    agent = harness["agent_id"]
    response = await report_entry.client.post(
        f"/v1/agents/{agent}/chat/completions",
        json={"stream": stream, "messages": _messages("Produce the stock report")},
    )
    run_id = _chat_run(response, stream)
    async with harness["session_factory"]() as db:
        run = await db.get(RunModel, run_id)
        assert run is not None and run.projection["state"] == "succeeded"
        assert any(
            {name: item[name] for name in ("kind", "issuer_domain", "id")} == reference
            for item in run.projection["artifacts"]
        )
    assert len(report_entry.calls) == 1


@pytest.mark.parametrize("stream", [False, True], ids=["sync-producer", "sse-producer"])
async def test_rest_admission_stops_when_chat_artifact_cannot_be_bound(harness, report_entry, artifact_sample, stream):
    """An unbound reference stops submission before claiming the idempotency key."""
    reference, _ = artifact_sample
    await _chat_produce(harness, report_entry, reference, stream=stream)
    reader_id = await _reader(harness, "unreleased artifact reader")
    async with harness["session_factory"]() as db:
        evidence = await db.get(EvidenceModel, uuid.UUID(reference["id"]))
        evidence.provenance = {"source_scopes": ["stock:read"]}
        await db.commit()
    body = {
        "agent_id": str(reader_id),
        "goal": READ,
        "idempotency_key": "heca47-consume-by-id",
        "input": {"messages": _messages(READ), "input_artifact_refs": [reference]},
    }
    result = await report_entry.client.post("/api/tasks", json=body)
    assert result.status_code == 422, result.text
    assert "Artifact authority is unavailable" in result.text

    body["input"]["input_artifact_refs"] = []
    ordinary = await report_entry.client.post("/api/tasks", json=body)
    assert ordinary.status_code == 201, ordinary.text
    task_ref = task_ref_of(ordinary.json()["task_id"])
    assert harness["store"].get_task_input(task_ref)["messages"] == _messages(READ)
    replay = await report_entry.client.post("/api/tasks", json=body)
    assert replay.status_code == 200, replay.text
    assert replay.json()["task_id"] == ordinary.json()["task_id"]
    assert len(report_entry.calls) == 1


async def _reader(harness, name, *, with_tools=False):
    tools = ["list_files"] if with_tools else []
    reader_id = await _add_agent(harness, name, tools=tools)
    async with harness["session_factory"]() as db:
        reader = await db.get(AgentModel, reader_id)
        reader.tools = tools
        reader.model_config_db = {"model": "stub"}
        principal = await db.get(AgentPrincipalModel, reader_id)
        principal.extra_metadata = {
            "task_authorization": {
                "max_grantable_scope": ["stock:read"],
                "source_scopes": ["stock:read"],
                "egress_policy": {},
                "scope_tool_patterns": {},
                "destination_arg_keys": [],
            }
        }
        if tools:
            db.add(
                ToolModel(
                    workspace_id=WS,
                    name="list_files",
                    description="List workspace files",
                    parameters={"type": "object"},
                    source="builtin",
                )
            )
        await db.commit()
    return reader_id


async def _revoke_read_scope(harness, agent_id):
    async with harness["session_factory"]() as db:
        principal = await db.get(AgentPrincipalModel, agent_id)
        authorization = dict(principal.extra_metadata["task_authorization"])
        principal.extra_metadata = {"task_authorization": {**authorization, "source_scopes": []}}
        await db.commit()


@pytest.fixture
def model_requests(harness, monkeypatch):
    monkeypatch.setattr("hecate_runtime.evidence_source._source", workspace_evidence_source(harness["session_factory"]))
    requests = []
    respond = StubReportProvider._response

    def inspect_model(messages, tools):
        if any(message.get("content") == READ for message in messages):
            requests.append(messages)
            return SELECTED if SELECTED in json.dumps(messages) else "No artifact fields", None, None
        return respond(messages, tools)

    monkeypatch.setattr(StubReportProvider, "_response", staticmethod(inspect_model))
    return requests


def _assert_projection(messages, reference):
    supplied = json.dumps(messages)
    assert SELECTED in supplied
    assert all(marker not in supplied for marker in (DISTRACTOR, RAW, reference["id"]))


@pytest.mark.parametrize("stream", [False, True], ids=["chat-sync", "chat-sse"])
async def test_chat_input_keeps_reference_separate_from_model_messages(
    harness, report_entry, artifact_sample, model_requests, stream
):
    """The model receives only the field authorized for the explicitly requested Evidence."""
    reference, _ = artifact_sample
    await _chat_produce(harness, report_entry, reference)
    reader_id = await _reader(harness, "explicit artifact reader", with_tools=True)
    response = await report_entry.client.post(
        f"/v1/agents/{reader_id}/chat/completions",
        json={"messages": _messages(READ), "input_artifact_refs": [reference, reference], "stream": stream},
    )
    _chat_run(response, stream)
    assert SELECTED in response.text
    assert len(report_entry.calls) == 1
    _assert_projection(model_requests, reference)


async def test_explicit_reference_counts_towards_rule_of_two(harness, report_entry, artifact_sample, model_requests):
    """A real registry writer with unrestricted egress cannot consume the protected fields."""
    reference, _ = artifact_sample
    await _chat_produce(harness, report_entry, reference)
    reader = await _reader(harness, "artifact authority donor")
    writer = harness["agent_id"]
    async with harness["session_factory"]() as db:
        donor = await db.get(AgentPrincipalModel, reader)
        principal = await db.get(AgentPrincipalModel, writer)
        principal.extra_metadata = donor.extra_metadata
        await db.commit()
    response = await report_entry.client.post(
        f"/v1/agents/{writer}/chat/completions",
        json={"messages": _messages(READ), "input_artifact_refs": [reference]},
    )
    assert response.status_code == 409, response.text
    assert "skill_governance_blocked" in response.text
    assert model_requests == []
    assert len(report_entry.calls) == 1


@pytest.mark.parametrize("authority_change", [None, "revoke", "release-drift"])
async def test_rest_reads_the_chat_artifact_after_durable_retrieval(
    harness, report_entry, artifact_sample, model_requests, authority_change
):
    """A fresh Worker resolves persisted references under live authorization."""
    reference, other = artifact_sample
    await _chat_produce(harness, report_entry, reference)
    reader_id = await _reader(harness, "durable artifact reader")
    body = {
        "agent_id": str(reader_id),
        "goal": READ,
        "idempotency_key": "heca47-bound-to-id",
        "input": {"messages": _messages(READ), "input_artifact_refs": [reference]},
    }
    response = await report_entry.client.post("/api/tasks", json=body)
    assert response.status_code == 201, response.text
    task = task_ref_of(response.json()["task_id"])
    stored = harness["store"].get_task_input(task)
    assert stored["input_artifact_refs"] == [reference]
    assert reference["id"] not in json.dumps(stored["messages"])
    replay = await report_entry.client.post("/api/tasks", json=body)
    assert replay.status_code == 200, replay.text
    assert replay.json()["task_id"] == task.id
    body["input"]["input_artifact_refs"] = [other]
    conflict = await report_entry.client.post("/api/tasks", json=body)
    assert conflict.status_code == 409, conflict.text
    if authority_change == "revoke":
        await _revoke_read_scope(harness, reader_id)
    elif authority_change == "release-drift":
        async with harness["session_factory"]() as db:
            evidence = await db.get(EvidenceModel, uuid.UUID(reference["id"]))
            evidence.provenance = {**evidence.provenance, "artifact_release_fields": ["quantity", "internal_note"]}
            await db.commit()
    assert await _worker_of(harness).dispatch_once(task)
    record = harness["store"].get_task_state(task)
    if authority_change:
        assert record.lifecycle_state is TaskLifecycleState.FAILED
        assert record.extra["result"]["error_category"] == "artifact_binding_unverified"
        assert "Artifact authority is unavailable" in json.dumps(record.extra)
        assert model_requests == []
    else:
        assert record.lifecycle_state is TaskLifecycleState.SUCCEEDED
        _assert_projection(model_requests, reference)
    assert len(report_entry.calls) == 1


@pytest.mark.parametrize("outbox_first", [False, True], ids=["direct-first", "outbox-first"])
async def test_rest_artifact_has_an_accepted_projection_for_chat(
    harness, report_entry, artifact_sample, model_requests, monkeypatch, outbox_first
):
    """Both terminal owners converge the same trusted references for Chat."""
    from hecate_durable.worker import OutboxRelay

    from hecate.execution.event_relay import PlatformOutboxProjector
    from hecate.execution.task_run_registry import TaskRunRegistry

    reference, _ = artifact_sample
    converge = TaskRunRegistry.converge_terminal_projection
    delayed = []

    async def defer_completion(self, run_id, workspace_id, **kwargs):
        delayed.append((run_id, workspace_id, kwargs))

    result = await report_entry.client.post(
        "/api/tasks",
        json={
            "agent_id": str(harness["agent_id"]),
            "goal": "Produce the stock report",
            "input": {"messages": _messages("Produce the stock report")},
        },
    )
    assert result.status_code == 201, result.text
    task = task_ref_of(result.json()["task_id"])
    with monkeypatch.context() as patch:
        if outbox_first:
            patch.setattr(TaskRunRegistry, "converge_terminal_projection", defer_completion)
        assert await report_entry.worker.dispatch_once(task)
    assert harness["store"].get_task_state(task).lifecycle_state is TaskLifecycleState.SUCCEEDED
    assert len(report_entry.calls) == 1
    assert await report_entry.relay.pump_once() > 0
    if outbox_first:
        [(run_id, workspace_id, terminal)] = delayed
        async with harness["session_factory"]() as db:
            before = (await db.get(RunModel, run_id)).projection
            assert any(item["id"] == reference["id"] for item in before["artifacts"])
            await converge(TaskRunRegistry(db), run_id, workspace_id, **terminal)
            assert (await db.get(RunModel, run_id)).projection == before
            await db.commit()
    store, sessions = harness["store"], harness["session_factory"]
    replay = OutboxRelay(store.session_factory, PlatformOutboxProjector(store, sessions), relay_key="artifact-replay")
    assert await replay.pump_once() > 0
    async with harness["session_factory"]() as db:
        run = await db.scalar(select(RunModel).where(RunModel.task_id == uuid.UUID(task.id)))
        assert run is not None
        references = (run.projection or {}).get("artifacts", [])
    assert any(item["id"] == reference["id"] for item in references)
    reader_id = await _reader(harness, "chat reader of a durable result")
    response = await report_entry.client.post(
        f"/v1/agents/{reader_id}/chat/completions",
        json={"messages": _messages(READ), "input_artifact_refs": [reference]},
    )
    _chat_run(response, False)
    assert SELECTED in response.text
    _assert_projection(model_requests, reference)


@pytest.mark.parametrize("revoke_before", [None, "child", "return"])
async def test_agent_child_retains_the_accepted_reference_outside_prompt_text(
    harness, report_entry, artifact_sample, monkeypatch, revoke_before
):
    """A parent and child can read the same fields across a verified callback."""
    reference, _ = artifact_sample
    await _chat_produce(harness, report_entry, reference)
    import hecate_llm.service as llm_module

    monkeypatch.setattr(settings, "DEEPAGENTS_HARNESS_ENABLED", False)
    provider = _AgentChildLLM(child_text=SELECTED, delegate_input={"task": READ, "input_artifact_refs": [reference]})
    requests = []
    stream = provider.chat_stream

    async def capture(*, messages, **kwargs):
        requests.append(messages)
        async for chunk in stream(messages=messages, **kwargs):
            yield chunk

    monkeypatch.setattr(provider, "chat_stream", capture)
    monkeypatch.setattr(llm_module, "llm_service", provider)
    child_agent = await _reader(harness, "artifact child")
    parent_agent = await _reader(harness, "artifact parent")
    harness = {**harness, "agent_id": parent_agent}
    declaration = _declaration_of(
        harness,
        child_agent,
        input_schema={
            "type": "object",
            "properties": {"task": {"type": "string"}, "input_artifact_refs": {"type": "array"}},
            "required": ["task", "input_artifact_refs"],
            "additionalProperties": False,
        },
    )
    parent = await _submit_parent(harness, declaration)
    worker = _worker_of(harness)
    assert await worker.dispatch_once(parent.task_ref)
    [(child_ref, _)] = _children_of(harness, parent.task_ref)
    child_input = harness["store"].get_task_input(child_ref)
    if revoke_before == "child":
        await _revoke_read_scope(harness, parent_agent)
        original_requests = len(requests)
        assert await worker.dispatch_once(child_ref)
        child_state = harness["store"].get_task_state(child_ref)
        assert child_state.lifecycle_state is TaskLifecycleState.FAILED
        assert child_state.extra["result"]["error_category"] == "artifact_binding_unverified"
        assert len(requests) == original_requests
        assert len(report_entry.calls) == 1
        return
    assert await worker.dispatch_once(child_ref)
    assert harness["store"].get_task_state(child_ref).lifecycle_state is TaskLifecycleState.SUCCEEDED
    if revoke_before == "return":
        await _revoke_read_scope(harness, child_agent)
        original_requests = len(requests)
        assert await worker.dispatch_once(parent.task_ref)
        parent_state = harness["store"].get_task_state(parent.task_ref)
        assert parent_state.lifecycle_state is TaskLifecycleState.FAILED
        assert parent_state.extra["result"]["error_category"] == "artifact_binding_unverified"
        assert len(requests) == original_requests
        assert len(report_entry.calls) == 1
        return
    assert await worker.dispatch_once(parent.task_ref)
    assert harness["store"].get_task_state(parent.task_ref).lifecycle_state is TaskLifecycleState.SUCCEEDED
    assert len(report_entry.calls) == 1
    assert child_input["input_artifact_refs"] == [reference]
    assert reference["id"] not in json.dumps(child_input["messages"])
    child_request = next(
        messages for messages in requests if any(READ in message.get("content", "") for message in messages)
    )
    _assert_projection(child_request, reference)
    callback = harness["store"].list_input_revisions(parent.task_ref)
    assert callback and callback[-1]["content"]["artifact_delivery"] is True
    assert callback[-1]["content"]["content"] is None
    assert all(marker not in json.dumps(callback) for marker in (SELECTED, DISTRACTOR, RAW, reference["id"]))
    assert SELECTED in json.dumps(requests[-1])
    assert all(marker not in json.dumps(requests[-1]) for marker in (DISTRACTOR, RAW))


@pytest.mark.parametrize(
    ("harness_enabled", "mode"),
    [
        *((enabled, mode) for enabled in (False, True) for mode in ("accept", "lose_receipt", "revoked")),
        (True, "checkpoint"),
        (True, "checkpoint_revoked"),
        (True, "account_refused"),
    ],
)
async def test_projected_write_never_replays_the_original_effect(
    harness, report_entry, artifact_sample, monkeypatch, mode, harness_enabled
):
    """Send the selected field through the actual account-bound Gateway to a local receiver."""
    from hecate.models.agent_version import AgentVersionModel
    from hecate.models.tool_policy import ToolPolicyModel
    from tests.scenarios.test_controller_rest_write_account import (
        ACCOUNT_A,
        ACCOUNT_B,
        TOOL,
        _declaration,
        _receivers,
        _register_crm,
    )

    reference, _ = artifact_sample
    await _chat_produce(harness, report_entry, reference)
    writer_id = await _reader(harness, "projected writer")
    monkeypatch.setattr(settings, "DEEPAGENTS_HARNESS_ENABLED", harness_enabled)
    seen = []

    def respond(messages, tools):
        _assert_projection(messages, reference)
        assert {tool["function"]["name"] for tool in tools} == {TOOL}
        seen.append(messages)
        if any(message.get("role") == "tool" for message in messages):
            return "Delivery complete", None, None
        projection = next(
            json.loads(message["content"])["artifact_fields"]
            for message in messages
            if str(message.get("content")).startswith('{"artifact_fields"')
        )
        assert projection == [{"quantity": SELECTED}]
        account = ACCOUNT_B if mode == "account_refused" else ACCOUNT_A
        return None, TOOL, {"account_id": account, "note": projection[0]["quantity"]}

    monkeypatch.setattr(StubReportProvider, "_response", staticmethod(respond))
    checkpoint = mode.startswith("checkpoint")
    async with _receivers("lose_receipt" if mode == "lose_receipt" else "accept") as (receiver,):
        async with harness["session_factory"]() as db:
            target = await _register_crm(db, receiver, workspace_id=WS)
            version = await db.scalar(select(AgentVersionModel).where(AgentVersionModel.agent_id == writer_id))
            version.config_snapshot = {
                **version.config_snapshot,
                "tools": [TOOL],
                "rest_write": _declaration(receiver, target),
            }
            if checkpoint:
                db.add(ToolPolicyModel(workspace_id=WS, tool_pattern=TOOL, rule_action="ask"))
            await db.commit()
        result = await report_entry.client.post(
            "/api/tasks",
            json={
                "agent_id": str(writer_id),
                "goal": "Deliver the authorized quantity",
                "input": {
                    "messages": _messages(READ),
                    "controller_loop": True,
                    "input_artifact_refs": [reference],
                    "approval_wait": checkpoint,
                },
            },
        )
        assert result.status_code == 201, result.text
        task = task_ref_of(result.json()["task_id"])
        if mode == "revoked":
            await _revoke_read_scope(harness, writer_id)
        assert await _worker_of(harness).dispatch_once(task)
        run_ref = harness["store"].run_for_task(task)
        if checkpoint:
            from hecate.contracts.execution.durable import CommandState, ControlCommandKind
            from tests.test_execution.test_agent_child_run import _service_of
            from tests.test_execution.test_approval_wait_park import _binding_of, _decide
            from tests.test_execution.test_unified_entry_cross_surface import OWNER

            waiting = harness["store"].get_task_state(task)
            assert waiting.lifecycle_state is TaskLifecycleState.WAITING_APPROVAL
            assert not receiver.requests
            wait = waiting.extra["wait"]
            approval_ref = wait["contract_ref"]["approval_ref"]
            models_before_resume = len(seen)
            if mode == "checkpoint_revoked":
                await _revoke_read_scope(harness, writer_id)
            await _decide(harness, approval_ref, approved=True, reason="Authorize the exact checkpoint write")
            async with harness["session_factory"]() as db:
                issued = await _service_of(harness, db).issue_command(
                    workspace_id=WS,
                    task_id=uuid.UUID(task.id),
                    kind=ControlCommandKind.RESUME,
                    issuer=str(OWNER),
                    detail_ns={"wait_token": wait["wait_token"]},
                    payload={"approval_ref": approval_ref},
                    payload_schema_ref="test:approval-resume/0",
                )
                assert issued.record.state is CommandState.APPLIED
                await db.commit()
            assert await _worker_of(harness).dispatch_once(task)
            assert harness["store"].run_for_task(task) == run_ref
            if mode == "checkpoint_revoked":
                record = harness["store"].get_task_state(task)
                assert record.lifecycle_state is TaskLifecycleState.FAILED
                assert record.extra["result"]["error_category"] == "artifact_binding_unverified"
                binding = await _binding_of(harness, approval_ref)
                assert binding.consumed_by_invocation_id is None
                assert receiver.requests == [] and len(seen) == models_before_resume
                return
        if mode == "account_refused":
            assert seen and receiver.requests == receiver.writes == []
            return
        if mode == "revoked":
            record = harness["store"].get_task_state(task)
            assert record.lifecycle_state is TaskLifecycleState.FAILED
            assert record.extra["result"]["error_category"] == "artifact_binding_unverified"
            assert seen == receiver.requests == receiver.writes == []
            assert harness["store"].list_run_actions(run_ref) == []
            return
        [action] = harness["store"].list_run_actions(run_ref)
        expected = (
            TaskLifecycleState.RECONCILIATION_REQUIRED if mode == "lose_receipt" else TaskLifecycleState.SUCCEEDED
        )
        assert harness["store"].get_task_state(task).lifecycle_state is expected
        assert action["pending_reconciliation"] is (mode == "lose_receipt")
        assert seen and len(receiver.writes) == len(receiver.requests) == 1
        assert json.loads(receiver.requests[0]["body"]) == {"note": SELECTED}
        await _revoke_read_scope(harness, writer_id)
        assert not await _worker_of(harness).dispatch_once(task)
        assert harness["store"].get_task_state(task).lifecycle_state is expected
        assert len(receiver.requests) == 1
        assert harness["store"].list_run_actions(run_ref) == [action]
