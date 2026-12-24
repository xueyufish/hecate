"""Kill switch across the six public entry surfaces and the approved-wake boundary (M2-T4).

Reuses the real cross-surface stack (HTTP chat sync/SSE, REST task, event,
schedule, Agent child) and the in-process approval park harness: a freeze
refuses every surface before any new Task is registered, and an approved
action stays parked while frozen, resuming exactly once after release.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from hecate.contracts.execution.durable import TaskLifecycleState
from hecate.execution.approval_decision import ApprovalResumeRecovery
from hecate.execution.kill_switch import KillSwitchService
from hecate.execution.scheduling.executors import AgentExecutor
from hecate.execution.task_control import KillSwitchRefusedError, task_ref_of
from hecate.models.user import UserModel
from hecate.models.workspace_member import WorkspaceMemberModel, WorkspaceRole
from tests.test_channel.test_chat_engine_g3_entry import _parse_sse
from tests.test_execution.conftest import HARNESS_WS as WS
from tests.test_execution.test_agent_child_run import _add_agent, _children_of, _declaration_of, _submit_parent
from tests.test_execution.test_approval_wait_park import WS as PARK_WS
from tests.test_execution.test_approval_wait_park import (
    _decide,
    _issue_resume,
    _parked_task,
    _task_result,
    _wait_for_state,
)
from tests.test_execution.test_approval_wait_park import (
    harness as _park_harness,
)
from tests.test_execution.test_unified_entry_cross_surface import (  # noqa: F401 — shared real-stack fixture
    ARGS,
    PROMPT,
    TOOL,
    report_entry,
)

# The in-process approval-park harness, re-exported under a module-local name so
# pytest registers it for the approved-wake drill below.
park_harness = _park_harness

ADMIN = uuid.UUID("00000000-0000-0000-0000-000000000b01")
DECIDER = uuid.UUID("00000000-0000-0000-0000-000000000b02")
MESSAGES = [{"role": "user", "content": PROMPT}]


async def _admin(harness, user: uuid.UUID, workspace_id: uuid.UUID = WS) -> None:
    """An active user with a persisted workspace ADMIN membership."""

    async with harness["session_factory"]() as db:
        db.add(UserModel(id=user, email=f"{user.hex}@example.com", hashed_password=user.hex))
        db.add(WorkspaceMemberModel(user_id=user, workspace_id=workspace_id, role=WorkspaceRole.ADMIN))
        await db.commit()


async def _freeze(harness, scope: str, operation_id: str, **ids):
    async with harness["session_factory"]() as db:
        return await KillSwitchService(db).activate(
            workspace_id=WS, actor_id=ADMIN, scope=scope, reason="incident", operation_id=operation_id, **ids
        )


async def _release(harness, scope: str, operation_id: str, **ids):
    async with harness["session_factory"]() as db:
        return await KillSwitchService(db).release(
            workspace_id=WS, actor_id=ADMIN, scope=scope, reason="contained", operation_id=operation_id, **ids
        )


async def _task_rows(harness) -> int:
    from sqlalchemy import func, select

    from hecate.models.task import TaskModel

    async with harness["session_factory"]() as db:
        return (await db.execute(select(func.count()).select_from(TaskModel))).scalar_one()


async def _schedule_fire(harness, when: datetime) -> dict:
    return await AgentExecutor().execute(
        uuid.uuid4(), {"message": PROMPT}, agent_id=harness["agent_id"], workspace_id=WS, triggered_at=when
    )


def _rest_body(key: str | None) -> dict:
    body = {
        "goal": PROMPT,
        "agent_id": "resolved-by-caller",
        "input": {"messages": MESSAGES, "controller_loop": True, "controller": {"max_turns": 8}},
    }
    if key:
        body["idempotency_key"] = key
    return body


async def test_interactive_registration_race(harness, report_entry, monkeypatch):  # noqa: F811
    """A freeze committed after preflight must prevent registration and execution."""
    from hecate.execution.entry_service import EntryExecutionService

    await _admin(harness, ADMIN)
    before = await _task_rows(harness)
    correlate = EntryExecutionService._correlate

    async def freeze_before_registration(self, *args, **kwargs):
        await _freeze(harness, "workspace", "race-chat")
        return await correlate(self, *args, **kwargs)

    monkeypatch.setattr(EntryExecutionService, "_correlate", freeze_before_registration)
    response = await report_entry.client.post(
        f"/v1/agents/{harness['agent_id']}/chat/completions", json={"messages": MESSAGES, "stream": False}
    )
    assert await _task_rows(harness) == before
    assert response.status_code == 409 and response.json()["error"]["reason_category"] == "kill_switch_frozen"
    assert report_entry.calls == []


@pytest.mark.parametrize("surface", ["chat_sync", "chat_sse", "rest", "schedule", "event", "child"])
async def test_freeze_refuses_every_entry_surface_and_release_admits_again(
    harness,
    report_entry,  # noqa: F811 — imported fixture
    surface,
):
    """K04/K06: no surface creates a task under a freeze; after release every surface works again."""
    client, worker, calls = report_entry.client, report_entry.worker, report_entry.calls
    store = harness["store"]
    await _admin(harness, ADMIN)
    if surface == "child":
        # The parent is admitted before the freeze; only the Child Run is refused.
        target_id = await _add_agent(harness, "frozen-worker", tools=[TOOL])
        declaration = _declaration_of(harness, target_id, allowed_tools=[TOOL])
        parent = await _submit_parent(harness, declaration, messages=MESSAGES)
        await _freeze(harness, "agent", "op-target", agent_id=target_id)
        assert await worker.dispatch_once(parent.task_ref)
        assert _children_of(harness, parent.task_ref) == []
        run_ref = await asyncio.to_thread(store.run_for_task, parent.task_ref)
        actions = await asyncio.to_thread(store.list_run_actions, run_ref)
        delegated = [a for a in actions if (a.get("intent") or {}).get("action_name") == "delegate_agent"]
        assert len(delegated) == 1
        refusal = json.dumps(delegated[0].get("result_payload"))
        assert "agent_child_refused" in refusal and "kill_switch_agent" in refusal
        assert calls == []
        assert await _task_rows(harness) == 1
        await _release(harness, "agent", "rel-target", agent_id=target_id)
        fresh = await _submit_parent(harness, declaration, messages=MESSAGES)
        assert await worker.dispatch_once(fresh.task_ref)
        assert len(_children_of(harness, fresh.task_ref)) == 1
        return

    before = await _task_rows(harness)
    await _freeze(harness, "workspace", "op-ws")
    if surface.startswith("chat_"):
        response = await client.post(
            f"/v1/agents/{harness['agent_id']}/chat/completions",
            json={"messages": MESSAGES, "stream": surface == "chat_sse"},
        )
        if surface == "chat_sse":
            assert response.status_code == 200, response.text
            frames = _parse_sse(response.text)
            errors = [frame["error"] for frame in frames if "error" in frame]
            assert len(errors) == 1 and errors[0]["reason_category"] == "kill_switch_frozen", frames
            assert "kill_switch_workspace" in errors[0]["detail"]
            assert not [frame for frame in frames if "hecate_correlation" in frame]
            assert "data: [DONE]" in response.text
        else:
            assert response.status_code == 409, response.text
            payload = response.json()
            assert payload["error"]["reason_category"] == "kill_switch_frozen"
            assert "kill_switch_workspace" in payload["error"]["detail"]
            assert "hecate_correlation" not in payload and "correlation" not in payload
    elif surface == "schedule":
        fired = await _schedule_fire(harness, datetime.now(UTC))
        assert fired["status"] == "failed" and fired["frozen"] is True
        assert fired["reason"] == "kill_switch_workspace" and "admission_blocked" not in fired
    else:
        body = _rest_body(None if surface == "event" else "frozen-request")
        body["agent_id"] = str(harness["agent_id"])
        path = "/api/tasks"
        if surface == "event":
            path += "/events"
            body.update(source="stock-report", event_id="frozen-stock")
        response = await client.post(path, json=body)
        assert response.status_code == 423, response.text
        error = response.json()["detail"]["error"]
        assert error["code"] == "KILL_SWITCH_REFUSED" and error["details"]["reason"] == "kill_switch_workspace"
    assert calls == []
    assert await _task_rows(harness) == before

    # Release: the same surface is admitted again and runs the write once.
    await _release(harness, "workspace", "rel-ws")
    if surface.startswith("chat_"):
        # Chat executes inside the request (correlation only); no worker dispatch.
        response = await client.post(
            f"/v1/agents/{harness['agent_id']}/chat/completions",
            json={"messages": MESSAGES, "stream": surface == "chat_sse"},
        )
        assert response.status_code == 200, response.text
        correlation = (
            next(frame["hecate_correlation"] for frame in _parse_sse(response.text) if "hecate_correlation" in frame)
            if surface == "chat_sse"
            else response.json()["hecate_correlation"]
        )
        assert correlation["status"] == "registered"
        assert "kill_switch_frozen" not in response.text
    else:
        if surface == "schedule":
            fired = await _schedule_fire(harness, datetime.now(UTC))
            assert fired["status"] == "queued"
            task_ref = task_ref_of(uuid.UUID(fired["durable"]["task_ref"].split("/")[-1]))
        else:
            body = _rest_body(None if surface == "event" else "released-request")
            body["agent_id"] = str(harness["agent_id"])
            path = "/api/tasks"
            if surface == "event":
                path += "/events"
                body.update(source="stock-report", event_id="released-stock")
            response = await client.post(path, json=body)
            assert response.status_code == 201, response.text
            task_ref = task_ref_of(uuid.UUID(response.json()["task_id"]))
        assert await worker.dispatch_once(task_ref)
        state = await asyncio.to_thread(store.get_task_state, task_ref)
        assert state.lifecycle_state is TaskLifecycleState.SUCCEEDED, state.extra
    assert calls == [ARGS]


async def test_approved_action_is_held_while_frozen_and_resumes_once(park_harness):  # noqa: F811 — imported fixture
    """K07: an approved wake is refused while frozen (nothing recorded) and resumes exactly once after release."""
    harness = park_harness
    # A second administrator decides; the parking owner may not approve their own task.
    async with harness["session_factory"]() as db:
        db.add(UserModel(id=DECIDER, email="decider@example.com", hashed_password=DECIDER.hex))
        db.add(WorkspaceMemberModel(user_id=DECIDER, workspace_id=PARK_WS, role=WorkspaceRole.ADMIN))
        await db.commit()
    task_uuid, t_ref, detail, worker, stub = await _parked_task(harness)
    wait = detail["wait"]
    ref = wait["contract_ref"]["approval_ref"]
    token = wait["wait_token"]
    park_calls = len(stub.calls)

    async with harness["session_factory"]() as db:
        receipt = await KillSwitchService(db).activate(
            workspace_id=PARK_WS,
            actor_id=DECIDER,
            scope="agent",
            reason="incident",
            operation_id="op-park",
            agent_id=harness["agent_id"],
        )
    assert receipt.outcome == "activated"

    # A raw wake of the frozen task is refused: no command, no consumed token.
    with pytest.raises(KillSwitchRefusedError):
        await _issue_resume(harness, task_uuid, token, worker, payload={"approval_ref": ref})
    state = await asyncio.to_thread(harness["store"].get_task_state, t_ref)
    assert state.lifecycle_state is TaskLifecycleState.WAITING_APPROVAL
    assert state.extra["wait"]["consumed"] is False
    assert len(stub.calls) == park_calls

    # A recorded approval whose resume phase never committed — the durable
    # state ``submit_decision`` leaves when its resume is refused — is healed
    # by the named recovery consumer. While frozen the consumer is held too:
    # it neither records a command nor consumes the token.
    await _decide(harness, ref, approved=True, reason="approved")
    from hecate.models.approval import ApprovalDecisionModel

    async with harness["session_factory"]() as db:
        db.add(
            ApprovalDecisionModel(
                operation_id="op-decide-1",
                approval_ref=ref,
                task_id=task_uuid,
                workspace_id=PARK_WS,
                decision="approve",
                reason="approved",
                decided_by=str(DECIDER),
                request_digest="d" * 64,
                wait_token=token,
                expected_revision=state.revision,
                resume_command_id=None,
            )
        )
        await db.commit()
    recovery = ApprovalResumeRecovery(harness["suite"].store, harness["session_factory"], worker=worker)
    assert await recovery.resume_once() == 0
    state = await asyncio.to_thread(harness["store"].get_task_state, t_ref)
    assert state.lifecycle_state is TaskLifecycleState.WAITING_APPROVAL
    assert state.extra["wait"]["consumed"] is False
    assert len(stub.calls) == park_calls
    async with harness["session_factory"]() as db:
        row = await db.scalar(select(ApprovalDecisionModel).where(ApprovalDecisionModel.operation_id == "op-decide-1"))
        assert row is not None and row.resume_command_id is None

    # Release: recovery completes the resume and the approved action runs exactly once.
    async with harness["session_factory"]() as db:
        released = await KillSwitchService(db).release(
            workspace_id=PARK_WS,
            actor_id=DECIDER,
            scope="agent",
            reason="contained",
            operation_id="rel-park",
            agent_id=harness["agent_id"],
        )
    assert released.outcome == "released"
    assert await recovery.resume_once() == 1
    # A bound worker makes the resume requeue only; drive the re-dispatch like
    # the worker's own cycle would. The approved action runs exactly once.
    assert await worker.dispatch_once(t_ref)
    assert await _wait_for_state(harness, t_ref, "succeeded") == "succeeded"
    assert (await _task_result(harness, t_ref))["content"] == "ticket created after approval"
    assert len(stub.calls) == park_calls + 1
    assert await recovery.resume_once() == 0  # the resume is recorded; nothing re-runs
