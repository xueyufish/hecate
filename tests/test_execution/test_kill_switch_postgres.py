"""Kill switch on isolated PostgreSQL: cross-process reads, crash takeover, claim races, receipts (M2-T4).

Runs the durable-dispatch harness against ``HECATE_STEP6_POSTGRES_URL``:
the freeze is a database fact read by independent interpreter processes
(K09), a worker that died mid-dispatch is held across the freeze and
taken over once after release, a freeze racing concurrent authorize/claim
attempts lets nothing new enter the dispatch boundary (K08), and claimed
actions keep their real receipts with zero duplicate dispatch (K10).
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid

import pytest
from hecate_durable.worker import DurableWorker
from hecate_governance.policy import PolicyContext
from hecate_governance.principal import ActionPrincipal, PrincipalSource
from sqlalchemy import select, text

from hecate.contracts.execution.durable import (
    ActionIntent,
    ActionOutcome,
    ActionOutcomeRecord,
    TaskLifecycleState,
    ToolSideEffectClass,
)
from hecate.contracts.execution.references import BackendRef, RefKind
from hecate.execution.governance_revocation import (
    KILL_SWITCH_WORKSPACE,
    PrincipalLifecycleRevocation,
)
from hecate.execution.kill_switch import KillSwitchDispatchGate, KillSwitchService
from hecate.execution.task_control import KillSwitchRefusedError, TaskControlService
from hecate.models.agent_deployment import AgentDeploymentModel
from hecate.models.workspace import WorkspaceModel
from hecate.models.workspace_member import WorkspaceMemberModel, WorkspaceRole
from tests.test_execution._agent_child_db import child_environment
from tests.test_execution.conftest import HARNESS_OWNER as OWNER
from tests.test_execution.conftest import HARNESS_WS as WS

pytestmark = [
    pytest.mark.skipif(
        not os.environ.get("HECATE_STEP6_POSTGRES_URL"),
        reason="HECATE_STEP6_POSTGRES_URL not configured; the kill switch PostgreSQL matrix reports skip",
    ),
    pytest.mark.timeout(420),
]


@pytest.fixture(autouse=True)
def _explicit_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    # Each drill drives the worker itself, including when a subprocess takes over.
    monkeypatch.setattr("hecate.execution.task_control._spawn_background", lambda coro: coro.close())


ADMIN = uuid.UUID("00000000-0000-0000-0000-000000000c01")
PROCESS = "tests.test_execution._kill_switch_process"


async def _run_process(harness, marker, *args: str, timeout: float = 120) -> tuple[int, dict, str]:
    import subprocess
    import sys
    from pathlib import Path

    env = child_environment(harness)
    env["HECATE_KILL_SWITCH_MARKER"] = str(marker)
    env["HECATE_KILL_SWITCH_CLOCK"] = harness["clock"].now.isoformat()
    completed = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", PROCESS, *args],
        cwd=Path(__file__).resolve().parents[2],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    report = json.loads(completed.stdout.strip().splitlines()[-1]) if completed.stdout.strip() else {}
    return completed.returncode, report, completed.stderr


async def _admin(harness) -> None:
    from hecate.models.user import UserModel

    async with harness["session_factory"]() as db:
        db.add(UserModel(id=ADMIN, email="ks-admin@example.com", hashed_password=ADMIN.hex))
        db.add(WorkspaceMemberModel(user_id=ADMIN, workspace_id=WS, role=WorkspaceRole.ADMIN))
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


async def _deployment_id(harness) -> uuid.UUID:
    async with harness["session_factory"]() as db:
        return (
            (
                await db.execute(
                    select(AgentDeploymentModel.id).where(
                        AgentDeploymentModel.agent_id == harness["agent_id"], AgentDeploymentModel.is_default.is_(True)
                    )
                )
            )
            .scalars()
            .first()
        )


async def _submit(harness, key: str):
    async with harness["session_factory"]() as db:
        return await TaskControlService(
            db,
            store=harness["store"],
            recorder=harness["store"],
            backend="postgres",
            ledger_source="core",
            session_factory=harness["session_factory"],
        ).submit(
            workspace_id=WS,
            user_id=OWNER,
            goal="kill switch drill",
            agent_id=harness["agent_id"],
            input={"messages": [{"role": "user", "content": "drill"}]},
            idempotency_key=key,
        )


class _RecordingDispatcher:
    """Completes every dispatched task and records the executions."""

    def __init__(self, store) -> None:
        self.store = store
        self.calls: list[str] = []

    async def __call__(self, task_ref, record, lease) -> None:
        self.calls.append(task_ref.id)
        # Sync-psycopg store calls run off the event-loop thread on PostgreSQL.
        await asyncio.to_thread(self.store.apply_task_state, task_ref, TaskLifecycleState.SUCCEEDED)


def _gated_worker(harness, dispatcher) -> DurableWorker:
    store = harness["store"]
    return DurableWorker(
        store, dispatcher, leases=store.leases, claim_gate=KillSwitchDispatchGate(store, harness["session_factory"])
    )


async def test_freeze_is_read_by_an_independent_process_and_holds_its_dispatch(harness, tmp_path):
    """K09: a fresh interpreter sees the freeze, holds the task, and dispatches after release."""
    await _admin(harness)
    submitted = await _submit(harness, "cross-process")
    task_ref = submitted.task_ref
    marker = tmp_path / "dispatched.txt"
    deployment_id = await _deployment_id(harness)
    await _freeze(harness, "agent", "op-agent", agent_id=harness["agent_id"])

    code, probe, err = await _run_process(harness, marker, "probe", str(WS), str(harness["agent_id"]))
    assert code == 0, err
    assert probe["backend"] == "postgresql"
    assert probe["frozen"] is True and probe["reason"] == "kill_switch_agent"
    assert probe["check_action"] == "kill_switch_agent"

    code, held, err = await _run_process(harness, marker, "dispatch", str(WS), task_ref.id, str(harness["agent_id"]))
    assert code == 0, err
    assert held["gate"] is False and held["dispatched"] is False and held["state"] == "queued"
    assert not marker.exists()
    state = await asyncio.to_thread(harness["store"].get_task_state, task_ref)
    assert state.lifecycle_state is TaskLifecycleState.QUEUED and "dispatch_starts" not in state.extra

    await _release(harness, "agent", "rel-agent", agent_id=harness["agent_id"])
    code, dispatched, err = await _run_process(
        harness, marker, "dispatch", str(WS), task_ref.id, str(harness["agent_id"])
    )
    assert code == 0, err
    assert dispatched["gate"] is True and dispatched["dispatched"] is True and dispatched["state"] == "succeeded"
    assert marker.read_text(encoding="utf-8").splitlines() == [task_ref.id]
    assert deployment_id


async def test_restart_after_a_crash_under_freeze_holds_then_takes_over(harness, tmp_path):
    """K09: a worker that died mid-dispatch is not re-dispatched while frozen; takeover happens once after release."""
    await _admin(harness)
    submitted = await _submit(harness, "crash-takeover")
    task_ref = submitted.task_ref
    marker = tmp_path / "dispatched.txt"
    deployment_id = await _deployment_id(harness)

    # The first worker claims the task and dies without releasing the lease.
    code, _, err = await _run_process(harness, marker, "claim-and-die", task_ref.id)
    assert code == 73, err
    state = await asyncio.to_thread(harness["store"].get_task_state, task_ref)
    assert state.lifecycle_state is TaskLifecycleState.RUNNING and state.extra["dispatch_starts"] == 1
    assert not marker.exists()

    await _freeze(harness, "deployment", "op-dep", deployment_id=deployment_id)
    # The crashed worker used the shared test clock and the default 60s lease.
    harness["clock"].advance(61)
    dispatcher = _RecordingDispatcher(harness["store"])
    restarted = _gated_worker(harness, dispatcher)
    assert await restarted.reconcile() == 0
    assert await restarted.reconcile() == 0
    state = await asyncio.to_thread(harness["store"].get_task_state, task_ref)
    assert state.lifecycle_state is TaskLifecycleState.QUEUED
    assert dispatcher.calls == [] and not marker.exists()

    await _release(harness, "deployment", "rel-dep", deployment_id=deployment_id)
    assert await restarted.reconcile() == 1
    assert dispatcher.calls == [task_ref.id]
    assert (
        await asyncio.to_thread(harness["store"].get_task_state, task_ref)
    ).lifecycle_state is TaskLifecycleState.SUCCEEDED
    assert await restarted.reconcile() == 0  # exactly one execution


async def test_freeze_committed_between_authorization_and_the_claim_gate(harness):
    """Exercise the T4 contract at a simulated T3 pre-claim boundary."""
    store = harness["store"]
    run_ref = BackendRef(RefKind.RUN, "hecate", str(uuid.uuid4()))
    task_ref = BackendRef(RefKind.TASK, "hecate", str(uuid.uuid4()))
    count = 8
    preliminary_checks = asyncio.Barrier(count + 1)
    freeze_committed = asyncio.Event()
    agent_id = harness["agent_id"]
    context = PolicyContext(
        principal=ActionPrincipal(
            actor=f"agent:{agent_id}",
            source=PrincipalSource.PLATFORM_ENTRY,
            agent_principal=str(agent_id),
        ),
        tool_name="biz_tool",
        arguments={},
        arguments_digest="d" * 64,
        workspace_id=str(WS),
        deployment_id=str(await _deployment_id(harness)),
    )

    async def attempt(index: int) -> str | None:
        key = f"race-{index}"
        async with harness["session_factory"]() as db:
            assert await PrincipalLifecycleRevocation(db, agent_id).check_action(context) is None
        await asyncio.to_thread(
            store.record_intent_ex,
            ActionIntent(key, "biz_tool", "argument-digest", ToolSideEffectClass.NON_IDEMPOTENT_WRITE),
            task_ref=task_ref,
            run_ref=run_ref,
            execution_id=f"exec-{key}",
            tool_call_id=f"tc-{key}",
            session_id="race",
        )
        await preliminary_checks.wait()
        await freeze_committed.wait()
        async with harness["session_factory"]() as db:
            reason = await PrincipalLifecycleRevocation(db, agent_id).check_action(context)
        if reason is None:
            await asyncio.to_thread(store.claim_ex, key, holder="race-worker")
        return reason

    async def activate() -> None:
        await preliminary_checks.wait()
        receipt = await _freeze(harness, "workspace", "op-race")
        assert receipt.outcome == "activated"
        freeze_committed.set()

    await _admin(harness)
    async with asyncio.timeout(30), asyncio.TaskGroup() as group:
        checks = [group.create_task(attempt(i)) for i in range(count)]
        group.create_task(activate())
    assert [check.result() for check in checks] == [KILL_SWITCH_WORKSPACE] * count
    rows = await asyncio.to_thread(store.list_run_actions, run_ref)
    assert len(rows) == count and all(row["claim_token"] == 0 and not row["active_claim"] for row in rows)
    with pytest.raises(KillSwitchRefusedError):
        await _submit(harness, "after-freeze")


async def test_production_dispatch_rechecks_a_freeze_after_claim(harness):
    """A real T3 boundary observes the PostgreSQL freeze after claiming, before registry dispatch."""
    from hecate_governance.claims import MemoryActionClaimLedger
    from hecate_governance.policy import DecisionLayer, FloorViolation, GovernanceService

    from hecate.core.composition.governance import GovernanceDeniedError, PlatformGovernance
    from hecate.tools.policy.governance_adapter import PipelinePolicyProfile

    class ClaimPaused(MemoryActionClaimLedger):
        async def claim(self, invocation_id, **kwargs):
            outcome = await super().claim(invocation_id, **kwargs)
            claimed.set()
            await freeze_committed.wait()
            return outcome

    class RecordingRegistry:
        calls = 0

        async def describe(self, name):
            return {"name": name, "source": "builtin", "risk_level": "low"}

        async def execute(self, name, arguments, context):
            self.calls += 1
            return {"done": True}

    claimed = asyncio.Event()
    freeze_committed = asyncio.Event()
    await _admin(harness)
    agent_id = harness["agent_id"]
    deployment_id = await _deployment_id(harness)
    ledger = ClaimPaused()
    registry = RecordingRegistry()

    async with harness["session_factory"]() as db:
        governance = PlatformGovernance(
            GovernanceService(PipelinePolicyProfile(), revocation=PrincipalLifecycleRevocation(db, agent_id)),
            action_claims=ledger,
            identity={
                "actor": f"agent:{agent_id}",
                "agent_principal": str(agent_id),
                "deployment_id": str(deployment_id),
            },
            workspace_id=WS,
        )
        context = {"invocation_id": "late-freeze"}

        async def attempt():
            with pytest.raises(GovernanceDeniedError) as denied:
                await governance.execute_tool(registry, "test_write", {}, context)
            assert denied.value.violation is FloorViolation.KILL_SWITCH_WORKSPACE
            assert denied.value.layer is DecisionLayer.HARD_DENY

        async with asyncio.timeout(15), asyncio.TaskGroup() as group:
            group.create_task(attempt())
            await claimed.wait()
            assert (await _freeze(harness, "workspace", "op-after-claim")).outcome == "activated"
            freeze_committed.set()
        assert registry.calls == 0
        assert governance.last_evidence is not None
        assert governance.last_evidence.violation == KILL_SWITCH_WORKSPACE

        await _release(harness, "workspace", "rel-after-claim")
        assert await governance.execute_tool(registry, "test_write", {}, context) == {"done": True}
        await _freeze(harness, "workspace", "op-after-write")
        assert await governance.execute_tool(registry, "test_write", {}, context) == {"done": True}
        assert registry.calls == 1


@pytest.mark.parametrize("surface", ["durable", "interactive"])
async def test_submission_waits_for_concurrent_workspace_freeze_commit(harness, surface):
    """A submission racing a locked activation still observes the committed freeze."""
    await _admin(harness)
    async with harness["session_factory"]() as admin, harness["session_factory"]() as observer:
        await admin.execute(select(WorkspaceModel.id).where(WorkspaceModel.id == WS).with_for_update())
        admin_pid = await admin.scalar(text("SELECT pg_backend_pid()"))

        async def wait_for_admission_lock() -> None:
            query = text(
                "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                "WHERE :pid = ANY(pg_blocking_pids(pid)) AND query LIKE '%FOR SHARE%')"
            )
            async with asyncio.timeout(10):
                while not await observer.scalar(query, {"pid": admin_pid}):
                    await observer.rollback()
                    await asyncio.sleep(0.02)

        async def submit_while_freezing() -> None:
            if surface == "interactive":
                from hecate_runtime.errors import ExecutionStoppedError

                from hecate.execution.entry_service import CorrelationInput, EntryExecutionService

                async with harness["session_factory"]() as db:
                    service = EntryExecutionService(
                        port=None, entry_name="chat", db=db, registry_session_factory=harness["session_factory"]
                    )
                    with pytest.raises(ExecutionStoppedError, match="kill_switch_workspace"):
                        await service.execute(
                            correlation=CorrelationInput(workspace_id=WS, agent_id=harness["agent_id"], user_id=OWNER)
                        )
                return
            with pytest.raises(KillSwitchRefusedError, match="workspace kill switch is active"):
                await _submit(harness, "submission-race")

        async with asyncio.TaskGroup() as group:
            group.create_task(submit_while_freezing())
            await wait_for_admission_lock()
            receipt = await KillSwitchService(admin).activate(
                workspace_id=WS,
                actor_id=ADMIN,
                scope="workspace",
                reason="incident",
                operation_id="op-admission-race",
            )
            assert receipt.outcome == "activated"
    assert await asyncio.to_thread(harness["store"].submission_for_key, "submission-race") is None


async def test_claimed_actions_keep_real_receipts_and_are_never_dispatched_twice(harness):
    """K10: confirmed receipts stand, unknown effects stay pending, zero duplicates across a freeze."""
    store = harness["store"]
    run_ref = BackendRef(RefKind.RUN, "hecate", str(uuid.uuid4()))
    task_ref = BackendRef(RefKind.TASK, "hecate", str(uuid.uuid4()))
    await _admin(harness)

    def record(key: str, outcome: ActionOutcome | None) -> None:
        store.record_intent_ex(
            ActionIntent(key, "biz_tool", "argument-digest", ToolSideEffectClass.NON_IDEMPOTENT_WRITE),
            task_ref=task_ref,
            run_ref=run_ref,
            execution_id=f"exec-{key}",
            tool_call_id=f"tc-{key}",
            session_id="receipts",
        )
        claim, token = store.claim_ex(key, holder="worker")
        assert claim.claimed
        if outcome is None:
            return
        store.record_outcome_ex(
            ActionOutcomeRecord(key, outcome, result_digest="r" * 64 if outcome is not ActionOutcome.UNKNOWN else None),
            claim_token=token,
        )

    await asyncio.to_thread(record, "done", ActionOutcome.SUCCEEDED)
    await asyncio.to_thread(record, "failed", ActionOutcome.FAILED)
    await asyncio.to_thread(record, "unknown", ActionOutcome.UNKNOWN)
    await asyncio.to_thread(record, "claimed-unknown", None)

    def snapshot() -> dict[str, tuple[str | None, bool]]:
        return {
            row["action_key"]: (
                (row.get("last_outcome") or {}).get("outcome"),
                bool(row.get("pending_reconciliation")),
            )
            for row in store.list_run_actions(run_ref)
        }

    before = await asyncio.to_thread(snapshot)
    assert before == {
        "done": ("succeeded", False),
        # A failed non-idempotent write keeps its real failure and stays flagged: the ledger never auto-replays it.
        "failed": ("failed", True),
        "unknown": ("unknown", True),
        "claimed-unknown": (None, True),
    }

    await _freeze(harness, "workspace", "op-ws")
    # A re-dispatch of any claimed action is refused by the ledger itself: one
    # claim per action identity, whatever the freeze state.
    for key in before:
        claim, _token = await asyncio.to_thread(store.claim_ex, key, holder="worker")
        assert not claim.claimed, key
    assert await asyncio.to_thread(snapshot) == before
    unknown = await asyncio.to_thread(store.get_run_action, run_ref, "unknown")
    assert unknown["pending_reconciliation"] is True

    await _release(harness, "workspace", "rel-ws")
    for key in before:
        claim, _token = await asyncio.to_thread(store.claim_ex, key, holder="worker")
        assert not claim.claimed, key
    assert await asyncio.to_thread(snapshot) == before
    # The reconciliation view still exposes the unknown effects after the release.
    pending = await asyncio.to_thread(store.list_run_actions, run_ref)
    assert sorted(row["action_key"] for row in pending if row["pending_reconciliation"]) == [
        "claimed-unknown",
        "failed",
        "unknown",
    ]
