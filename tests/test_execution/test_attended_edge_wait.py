"""Attended-edge independent lifecycle and callback integration evidence."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from hecate_durable.contracts.durable import canonical_request_digest

from hecate.contracts.execution.durable import CommandState, ControlCommandKind, TaskLifecycleState
from hecate.execution import dispatch_lifecycle, dispatch_orchestration, dispatch_waits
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


@pytest.fixture
def prepared_dispatch(monkeypatch):
    """Exercise the extracted modules on the original worker before production cutover."""
    for module, methods in (
        (dispatch_lifecycle, ("_resume_fixed_process", "_finish", "_run_is_terminal", "_engine_session_of")),
        (dispatch_orchestration, ("_execute_fixed_process",)),
        (dispatch_waits, ("_park",)),
    ):
        for name in methods:
            function = getattr(module, name)
            if name in ("_run_is_terminal", "_engine_session_of"):
                function = staticmethod(function)
            monkeypatch.setattr(PlatformTaskDispatcher, name, function)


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


async def test_attended_edge_restarts_and_validates_callback_once(harness, monkeypatch, prepared_dispatch):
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


async def test_attended_edge_expiry_consumes_token(harness, monkeypatch, prepared_dispatch):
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


async def test_attended_edge_concurrent_results_consume_wait_once(harness, monkeypatch, prepared_dispatch):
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


async def test_attended_edge_failure_result_remains_failure(harness, monkeypatch, prepared_dispatch):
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


async def test_attended_edge_cancelled_wait_cannot_be_woken(harness, monkeypatch, prepared_dispatch):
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
