"""Attended-edge production lifecycle and callback integration evidence."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from hecate_durable.contracts.durable import canonical_request_digest

from hecate.contracts.execution.durable import CommandState, ControlCommandKind, TaskLifecycleState
from hecate.execution.input_wait_expiration import InputWaitExpirer
from hecate.execution.task_control import TaskControlNotFoundError
from hecate.execution.task_dispatcher import PlatformTaskDispatcher
from tests.test_execution.test_fixed_process import (
    OWNER,
    WS,
    _install_port,
    _register,
    _service,
    _submit_fixed,
    _wait_for_state,
)
from tests.test_execution.test_fixed_process import harness as harness


async def _park_edge(harness, monkeypatch):
    port = _install_port(monkeypatch)
    deadline = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
    name = f"attended-{uuid.uuid4().hex}"

    async def handler(inputs, context):
        result = await context.await_attended_edge(
            step_id="service-review",
            request_id="request-one",
            subject=str(OWNER),
            result_schema={"type": "object", "required": ["approved"], "properties": {"approved": {"type": "boolean"}}},
            deadline=deadline,
        )
        return {"status": result["status"], "content": "reviewed"}

    binding = _register(name, 1, handler)
    task_id, task_ref, worker = await _submit_fixed(
        harness, handler={"name": name, "version": 1, "digest": binding.digest}
    )
    parked = await _wait_for_state(harness, task_ref, "waiting_input", "failed", worker=worker)
    assert parked.lifecycle_state is TaskLifecycleState.WAITING_INPUT
    wait = parked.extra["wait"]
    assert wait["contract_ref"]["kind"] == "attended_edge_wait"
    assert wait["wait_expires_at"] == deadline
    run = harness["store"].run_for_task(task_ref)
    result = {
        "request_id": "request-one",
        "step_id": "service-review",
        "run_ref": run.to_dict(),
        "status": "succeeded",
        "result_ref": "evidence:review",
        "result": {"approved": True},
        "result_digest": canonical_request_digest({"result": {"approved": True}}),
    }
    return task_id, task_ref, worker, parked, result, run, port


async def test_attended_edge_restarts_and_validates_callback_once(harness, monkeypatch):
    await _exercise_attended_edge_restart(harness, monkeypatch)


async def _exercise_attended_edge_restart(harness, monkeypatch):
    task_id, task_ref, worker, parked, result, original_run, port = await _park_edge(harness, monkeypatch)
    wait = parked.extra["wait"]

    async def callback(
        command_id, *, subject=str(OWNER), payload=result, revision=parked.revision, token=wait["wait_token"]
    ):
        async with harness["session_factory"]() as db:
            return await _service(harness, db, worker=worker).submit_attended_edge_result(
                workspace_id=WS,
                task_id=task_id,
                subject=subject,
                command_id=command_id,
                wait_token=token,
                expected_revision=revision,
                payload=payload,
            )

    assert (await callback("bad-subject", subject=str(uuid.uuid4()))).record.state is CommandState.REJECTED
    assert (await callback("bad-token", token="expired-token")).record.state is CommandState.REJECTED
    assert (await callback("stale", revision=parked.revision - 1)).record.state is CommandState.REJECTED
    assert (
        await callback("bad-digest", payload={**result, "result_digest": "tampered"})
    ).record.state is CommandState.REJECTED
    async with harness["session_factory"]() as db:
        generic = await _service(harness, db, worker=worker).issue_command(
            workspace_id=WS,
            task_id=task_id,
            kind=ControlCommandKind.PROVIDE_INPUT,
            issuer=str(OWNER),
            detail_ns={"wait_token": wait["wait_token"]},
        )
        assert generic.record.state is CommandState.REJECTED
        with pytest.raises(TaskControlNotFoundError):
            await _service(harness, db, worker=worker).submit_attended_edge_result(
                workspace_id=uuid.uuid4(),
                task_id=task_id,
                subject=str(OWNER),
                command_id="foreign",
                wait_token=wait["wait_token"],
                expected_revision=parked.revision,
                payload=result,
            )
    assert harness["store"].get_task_state(task_ref).revision == parked.revision
    assert (await callback("confirmed")).record.state is CommandState.APPLIED

    # A fresh worker and dispatcher resume from the consumed durable request.
    from hecate_durable.worker import DurableWorker

    worker2 = DurableWorker(
        harness["store"],
        PlatformTaskDispatcher(harness["store"], harness["session_factory"]),
        leases=harness["store"].leases,
    )
    complete = await _wait_for_state(harness, task_ref, "succeeded", "failed", worker=worker2)
    assert complete.lifecycle_state is TaskLifecycleState.SUCCEEDED
    assert harness["store"].run_for_task(task_ref) == original_run
    assert (await callback("confirmed")).record.state is CommandState.APPLIED
    assert (await callback("new-command")).record.state is CommandState.REJECTED
    assert port.writes == []


async def test_attended_edge_expiry_consumes_token(harness, monkeypatch):
    await _exercise_attended_edge_expiry(harness, monkeypatch)


async def _exercise_attended_edge_expiry(harness, monkeypatch):
    _, task_ref, _, parked, _, _, _ = await _park_edge(harness, monkeypatch)
    expiry = datetime.fromisoformat(parked.extra["wait"]["wait_expires_at"])
    expirer = InputWaitExpirer(
        harness["store"], harness["session_factory"], clock=lambda: expiry + timedelta(seconds=1)
    )
    assert await expirer.expire_once() == 1
    record = harness["store"].get_task_state(task_ref)
    assert record.lifecycle_state is TaskLifecycleState.FAILED
    assert record.extra["wait"]["consumed"] is True
    assert record.extra["result"]["error_category"] == "attended_edge_wait_expired"
    assert await expirer.expire_once() == 0


async def test_attended_edge_concurrent_results_consume_wait_once(harness, monkeypatch):
    await _exercise_attended_edge_concurrency(harness, monkeypatch)


async def _exercise_attended_edge_concurrency(harness, monkeypatch):
    task_id, task_ref, worker, parked, result, original_run, _ = await _park_edge(harness, monkeypatch)

    async def callback(command_id):
        async with harness["session_factory"]() as db:
            return await _service(harness, db, worker=worker).submit_attended_edge_result(
                workspace_id=WS,
                task_id=task_id,
                subject=str(OWNER),
                command_id=command_id,
                wait_token=parked.extra["wait"]["wait_token"],
                expected_revision=parked.revision,
                payload=result,
            )

    first, second = await asyncio.gather(callback("race-one"), callback("race-two"))
    assert sorted([first.record.state.value, second.record.state.value]) == ["applied", "rejected"]
    done = await _wait_for_state(harness, task_ref, "succeeded", "failed", worker=worker)
    assert done.lifecycle_state is TaskLifecycleState.SUCCEEDED
    assert harness["store"].run_for_task(task_ref) == original_run


async def test_attended_edge_failure_result_remains_failure(harness, monkeypatch):
    await _exercise_attended_edge_failure(harness, monkeypatch)


async def _exercise_attended_edge_failure(harness, monkeypatch):
    task_id, task_ref, worker, parked, result, _, port = await _park_edge(harness, monkeypatch)
    failed = {"error": "external review refused"}
    payload = {
        **result,
        "status": "failed",
        "result": failed,
        "result_digest": canonical_request_digest({"result": failed}),
    }
    async with harness["session_factory"]() as db:
        issued = await _service(harness, db, worker=worker).submit_attended_edge_result(
            workspace_id=WS,
            task_id=task_id,
            subject=str(OWNER),
            command_id="review-failure",
            wait_token=parked.extra["wait"]["wait_token"],
            expected_revision=parked.revision,
            payload=payload,
        )
    assert issued.record.state is CommandState.APPLIED
    done = await _wait_for_state(harness, task_ref, "succeeded", "failed", worker=worker)
    assert done.lifecycle_state is TaskLifecycleState.FAILED
    assert port.writes == []


async def test_attended_edge_cancelled_wait_cannot_be_woken(harness, monkeypatch):
    await _exercise_attended_edge_cancellation(harness, monkeypatch)


async def _exercise_attended_edge_cancellation(harness, monkeypatch):
    task_id, task_ref, worker, parked, result, _, port = await _park_edge(harness, monkeypatch)
    async with harness["session_factory"]() as db:
        service = _service(harness, db, worker=worker)
        cancelled = await service.issue_command(
            workspace_id=WS,
            task_id=task_id,
            issuer=str(OWNER),
            kind=ControlCommandKind.CANCEL,
        )
        assert cancelled.record.state is CommandState.APPLIED
        refused = await service.submit_attended_edge_result(
            workspace_id=WS,
            task_id=task_id,
            subject=str(OWNER),
            command_id="after-cancel",
            wait_token=parked.extra["wait"]["wait_token"],
            expected_revision=parked.revision,
            payload=result,
        )
        assert refused.record.state is CommandState.REJECTED
    assert harness["store"].get_task_state(task_ref).lifecycle_state is TaskLifecycleState.CANCELLED
    assert port.writes == []


async def test_event_and_attended_edge_http_access_boundary(harness, monkeypatch):
    await _exercise_attended_edge_http_boundary(harness, monkeypatch)


async def _exercise_attended_edge_http_boundary(harness, monkeypatch):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from sqlalchemy import select

    from hecate.channel.api.tasks import get_task_control_service, router
    from hecate.core.auth_context import AuthContext
    from hecate.core.deps_workspace import get_auth_context
    from hecate.models.task import TaskModel
    from hecate.models.workspace_member import WorkspaceRole
    from tests.test_execution.test_fixed_process import ORG

    task_id, task_ref, worker, parked, result, _, _ = await _park_edge(harness, monkeypatch)
    ctx = AuthContext(
        user_id=OWNER, org_id=ORG, workspace_id=WS, role=WorkspaceRole.EDITOR, auth_method="jwt", api_key_scope=None
    )
    current = [ctx]
    app = FastAPI()
    app.include_router(router, prefix="/api")
    app.dependency_overrides[get_auth_context] = lambda: current[0]

    async def service_override():
        async with harness["session_factory"]() as db:
            yield _service(harness, db, worker=worker)

    app.dependency_overrides[get_task_control_service] = service_override
    edge = {
        **result,
        "command_id": "http",
        "wait_token": parked.extra["wait"]["wait_token"],
        "expected_revision": parked.revision,
    }
    event = {
        "source": "external",
        "event_id": "unknown",
        "goal": "inventory",
        "agent_id": str(harness["agent_id"]),
        "input": {"messages": [{"role": "user", "content": "check"}]},
    }
    path = f"/api/tasks/{task_id}/attended-edge-result"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for denied in (
            replace(ctx, role=WorkspaceRole.VIEWER),
            replace(ctx, role=None),
            replace(ctx, workspace_id=None),
            replace(ctx, api_key_scope="system"),
        ):
            current[0] = denied
            assert (await client.post(path, json=edge)).status_code == 403
            assert (await client.post("/api/tasks/events", json=event)).status_code == 403
        current[0] = replace(ctx, workspace_id=uuid.uuid4())
        assert (await client.post(path, json=edge)).status_code == 404
        assert (await client.post("/api/tasks/events", json=event)).status_code == 404
        current[0] = replace(ctx, user_id=uuid.uuid4())
        assert (await client.post(path, json={**edge, "subject": str(OWNER)})).status_code == 422
        assert (await client.post("/api/tasks/events", json={**event, "user_id": str(OWNER)})).status_code == 422
        refused = await client.post(path, json=edge)
        assert refused.status_code == 201
        assert refused.json()["state"] == "rejected"
        assert harness["store"].get_task_state(task_ref).revision == parked.revision
        current[0] = ctx
        accepted = await client.post(path, json={**edge, "command_id": "accepted-http"})
        assert accepted.status_code == 201 and accepted.json()["state"] == "applied"
    completed = await _wait_for_state(harness, task_ref, "succeeded", "failed", worker=worker)
    assert completed.lifecycle_state is TaskLifecycleState.SUCCEEDED
    async with harness["session_factory"]() as db:
        assert len((await db.scalars(select(TaskModel))).all()) == 1


async def test_attended_edge_cancel_during_handler_before_park(harness, monkeypatch) -> None:
    """A requested cancel wins before the running handler can park."""
    from hecate.models.run import RunModel

    port = _install_port(monkeypatch)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def handler(inputs, context):
        entered.set()
        await release.wait()
        result = await context.await_attended_edge(
            step_id="step",
            request_id="edge",
            subject=str(OWNER),
            result_schema={"type": "object"},
            deadline=(datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
        )
        return {"status": result["status"], "content": "reviewed"}

    name = f"edge-cancel-running-{uuid.uuid4().hex}"
    binding = _register(name, 1, handler)
    task_id, task_ref, worker = await _submit_fixed(
        harness, handler={"name": name, "version": 1, "digest": binding.digest}
    )
    claim = asyncio.create_task(worker.dispatch_once(task_ref))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        async with harness["session_factory"]() as db:
            cancel = await _service(harness, db, worker=worker).issue_command(
                workspace_id=WS, task_id=task_id, kind=ControlCommandKind.CANCEL, issuer=str(OWNER)
            )
        assert cancel.record.state is CommandState.REQUESTED
    finally:
        release.set()
        assert await asyncio.wait_for(claim, timeout=10)
    store = harness["store"]
    state = store.get_task_state(task_ref)
    assert state.lifecycle_state is TaskLifecycleState.CANCELLED
    assert not state.extra.get("wait")
    assert state.extra["result"]["error_category"] == "cancelled"
    assert store.get(cancel.record.command_id).state is CommandState.APPLIED
    assert not await worker.dispatch_once(task_ref)
    run_ref = store.run_for_task(task_ref)
    async with harness["session_factory"]() as db:
        run = await db.get(RunModel, uuid.UUID(run_ref.id))
        assert run.projection["state"] == TaskLifecycleState.CANCELLED.value
    assert port.writes == []


async def test_attended_edge_deadline_elapsed_before_first_park(harness, monkeypatch) -> None:
    """An elapsed absolute edge deadline is a terminal failure without retries."""
    from hecate.models.run import RunModel

    port = _install_port(monkeypatch)
    expiry = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()

    async def handler(inputs, context):
        result = await context.await_attended_edge(
            step_id="step",
            request_id="edge",
            subject=str(OWNER),
            result_schema={"type": "object"},
            deadline=expiry,
        )
        return {"status": result["status"], "content": "reviewed"}

    name = f"edge-expired-before-park-{uuid.uuid4().hex}"
    binding = _register(name, 1, handler)
    _, task_ref, worker = await _submit_fixed(harness, handler={"name": name, "version": 1, "digest": binding.digest})
    assert await worker.dispatch_once(task_ref)
    store = harness["store"]
    state = store.get_task_state(task_ref)
    assert state.lifecycle_state is TaskLifecycleState.FAILED
    assert not state.extra.get("wait")
    assert state.extra["result"]["error_category"] == "attended_edge_wait_expired"
    assert not await worker.dispatch_once(task_ref)
    run_ref = store.run_for_task(task_ref)
    async with harness["session_factory"]() as db:
        run = await db.get(RunModel, uuid.UUID(run_ref.id))
        assert run.projection["state"] == TaskLifecycleState.FAILED.value
        assert run.projection["error_category"] == "attended_edge_wait_expired"
    assert port.writes == []
