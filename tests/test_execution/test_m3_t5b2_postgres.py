"""Real-process revocation timing and same-action HTTP reconciliation."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import perf_counter_ns
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from hecate_durable.storage.lease import LeaseHandle
from hecate_enterprise.scim.authority import DirectoryProof
from hecate_enterprise.scim.users import router as scim_router
from hecate_governance.action import target_resources_for, tool_arguments_digest
from hecate_governance.approval import ApprovalBinding
from sqlalchemy import select, update

from hecate.contracts.execution.durable import TaskLifecycleState
from hecate.core.composition.governance import (
    GovernanceDeniedError,
    GovernanceMode,
    GovernanceService,
    PlatformGovernance,
)
from hecate.core.config import settings
from hecate.core.database import get_db
from hecate.enterprise.governance_ledgers import SqlActionClaimLedger, SqlApprovalLedger
from hecate.execution.governance_revocation import PrincipalLifecycleRevocation
from hecate.execution.principal_registry import PrincipalRegistry
from hecate.execution.task_control import ReconciliationAuthorizationError, TaskControlService
from hecate.models.agent_principal import AgentPrincipalModel, PrincipalLifecycle
from hecate.models.agent_version import AgentVersionModel
from hecate.models.audit import AuditLogModel
from hecate.models.user import UserModel
from hecate.models.workspace_member import WorkspaceMemberModel, WorkspaceRole
from hecate.ops.tool_decisions import SqlDecisionEvidenceWriter
from hecate.tools.policy.governance_adapter import PipelinePolicyProfile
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
from scripts.m3_t5b2.report import record_approval_race, record_joint, record_reconciliation, record_timeline
from scripts.m3_t5b2.timeline import Point, Stamp
from tests.scenarios._m3_t5b2_process import (
    APPROVAL,
    CRASH_EXIT,
    committed_consumptions,
    ensure_consumption_audit,
)
from tests.scenarios._m3_t5b2_reference_service import ReferenceService
from tests.test_execution._agent_child_db import child_environment
from tests.test_execution._m3_t2_approval_process import TOOL, _identity, save_approval
from tests.test_execution.conftest import HARNESS_ORG as ORG
from tests.test_execution.conftest import HARNESS_OWNER as OWNER
from tests.test_execution.conftest import HARNESS_WS as WS
from tests.test_execution.test_agent_child_run import (
    _add_agent,
    _children_of,
    _declaration_of,
    _submit_parent,
    _worker_of,
)
from tests.test_execution.test_agent_child_run import llm_stub as llm_stub
from tests.test_execution.test_controller_loop_dispatch import _ScriptedAssembly
from tests.test_execution.test_m3_t2_postgres import _run_process, _unrelated_control_submission
from tests.test_execution.test_timer_wait import _TimerPollPort
from tests.test_execution.test_timer_wait import readonly_poll_tool as readonly_poll_tool

pytestmark = [
    pytest.mark.skipif(
        not os.environ.get("HECATE_STEP6_POSTGRES_URL"), reason="requires isolated HECATE_STEP6_POSTGRES_URL"
    ),
    pytest.mark.timeout(150),
]
_ROOT = Path(__file__).resolve().parents[2]


def _service(db, harness):
    return TaskControlService(
        db, store=harness["store"], recorder=harness["store"], backend="postgres", ledger_source="core"
    )


@pytest.fixture
async def authority(harness, monkeypatch):
    """Set up three distinct actors in the isolated schema."""
    monkeypatch.setattr("hecate.execution.task_control._spawn_background", lambda coroutine: coroutine.close())
    admin, sponsor = uuid4(), uuid4()
    async with harness["session_factory"].begin() as db:
        for actor in (admin, sponsor):
            db.add(UserModel(id=actor, email=f"{actor.hex}@example.com", hashed_password=uuid4().hex))
        await db.flush()
        for actor in (admin, sponsor):
            db.add(WorkspaceMemberModel(user_id=actor, workspace_id=WS, role=WorkspaceRole.ADMIN))
        await db.execute(
            update(AgentPrincipalModel)
            .where(AgentPrincipalModel.agent_id == harness["agent_id"])
            .values(owner_user_id=sponsor)
        )
    return admin, sponsor


async def _submit(harness, *, park=False):
    async with harness["session_factory"]() as db:
        submitted = await _service(db, harness).submit(
            workspace_id=WS,
            agent_id=harness["agent_id"],
            user_id=OWNER,
            goal="controlled rehearsal",
            input={"messages": [{"role": "user", "content": "reference action"}]},
        )
    if park:
        store = harness["store"]
        await asyncio.to_thread(store.apply_task_state, submitted.task_ref, TaskLifecycleState.RUNNING)
        await asyncio.to_thread(
            store.apply_task_state,
            submitted.task_ref,
            TaskLifecycleState.WAITING_INPUT,
            extra_update={
                "wait": {
                    "wake_kind": "provide_input",
                    "wait_token": uuid4().hex,
                    "consumed": False,
                    "wait_expires_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
                }
            },
        )
    return submitted


async def _run_child(harness, command, task_id, **config):
    env = child_environment(harness)
    env["HECATE_M3_T5B2_CHILD"] = json.dumps({"lease_clock": harness["clock"].now.isoformat(), **config})
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "tests.scenarios._m3_t5b2_process",
        command,
        task_id,
        cwd=_ROOT,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(75):
            stdout, stderr = await proc.communicate()
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    assert proc.returncode in (0, CRASH_EXIT), stderr.decode(errors="replace")[-6000:]
    return proc.returncode, json.loads(stdout.decode().strip().splitlines()[-1])


async def _revoke(harness, subject, admin, sponsor):
    sessions = harness["session_factory"]
    received = Stamp.local()
    async with sessions.begin() as db:
        if subject == "principal":
            await PrincipalRegistry(db).transition(
                harness["agent_id"],
                PrincipalLifecycle.REVOKED,
                workspace_id=WS,
                actor_id=admin,
            )
        else:
            user = sponsor if subject == "sponsor" else OWNER
            await db.execute(
                update(WorkspaceMemberModel)
                .where(WorkspaceMemberModel.workspace_id == WS, WorkspaceMemberModel.user_id == user)
                .values(deleted=True, deleted_at=datetime.now(UTC)),
            )
    return {Point.RECEIVED: received, Point.COMMITTED: Stamp.local()}


def _stamp(row):
    return Stamp(datetime.fromisoformat(row["utc"]), row["domain"], row["monotonic_ns"])


async def _load_reads(harness, workspace, ready, stop, concurrency, transaction_times):
    async def query():
        while not stop.is_set():
            started = perf_counter_ns()
            async with harness["session_factory"]() as db:
                await db.execute(
                    select(WorkspaceMemberModel.role).where(WorkspaceMemberModel.workspace_id == workspace)
                )
            transaction_times.append((perf_counter_ns() - started) / 1_000_000)
            ready.set()
            await asyncio.sleep(0)

    async with asyncio.TaskGroup() as group:
        for _ in range(concurrency):
            group.create_task(query())


async def _directory_source(harness, monkeypatch, sponsor):
    application = FastAPI()
    application.include_router(scim_router)
    evidence = {}
    mock_subject = "reference-sponsor"
    monkeypatch.setattr(settings, "SCIM_ENABLED", True)
    monkeypatch.setattr(settings, "SCIM_ORGANIZATION_ID", ORG)
    monkeypatch.setattr(settings, "SCIM_BEARER_TOKEN", "reference-directory-token")

    async def session():
        async with harness["session_factory"].begin() as db:
            yield db
        evidence[Point.COMMITTED] = Stamp.local()

    proof = {}

    async def lookup(org, subject):
        assert (org, subject) == (ORG, mock_subject)
        evidence[Point.RECEIVED] = Stamp.local()
        return DirectoryProof(organization_id=org, subject=subject, **proof)

    monkeypatch.setattr("hecate_enterprise.scim.authority._lookup_proof", lookup)
    application.dependency_overrides[get_db] = session
    async with harness["session_factory"].begin() as db:
        await db.execute(
            update(UserModel)
            .where(UserModel.id == sponsor)
            .values(
                scim_organization_id=ORG,
                scim_subject=mock_subject,
                scim_source_version=1,
                scim_valid_until=datetime.now(UTC) + timedelta(minutes=10),
            )
        )

    async def publish(version, active):
        stamp = Stamp.local()
        proof.update(
            version=version,
            active=active,
            effective_at=stamp.utc,
            valid_until=stamp.utc + timedelta(minutes=5),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=application), base_url="http://scim.test"
        ) as client:
            response = await client.post(
                f"/scim/v2/Users/{sponsor}/authority-confirmation",
                headers={"Authorization": "Bearer reference-directory-token"},
            )
        assert response.status_code == 200
        return response.json()["decision"], {**evidence, Point.EFFECTIVE: stamp}

    return publish


@pytest.mark.parametrize(
    ("subject", "load", "directory"),
    [
        pytest.param(subject, load, False, id=f"{load.lower()}-{subject}")
        for subject in ("principal", "sponsor", "initiator")
        for load in ("L1", "L2", "L3", "L4", "L5", "L6")
    ]
    + [pytest.param("sponsor", "L1", True, id="l1-sponsor-scim")],
)
async def test_revocation_latency(harness, authority, tmp_path, monkeypatch, subject, load, directory):
    """Observe the committed change, wake denial and independent dispatcher denial."""
    admin, sponsor = authority
    publish = await _directory_source(harness, monkeypatch, sponsor) if directory else None
    outage = await _submit(harness) if load in {"L5", "L6"} else None
    wake, wake_control = await _submit(harness, park=True), await _submit(harness, park=True)
    dispatch_control = await _submit(harness)
    ready = tmp_path / "reader-ready"
    committed = tmp_path / "committed"
    stop_load, load_started = asyncio.Event(), asyncio.Event()
    transaction_times: list[float] = []
    load_workspace = WS
    if load == "L3":
        async with harness["session_factory"]() as db:
            load_workspace, _ = await _unrelated_control_submission(db, _service(db, harness))
    period = float(os.environ.get("HECATE_M3_T5B2_PROBE_INTERVAL", "0.025"))
    concurrency = int(os.environ.get("HECATE_M3_T5B2_CONCURRENCY", "4"))
    points = {}
    worker_load = load in {"L2", "L3"}
    try:
        async with asyncio.TaskGroup() as group:
            if worker_load:
                group.create_task(
                    _load_reads(harness, load_workspace, load_started, stop_load, concurrency, transaction_times)
                )
            probe = group.create_task(
                _run_child(
                    harness,
                    "probe",
                    wake.task_ref.id,
                    subject=subject,
                    ready=str(ready),
                    committed=str(committed),
                    principal=str(harness["agent_id"]),
                    initiator=str(OWNER),
                    probe_interval=period,
                    contend_pool=load == "L4",
                    dispatch_control=dispatch_control.task_ref.id,
                    wake_control=wake_control.task_ref.id,
                    outage_task=outage.task_ref.id if outage else None,
                    recover_source=load == "L6",
                    expected="suspended" if directory else "revoked",
                )
            )
            try:
                async with asyncio.timeout(25):
                    if worker_load:
                        await load_started.wait()
                    while not ready.is_file() and not probe.done():
                        await asyncio.sleep(period)
                assert ready.is_file()
                if publish:
                    decision, points = await publish(2, False)
                    assert decision == "accepted"
                else:
                    points = await _revoke(harness, subject, admin, sponsor)
                committed.touch()
                exit_code, payload = await probe
            finally:
                stop_load.set()
    except Exception as exc:
        failures = exc.exceptions if isinstance(exc, ExceptionGroup) else (exc,)
        reason = "timeout" if any(isinstance(failure, TimeoutError) for failure in failures) else "observation_failed"
        record_timeline(
            subject=subject,
            load=load,
            points=points,
            wake_allowed=None,
            dispatch_allowed=None,
            probe_interval_ms=period * 1000,
            directory=directory,
            probe_failure=reason,
            background_transaction_ms=transaction_times if worker_load else None,
            tenant=str(WS),
        )
        raise
    assert exit_code == 0 and payload["pid"] != os.getpid()
    points.update({Point(point): _stamp(stamp) for point, stamp in payload["timeline"].items()})
    record_timeline(
        subject=subject,
        load=load,
        points={point: stamp for point, stamp in points.items() if point in {Point.RECEIVED, Point.COMMITTED}}
        if load == "L5"
        else points,
        wake_allowed=_stamp(payload["wake_allowed"]),
        dispatch_allowed=_stamp(payload["dispatch_allowed"]),
        probe_interval_ms=period * 1000,
        pool_wait_ms=payload.get("connection_wait_ms"),
        directory=directory,
        unavailable_held=payload.get("unavailable_held"),
        authority_reads=payload["authority_reads"],
        last_authority_allowed=_stamp(payload["last_authority_allowed"]),
        background_transaction_ms=transaction_times if worker_load else None,
        tenant=str(WS),
    )
    assert points[Point.COMMITTED].monotonic_ns < points[Point.WAKE_DENIED].monotonic_ns
    assert points[Point.COMMITTED].monotonic_ns < points[Point.DISPATCH_DENIED].monotonic_ns
    assert points[Point.RECEIVED].monotonic_ns < points[Point.OBSERVED].monotonic_ns
    if load in {"L5", "L6"}:
        assert payload["unavailable_held"] is True
    if publish:
        assert Point.EFFECTIVE in points
        decision, _ = await publish(1, True)
        assert decision == "replayed_or_older"
        decision, _ = await publish(3, True)
        assert decision == "accepted"
        control = await _submit(harness)
        exit_code, restored = await _run_process(harness, "complete-control", UUID(control.task_ref.id))
        assert exit_code == 0 and restored["state"] == "succeeded"


@pytest.mark.parametrize("subject", ["principal", "sponsor", "initiator"])
async def test_s05_bound_business_effect_survives_revocation(harness, authority, tmp_path, subject):
    """Use one governed action from approval through receipt loss, fencing and projection."""
    admin, sponsor = authority
    submitted = await _submit(harness)
    task_id = submitted.task_ref.id
    store = harness["store"]
    sessions = harness["session_factory"]
    await save_approval(sessions, task_id, APPROVAL)
    await ensure_consumption_audit(sessions)
    binding = Action(str(WS), task_id, submitted.run_ref.id, uuid4().hex, uuid4().hex)
    business = ReferenceService(tmp_path / "reference-ledger.sqlite", binding)
    original_exit, takeover_fence, late_receipt = None, None, None
    crashed, recovered, projection = {}, {}, None
    points = {}
    async with await business.serve() as server:
        port = server.sockets[0].getsockname()[1]
        observed = tmp_path / "platform-events.jsonl"
        config = {
            "url": f"http://127.0.0.1:{port}/{binding.correlation}",
            "action": binding.action,
            "run": binding.run,
            "events": str(observed),
        }
        try:
            original_exit, crashed = await _run_child(harness, "write", task_id, **config)
            assert original_exit == CRASH_EXIT and crashed["receipt_lost"]
            original = LeaseHandle(**crashed["lease"])
            points = await _revoke(harness, subject, admin, sponsor)
            harness["clock"].advance(600)
            recovery_exit, recovered = await _run_child(harness, "recover", task_id, **config)
            assert recovery_exit == 0 and recovered["pid"] != crashed["pid"]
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
            assert late_exit == 0 and late["pid"] != crashed["pid"]
            late_receipt = late["late_receipt_rejected"]
            second_exit, second = await _run_child(harness, "recover", task_id, **config)
            assert second_exit == 0 and second["dispatch_starts"] == recovered["dispatch_starts"]
            async with sessions.begin() as db:
                projection = await _service(db, harness).pending_reconciliation(WS, actor_user_id=admin)
            points[Point.RECONCILED] = Stamp.local()
        finally:
            after = await asyncio.to_thread(store.recovery, binding.action)
            approvals = await SqlApprovalLedger(None, session_factory=sessions).get(APPROVAL)
            consumptions = await committed_consumptions(sessions, APPROVAL)
            requests, effects, dispatch_ids = business.snapshot()
            events = (
                [json.loads(line) for line in observed.read_text(encoding="utf-8").splitlines()]
                if observed.exists()
                else None
            )
            dispatches = (
                tuple(
                    Dispatch(row["event"], Authorization.DENIED if row["recovery"] else Authorization.ALLOWED)
                    for row in events
                    if row["kind"] == "dispatch"
                )
                if events is not None
                else None
            )
            pending = (
                any(
                    (row["task_id"], row["run_id"], row["action_key"]) == (binding.task, binding.run, binding.action)
                    for row in projection["actions"]
                )
                if projection is not None
                else None
            )
            report = Evidence(
                binding,
                LedgerState.PENDING if after.pending_reconciliation else LedgerState.UNKNOWN,
                Receipt.ABSENT if crashed.get("receipt_lost") and after.last_outcome is None else Receipt.UNKNOWN,
                late_receipt_rejected=late_receipt,
                dispatches=dispatches,
                approval_checks=sum(row["kind"] == "approval_check" for row in events) if events is not None else None,
                requests=bound_rows(binding, requests),
                commits=bound_rows(binding, effects),
                approval_consumptions=len(consumptions),
                dispatcher_starts=recovered.get("dispatch_starts"),
                projection_pending=pending,
                approval_contract=ApprovalContract.ONE_TIME,
            )
            action_alias = record_reconciliation(
                report, original_worker_exited=original_exit == CRASH_EXIT, takeover_verified=takeover_fence is not None
            )
            record_timeline(
                subject=subject,
                load="L1",
                points=points,
                wake_allowed=None,
                dispatch_allowed=None,
                probe_interval_ms=0,
                action_alias=action_alias,
                tenant=str(WS),
            )
    assert recovered["state"] == "failed" and recovered["reason"] == f"{subject}_revoked"
    assert after.last_outcome is None and pending is True
    assert projection["tasks"][0]["lifecycle_state"] == "failed"
    assert business.invalid_requests == 0 and dispatch_ids == {crashed["dispatch"]}
    assert approvals is not None and approvals.consumed_by_invocation_id == crashed["approval_invocation"]
    # The committed transition audit proves exactly one consumption; its normalized invocation key and the
    # downstream dispatch identifier are different identifiers bound by the same crashed execution.
    assert consumptions == (crashed["approval_invocation"],) and not consumptions[0].startswith(crashed["dispatch"])
    assert reconcile(report).findings == (Finding.PENDING,)
    assert len(report.requests) == len(report.commits) == 1
    async with sessions() as db:
        audit = await db.scalar(select(AuditLogModel).where(AuditLogModel.action == "task_reconciliation_read"))
        assert audit is not None
        with pytest.raises(ReconciliationAuthorizationError):
            await _service(db, harness).pending_reconciliation(WS, actor_user_id=uuid4())


async def test_s06_approval_race_evidence(harness, authority, tmp_path):
    """Separate completed registry calls from the committed one-time approval."""
    submitted = await _submit(harness)
    task_id = submitted.task_ref.id
    sessions = harness["session_factory"]
    approval_ref = "approval-race"
    await save_approval(sessions, task_id, approval_ref)
    outcomes = await asyncio.gather(
        *(
            _run_process(harness, f"approval-race-{suffix}", UUID(task_id), HECATE_M3_T2_APPROVAL_BARRIER=str(tmp_path))
            for suffix in ("a", "b")
        )
    )
    binding = await SqlApprovalLedger(None, session_factory=sessions).get(approval_ref)
    observed = [row for code, row in outcomes if code == 0]
    contenders = len({row["pid"] for row in observed})
    invocations = sum(row["business_calls"] for row in observed)
    consumed = int(binding.consumed_by_invocation_id is not None) if binding else None
    record_approval_race(contenders=contenders, approval_consumptions=consumed, dispatch_attempts=invocations)
    assert contenders == 2 and consumed == invocations == 1
    assert {row["violation"] for row in observed} == {None, "approval_binding_invalid"}


async def test_revoked_timer_does_not_consume_wait(harness, authority, readonly_poll_tool):
    """Observe the normal timer scanner in a new process after principal revocation."""
    assembly = _ScriptedAssembly(_TimerPollPort())
    assembly.patch()
    try:
        async with harness["session_factory"].begin() as db:
            await db.execute(
                update(AgentVersionModel)
                .where(AgentVersionModel.agent_id == harness["agent_id"])
                .values(config_snapshot={"model": "stub", "tools": ["query_inventory"]}),
            )
        async with harness["session_factory"]() as db:
            submitted = await _service(db, harness).submit(
                workspace_id=WS,
                agent_id=harness["agent_id"],
                user_id=OWNER,
                goal="timed reference",
                input={
                    "messages": [{"role": "user", "content": "reference poll"}],
                    "controller_loop": True,
                    "controller": {"max_turns": 8, "timer_wait": {}},
                },
            )
        task = submitted.task_ref
        assert await _worker_of(harness).dispatch_once(task)
        parked = await asyncio.to_thread(harness["store"].get_task_state, task)
        assert parked is not None and parked.lifecycle_state is TaskLifecycleState.WAITING_INPUT, parked
        assert parked.extra["wait"]["wake_kind"] == "timer"
    finally:
        assembly.unpatch()
    await _revoke(harness, "principal", *authority)
    code, state = await _run_child(harness, "timer", task.id)
    assert code == 0 and state["pid"] != os.getpid()
    assert state["state"] == "failed" and state["reason"] == "principal_revoked"
    assert state["woken"] == 0 and state["wait_consumed"] is False


async def test_child_callback_rechecks_revoked_parent(harness, authority, llm_stub):
    """A normally completed child cannot consume a revoked parent's wait."""
    async with harness["session_factory"].begin() as db:
        await db.execute(
            update(AgentPrincipalModel).where(AgentPrincipalModel.id == harness["agent_id"]).values(owner_user_id=OWNER)
        )
    target = await _add_agent(harness, "rehearsal child")
    parent = await _submit_parent(harness, _declaration_of(harness, target))
    worker = _worker_of(harness)
    store = harness["store"]
    assert await worker.dispatch_once(parent.task_ref)
    parked = await asyncio.to_thread(store.get_task_state, parent.task_ref)
    assert parked is not None and parked.lifecycle_state is TaskLifecycleState.WAITING_INPUT, parked
    children = _children_of(harness, parent.task_ref)
    assert len(children) == 1
    child, _ = children[0]
    await _revoke(harness, "principal", *authority)
    assert await worker.dispatch_once(child)
    child_state = await asyncio.to_thread(store.get_task_state, child)
    assert child_state is not None and child_state.lifecycle_state is TaskLifecycleState.SUCCEEDED
    parent_state = await asyncio.to_thread(store.get_task_state, parent.task_ref)
    assert parent_state is not None and parent_state.lifecycle_state is TaskLifecycleState.FAILED
    assert parent_state.extra["last_error"] == "principal_revoked"
    assert parent_state.extra["wait"]["consumed"] is False
    assert not await asyncio.to_thread(store.list_input_revisions, parent.task_ref)


@pytest.mark.parametrize(("field", "value"), [("sku", "different-order"), ("recipient", "different-receiver")])
async def test_s06_approval_rejects_changed_object_or_recipient(harness, authority, field, value):
    """A change in either approved field leaves the binding unspent."""
    submitted = await _submit(harness)
    task_id = submitted.task_ref.id
    sessions = harness["session_factory"]
    args = {"sku": "original-order", "recipient": "original-receiver"}
    actor = _identity(task_id)
    approvals = SqlApprovalLedger(None, session_factory=sessions)
    await approvals.save(
        ApprovalBinding(
            approval_ref="bound-transfer",
            principal_fingerprint=PlatformGovernance.build_principal({}, actor).fingerprint(),
            tool_name=TOOL,
            arguments_digest=tool_arguments_digest(args),
            target_resources=target_resources_for(args),
            task_scope=task_id,
            issued_at=datetime.now(UTC),
        ),
    )
    await approvals.decide(
        "bound-transfer", approved=True, reason="reference approval", decided_by="reference approver"
    )

    class BusinessRegistry:
        async def describe(self, name):
            return {"name": name, "risk_level": "low"}

        async def execute(self, *args, **kwargs):
            pytest.fail("an invalid approval yielded a business dispatch")

    async with sessions() as db:
        governance = PlatformGovernance(
            GovernanceService(
                PipelinePolicyProfile(rules=[{"action": "ask", "tool_pattern": TOOL, "priority": 5}]),
                approval_ledger=approvals,
                revocation=PrincipalLifecycleRevocation(db),
            ),
            GovernanceMode.ENFORCED,
            workspace_id=str(WS),
            identity=actor,
            action_claims=SqlActionClaimLedger(None, session_factory=sessions),
            evidence_writer=SqlDecisionEvidenceWriter(session_factory=sessions),
        )
        with pytest.raises(GovernanceDeniedError) as refused:
            await governance.execute_tool(
                BusinessRegistry(),
                TOOL,
                {**args, field: value},
                {"invocation_id": "changed-binding", "approval_ref": "bound-transfer"},
            )
        assert refused.value.violation.value == "approval_binding_invalid"
    binding = await approvals.get("bound-transfer")
    assert binding is not None and binding.consumed_by_invocation_id is None
    record_joint(
        "JD15",
        tenant=str(WS),
        consumed=False,
        violation="approval_binding_invalid",
        changed=field,
        business_calls=0,
    )
