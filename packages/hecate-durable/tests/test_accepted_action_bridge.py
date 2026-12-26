"""Accepted-action dispatch against real SQL decisions, leases and action ledger."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
from dataclasses import asdict, replace
from pathlib import Path

import pytest
from _decision_helpers import decision_database, prepare_decision_run
from hecate_durable.contracts.durable import (
    ActionIntent,
    ActionOutcome,
    ActionOutcomeRecord,
    TaskLifecycleState,
    ToolSideEffectClass,
)
from hecate_durable.contracts.references import BackendRef, RefKind
from hecate_durable.runtime_hook import SqlAcceptedDecisionStore, SqlActionLedgerHook
from hecate_durable.storage.lease import LeaseHandle, StaleFenceError, task_dispatch_lease_key
from hecate_durable.storage.models import ActionIntentRow
from hecate_durable.storage.store import LateOutcomeError
from hecate_runtime.accepted_action_step import AcceptedActionStep, execution_id_for_action
from hecate_runtime.accepted_decision import (
    AcceptedAction,
    AcceptedDecisionRecord,
    DecisionValidationError,
    RunRef,
    StaleDecisionFenceError,
)
from hecate_runtime.ports import StubRuntimePort
from hecate_runtime.tool_access import AccessDecision, ApprovalDecision
from hecate_runtime.tool_call_executor import ToolCallExecutor

RUN = RunRef("domain", "run-1")
SQL_RUN = BackendRef(RefKind.RUN, RUN.issuer_domain, RUN.run_id)
SQL_TASK = BackendRef(RefKind.TASK, "domain", "task-run-1")
URLS = [""] + ([os.environ["DURABLE_TEST_POSTGRES_URL"]] if os.environ.get("DURABLE_TEST_POSTGRES_URL") else [])


class StubBusinessPort(StubRuntimePort):
    """Count business calls without contacting external systems."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def tool_execute(self, name, args, context=None):
        self.calls.append((name, args))
        return {"business": args["q"]}


@pytest.fixture(params=URLS, ids=["sqlite"] + (["postgres"] if len(URLS) > 1 else []))
def database(request, tmp_path):
    """Own a fresh SQLite file or isolated PostgreSQL schema per case."""
    with decision_database(tmp_path, request.param) as values:
        yield values


@pytest.fixture
async def accepted(database):
    """Persist two original actions under an authoritative Task dispatch lease."""
    backend, clock, url = database
    store = SqlAcceptedDecisionStore(backend)
    owner = prepare_decision_run(backend, RUN)
    await store.commit(
        AcceptedDecisionRecord(
            RUN,
            "step-1",
            {"config": "v1"},
            {"text": "accepted"},
            (AcceptedAction("action-1", "memory_add", {"q": 7}), AcceptedAction("read-1", "web_search", {"q": 8})),
        ),
        owner,
    )
    return backend, clock, url, store, owner


def _executor(backend, owner, port, *, run=SQL_RUN, task=SQL_TASK, **kwargs):
    hook = SqlActionLedgerHook(
        backend,
        task_ref=task,
        run_ref=run,
        holder=owner.holder,
        lease=LeaseHandle(owner.lease_key, owner.holder, owner.fence_token, ""),
    )
    return ToolCallExecutor(port=port, action_hook=hook, **kwargs)


async def test_real_ledger_reuses_completed_result_without_reexecuting(accepted) -> None:
    backend, _, _, store, owner = accepted
    port = StubBusinessPort()
    first = await AcceptedActionStep(store, _executor(backend, owner, port)).dispatch(
        run_ref=RUN, decision_step_id="step-1", action_key="action-1", ownership=owner
    )
    before = backend.list_run_actions(SQL_RUN)
    fresh = StubBusinessPort()
    second = await AcceptedActionStep(SqlAcceptedDecisionStore(backend), _executor(backend, owner, fresh)).dispatch(
        run_ref=RUN, decision_step_id="step-1", action_key="action-1", ownership=owner
    )
    assert first.status == second.status == "succeeded"
    assert first.execution_id == second.execution_id
    assert second.result is not None
    assert json.loads(second.result["content"]) == {"business": 7}
    assert port.calls == [("memory_add", {"q": 7})]
    assert fresh.calls == []
    assert backend.list_run_actions(SQL_RUN) == before
    assert len(before) == 1  # Other accepted actions are still undispatched.


@pytest.mark.parametrize(
    "kind", ["missing", "holder", "token", "expired", "takeover", "other_run", "wrong_hook_run", "wrong_hook_task"]
)
async def test_bad_owner_or_hook_binding_cannot_create_an_intent(accepted, kind) -> None:
    backend, clock, _, store, owner = accepted
    presented = owner
    run, task = SQL_RUN, SQL_TASK
    if kind == "missing":
        presented = None
    elif kind == "holder":
        presented = replace(owner, holder="forged")
    elif kind == "token":
        presented = replace(owner, fence_token=owner.fence_token + 100)
    elif kind in ("expired", "takeover"):
        clock.advance(120)
        if kind == "takeover":
            assert backend.leases.acquire(task_dispatch_lease_key("domain", "task-run-1"), "new-worker", 60)
    elif kind == "other_run":
        presented = prepare_decision_run(backend, RunRef("other", "run-2"))
    elif kind == "wrong_hook_run":
        run = BackendRef(RefKind.RUN, "domain", "wrong")
    elif kind == "wrong_hook_task":
        task = BackendRef(RefKind.TASK, "domain", "wrong")
    port = StubBusinessPort()
    with pytest.raises((DecisionValidationError, StaleDecisionFenceError)):
        await AcceptedActionStep(store, _executor(backend, owner, port, run=run, task=task)).dispatch(
            run_ref=RUN, decision_step_id="step-1", action_key="action-1", ownership=presented
        )
    assert port.calls == []
    assert backend.list_run_actions(SQL_RUN) == []


async def test_readonly_cannot_execute_after_lease_expires_while_awaiting_approval(accepted) -> None:
    backend, clock, _, store, owner = accepted

    class StubPolicy:
        def evaluate(self, *args, **kwargs):
            return AccessDecision.REQUIRE_APPROVAL

    class StubApproval:
        async def request_approval(self, **kwargs):
            clock.advance(120)
            return ApprovalDecision(approved=True, reason="approved", approval_ref="a1")

    port = StubBusinessPort()
    executor = _executor(backend, owner, port, access_policy=StubPolicy(), approval_callback=StubApproval())
    with pytest.raises(StaleDecisionFenceError):
        await AcceptedActionStep(store, executor).dispatch(
            run_ref=RUN, decision_step_id="step-1", action_key="read-1", ownership=owner
        )
    assert port.calls == []
    assert backend.list_run_actions(SQL_RUN) == []


async def test_outcome_storage_failure_stops_and_recovery_does_not_repeat_effect(accepted, monkeypatch) -> None:
    backend, _, _, store, owner = accepted
    port = StubBusinessPort()

    def fail(*args, **kwargs):
        raise RuntimeError("receipt write failed")

    with monkeypatch.context() as patch:
        patch.setattr(backend, "record_outcome_ex", fail)
        first = await AcceptedActionStep(store, _executor(backend, owner, port)).dispatch(
            run_ref=RUN, decision_step_id="step-1", action_key="action-1", ownership=owner
        )
    second = await AcceptedActionStep(store, _executor(backend, owner, port)).dispatch(
        run_ref=RUN, decision_step_id="step-1", action_key="action-1", ownership=owner
    )
    assert first.status == second.status == "stopped"
    assert first.stop_reason == "reconciliation_required"
    assert second.stop_reason == "needs_review"
    assert len(port.calls) == 1


@pytest.mark.parametrize("loss", ["expired", "released", "different_holder", "same_holder"])
async def test_dispatch_ownership_loss_during_business_call_stops_settlement(accepted, loss):
    backend, clock, _, store, owner = accepted

    class StubTakeoverPort(StubBusinessPort):
        async def tool_execute(self, name, args, context=None):
            result = await super().tool_execute(name, args, context)
            if loss == "expired":
                clock.advance()
            else:
                assert backend.leases.release(owner.lease_key, owner.holder, fencing_token=owner.fence_token)
            if loss in ("different_holder", "same_holder"):
                holder = owner.holder if loss == "same_holder" else "takeover"
                successor = backend.leases.acquire(owner.lease_key, holder, 60)
                assert successor is not None and successor.fencing_token > owner.fence_token
            return result

    port = StubTakeoverPort()
    outcome = await AcceptedActionStep(store, _executor(backend, owner, port)).dispatch(
        run_ref=RUN, decision_step_id="step-1", action_key="action-1", ownership=owner
    )
    assert outcome.status == "stopped"
    assert outcome.stop_reason == "lease_lost"
    assert backend.recovery(outcome.execution_id).last_outcome is None
    assert backend.action_result(outcome.execution_id, SQL_TASK) is None
    assert len(port.calls) == 1


@pytest.mark.parametrize("failure", ["claim", "rollback", "already_settled"])
async def test_dispatch_settlement_preserves_claim_and_authoritative_result(accepted, monkeypatch, failure):
    backend, _, _, store, owner = accepted
    action_key = execution_id_for_action(RUN, "step-1", "action-1")
    lease = LeaseHandle(owner.lease_key, owner.holder, owner.fence_token, "")
    write_outcome = backend._write_outcome

    class StubSettlementPort(StubBusinessPort):
        async def tool_execute(self, name, args, context=None):
            result = await super().tool_execute(name, args, context)
            if failure == "claim":
                with backend.session_factory() as session, session.begin():
                    session.get(ActionIntentRow, action_key).claim_token += 1
            elif failure == "already_settled":
                with backend.session_factory() as session:
                    claim_token = session.get(ActionIntentRow, action_key).claim_token
                record = ActionOutcomeRecord(action_key=action_key, outcome=ActionOutcome.SUCCEEDED)
                backend.record_outcome_ex(
                    record,
                    claim_token=claim_token,
                    dispatch_lease=lease,
                    dispatch_task_ref=SQL_TASK,
                    result_payload={"authoritative": True},
                )
            return result

    def rollback_after_write(*args):
        write_outcome(*args)
        raise RuntimeError("test rollback after claim consumption and outcome write")

    if failure == "rollback":
        monkeypatch.setattr(backend, "_write_outcome", rollback_after_write)
    outcome = await AcceptedActionStep(store, _executor(backend, owner, StubSettlementPort())).dispatch(
        run_ref=RUN, decision_step_id="step-1", action_key="action-1", ownership=owner
    )
    assert outcome.status == "stopped"
    assert outcome.stop_reason == "reconciliation_required"
    if failure == "already_settled":
        assert backend.action_result(action_key, SQL_TASK) == {"authoritative": True}
        with pytest.raises(LateOutcomeError):
            backend.record_outcome_ex(
                ActionOutcomeRecord(action_key=action_key, outcome=ActionOutcome.FAILED),
                claim_token=1,
                dispatch_lease=lease,
                dispatch_task_ref=SQL_TASK,
            )
        assert backend.action_result(action_key, SQL_TASK) == {"authoritative": True}
    else:
        assert backend.recovery(action_key).last_outcome is None
        with backend.session_factory() as session:
            assert session.get(ActionIntentRow, action_key).active


async def test_takeover_after_business_response_prevents_outcome_write(accepted, monkeypatch):
    backend, _, _, store, owner = accepted
    port = StubBusinessPort()
    write = backend.record_outcome_ex

    def take_over_before_settlement(record, **kwargs):
        assert port.calls == [("memory_add", {"q": 7})]
        assert record.outcome is ActionOutcome.SUCCEEDED
        assert backend.leases.release(owner.lease_key, owner.holder, fencing_token=owner.fence_token)
        assert backend.leases.acquire(owner.lease_key, "new-worker", 60) is not None
        write(record, **kwargs)

    monkeypatch.setattr(backend, "record_outcome_ex", take_over_before_settlement)
    outcome = await AcceptedActionStep(store, _executor(backend, owner, port)).dispatch(
        run_ref=RUN, decision_step_id="step-1", action_key="action-1", ownership=owner
    )
    assert outcome.stop_reason == "lease_lost"
    assert backend.recovery(outcome.execution_id).last_outcome is None


@pytest.mark.parametrize("late_outcome", [ActionOutcome.SUCCEEDED, ActionOutcome.FAILED])
async def test_old_receipt_cannot_replace_success_confirmed_by_takeover_owner(accepted, late_outcome):
    backend, _, _, _, owner = accepted
    prior = LeaseHandle(owner.lease_key, owner.holder, owner.fence_token, "")
    backend.apply_task_state(SQL_TASK, TaskLifecycleState.RUNNING, lease=prior)
    key = "host-confirmation"
    backend.record_intent_ex(
        ActionIntent(key, "idempotent_probe", "test-digest", ToolSideEffectClass.IDEMPOTENT_WRITE),
        task_ref=SQL_TASK,
        run_ref=SQL_RUN,
        lease=prior,
    )
    receipt, token = backend.claim_ex(key, holder=owner.holder, lease=prior)
    assert receipt.claimed and token is not None
    assert backend.leases.release(prior.lease_key, prior.holder, fencing_token=prior.fencing_token)
    current = backend.leases.acquire(prior.lease_key, "new-worker", 60)
    assert current is not None and current.fencing_token > prior.fencing_token
    known = ActionOutcomeRecord(action_key=key, outcome=ActionOutcome.SUCCEEDED)
    backend.record_outcome_ex(known, lease=current, result_payload={"confirmed": True})

    with pytest.raises(StaleFenceError):
        backend.record_outcome_ex(
            ActionOutcomeRecord(action_key=key, outcome=late_outcome),
            claim_token=token,
            dispatch_lease=prior,
            dispatch_task_ref=SQL_TASK,
            result_payload={"confirmed": False},
        )
    assert backend.recovery(key).last_outcome.outcome is ActionOutcome.SUCCEEDED
    assert backend.action_result(key, SQL_TASK) == {"confirmed": True}


async def test_concurrent_sql_hooks_grant_only_one_first_execution(accepted) -> None:
    backend, _, _, store, owner = accepted
    started, release = asyncio.Event(), asyncio.Event()

    class StubBlockingPort(StubBusinessPort):
        async def tool_execute(self, name, args, context=None):
            result = await super().tool_execute(name, args, context)
            started.set()
            await release.wait()
            return result

    port = StubBlockingPort()
    first = asyncio.create_task(
        AcceptedActionStep(store, _executor(backend, owner, port)).dispatch(
            run_ref=RUN, decision_step_id="step-1", action_key="action-1", ownership=owner
        )
    )
    try:
        await asyncio.wait_for(started.wait(), 5)
        loser = await AcceptedActionStep(store, _executor(backend, owner, port)).dispatch(
            run_ref=RUN, decision_step_id="step-1", action_key="action-1", ownership=owner
        )
        assert loser.status == "stopped"
        assert len(port.calls) == 1
    finally:
        release.set()
        winner = await first
    assert winner.status == "succeeded"


async def test_postgres_settlement_holds_dispatch_lock_through_commit(accepted, monkeypatch):
    backend, _, url, store, owner = accepted
    if not url.startswith("postgresql"):
        pytest.skip("PostgreSQL row lock test")
    writing, finish = threading.Event(), threading.Event()

    def hold_transaction(*args):
        original_write(*args)
        writing.set()
        assert finish.wait(25), "settlement transaction was never released"

    original_write = backend._write_outcome
    monkeypatch.setattr(backend, "_write_outcome", hold_transaction)
    worker = asyncio.create_task(
        AcceptedActionStep(store, _executor(backend, owner, StubBusinessPort())).dispatch(
            run_ref=RUN, decision_step_id="step-1", action_key="action-1", ownership=owner
        )
    )
    try:
        assert await asyncio.to_thread(writing.wait, 8), "settlement did not reach the outcome write"
        contender = """
import json
import sys
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError

url, lease_key = json.load(sys.stdin)
with create_engine(url).begin() as connection:
    connection.execute(text("SET LOCAL lock_timeout = '500ms'"))
    try:
        connection.execute(
            text("UPDATE durable_lease SET expires_at_epoch = 0 WHERE lease_key = :key"),
            {"key": lease_key},
        )
    except OperationalError as exc:
        if exc.orig.sqlstate != "55P03":
            raise
    else:
        raise AssertionError("dispatch lease was writable before settlement committed")
"""
        process = await asyncio.to_thread(
            subprocess.run,  # noqa: S603 — fixed interpreter and local test code
            [sys.executable, "-I", "-c", contender],
            input=json.dumps([url, owner.lease_key]),
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert process.returncode == 0, process.stderr
    finally:
        finish.set()
        settled = await worker
    assert settled.status == "succeeded"
    assert backend.action_result(settled.execution_id, SQL_TASK) == {"business": 7}
    assert backend.leases.release(owner.lease_key, owner.holder, fencing_token=owner.fence_token)
    takeover = backend.leases.acquire(owner.lease_key, "new-worker", 60)
    assert takeover is not None and takeover.fencing_token > owner.fence_token


def test_two_independent_processes_recover_original_action(accepted, tmp_path) -> None:
    backend, _, url, _, owner = accepted
    config = json.dumps({"url": url, "ownership": asdict(owner)})
    probe = Path(__file__).with_name("_accepted_action_process.py")
    effect = tmp_path / "business-effects.txt"
    values = []
    for mode in ("write", "read"):
        process = subprocess.run(  # noqa: S603 — fixed interpreter and local test helper; no shell
            [sys.executable, "-I", str(probe), config, mode, str(effect)], capture_output=True, text=True, timeout=25
        )
        assert process.returncode == 0, process.stderr
        values.append(json.loads(process.stdout))
    assert values[0]["execution_id"] == values[1]["execution_id"] == execution_id_for_action(RUN, "step-1", "action-1")
    assert json.loads(values[1]["content"]) == {"business": 7}
    assert effect.read_text(encoding="utf-8").splitlines() == ["effect"]
    assert len(backend.list_run_actions(SQL_RUN)) == 1
