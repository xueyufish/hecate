"""Child-side observations for the reference PostgreSQL rehearsal."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
from hecate_durable.storage.lease import LeaseHandle, LeaseManager, StaleFenceError
from hecate_durable.storage.store import LateOutcomeError
from hecate_durable.worker import DurableWorker
from hecate_governance.action import tool_arguments_digest
from hecate_governance.approval import ActionRequest, ConsumeOutcome, ConsumeStatus
from sqlalchemy import event, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from hecate.contracts.execution.durable import (
    ActionIntent,
    ActionOutcome,
    ActionOutcomeRecord,
    ControlCommandKind,
    ToolSideEffectClass,
)
from hecate.core.composition.governance import (
    GovernanceDeniedError,
    GovernanceMode,
    GovernanceService,
    PlatformGovernance,
)
from hecate.enterprise.governance_ledgers import SqlActionClaimLedger, SqlApprovalLedger
from hecate.execution.governance_revocation import PrincipalLifecycleRevocation
from hecate.execution.principal_status import AuthorityState, read_principal_authority
from hecate.execution.task_control import TaskControlService, task_ref_of
from hecate.execution.task_dispatcher import PlatformTaskDispatcher
from hecate.execution.timer_wait_wake import TimerWaitWaker
from hecate.ops.tool_decisions import SqlDecisionEvidenceWriter
from hecate.tools.policy.governance_adapter import PipelinePolicyProfile
from scripts.m3_t5b2.timeline import Stamp
from tests.test_execution._agent_child_db import open_store_and_sessions
from tests.test_execution._m3_t2_approval_process import ARGUMENTS, TOOL, _identity

CRASH_EXIT = 74
APPROVAL = "m3-t5b2-crash-approval"
CONSUMPTION_AUDIT = "approval_consumption_audit"
MODEL_TOKENS = 5


def _emit(**data):
    print(json.dumps(data, default=lambda value: value.isoformat(), allow_nan=False), flush=True)


class AuditedApprovalLedger(SqlApprovalLedger):
    """Record every committed one-time consumption in the same transaction as its CAS.

    A lost race, a rebound of the same action or a rolled-back transaction leaves
    no row, so the audit can be read back as the number of real transitions.
    """

    async def consume(self, approval_ref: str, request: ActionRequest, *, now: datetime) -> ConsumeOutcome:
        if self._factory is not None:
            async with self._factory.begin() as db:
                return await AuditedApprovalLedger(db).consume(approval_ref, request, now=now)
        outcome = await super().consume(approval_ref, request, now=now)
        binding = outcome.binding
        if outcome.status is ConsumeStatus.CONSUMED and binding is not None and binding.one_time:
            await self._db.execute(
                text(
                    f"INSERT INTO {CONSUMPTION_AUDIT} (approval_ref, invocation_id, consumer_pid) "  # noqa: S608
                    "VALUES (:approval_ref, :invocation_id, :pid)"
                ),
                {"approval_ref": approval_ref, "invocation_id": request.invocation_id, "pid": os.getpid()},
            )
        return outcome


async def ensure_consumption_audit(session_factory) -> None:
    """Create the audit table inside the isolated test schema before any child runs."""
    async with session_factory.begin() as db:
        await db.execute(
            text(
                f"CREATE TABLE IF NOT EXISTS {CONSUMPTION_AUDIT} ("  # noqa: S608
                "seq BIGSERIAL PRIMARY KEY, approval_ref TEXT NOT NULL, invocation_id TEXT NOT NULL, "
                "consumer_pid INTEGER NOT NULL, recorded_at TIMESTAMPTZ NOT NULL DEFAULT now())"
            )
        )


async def committed_consumptions(session_factory, approval_ref: str) -> tuple[str, ...]:
    """Read back committed transitions for one approval; the caller checks their ownership."""
    async with session_factory() as db:
        rows = await db.execute(
            text(f"SELECT invocation_id FROM {CONSUMPTION_AUDIT} WHERE approval_ref = :ref ORDER BY seq"),  # noqa: S608
            {"ref": approval_ref},
        )
        return tuple(row[0] for row in rows.all())


async def _metered_model_call(sessions, workspace_id: str, *, fault: bool = False) -> None:
    """Charge one provider call through the production budget gate of the workspace."""
    from hecate.core.composition.governance import GovernedModelService, build_platform_governance
    from hecate.core.config import settings

    settings.QUOTA_ENABLED = True

    class Provider:
        async def chat(self, **kwargs):
            if fault:
                raise ConnectionError("controlled provider interruption")
            return SimpleNamespace(
                content="reference model result",
                usage={"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": MODEL_TOKENS},
            )

    async with sessions() as db:
        model = GovernedModelService(Provider(), build_platform_governance(db, workspace_id=UUID(workspace_id)))
        if fault:
            try:
                await model.chat(messages=[{"role": "user", "content": "reference"}], max_tokens=8)
            except ConnectionError:
                return
            raise RuntimeError("the controlled provider fault did not surface")
        await model.chat(messages=[{"role": "user", "content": "reference"}], max_tokens=8)


class _ObservedDispatcher(PlatformTaskDispatcher):
    def __init__(self, store, sessions):
        super().__init__(store, sessions)
        self.authority_checks = []
        self.executions = []

    async def _dispatch_authority(self, *args, **kwargs):
        verdict = await super()._dispatch_authority(*args, **kwargs)
        self.authority_checks.append((verdict.reason, asdict(Stamp.local())))
        return verdict

    async def _execute(self, db, context, **kwargs):
        self.executions.append(asdict(Stamp.local()))
        return {"status": "succeeded", "content": "reference model result"}


async def _endpoint_probes(store, engine, sessions, config, task_ref, payload):
    dispatcher = _ObservedDispatcher(store, sessions)
    worker = DurableWorker(store, dispatcher, leases=store.leases)
    control = task_ref_of(config["dispatch_control"])
    dispatch_target = task_ref_of(config["wake_control"])
    await worker.dispatch_once(control)
    assert len(dispatcher.executions) == 1
    dispatch_allowed = dispatcher.executions[0]

    async def wake(ref, command_id):
        state = await asyncio.to_thread(store.get_task_state, ref)
        assert state is not None
        async with sessions() as db:
            service = TaskControlService(
                db, store=store, recorder=store, backend="postgres", ledger_source="core", worker=worker
            )
            issued = await service.issue_command(
                workspace_id=UUID(payload["workspace_id"]),
                task_id=UUID(ref.id),
                kind=ControlCommandKind.PROVIDE_INPUT,
                issuer="verified-operator-in-test",
                command_id=command_id,
                detail_ns={"wait_token": state.extra["wait"]["wait_token"]},
            )
        final = await asyncio.to_thread(store.get_task_state, ref)
        assert final is not None
        return issued, final

    wake_control = task_ref_of(config["wake_control"])
    _, before = await wake(wake_control, "m3t5b2-before-change")
    assert before.lifecycle_state.value == "queued" and before.extra["wait"]["consumed"]
    wake_allowed = asdict(Stamp.local())

    kwargs = {
        "workspace_id": UUID(payload["workspace_id"]),
        "agent_id": UUID(payload["agent_id"]),
        "principal_id": UUID(config["principal"]),
        "initiator_user_id": UUID(config["initiator"]),
    }

    async def read():
        async with sessions() as db:
            return await read_principal_authority(db, **kwargs)

    timeline = {}
    active = await read()
    assert active is not None
    subject = config["subject"]
    state_expected = AuthorityState(config["expected"])
    denial_reason = f"{subject}_{state_expected.value}"
    unavailable_held = None
    if config["outage_task"]:

        def unavailable(connection, cursor, statement, parameters, context, executemany):
            if "agent_principals.lifecycle" in statement:
                raise OperationalError(None, None, OSError("controlled authority read failure"))

        event.listen(engine.sync_engine, "before_cursor_execute", unavailable)
        try:
            lookup = await read()
            assert lookup.reason_codes == ("authority_unavailable",)
            outage = task_ref_of(config["outage_task"])
            await worker.dispatch_once(outage)
            state = await asyncio.to_thread(store.get_task_state, outage)
            unavailable_held = state.lifecycle_state.value == "queued" and "authority_hold_reason" in state.extra
            assert unavailable_held and len(dispatcher.executions) == 1
            if config["recover_source"]:
                Path(config["ready"]).touch()
                async with asyncio.timeout(12):
                    while not Path(config["committed"]).is_file():
                        await asyncio.sleep(config["probe_interval"])
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", unavailable)
    assert getattr(active, f"{subject}_state") is AuthorityState.ACTIVE
    last_authority_allowed = asdict(Stamp.local())
    authority_reads = 1
    connection_wait_ms = None
    if config["contend_pool"]:
        constrained = create_async_engine(
            engine.url,
            connect_args={"server_settings": {"search_path": os.environ["HECATE_AGENT_CHILD_SCHEMA"]}},
            pool_size=1,
            max_overflow=0,
        )
        limited = async_sessionmaker(constrained)

        async def read_contended():
            async with limited() as db:
                started = Stamp.local()
                await db.connection()
                wait = (Stamp.local().monotonic_ns - started.monotonic_ns) / 1_000_000
                return await read_principal_authority(db, **kwargs), wait

        try:
            async with constrained.connect():
                Path(config["ready"]).touch()
                first_read = asyncio.create_task(read_contended())
                async with asyncio.timeout(12):
                    while not Path(config["committed"]).is_file():
                        await asyncio.sleep(config["probe_interval"])
                await asyncio.sleep(config["probe_interval"])
            facts, connection_wait_ms = await first_read
            authority_reads += 1
            assert getattr(facts, f"{subject}_state") is state_expected
            timeline["t3"] = asdict(Stamp.local())
        finally:
            await constrained.dispose()
    else:
        Path(config["ready"]).touch()
        async with asyncio.timeout(12):
            while True:
                facts = await read()
                authority_reads += 1
                if getattr(facts, f"{subject}_state") is state_expected:
                    timeline["t3"] = asdict(Stamp.local())
                    break
                if getattr(facts, f"{subject}_state") is AuthorityState.ACTIVE:
                    last_authority_allowed = asdict(Stamp.local())
                await asyncio.sleep(config["probe_interval"])

    async def observe_wake():
        issued, final = await wake(task_ref, "m3t5b2-after-change")
        assert issued.record.state.value == ("rejected" if state_expected is AuthorityState.REVOKED else "requested")
        assert issued.detail == denial_reason
        assert final.extra["wait"]["consumed"] is False
        timeline["t4"] = asdict(Stamp.local())

    async def observe_dispatch():
        await worker.dispatch_once(dispatch_target)
        denial = next(stamp for reason, stamp in dispatcher.authority_checks if reason == denial_reason)
        state = await asyncio.to_thread(store.get_task_state, dispatch_target)
        assert state is not None and state.lifecycle_state.value == (
            "failed" if state_expected is AuthorityState.REVOKED else "queued"
        )
        assert len(dispatcher.executions) == 1
        timeline["t5"] = denial

    await asyncio.gather(observe_wake(), observe_dispatch())
    _emit(
        pid=os.getpid(),
        timeline=timeline,
        wake_allowed=wake_allowed,
        dispatch_allowed=dispatch_allowed,
        connection_wait_ms=connection_wait_ms,
        unavailable_held=unavailable_held,
        last_authority_allowed=last_authority_allowed,
        authority_reads=authority_reads,
    )


async def _write_then_exit(store, sessions, config, task_ref, payload, *, recovering):
    def log(kind, event=None):
        with Path(config["events"]).open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"kind": kind, "event": event, "recovery": recovering}) + "\n")

    if not recovering and config.get("meter_model"):
        # The Skill's model call is metered first and reported separately from the business write.
        await _metered_model_call(sessions, payload["workspace_id"], fault=bool(config.get("model_fault")))
        log("model_call_unknown" if config.get("model_fault") else "model_call", os.getpid())

    class ObservedGovernanceService(GovernanceService):
        async def check_approval(self, *args, **kwargs):
            log("approval_check")
            return await super().check_approval(*args, **kwargs)

    class ReferenceDispatcher(PlatformTaskDispatcher):
        async def __call__(self, dispatch_ref, record, lease, **kwargs):
            self.dispatch_lease = lease
            await super().__call__(dispatch_ref, record, lease, **kwargs)

        async def _execute(self, db, context, **kwargs):
            lease = self.dispatch_lease
            run_ref = await asyncio.to_thread(store.run_for_task, task_ref)
            assert run_ref is not None and run_ref.id == config["run"]
            action = config["action"]
            dispatch_id = uuid4().hex

            class ReferenceRegistry:
                async def describe(self, name):
                    return {"name": name, "risk_level": "low"}

                async def execute(self, name, args, context=None):
                    await asyncio.to_thread(
                        store.record_intent_ex,
                        ActionIntent(
                            action, name, tool_arguments_digest(args), ToolSideEffectClass.NON_IDEMPOTENT_WRITE
                        ),
                        task_ref=task_ref,
                        run_ref=run_ref,
                        execution_id=action,
                        lease=lease,
                    )
                    receipt, claim = await asyncio.to_thread(store.claim_ex, action, holder=lease.holder, lease=lease)
                    assert receipt.claimed and claim
                    async with httpx.AsyncClient(trust_env=False, timeout=8) as client:
                        try:
                            log("dispatch", dispatch_id)
                            await client.post(config["url"], headers={"X-Reference-Dispatch": dispatch_id})
                        except httpx.RemoteProtocolError:
                            _emit(
                                pid=os.getpid(),
                                lease=asdict(lease),
                                claim_token=claim,
                                dispatch=dispatch_id,
                                approval_invocation=context["invocation_id"],
                                receipt_lost=True,
                            )
                            os._exit(CRASH_EXIT)
                    raise RuntimeError("the reference service did not drop the response")

            governance = PlatformGovernance(
                ObservedGovernanceService(
                    PipelinePolicyProfile(rules=[{"action": "ask", "tool_pattern": TOOL, "priority": 5}]),
                    approval_ledger=AuditedApprovalLedger(None, session_factory=sessions),
                    revocation=PrincipalLifecycleRevocation(db),
                ),
                GovernanceMode.ENFORCED,
                workspace_id=payload["workspace_id"],
                identity=_identity(task_ref.id),
                action_claims=SqlActionClaimLedger(None, session_factory=sessions),
                evidence_writer=SqlDecisionEvidenceWriter(session_factory=sessions),
            )
            try:
                return await governance.execute_tool(
                    ReferenceRegistry(),
                    TOOL,
                    ARGUMENTS,
                    {"invocation_id": dispatch_id, "approval_ref": config.get("approval", APPROVAL)},
                )
            except GovernanceDeniedError as denied:
                # A restored identity may retry the held task; the spent one-time approval must refuse it.
                log("governance_denied", denied.violation.value)
                if not config.get("expect_refusal"):
                    raise
                return {"status": "refused", "violation": denied.violation.value}

    worker = DurableWorker(store, ReferenceDispatcher(store, sessions), leases=store.leases)
    if recovering:
        await worker.reconcile()
        state = await asyncio.to_thread(store.get_task_state, task_ref)
        assert state is not None
        _emit(
            pid=os.getpid(),
            state=state.lifecycle_state.value,
            reason=state.extra.get("last_error"),
            hold_reason=state.extra.get("authority_hold_reason"),
            dispatch_starts=state.extra.get("dispatch_starts"),
        )
    elif config.get("expect_refusal"):
        await worker.dispatch_once(task_ref)
        state = await asyncio.to_thread(store.get_task_state, task_ref)
        assert state is not None
        _emit(
            pid=os.getpid(),
            state=state.lifecycle_state.value,
            reason=state.extra.get("last_error"),
            hold_reason=state.extra.get("authority_hold_reason"),
            dispatch_starts=state.extra.get("dispatch_starts"),
        )
    else:
        await worker.dispatch_once(task_ref)
        raise RuntimeError("the reference dispatcher did not reach the crash point")


async def _late_receipt(store, config, task_ref):
    lease = LeaseHandle(**config["lease"])
    action = config["action"]
    try:
        await asyncio.to_thread(store.claim_ex, action, holder=lease.holder, lease=lease)
    except StaleFenceError:
        pass
    else:
        raise RuntimeError("old lease entered action claim")
    try:
        await asyncio.to_thread(
            store.record_outcome_ex,
            ActionOutcomeRecord(action, ActionOutcome.SUCCEEDED),
            claim_token=config["claim_token"],
            dispatch_lease=lease,
            dispatch_task_ref=task_ref,
        )
    except (StaleFenceError, LateOutcomeError):
        _emit(pid=os.getpid(), late_receipt_rejected=True)
    else:
        raise RuntimeError("old lease settled the action")


async def main():
    """Run the designated probe or governed write in an independent process."""
    mode, task_id = sys.argv[1:]
    task_ref = task_ref_of(task_id)
    config = json.loads(os.environ["HECATE_M3_T5B2_CHILD"])
    store, engine, sessions = open_store_and_sessions()
    lease_clock = datetime.fromisoformat(config["lease_clock"]).astimezone(UTC)
    store.leases = LeaseManager(store.session_factory, clock=lambda: lease_clock)
    try:
        payload = await asyncio.to_thread(store.get_task_input, task_ref)
        assert payload is not None
        if mode == "probe":
            await _endpoint_probes(store, engine, sessions, config, task_ref, payload)
        elif mode in {"write", "recover"}:
            await _write_then_exit(store, sessions, config, task_ref, payload, recovering=mode == "recover")
        elif mode == "dispatch":
            # One plain dispatch of a fresh task: the execution callback must stay untouched when authority denies.
            dispatcher = _ObservedDispatcher(store, sessions)
            await DurableWorker(store, dispatcher, leases=store.leases).dispatch_once(task_ref)
            state = await asyncio.to_thread(store.get_task_state, task_ref)
            assert state is not None
            _emit(
                pid=os.getpid(),
                state=state.lifecycle_state.value,
                reason=state.extra.get("last_error"),
                executions=len(dispatcher.executions),
            )
        elif mode == "timer":
            now = datetime.now(UTC) + timedelta(minutes=1)
            count = await TimerWaitWaker(store, sessions, clock=lambda: now).wake_once()
            state = await asyncio.to_thread(store.get_task_state, task_ref)
            assert state is not None
            _emit(
                pid=os.getpid(),
                woken=count,
                state=state.lifecycle_state.value,
                reason=state.extra.get("last_error"),
                wait_consumed=state.extra["wait"]["consumed"],
            )
        elif mode == "late-receipt":
            await _late_receipt(store, config, task_ref)
        else:
            raise ValueError("unknown child mode")
    finally:
        await engine.dispose()
        store.dispose()


if __name__ == "__main__":
    asyncio.run(main())
