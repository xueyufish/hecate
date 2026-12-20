"""Independent lifecycle/orchestration version-pinned approval recovery."""

import uuid

from hecate.contracts.execution.durable import CommandState, ControlCommandKind, TaskLifecycleState
from tests.test_execution.test_fixed_process import (
    OWNER,
    PROTECTED_ARGS,
    PROTECTED_TOOL,
    WS,
    _decide,
    _install_port,
    _register,
    _service,
    _submit_fixed,
    _wait_for_state,
)
from tests.test_execution.test_fixed_process import harness as harness


async def test_version_recovery_through_production_dispatch_modules(harness, monkeypatch):
    """Publish v2 during v1's approval wait; resume v1 and write once."""
    port = _install_port(monkeypatch)
    name = f"pinned-{uuid.uuid4().hex}"

    async def v1(inputs, context):
        result = await context.execute_tool(PROTECTED_TOOL, dict(PROTECTED_ARGS), "business-write")
        return {"content": f"v1:{result['content']}"}

    async def v2(inputs, context):
        return {"content": "v2"}

    binding = _register(name, 1, v1)
    task_id, task_ref, worker = await _submit_fixed(
        harness, handler={"name": name, "version": 1, "digest": binding.digest}, approval_wait=True
    )
    parked = await _wait_for_state(harness, task_ref, "waiting_approval", "failed", worker=worker)
    assert parked.lifecycle_state is TaskLifecycleState.WAITING_APPROVAL
    original_run = harness["store"].run_for_task(task_ref)
    wait = parked.extra["wait"]
    approval = wait["contract_ref"]["approval_ref"]
    next_binding = _register(name, 2, v2)
    await _decide(harness, approval, approved=True, reason="approved")

    async def resume():
        async with harness["session_factory"]() as db:
            return await _service(harness, db, worker=worker).issue_command(
                workspace_id=WS,
                task_id=task_id,
                kind=ControlCommandKind.RESUME,
                issuer=str(OWNER),
                command_id="pinned-approval",
                detail_ns={"wait_token": wait["wait_token"]},
                payload={"approval_ref": approval},
                payload_schema_ref="test:fixed-process-resume/0",
            )

    assert (await resume()).record.state is CommandState.APPLIED
    finished = await _wait_for_state(harness, task_ref, "succeeded", "failed", worker=worker)
    assert finished.lifecycle_state is TaskLifecycleState.SUCCEEDED
    assert finished.extra["result"]["content"].startswith("v1:")
    assert harness["store"].run_for_task(task_ref) == original_run
    assert (await resume()).record.state is CommandState.APPLIED
    assert len(port.writes) == 1
    ledger = harness["store"].list_run_actions(original_run)
    assert len(ledger) == 1

    _, next_task_ref, next_worker = await _submit_fixed(
        harness, handler={"name": name, "version": 2, "digest": next_binding.digest}
    )
    next_result = await _wait_for_state(harness, next_task_ref, "succeeded", "failed", worker=next_worker)
    assert next_result.extra["result"]["content"] == "v2"
    assert len(port.writes) == 1
