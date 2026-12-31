"""One bound action across Skill metering, approval, controlled write, lost receipt, revocation and takeover.

Every test drives the same action through real PostgreSQL, a governed child process,
the reference HTTP downstream and the production budget ledger, then judges the
evidence with the classifier and records its own joint acceptance facts (JD21–JD28).
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from pathlib import Path

import pytest
from hecate_durable.storage.lease import LeaseHandle
from hecate_governance.usage import ReleaseStatus, ReservationStatus, SettleStatus, UsageRecord, UsageStatus
from sqlalchemy import select, update

from hecate.enterprise.governance_ledgers import SqlApprovalLedger
from hecate.models.quota import QuotaReservationModel
from hecate.models.workspace_member import WorkspaceMemberModel
from hecate.ops.budget_reservations import MODEL_TOKEN_UNIT_SCALE, QuotaBudgetLedger
from scripts.m3_t5b2.reconciliation import (
    Action,
    ApprovalContract,
    Authorization,
    Dispatch,
    Evidence,
    Finding,
    LedgerState,
    Receipt,
    bound_rows,
    reconcile,
)
from scripts.m3_t5b2.report import record_joint, record_reconciliation, record_timeline
from scripts.m3_t5b2.timeline import Point, Stamp
from tests.scenarios._m3_t5b2_process import (
    APPROVAL,
    CRASH_EXIT,
    MODEL_TOKENS,
    committed_consumptions,
    ensure_consumption_audit,
)
from tests.scenarios._m3_t5b2_reference_service import ReferenceService
from tests.test_execution._m3_t2_approval_process import save_approval
from tests.test_execution.conftest import HARNESS_OWNER as OWNER
from tests.test_execution.conftest import HARNESS_WS as WS
from tests.test_execution.conftest import harness as harness
from tests.test_execution.test_m3_t5b2_postgres import (
    _directory_source,
    _revoke,
    _run_child,
    _service,
    _submit,
)
from tests.test_execution.test_m3_t5b2_postgres import authority as authority

pytestmark = [
    pytest.mark.skipif(
        not os.environ.get("HECATE_STEP6_POSTGRES_URL"), reason="requires isolated HECATE_STEP6_POSTGRES_URL"
    ),
    pytest.mark.timeout(400),
]
SUBJECTS = ("principal", "sponsor", "initiator", "directory")


async def _budget(sessions) -> dict:
    """Read every reservation of the tenant through the public ledger and trusted rows."""
    ledger = QuotaBudgetLedger(None, workspace_id=WS, session_factory=sessions, unit_scale=MODEL_TOKEN_UNIT_SCALE)
    async with sessions() as db:
        keys = list(
            await db.scalars(select(QuotaReservationModel.invocation_key).where(QuotaReservationModel.scope_id == WS))
        )
    states = {key: await ledger.reservation_state(key) for key in keys}
    usage = {key: await ledger.usage_for(key) for key in keys}
    return {
        "ledger": ledger,
        "keys": sorted(keys),
        "states": states,
        "usage": usage,
        "settled_units": sum(record.units for record in usage.values() if record is not None),
        "settled": sum(state["settled"] for state in states.values()),
        "unknown_hold": sum(state["unknown_hold"] for state in states.values()),
        "released": sum(state["released"] for state in states.values()),
    }


def _facts(budget: dict, model_calls: int) -> dict:
    return {
        "model_calls": model_calls,
        "reservations": len(budget["keys"]),
        "settled": budget["settled"],
        "unknown_hold": budget["unknown_hold"],
        "released": budget["released"],
        "settled_units": budget["settled_units"],
    }


async def _joint(harness, authority, tmp_path, monkeypatch, subject: str, *, model_fault: bool = False) -> dict:
    """Drive the complete JD26 flow once and collect every independent observation."""
    admin, sponsor = authority
    publish = await _directory_source(harness, monkeypatch, sponsor) if subject == "directory" else None
    submitted = await _submit(harness)
    task_id = submitted.task_ref.id
    store, sessions = harness["store"], harness["session_factory"]
    await save_approval(sessions, task_id, APPROVAL)
    await ensure_consumption_audit(sessions)
    binding = Action(str(WS), task_id, submitted.run_ref.id, uuid.uuid4().hex, uuid.uuid4().hex)
    business = ReferenceService(tmp_path / "reference-ledger.sqlite", binding)
    observed = tmp_path / "platform-events.jsonl"
    points: dict[Point, Stamp] = {}
    budget_before = await _budget(sessions)
    async with await business.serve() as server:
        port = server.sockets[0].getsockname()[1]
        config = {
            "url": f"http://127.0.0.1:{port}/{binding.correlation}",
            "action": binding.action,
            "run": binding.run,
            "events": str(observed),
            "meter_model": True,
            "model_fault": model_fault,
        }
        original_exit, crashed = await _run_child(harness, "write", task_id, **config)
        assert original_exit == CRASH_EXIT and crashed["receipt_lost"]
        budget_after_call = await _budget(sessions)
        if publish:
            decision, points = await publish(2, False)
            assert decision == "accepted"
        else:
            points = await _revoke(harness, subject, admin, sponsor)
        budget_after_revocation = await _budget(sessions)
        harness["clock"].advance(600)
        recovery_exit, recovered = await _run_child(harness, "recover", task_id, **config)
        assert recovery_exit == 0 and recovered["pid"] != crashed["pid"]
        original = LeaseHandle(**crashed["lease"])
        takeover_fence = await asyncio.to_thread(store.leases.current_token, original.lease_key)
        assert takeover_fence is not None and takeover_fence > original.fencing_token
        late_exit, late = await _run_child(
            harness,
            "late-receipt",
            task_id,
            action=binding.action,
            lease=crashed["lease"],
            claim_token=crashed["claim_token"],
        )
        assert late_exit == 0 and late["pid"] != crashed["pid"] and late["late_receipt_rejected"]
        second_exit, second = await _run_child(harness, "recover", task_id, **config)
        assert second_exit == 0 and second["dispatch_starts"] == recovered["dispatch_starts"]
        async with sessions.begin() as db:
            projection = await _service(db, harness).pending_reconciliation(WS, actor_user_id=admin)
        points[Point.RECONCILED] = Stamp.local()
        after = await asyncio.to_thread(store.recovery, binding.action)
        consumptions = await committed_consumptions(sessions, APPROVAL)
        requests, effects, dispatch_ids = business.snapshot()
        events = [json.loads(line) for line in observed.read_text(encoding="utf-8").splitlines()]
        budget_after_takeover = await _budget(sessions)
    dispatches = tuple(
        Dispatch(row["event"], Authorization.DENIED if row["recovery"] else Authorization.ALLOWED)
        for row in events
        if row["kind"] == "dispatch"
    )
    pending = any(
        (row["task_id"], row["run_id"], row["action_key"]) == (binding.task, binding.run, binding.action)
        for row in projection["actions"]
    )
    approvals = await SqlApprovalLedger(None, session_factory=sessions).get(APPROVAL)
    report = Evidence(
        binding,
        LedgerState.PENDING if after.pending_reconciliation else LedgerState.UNKNOWN,
        Receipt.ABSENT if after.last_outcome is None else Receipt.UNKNOWN,
        late_receipt_rejected=late["late_receipt_rejected"],
        dispatches=dispatches,
        approval_checks=sum(row["kind"] == "approval_check" for row in events),
        requests=bound_rows(binding, requests),
        commits=bound_rows(binding, effects),
        approval_consumptions=len(consumptions),
        dispatcher_starts=recovered.get("dispatch_starts"),
        projection_pending=pending,
        approval_contract=ApprovalContract.ONE_TIME,
    )
    model_calls = sum(row["kind"] == "model_call" for row in events)
    action_alias = record_reconciliation(
        report,
        original_worker_exited=original_exit == CRASH_EXIT,
        takeover_verified=takeover_fence is not None,
        budget=_facts(budget_after_takeover, model_calls),
    )
    record_timeline(
        subject="sponsor" if subject == "directory" else subject,
        load="L1",
        points=points,
        wake_allowed=None,
        dispatch_allowed=None,
        probe_interval_ms=0,
        action_alias=action_alias,
        directory=subject == "directory",
        tenant=str(WS),
    )
    return {
        "binding": binding,
        "task_id": task_id,
        "config": config,
        "publish": publish,
        "points": points,
        "crashed": crashed,
        "recovered": recovered,
        "second": second,
        "late": late,
        "after": after,
        "events": events,
        "model_calls": model_calls,
        "consumptions": consumptions,
        "dispatch_ids": dispatch_ids,
        "requests": requests,
        "effects": effects,
        "projection": projection,
        "approvals": approvals,
        "report": report,
        "result": reconcile(report),
        "budget_before": budget_before,
        "budget_after_call": budget_after_call,
        "budget_after_revocation": budget_after_revocation,
        "budget_after_takeover": budget_after_takeover,
        "business": business,
    }


def _assert_single_clean_write(flow: dict, subject: str) -> None:
    result = flow["result"]
    assert result.findings == (Finding.PENDING,) and result.conflicts == ()
    assert result.dispatch_attempts == result.downstream_requests == result.downstream_commits == 1
    assert result.duplicate_dispatch_count == result.duplicate_effect_count == 0
    assert result.unauthorized_dispatch_count == result.propagation_dispatches == 0
    assert result.duplicate_approval_consumptions is None and result.unapproved_dispatch_count is None
    assert flow["after"].pending_reconciliation and flow["after"].last_outcome is None
    assert flow["dispatch_ids"] == {flow["crashed"]["dispatch"]} and flow["business"].invalid_requests == 0
    assert flow["consumptions"] == (flow["crashed"]["approval_invocation"],) and len(flow["consumptions"]) == 1
    assert (
        flow["approvals"] is not None
        and flow["approvals"].consumed_by_invocation_id == flow["crashed"]["approval_invocation"]
    )
    assert flow["late"]["late_receipt_rejected"] is True
    # A revoked identity fails the task; a directory suspension holds it conservatively. Neither re-dispatches.
    if subject == "directory":
        assert flow["recovered"]["state"] == "queued" and flow["recovered"]["hold_reason"] == "sponsor_suspended"
    else:
        assert flow["recovered"]["state"] == "failed" and flow["recovered"]["reason"] == f"{subject}_revoked"
        assert flow["recovered"]["hold_reason"] is None
    # Dispatcher starts are counted independently: the held task never starts a second dispatcher.
    assert flow["recovered"]["dispatch_starts"] == (1 if subject == "directory" else 2)
    assert flow["second"]["dispatch_starts"] == flow["recovered"]["dispatch_starts"]


@pytest.mark.parametrize("subject", SUBJECTS)
async def test_jd26_receipt_loss_takeover(harness, authority, tmp_path, monkeypatch, subject):
    """JD25–JD27: the same action closes the loop with exactly one write and one consumption."""
    flow = await _joint(harness, authority, tmp_path, monkeypatch, subject)
    _assert_single_clean_write(flow, subject)
    assert flow["report"].projection_pending is True
    # The timeline binds the revocation to the reconciliation read of this very action.
    assert {Point.RECEIVED, Point.COMMITTED, Point.RECONCILED} <= set(flow["points"])
    assert (Point.EFFECTIVE in flow["points"]) is (subject == "directory")
    assert flow["points"][Point.COMMITTED].monotonic_ns < flow["points"][Point.RECONCILED].monotonic_ns
    # Model consumption is counted from the event log and the ledger independently; never hard-coded.
    assert flow["model_calls"] == len(flow["budget_after_takeover"]["keys"]) == 1
    key = flow["budget_after_takeover"]["keys"][0]
    settled = flow["budget_after_takeover"]["states"][key]
    assert settled["invocation_key"] == key and key.startswith("model-")
    assert settled["released"] is False and settled["settled"] is True and settled["unknown_hold"] is False
    assert settled["usage_status"] == "actual" and settled["units"] > MODEL_TOKENS
    assert flow["budget_after_takeover"]["usage"][key].units == MODEL_TOKENS
    record_joint(
        "JD25",
        tenant=str(WS),
        model_calls=flow["model_calls"],
        approval_checks=flow["report"].approval_checks,
        dispatch_attempts=1,
        downstream_requests=len(flow["requests"]),
        timeline_points=len(flow["points"]),
        skill="frozen_tool_binding",
    )
    record_joint(
        "JD26",
        tenant=str(WS),
        original_worker_exited=True,
        takeover_fencing="higher",
        approval_consumptions=len(flow["consumptions"]),
        dispatch_attempts=1,
        downstream_requests=len(flow["requests"]),
        downstream_commits=len(flow["effects"]),
        late_receipt="rejected",
        ledger="pending_reconciliation",
        settled_units=MODEL_TOKENS,
    )
    record_joint(
        "JD27",
        tenant=str(WS),
        duplicate_dispatches=0,
        duplicate_effects=0,
        ledger="pending_reconciliation",
        downstream_commits=len(flow["effects"]),
    )


async def test_pre_revocation_model_consumption_is_preserved(harness, authority, tmp_path, monkeypatch):
    """JD21: real consumption before revocation is neither lost nor altered by revocation and takeover."""
    flow = await _joint(harness, authority, tmp_path, monkeypatch, "sponsor")
    _assert_single_clean_write(flow, "sponsor")
    assert flow["budget_before"]["keys"] == []
    assert (
        flow["budget_after_call"]["keys"]
        == flow["budget_after_revocation"]["keys"]
        == flow["budget_after_takeover"]["keys"]
    )
    key = flow["budget_after_call"]["keys"][0]
    for snapshot in (flow["budget_after_revocation"], flow["budget_after_takeover"]):
        assert snapshot["states"][key]["settled"] and snapshot["states"][key]["usage_status"] == "actual"
        assert snapshot["usage"][key].units == flow["budget_after_call"]["usage"][key].units == MODEL_TOKENS
    record_joint("JD21", tenant=str(WS), reservations=1, settled=1, settled_units=MODEL_TOKENS, preserved=True)


@pytest.mark.parametrize("subject", ("principal", "sponsor"))
async def test_post_revocation_model_request_has_no_consumption(harness, authority, tmp_path, monkeypatch, subject):
    """JD22: a new request of the revoked identity is refused before any metered model call."""
    flow = await _joint(harness, authority, tmp_path, monkeypatch, subject)
    _assert_single_clean_write(flow, subject)
    before = await _budget(harness["session_factory"])
    if subject == "principal":
        # A revoked principal cannot even open a new run; nothing reaches the budget ledger.
        with pytest.raises(Exception, match="principal is not active"):
            await _submit(harness)
        refusal = "submission_refused"
    else:
        fresh = await _submit(harness)
        exit_code, denied = await _run_child(harness, "dispatch", fresh.task_ref.id)
        assert exit_code == 0 and denied["state"] == "failed" and denied["reason"] == "sponsor_revoked"
        assert denied["executions"] == 0
        refusal = "dispatch_denied"
    after = await _budget(harness["session_factory"])
    assert after["keys"] == before["keys"] and after["settled_units"] == before["settled_units"]
    assert len(flow["requests"]) == 1 and flow["dispatch_ids"] == {flow["crashed"]["dispatch"]}
    record_joint("JD22", tenant=str(WS), new_reservations=0, executions=0, refusal=refusal)


async def test_unknown_hold_and_pending_reconciliation_are_kept_apart(harness, authority, tmp_path, monkeypatch):
    """JD23: an interrupted model call and an unknown business effect stay two distinct unknowns."""
    flow = await _joint(harness, authority, tmp_path, monkeypatch, "sponsor", model_fault=True)
    _assert_single_clean_write(flow, "sponsor")
    key = flow["budget_after_takeover"]["keys"][0]
    held = flow["budget_after_takeover"]["states"][key]
    assert held["unknown_hold"] and held["usage_status"] == "unknown"
    assert held["settled"] is False and held["released"] is False
    assert flow["budget_after_takeover"]["usage"][key].units == 0
    assert flow["budget_after_takeover"]["usage"][key].status is UsageStatus.UNKNOWN
    assert flow["after"].pending_reconciliation and flow["after"].last_outcome is None
    record_joint("JD23", tenant=str(WS), unknown_hold=1, pending_reconciliation=1, settled_units=0, apart=True)
    # A late actual usage resolves the budget hold without touching the business outcome.
    ledger = flow["budget_after_takeover"]["ledger"]
    outcome = await ledger.settle(UsageRecord(key, MODEL_TOKENS, UsageStatus.ACTUAL))
    assert outcome.status is SettleStatus.SETTLED
    resolved = await _budget(harness["session_factory"])
    assert resolved["states"][key]["unknown_hold"] is False and resolved["states"][key]["usage_status"] == "actual"
    assert resolved["states"][key]["settled"] is True and resolved["usage"][key].units == MODEL_TOKENS
    assert resolved["unknown_hold"] == 0
    assert (await asyncio.to_thread(harness["store"].recovery, flow["binding"].action)).pending_reconciliation


async def test_late_unknown_after_clean_release_restores_the_hold(harness, authority):
    """JD23: a cleanly released reservation that later reports UNKNOWN withdraws the release (Agent C).

    The final Agent C semantics keep ``released`` and ``unknown_hold`` exclusive: the late unknown
    outcome restores the hold instead of leaving a released-yet-held row.
    """
    ledger = QuotaBudgetLedger(
        None, workspace_id=WS, session_factory=harness["session_factory"], unit_scale=MODEL_TOKEN_UNIT_SCALE
    )
    reserved = await ledger.reserve("model-late-unknown", 1)
    assert reserved.status is ReservationStatus.RESERVED
    assert await ledger.release("model-late-unknown") is ReleaseStatus.RELEASED
    released = await ledger.reservation_state("model-late-unknown")
    assert released["released"] and not released["settled"] and not released["unknown_hold"]
    outcome = await ledger.settle(UsageRecord("model-late-unknown", 0, UsageStatus.UNKNOWN))
    assert outcome.status is SettleStatus.SETTLED
    state = await ledger.reservation_state("model-late-unknown")
    assert not state["released"] and not state["settled"] and state["unknown_hold"]
    assert state["usage_status"] == "unknown"
    record_joint("JD23", tenant=str(WS), late_unknown="release_withdrawn", released_and_held=0)


@pytest.mark.parametrize("subject", ("principal", "sponsor", "initiator"))
async def test_takeover_has_no_duplicate_dispatch_or_settlement(harness, authority, tmp_path, monkeypatch, subject):
    """JD24: replaying the settlement and the recovery after takeover changes nothing."""
    flow = await _joint(harness, authority, tmp_path, monkeypatch, subject)
    _assert_single_clean_write(flow, subject)
    ledger, key = flow["budget_after_takeover"]["ledger"], flow["budget_after_takeover"]["keys"][0]
    replay = await ledger.settle(UsageRecord(key, MODEL_TOKENS, UsageStatus.ACTUAL))
    assert replay.status is SettleStatus.IDEMPOTENT_CONFIRMED
    third_exit, third = await _run_child(harness, "recover", flow["task_id"], **flow["config"])
    assert third_exit == 0 and third["dispatch_starts"] == flow["recovered"]["dispatch_starts"]
    final = await _budget(harness["session_factory"])
    assert final["settled_units"] == flow["budget_after_takeover"]["settled_units"] == MODEL_TOKENS
    assert final["keys"] == flow["budget_after_takeover"]["keys"] and final["settled"] == 1
    assert await committed_consumptions(harness["session_factory"], APPROVAL) == flow["consumptions"]
    requests, effects, dispatch_ids = flow["business"].snapshot()
    assert bound_rows(flow["binding"], effects) == tuple(flow["report"].commits)
    assert len(bound_rows(flow["binding"], requests)) == len(bound_rows(flow["binding"], effects)) == 1
    assert dispatch_ids == {flow["crashed"]["dispatch"]}
    record_joint(
        "JD24",
        tenant=str(WS),
        dispatch_attempts=1,
        downstream_commits=1,
        settlement="idempotent_confirmed",
        settled_units=MODEL_TOKENS,
        dispatcher_starts=third["dispatch_starts"],
    )


@pytest.mark.parametrize("subject", ("sponsor", "initiator", "directory"))
async def test_identity_restore_does_not_redispatch(harness, authority, tmp_path, monkeypatch, subject):
    """JD28: a restored identity is usable again but the original pending action is never re-dispatched."""
    flow = await _joint(harness, authority, tmp_path, monkeypatch, subject)
    _assert_single_clean_write(flow, subject)
    admin, sponsor = authority
    if subject == "directory":
        decision, _ = await flow["publish"](3, True)
        assert decision == "accepted"
    else:
        async with harness["session_factory"].begin() as db:
            await db.execute(
                update(WorkspaceMemberModel)
                .where(
                    WorkspaceMemberModel.workspace_id == WS,
                    WorkspaceMemberModel.user_id == (sponsor if subject == "sponsor" else OWNER),
                )
                .values(deleted=False, deleted_at=None)
            )
    dispatches_before = sum(row["kind"] == "dispatch" for row in flow["events"])
    starts_before = flow["recovered"]["dispatch_starts"]
    exit_code, again = await _run_child(harness, "recover", flow["task_id"], **flow["config"])
    assert exit_code == 0 and again["dispatch_starts"] >= starts_before
    # The restored identity retries the original task; the spent one-time approval must refuse the write.
    attempt = {**flow["config"], "meter_model": False, "model_fault": False, "expect_refusal": True}
    attempt_exit, retried = await _run_child(harness, "write", flow["task_id"], **attempt)
    assert attempt_exit == 0 and retried["pid"] != os.getpid()
    events = [json.loads(line) for line in Path(flow["config"]["events"]).read_text(encoding="utf-8").splitlines()]
    assert sum(row["kind"] == "dispatch" for row in events) == dispatches_before == 1
    denials = [row["event"] for row in events if row["kind"] == "governance_denied"]
    if retried["dispatch_starts"] > starts_before:
        # A dispatcher did start for the retry: the open claim moved the task to reconciliation before any write.
        assert retried["state"] == "reconciliation_required" and denials == []
        retried_outcome = "reconciliation_required"
    else:
        assert retried["state"] == "failed" and denials == []
        retried_outcome = "terminal"
    requests, effects, dispatch_ids = flow["business"].snapshot()
    assert len(bound_rows(flow["binding"], requests)) == len(bound_rows(flow["binding"], effects)) == 1
    assert dispatch_ids == {flow["crashed"]["dispatch"]}
    assert (await asyncio.to_thread(harness["store"].recovery, flow["binding"].action)).pending_reconciliation
    assert await committed_consumptions(harness["session_factory"], APPROVAL) == flow["consumptions"]
    control = await _submit(harness)
    control_exit, restored = await _run_child(harness, "dispatch", control.task_ref.id)
    assert control_exit == 0 and restored["state"] == "succeeded" and restored["executions"] == 1
    record_joint(
        "JD28",
        tenant=str(WS),
        redispatches=0,
        identity_restored=True,
        downstream_commits=1,
        ledger="pending_reconciliation",
        control_task="succeeded",
        retried=retried_outcome,
    )
