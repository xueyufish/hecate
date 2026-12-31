"""Workflow steps that were released and reserved again (M3-T5b-1-R2, RC2-37 / RC2-38).

A controller step's workspace hold is taken before its child exists. When the
submission fails the hold is released, and the retry reserves the same
``workflow-step`` key again — two attempts on one logical step. The child
persisted at submission carries the identity of the hold it was minted under,
and the terminal settlement writes through that identity only: the retried
step settles its own attempt, the superseded attempt stays as it was, and
late evidence that names no attempt is refused while both exist. Provider
responses are doubles; the durable store, quota ledger and dispatch chain
are real.
"""

from __future__ import annotations

import asyncio
import dataclasses
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from hecate_governance.usage import SettleStatus, UsageRecord, UsageStatus

from hecate.contracts.execution.durable import TaskLifecycleState
from hecate.contracts.execution.references import BackendRef, RefKind
from hecate.execution.task_control import TaskControlService, TaskControlValidationError
from hecate.execution.task_dispatcher import PlatformTaskDispatcher
from hecate.execution.workflow_child import WorkflowChildTaskAdapter
from hecate.ops.budget_reservations import MODEL_TOKEN_UNIT_SCALE, QuotaBudgetLedger
from tests.test_execution.conftest import HARNESS_OWNER as OWNER
from tests.test_execution.conftest import HARNESS_WS as WS
from tests.test_execution.test_workflow_child_adapter import _children_of
from tests.test_execution.test_workflow_controller_steps import (
    _agent_with_tools,
    _controller_step,
    _ControllerStepLLM,
    _holds,
    _submit_workflow,
    _tools_and_effects,  # noqa: F401 - autouse fixture shared with the controller-step suite
)

SLICE = 50000


@pytest.fixture
def llm_stub(monkeypatch: pytest.MonkeyPatch) -> _ControllerStepLLM:
    """The controller-step provider double: the child asks for its tool, then answers."""
    import hecate_llm.service as llm_module

    stub = _ControllerStepLLM()
    monkeypatch.setattr(llm_module, "llm_service", stub)
    return stub


@pytest.fixture(autouse=True)
def _suppress_inline_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    import hecate.execution.task_control as task_control_module

    monkeypatch.setattr(task_control_module, "_spawn_background", lambda coro: coro.close())


@asynccontextmanager
async def _service(harness) -> AsyncIterator[TaskControlService]:
    """A control service on its own session, the way the dispatcher builds one."""
    async with harness["session_factory"]() as db:
        yield TaskControlService(
            db,
            store=harness["store"],
            recorder=harness["store"],
            backend="postgres",
            ledger_source="core",
            session_factory=harness["session_factory"],
        )


def _worker_of(harness, *, minutes_ahead: int = 0):
    """A durable worker over the real dispatcher; a clock ahead of the lease makes retries eligible."""
    from hecate_durable.worker import DurableWorker

    return DurableWorker(
        harness["store"],
        PlatformTaskDispatcher(harness["store"], harness["session_factory"]),
        leases=harness["store"].leases,
        clock=lambda: datetime.now(UTC) + timedelta(minutes=minutes_ahead),
    )


def _step_key(parent_ref: BackendRef, index: int = 0) -> str:
    return f"workflow-step:{parent_ref.id}:{index}"


def _parent_id(parent_ref: BackendRef) -> uuid.UUID:
    return uuid.UUID(parent_ref.id)


def _other_task_ref(task_ref: BackendRef) -> BackendRef:
    return BackendRef(RefKind.TASK, task_ref.issuer_domain, uuid.uuid4().hex)


async def _child_input(harness, child_ref: BackendRef) -> dict[str, Any]:
    return await asyncio.to_thread(harness["store"].get_task_input, child_ref) or {}


async def _binding_of(harness, child_ref: BackendRef) -> str | None:
    return (await _child_input(harness, child_ref)).get("workflow_budget_reservation_id")


async def _unbound(harness, key: str, units: int) -> SettleStatus:
    """Report a figure the pre-fix way: by key only, from its own committed transaction."""
    async with harness["session_factory"]() as db:
        ledger = QuotaBudgetLedger(
            db, workspace_id=WS, session_factory=harness["session_factory"], unit_scale=MODEL_TOKEN_UNIT_SCALE
        )
        return (await ledger.settle(UsageRecord(key, units, UsageStatus.ACTUAL))).status


async def _terminate_child_with_slice(harness, child_ref: BackendRef, *, used: int) -> None:
    """Finish a child the way the controller chain does: a durable slice block, then a terminal state."""
    store = harness["store"]
    await asyncio.to_thread(
        store.update_task_extra,
        child_ref,
        {
            "budget_slice": {
                "allocated": SLICE,
                "entries": {"call-1": {"reserved": 100, "settled": used, "status": "actual"}},
            }
        },
    )
    await asyncio.to_thread(store.apply_task_state, child_ref, TaskLifecycleState.RUNNING)
    await asyncio.to_thread(store.apply_task_state, child_ref, TaskLifecycleState.SUCCEEDED)


async def _terminate_parent(harness, parent_ref: BackendRef) -> None:
    store = harness["store"]
    await asyncio.to_thread(store.apply_task_state, parent_ref, TaskLifecycleState.RUNNING)
    await asyncio.to_thread(store.apply_task_state, parent_ref, TaskLifecycleState.FAILED)


async def _holds_by_id(harness, parent_ref: BackendRef) -> dict[str, Any]:
    return {str(row.id): row for row in await _holds(harness, parent_ref)}


async def _reserve(service: TaskControlService, parent_ref: BackendRef, index: int = 0):
    outcome = await service.reserve_workflow_step_budget(
        workspace_id=WS, parent_task_id=_parent_id(parent_ref), step_index=index, units=SLICE
    )
    assert outcome.status.value == "reserved" and outcome.reservation_id, outcome
    return outcome.reservation_id


async def _release(service: TaskControlService, parent_ref: BackendRef, index: int = 0):
    return await service.release_workflow_step_budget(
        workspace_id=WS, parent_task_id=_parent_id(parent_ref), step_index=index
    )


async def _submit_step(service: TaskControlService, agent_id, parent_ref: BackendRef, index: int = 0):
    goal = "research the stock" if index == 0 else f"step {index}"
    return await WorkflowChildTaskAdapter.submit_step(
        service,
        WS,
        agent_id,
        parent_ref,
        _controller_step(goal, budget_units=SLICE),
        index,
        initiator_user_id=str(OWNER),
    )


async def test_step_child_carries_its_hold_identity_and_settles_through_it(harness, llm_stub) -> None:
    """First submission: the child's durable input names the open hold, the request digest is unchanged,
    a replayed submission resolves to the same child, and the terminal figure settles that hold."""
    agent_id = await _agent_with_tools(harness, "workflow-attempt-first")
    parent = await _submit_workflow(harness, agent_id, [_controller_step(budget_units=SLICE)], budget_units=SLICE)
    worker = _worker_of(harness)
    assert await worker.dispatch_once(parent.task_ref) is True
    child_ref, _index = (await asyncio.to_thread(_children_of, harness, parent.task_ref))[0]
    [hold] = await _holds(harness, parent.task_ref)
    assert not hold.released and not hold.settled
    assert await _binding_of(harness, child_ref) == str(hold.id)
    assert "workflow_budget_reservation_id" not in await _child_input(harness, parent.task_ref)

    async with _service(harness) as service:
        replay = await _submit_step(service, agent_id, parent.task_ref)
    assert replay == child_ref
    assert await _binding_of(harness, child_ref) == str(hold.id)
    assert len(await _holds(harness, parent.task_ref)) == 1

    assert await worker.dispatch_once(child_ref) is True
    child_state = await asyncio.to_thread(harness["store"].get_task_state, child_ref)
    assert child_state.lifecycle_state.value == "succeeded", child_state.extra
    used = (child_state.extra or {})["result"]["budget"]["used"]
    [settled] = await _holds(harness, parent.task_ref)
    assert settled.id == hold.id and settled.settled and not settled.released
    assert settled.settled_units == pytest.approx(used * MODEL_TOKEN_UNIT_SCALE)

    async with _service(harness) as service:
        budget, changed = await service.settle_workflow_step_budget(
            workspace_id=WS, child_task_id=uuid.UUID(child_ref.id)
        )
    assert (budget["used"], changed) == (used, False), "a replay confirms, never re-charges"
    assert budget["status"] in {"actual", "estimated"}
    assert (await _holds_by_id(harness, parent.task_ref))[str(hold.id)].usage_status == budget["status"]
    assert (await _holds_by_id(harness, parent.task_ref))[str(hold.id)].settled_units == pytest.approx(
        used * MODEL_TOKEN_UNIT_SCALE
    )


async def test_pre_submit_failure_then_retry_binds_the_new_attempt(harness, llm_stub, monkeypatch) -> None:
    """RC2-37: a failed submission releases the hold; the retry's child carries the NEW hold's identity,
    settles it, and the superseded attempt is never touched — by the new figure or by an old unbound one."""
    agent_id = await _agent_with_tools(harness, "workflow-attempt-retry")
    parent = await _submit_workflow(harness, agent_id, [_controller_step(budget_units=SLICE)], budget_units=SLICE)
    real_submit = TaskControlService.submit
    failures = 1

    async def failing_once(self, *args, **kwargs):
        nonlocal failures
        if failures and kwargs.get("idempotency_key", "").startswith("workflow:"):
            failures -= 1
            raise OSError("injected submission storage failure")
        return await real_submit(self, *args, **kwargs)

    monkeypatch.setattr(TaskControlService, "submit", failing_once)
    worker = _worker_of(harness)
    assert await worker.dispatch_once(parent.task_ref) is False
    [first] = await _holds(harness, parent.task_ref)
    assert first.released and not first.settled

    # The retry runs once the failed dispatch becomes eligible again.
    worker = _worker_of(harness, minutes_ahead=1)
    assert await worker.dispatch_once(parent.task_ref) is True
    child_ref, _index = (await asyncio.to_thread(_children_of, harness, parent.task_ref))[0]
    holds = await _holds(harness, parent.task_ref)
    assert len(holds) == 2
    second = next(row for row in holds if not row.released)
    assert second.id != first.id
    assert await _binding_of(harness, child_ref) == str(second.id)

    assert await worker.dispatch_once(child_ref) is True
    child_state = await asyncio.to_thread(harness["store"].get_task_state, child_ref)
    assert child_state.lifecycle_state.value == "succeeded", child_state.extra
    used = (child_state.extra or {})["result"]["budget"]["used"]
    rows = await _holds_by_id(harness, parent.task_ref)
    old, new = rows[str(first.id)], rows[str(second.id)]
    assert old.released and not old.settled and old.usage_status is None
    assert new.settled and not new.released and new.settled_units == pytest.approx(used * MODEL_TOKEN_UNIT_SCALE)

    # Late evidence from the superseded attempt, reported the pre-fix way.
    key = _step_key(parent.task_ref)
    assert await _unbound(harness, key, SLICE) is SettleStatus.CONFLICT
    assert await _unbound(harness, key, 1) is SettleStatus.CONFLICT
    async with harness["session_factory"]() as db:
        ledger = QuotaBudgetLedger(db, workspace_id=WS, unit_scale=MODEL_TOKEN_UNIT_SCALE)
        states = await ledger.attempt_states(key)
    assert {state["reservation_id"]: (state["released"], state["settled"]) for state in states} == {
        str(second.id): (False, True),
        str(first.id): (True, False),
    }
    after = await _holds_by_id(harness, parent.task_ref)
    assert after[str(first.id)].usage_status is None
    assert after[str(second.id)].settled_units == pytest.approx(used * MODEL_TOKEN_UNIT_SCALE)


async def test_lost_confirmation_keeps_the_original_child_and_its_binding(harness, llm_stub, monkeypatch) -> None:
    """A submission that committed before its confirmation was lost keeps the hold and the binding;
    the next dispatcher replays the same child instead of binding a newer attempt."""
    agent_id = await _agent_with_tools(harness, "workflow-attempt-lost")
    parent = await _submit_workflow(harness, agent_id, [_controller_step(budget_units=SLICE)], budget_units=SLICE)
    submit = TaskControlService.submit

    async def submit_then_lose_response(self, **kwargs):
        result = await submit(self, **kwargs)
        if kwargs.get("idempotency_key", "").startswith("workflow:"):
            raise OSError("lost confirmation after durable submit")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(TaskControlService, "submit", submit_then_lose_response)
        assert await _worker_of(harness).dispatch_once(parent.task_ref) is False
    children = await asyncio.to_thread(_children_of, harness, parent.task_ref)
    assert len(children) == 1
    child_ref = children[0][0]
    [hold] = await _holds(harness, parent.task_ref)
    assert not hold.released
    assert await _binding_of(harness, child_ref) == str(hold.id)

    worker = _worker_of(harness, minutes_ahead=1)
    assert await worker.dispatch_once(parent.task_ref) is True
    assert await asyncio.to_thread(_children_of, harness, parent.task_ref) == children
    assert len(await _holds(harness, parent.task_ref)) == 1
    assert await _binding_of(harness, child_ref) == str(hold.id)

    assert await worker.dispatch_once(child_ref) is True
    assert await worker.dispatch_once(parent.task_ref) is True
    final = await asyncio.to_thread(harness["store"].get_task_state, parent.task_ref)
    assert final.lifecycle_state.value == "succeeded", final.extra
    [settled] = await _holds(harness, parent.task_ref)
    assert settled.id == hold.id and settled.settled and not settled.released


async def test_child_without_binding_conflicts_after_a_reopen_and_keeps_its_evidence(harness) -> None:
    """RC2-38 / RC2-10: a child minted before the binding existed settles nothing while the key holds two
    attempts; its durable slice stays, the sweep keeps the open hold, and a bound settlement lands it."""
    agent_id = await _agent_with_tools(harness, "workflow-attempt-legacy")
    parent = await _submit_workflow(harness, agent_id, [_controller_step(budget_units=SLICE)], budget_units=SLICE)
    store = harness["store"]
    async with _service(harness) as service:
        first = await _reserve(service, parent.task_ref)
        assert await _release(service, parent.task_ref) is not None
        # No hold is open: the child is minted the way pre-fix workers did, without a binding.
        child_ref = await _submit_step(service, agent_id, parent.task_ref)
        assert await _binding_of(harness, child_ref) is None
        second = await _reserve(service, parent.task_ref)
        await _terminate_child_with_slice(harness, child_ref, used=20)

        with pytest.raises(TaskControlValidationError, match="requires reconciliation"):
            await service.settle_workflow_step_budget(workspace_id=WS, child_task_id=uuid.UUID(child_ref.id))
        rows = await _holds_by_id(harness, parent.task_ref)
        assert {key: row.settled for key, row in rows.items()} == {first: False, second: False}
        assert rows[second].released is False and rows[first].released is True
        slice_block = (await asyncio.to_thread(store.get_task_state, child_ref)).extra or {}
        assert slice_block["budget_slice"]["entries"]["call-1"]["settled"] == 20, "the caller's evidence is intact"

        await _terminate_parent(harness, parent.task_ref)
        swept = await service.reclaim_workflow_step_reservations(
            workspace_id=WS, parent_task_id=_parent_id(parent.task_ref)
        )
        assert swept["steps"] == {"0": "kept_submitted"}
        assert {key: row.released for key, row in (await _holds_by_id(harness, parent.task_ref)).items()} == {
            first: True,
            second: False,
        }

    # Reconciliation binds the kept evidence to the superseded attempt by its identity.
    async with harness["session_factory"]() as db:
        ledger = QuotaBudgetLedger(db, workspace_id=WS, unit_scale=MODEL_TOKEN_UNIT_SCALE)
        bound = UsageRecord(_step_key(parent.task_ref), 20, UsageStatus.ACTUAL, reservation_id=first)
        assert (await ledger.settle(bound)).status is SettleStatus.SETTLED
        await db.commit()
    after = await _holds_by_id(harness, parent.task_ref)
    assert after[first].settled and after[first].settled_units == pytest.approx(20 * MODEL_TOKEN_UNIT_SCALE)
    assert not after[second].settled and after[second].usage_status is None


async def test_binding_that_contradicts_the_submission_association_is_refused(harness, monkeypatch) -> None:
    """A binding is only trusted while the step's submission still resolves to the child carrying it."""
    agent_id = await _agent_with_tools(harness, "workflow-attempt-mismatch")
    parent = await _submit_workflow(harness, agent_id, [_controller_step(budget_units=SLICE)], budget_units=SLICE)
    assert await _worker_of(harness).dispatch_once(parent.task_ref) is True
    child_ref, _index = (await asyncio.to_thread(_children_of, harness, parent.task_ref))[0]
    assert await _binding_of(harness, child_ref) is not None
    await _terminate_child_with_slice(harness, child_ref, used=20)

    store = harness["store"]
    key = WorkflowChildTaskAdapter.submission_key(parent.task_ref, 0)
    association = await asyncio.to_thread(store.submission_for_key, key)

    def pointing_elsewhere(submission_key: str):
        if submission_key == key:
            return dataclasses.replace(association, task_ref=_other_task_ref(parent.task_ref))
        return real_lookup(submission_key)

    real_lookup = store.submission_for_key
    monkeypatch.setattr(store, "submission_for_key", pointing_elsewhere)
    async with _service(harness) as service:
        with pytest.raises(TaskControlValidationError, match="does not match the step's submission"):
            await service.settle_workflow_step_budget(workspace_id=WS, child_task_id=uuid.UUID(child_ref.id))
    [hold] = await _holds(harness, parent.task_ref)
    assert not hold.settled

    monkeypatch.setattr(store, "submission_for_key", real_lookup)
    async with _service(harness) as service:
        budget, changed = await service.settle_workflow_step_budget(
            workspace_id=WS, child_task_id=uuid.UUID(child_ref.id)
        )
    assert (budget["used"], changed) == (20, True)
    [settled] = await _holds(harness, parent.task_ref)
    assert settled.settled_units == pytest.approx(20 * MODEL_TOKEN_UNIT_SCALE)


async def test_sweep_releases_a_superseded_hold_and_keeps_a_bound_childs(harness) -> None:
    """A terminal parent's sweep closes an unsubmitted retry and releases exactly its hold; a step whose
    child carries a binding keeps that hold for settlement."""
    agent_id = await _agent_with_tools(harness, "workflow-attempt-sweep")
    parent = await _submit_workflow(
        harness,
        agent_id,
        [_controller_step(budget_units=SLICE), _controller_step("second", budget_units=SLICE)],
        budget_units=2 * SLICE,
    )
    async with _service(harness) as service:
        # Step 0: a released hold, then a reopened one the child is submitted under.
        first = await _reserve(service, parent.task_ref, 0)
        await _release(service, parent.task_ref, 0)
        second = await _reserve(service, parent.task_ref, 0)
        child_ref = await _submit_step(service, agent_id, parent.task_ref, 0)
        assert await _binding_of(harness, child_ref) == second
        # Step 1: a released hold and a reopened one nobody submitted under.
        superseded = await _reserve(service, parent.task_ref, 1)
        await _release(service, parent.task_ref, 1)
        orphan = await _reserve(service, parent.task_ref, 1)

        await _terminate_parent(harness, parent.task_ref)
        swept = await service.reclaim_workflow_step_reservations(
            workspace_id=WS, parent_task_id=_parent_id(parent.task_ref)
        )
    assert swept["steps"] == {"0": "kept_submitted", "1": "reclaimed"}
    rows = await _holds_by_id(harness, parent.task_ref)
    assert {key: row.released for key, row in rows.items()} == {
        first: True,
        second: False,
        superseded: True,
        orphan: True,
    }
    assert rows[orphan].invocation_key == _step_key(parent.task_ref, 1)
    assert all(not row.settled for row in rows.values())


async def test_late_callback_for_a_single_released_attempt_still_settles(harness) -> None:
    """RC2-38: without a reopen the key has one attempt, so a late callback's figure is unambiguous and
    settles it — the first-round semantics are kept for keys that were never retried."""
    agent_id = await _agent_with_tools(harness, "workflow-attempt-late-callback")
    parent = await _submit_workflow(harness, agent_id, [_controller_step(budget_units=SLICE)], budget_units=SLICE)
    async with _service(harness) as service:
        first = await _reserve(service, parent.task_ref)
        child_ref = await _submit_step(service, agent_id, parent.task_ref)
        assert await _binding_of(harness, child_ref) == first
        # The hold is released after the child exists (the interrupted close→release gap).
        await _release(service, parent.task_ref)
        await _terminate_child_with_slice(harness, child_ref, used=20)
        assert await _unbound(harness, _step_key(parent.task_ref), 20) is SettleStatus.SETTLED
        _budget, changed = await service.settle_workflow_step_budget(
            workspace_id=WS, child_task_id=uuid.UUID(child_ref.id)
        )
        assert changed is False, "the bound replay confirms the unbound charge"
    [hold] = await _holds(harness, parent.task_ref)
    assert hold.id == uuid.UUID(first) and hold.settled and hold.released
    assert hold.settled_units == pytest.approx(20 * MODEL_TOKEN_UNIT_SCALE)
