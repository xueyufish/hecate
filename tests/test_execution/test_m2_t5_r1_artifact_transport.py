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


class ArtifactTransportPendingError(AssertionError):
    """The positive control ran, but the host did not transport the same reference."""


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
            provenance={"source_scopes": ["stock:read"]},
        )
        distractor = EvidenceModel(
            session_id=uuid.uuid4(),
            workspace_id=WS,
            tool_name="stock",
            normalized_content={"quantity": DISTRACTOR},
            raw_content=DISTRACTOR,
            provenance={"source_scopes": ["stock:read"]},
        )
        db.add_all([selected, distractor])
        await db.commit()

    reference = {"kind": "artifact", "issuer_domain": "hecate", "id": str(selected.id)}

    async def produce(self, args):
        report_entry.calls.append(dict(args))
        return json.dumps({"message": RESULT, "declared_artifacts": [reference]})

    monkeypatch.setattr(BuiltInToolExecutor, "_write_file", produce)
    return reference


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
    await _chat_produce(harness, report_entry, artifact_sample, stream=stream)
    body = {
        "agent_id": str(harness["agent_id"]),
        "goal": READ,
        "idempotency_key": "heca47-consume-by-id",
        "input": {"messages": _messages(READ), "input_artifact_refs": [artifact_sample]},
    }
    result = await report_entry.client.post("/api/tasks", json=body)
    assert result.status_code == 422, result.text
    assert "input_artifact_refs cannot be bound by durable submission" in result.text

    body["input"]["input_artifact_refs"] = []
    ordinary = await report_entry.client.post("/api/tasks", json=body)
    assert ordinary.status_code == 201, ordinary.text
    task_ref = task_ref_of(ordinary.json()["task_id"])
    assert harness["store"].get_task_input(task_ref)["messages"] == _messages(READ)
    replay = await report_entry.client.post("/api/tasks", json=body)
    assert replay.status_code == 200, replay.text
    assert replay.json()["task_id"] == ordinary.json()["task_id"]
    assert len(report_entry.calls) == 1


@pytest.mark.parametrize("stream", [False, True], ids=["chat-sync", "chat-sse"])
@pytest.mark.xfail(
    strict=True, raises=ArtifactTransportPendingError, reason="Agent Chat adapter drops the structured artifact input"
)
async def test_chat_input_keeps_reference_separate_from_model_messages(
    harness, report_entry, artifact_sample, monkeypatch, stream
):
    """A second Chat request must resolve the accepted reference, never rely on prompt text."""
    await _chat_produce(harness, report_entry, artifact_sample)
    reader_id = await _add_agent(harness, "explicit artifact reader", tools=["list_files"])
    async with harness["session_factory"]() as db:
        reader = await db.get(AgentModel, reader_id)
        reader.tools = ["list_files"]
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
    monkeypatch.setattr("hecate_runtime.evidence_source._source", workspace_evidence_source(harness["session_factory"]))
    requests = []
    respond = StubReportProvider._response

    def inspect_model(messages, tools):
        if any(message.get("content") == READ for message in messages):
            requests.append(messages)
            return "Read attempt complete", None, None
        return respond(messages, tools)

    monkeypatch.setattr(StubReportProvider, "_response", staticmethod(inspect_model))
    response = await report_entry.client.post(
        f"/v1/agents/{reader_id}/chat/completions",
        json={"messages": _messages(READ), "input_artifact_refs": [artifact_sample], "stream": stream},
    )
    _chat_run(response, stream)
    assert requests and len(report_entry.calls) == 1
    supplied = json.dumps(requests)
    assert DISTRACTOR not in supplied and RAW not in supplied
    if SELECTED not in supplied:
        raise ArtifactTransportPendingError("Agent Chat dropped input_artifact_refs before authorized model assembly")


@pytest.mark.xfail(
    strict=True,
    raises=ArtifactTransportPendingError,
    reason="durable REST terminal projection drops the accepted reference",
)
async def test_rest_artifact_has_an_accepted_projection_for_chat(harness, report_entry, artifact_sample, monkeypatch):
    """The REST producer must expose the same accepted ID to a later authorized Chat request."""
    monkeypatch.setattr(settings, "DEEPAGENTS_HARNESS_ENABLED", False)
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
    assert await report_entry.worker.dispatch_once(task)
    assert harness["store"].get_task_state(task).lifecycle_state is TaskLifecycleState.SUCCEEDED
    assert len(report_entry.calls) == 1
    async with harness["session_factory"]() as db:
        run = await db.scalar(select(RunModel).where(RunModel.task_id == uuid.UUID(task.id)))
        assert run is not None
        references = (run.projection or {}).get("artifacts", [])
    if not any(item["id"] == artifact_sample["id"] for item in references):
        raise ArtifactTransportPendingError("durable REST execution did not project its accepted Evidence ID")


@pytest.mark.xfail(
    strict=True, raises=ArtifactTransportPendingError, reason="Agent child serializes the reference into model messages"
)
async def test_agent_child_retains_the_accepted_reference_outside_prompt_text(
    harness, report_entry, artifact_sample, monkeypatch
):
    """A durable parent delegation binds the same reference as data, outside child chat history."""
    await _chat_produce(harness, report_entry, artifact_sample)
    import hecate_llm.service as llm_module

    monkeypatch.setattr(settings, "DEEPAGENTS_HARNESS_ENABLED", False)
    provider = _AgentChildLLM(delegate_input={"task": READ, "input_artifact_refs": [artifact_sample]})
    monkeypatch.setattr(llm_module, "llm_service", provider)
    child_agent = await _add_agent(harness, "artifact child")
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
    assert await worker.dispatch_once(child_ref)
    assert harness["store"].get_task_state(child_ref).lifecycle_state is TaskLifecycleState.SUCCEEDED
    assert await worker.dispatch_once(parent.task_ref)
    assert harness["store"].get_task_state(parent.task_ref).lifecycle_state is TaskLifecycleState.SUCCEEDED
    assert len(report_entry.calls) == 1
    if child_input.get("input_artifact_refs") != [artifact_sample]:
        raise ArtifactTransportPendingError("Agent child placed the reference only in serialized model input")
    assert artifact_sample["id"] not in json.dumps(child_input["messages"])
