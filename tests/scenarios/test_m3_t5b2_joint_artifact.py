"""REST-produced Artifact read through Chat is re-judged after the reader's authorization narrows (JD10)."""

from __future__ import annotations

from hecate.contracts.execution.durable import TaskLifecycleState
from hecate.execution.task_control import task_ref_of
from scripts.m3_t5b2.report import record_joint
from tests.test_execution.conftest import HARNESS_WS as WS
from tests.test_execution.conftest import harness as harness
from tests.test_execution.test_agent_child_run import _worker_of
from tests.test_execution.test_m2_t5_r1_artifact_transport import (
    READ,
    SELECTED,
    _assert_projection,
    _chat_run,
    _messages,
    _reader,
    _revoke_read_scope,
)
from tests.test_execution.test_m2_t5_r1_artifact_transport import (
    artifact_sample as artifact_sample,
)
from tests.test_execution.test_m2_t5_r1_artifact_transport import (
    model_requests as model_requests,
)
from tests.test_execution.test_unified_entry_cross_surface import (
    report_entry as report_entry,
)


async def test_rest_artifact_chat_read_rejudged_after_revocation(
    harness, report_entry, artifact_sample, model_requests
):
    """The same Artifact is readable while authorized and refused through Chat once the scope is gone."""
    reference, _ = artifact_sample
    produced = await report_entry.client.post(
        "/api/tasks",
        json={
            "agent_id": str(harness["agent_id"]),
            "goal": "Produce the stock report",
            "input": {"messages": _messages("Produce the stock report")},
        },
    )
    assert produced.status_code == 201, produced.text
    task = task_ref_of(produced.json()["task_id"])
    assert await _worker_of(harness).dispatch_once(task)
    assert harness["store"].get_task_state(task).lifecycle_state is TaskLifecycleState.SUCCEEDED
    await report_entry.relay.pump_once()
    reader_id = await _reader(harness, "chat reader of a REST result")
    parameters = {"messages": _messages(READ), "input_artifact_refs": [reference]}
    allowed = await report_entry.client.post(f"/v1/agents/{reader_id}/chat/completions", json=parameters)
    _chat_run(allowed, False)
    assert SELECTED in allowed.text
    _assert_projection(model_requests, reference)
    await _revoke_read_scope(harness, reader_id)
    requests_before = len(model_requests)
    denied = await report_entry.client.post(f"/v1/agents/{reader_id}/chat/completions", json=parameters)
    assert denied.status_code == 409 and "artifact_binding_unverified" in denied.text
    assert SELECTED not in denied.text and len(model_requests) == requests_before
    record_joint(
        "JD10",
        tenant=str(WS),
        produced_by="rest",
        read_surface="chat",
        allowed_before=1,
        denied_after=1,
        model_requests_added=0,
    )
