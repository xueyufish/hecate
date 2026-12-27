"""M3-T2 controlled HTTP write, real worker exit and PostgreSQL takeover."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import update

from hecate.contracts.execution.durable import TaskLifecycleState
from hecate.enterprise.governance_ledgers import SqlApprovalLedger
from hecate.execution.task_control import TaskControlService
from hecate.models.agent import AgentModel
from hecate.models.agent_deployment import AccessMode, AgentDeploymentModel, BackendType
from hecate.models.agent_principal import AgentPrincipalModel, PrincipalLifecycle
from hecate.models.agent_version import AgentVersionModel
from hecate.models.organization import OrganizationModel
from hecate.models.user import UserModel
from hecate.models.workspace import WorkspaceModel
from hecate.models.workspace_member import WorkspaceMemberModel, WorkspaceRole
from tests.test_execution._agent_child_db import child_environment
from tests.test_execution._m3_t2_approval_process import save_approval
from tests.test_execution._m3_t2_process import ACTION_KEY, CRASH_EXIT
from tests.test_execution.conftest import HARNESS_OWNER as OWNER
from tests.test_execution.conftest import HARNESS_WS as WS

pytestmark = [
    pytest.mark.skipif(
        not os.environ.get("HECATE_STEP6_POSTGRES_URL"), reason="requires isolated HECATE_STEP6_POSTGRES_URL"
    ),
    pytest.mark.timeout(160),
]


@pytest.fixture(autouse=True)
async def enterprise_binding(harness):
    sponsor = uuid4()
    async with harness["session_factory"]() as db:
        db.add(UserModel(id=sponsor, email="m3t2-sponsor@example.com", hashed_password=uuid4().hex))
        await db.flush()
        db.add_all(
            [
                WorkspaceMemberModel(user_id=sponsor, workspace_id=WS, role=WorkspaceRole.ADMIN),
            ]
        )
        await db.execute(
            update(AgentPrincipalModel)
            .where(AgentPrincipalModel.agent_id == harness["agent_id"])
            .values(owner_user_id=sponsor, sponsor_bound_at=datetime.now(UTC))
        )
        await db.commit()
    return sponsor


async def _run_process(harness, mode: str, task_id: UUID, **env_overrides: str) -> tuple[int, dict[str, Any]]:
    env = child_environment(harness)
    env.update(env_overrides)
    env["HECATE_M3_T2_LEASE_CLOCK"] = harness["clock"].now.isoformat()
    completed = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "tests.test_execution._m3_t2_process", mode, str(task_id)],
        cwd=Path(__file__).resolve().parents[2],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode in (0, CRASH_EXIT), f"{mode} exited {completed.returncode}"
    return completed.returncode, json.loads(completed.stdout.strip().splitlines()[-1])


async def _unrelated_control_submission(db, service):
    owner_id, org_id, workspace_id = uuid4(), uuid4(), uuid4()
    db.add_all(
        (
            UserModel(id=owner_id, email="control-owner@example.com", hashed_password=uuid4().hex),
            OrganizationModel(id=org_id, name="Control org", slug=org_id.hex, owner_id=owner_id),
            WorkspaceModel(id=workspace_id, org_id=org_id, name="Control workspace", slug=workspace_id.hex),
        )
    )
    await db.flush()
    db.add(WorkspaceMemberModel(user_id=owner_id, workspace_id=workspace_id, role=WorkspaceRole.ADMIN))
    agent = AgentModel(workspace_id=workspace_id, name="Control agent")
    db.add(agent)
    await db.flush()
    version = AgentVersionModel(agent_id=agent.id, version=1, config_snapshot={"model": "stub"}, content_hash="a" * 64)
    db.add(version)
    await db.flush()
    db.add_all(
        (
            AgentPrincipalModel(
                agent_id=agent.id,
                workspace_id=workspace_id,
                organization_id=org_id,
                owner_user_id=owner_id,
                sponsor_bound_at=datetime.now(UTC),
            ),
            AgentDeploymentModel(
                agent_id=agent.id,
                agent_version_id=version.id,
                workspace_id=workspace_id,
                backend_type=BackendType.BUILTIN,
                access_mode=AccessMode.IN_PROCESS,
                issuer_domain="hecate",
                capability_snapshot={},
                axes_harness="hecate",
                axes_environment="none",
                axes_tool_execution="hecate_gateway",
                is_default=True,
            ),
        )
    )
    await db.commit()
    control = await service.submit(
        workspace_id=workspace_id,
        agent_id=agent.id,
        user_id=owner_id,
        goal="unrelated control",
        input={"messages": [{"role": "user", "content": "unrelated control"}]},
    )
    return workspace_id, UUID(control.task_ref.id)


@pytest.mark.parametrize("revoked_subject", ["principal", "sponsor", "initiator"])
async def test_s05_crash_recovery_keeps_revoked_tasks_write_visible(
    harness, monkeypatch, record_property, enterprise_binding, revoked_subject
):
    """The restarted platform worker fails the task while the action stays unresolved."""
    monkeypatch.setattr("hecate.execution.task_control._spawn_background", lambda coroutine: coroutine.close())
    store = harness["store"]

    def service(db):
        return TaskControlService(db, store=store, recorder=store, backend="postgres", ledger_source="core")

    async with harness["session_factory"]() as db:
        submission = await service(db).submit(
            workspace_id=WS,
            agent_id=harness["agent_id"],
            user_id=OWNER,
            goal="controlled write",
            input={"messages": [{"role": "user", "content": "controlled write"}]},
        )
    task_id = UUID(submission.task_ref.id)
    writes = []

    async def receive_write(reader, writer):
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            if headers.startswith(b"POST /write "):
                writes.append("committed")
                writer.write(b"HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n")
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_server(receive_write, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        crash_exit, crashed = await _run_process(
            harness, "write-and-exit", task_id, HECATE_M3_T2_WRITE_URL=f"http://127.0.0.1:{port}/write"
        )
        assert crash_exit == CRASH_EXIT
        assert crashed["http_status"] == 204
        assert writes == ["committed"]
        in_flight = await asyncio.to_thread(store.recovery, ACTION_KEY)
        assert in_flight.pending_reconciliation and in_flight.last_outcome is None

        async with harness["session_factory"]() as db:
            if revoked_subject in ("sponsor", "initiator"):
                user_id = enterprise_binding if revoked_subject == "sponsor" else OWNER
                await db.execute(
                    update(WorkspaceMemberModel)
                    .where(WorkspaceMemberModel.workspace_id == WS, WorkspaceMemberModel.user_id == user_id)
                    .values(deleted=True, deleted_at=datetime.now(UTC))
                )
            else:
                await db.execute(
                    update(AgentPrincipalModel)
                    .where(AgentPrincipalModel.agent_id == harness["agent_id"])
                    .values(lifecycle=PrincipalLifecycle.REVOKED, lifecycle_changed_at=datetime.now(UTC))
                )
            await db.commit()
        harness["clock"].advance(600)
        (recover_exit, recovered), (late_exit, late) = await asyncio.gather(
            _run_process(harness, "recover", task_id),
            _run_process(harness, "late-receipt", task_id, HECATE_M3_T2_ORIGINAL_LEASE=json.dumps(crashed)),
        )

        assert recover_exit == late_exit == 0
        assert recovered["pid"] != crashed["pid"]
        assert late["pid"] != crashed["pid"]
        assert recovered["state"] == "failed"
        assert recovered["reason"] == f"{revoked_subject}_revoked"
        assert recovered["dispatch_starts"] == 2
        assert late["late_receipt_rejected"]
        assert late["old_claim_rejected"]
        assert writes == ["committed"]

    fence = await asyncio.to_thread(store.leases.current_token, crashed["lease"]["lease_key"])
    assert fence is not None and fence > crashed["lease"]["fencing_token"]
    async with harness["session_factory"]() as db:
        pending = await service(db).pending_reconciliation(WS)
    assert pending["tasks"][0]["lifecycle_state"] == "failed"
    assert [(row["action_key"], row["run_id"]) for row in pending["actions"]] == [(ACTION_KEY, submission.run_ref.id)]
    after_takeover = await asyncio.to_thread(store.recovery, ACTION_KEY)
    assert after_takeover.pending_reconciliation and after_takeover.last_outcome is None

    async with harness["session_factory"]() as db:
        control_workspace, control_task = await _unrelated_control_submission(db, service(db))
    control_exit, control = await _run_process(harness, "complete-control", control_task)
    assert control_exit == 0 and control["state"] == "succeeded"
    async with harness["session_factory"]() as db:
        control_view = await service(db).pending_reconciliation(control_workspace)
        revoked_view = await service(db).pending_reconciliation(WS)
    assert control_view["tasks"] == control_view["actions"] == []
    assert [row["action_key"] for row in revoked_view["actions"]] == [ACTION_KEY]

    record_property("worker_pids", [crashed["pid"], recovered["pid"], late["pid"]])
    record_property("fencing", [crashed["lease"]["fencing_token"], fence])
    record_property("http_writes", len(writes))
    record_property("claim_token", crashed["claim_token"])


@pytest.mark.parametrize("permanent", [False, True])
async def test_s04_waiting_user_revocation_is_read_in_new_process(harness, monkeypatch, permanent):
    """A new process reads the committed authority and cannot consume the parked wait."""
    monkeypatch.setattr("hecate.execution.task_control._spawn_background", lambda coroutine: coroutine.close())
    store = harness["store"]
    async with harness["session_factory"]() as db:
        submission = await TaskControlService(
            db, store=store, recorder=store, backend="postgres", ledger_source="core"
        ).submit(
            workspace_id=WS,
            agent_id=harness["agent_id"],
            user_id=OWNER,
            goal="suspended waiting task",
            input={"messages": [{"role": "user", "content": "waiting task"}]},
        )
    await asyncio.to_thread(store.apply_task_state, submission.task_ref, TaskLifecycleState.RUNNING)
    await asyncio.to_thread(
        store.apply_task_state,
        submission.task_ref,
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
    async with harness["session_factory"]() as db:
        if permanent:
            await db.execute(
                update(WorkspaceMemberModel)
                .where(WorkspaceMemberModel.workspace_id == WS, WorkspaceMemberModel.user_id == OWNER)
                .values(deleted=True, deleted_at=datetime.now(UTC))
            )
        else:
            await db.execute(update(UserModel).where(UserModel.id == OWNER).values(active=False))
        await db.commit()
    exit_code, result = await _run_process(harness, "wake-with-initiator-status", UUID(submission.task_ref.id))
    assert exit_code == 0
    assert result["pid"] != os.getpid()
    assert result["state"] == ("failed" if permanent else "waiting_input")
    assert result["command"] == ("rejected" if permanent else "requested")
    assert result["reason"] == ("initiator_revoked" if permanent else "initiator_suspended")
    assert result["wait_consumed"] is False
    pending = await asyncio.to_thread(store.list_pending_reconciliation_actions, str(WS))
    assert pending == []


async def test_s06_approval_cas_across_independent_execution_processes(harness, monkeypatch, tmp_path):
    """Only one approved business dispatch can pass the actual PostgreSQL CAS."""
    monkeypatch.setattr("hecate.execution.task_control._spawn_background", lambda coroutine: coroutine.close())
    sessions = harness["session_factory"]
    store = harness["store"]
    async with sessions() as db:
        submission = await TaskControlService(
            db, store=store, recorder=store, backend="postgres", ledger_source="core"
        ).submit(
            workspace_id=WS,
            agent_id=harness["agent_id"],
            user_id=OWNER,
            goal="controlled approval",
            input={"messages": [{"role": "user", "content": "controlled approval"}]},
        )
    task_id = UUID(submission.task_ref.id)
    approvals = SqlApprovalLedger(None, session_factory=sessions)
    for ref in (
        "approval-race",
        "approval-hard-deny",
        "approval-revoked-after-claim",
        "approval-expiring-across-process",
    ):
        await save_approval(sessions, str(task_id), ref)
    _, changed = await _run_process(harness, "approval-changed", task_id)
    binding = await approvals.get("approval-race")
    assert binding is not None and binding.consumed_by_invocation_id is None
    assert changed["business_calls"] == 0 and changed["violation"] == "approval_binding_invalid"
    _, hard_denied = await _run_process(harness, "approval-hard-deny", task_id)
    binding = await approvals.get("approval-hard-deny")
    assert binding is not None and binding.consumed_by_invocation_id is None
    assert hard_denied["business_calls"] == 0 and hard_denied["layer"] == "hard_deny"
    _, expired = await _run_process(harness, "approval-expiring-across-process", task_id)
    binding = await approvals.get("approval-expiring-across-process")
    assert binding is not None and binding.consumed_by_invocation_id is None
    assert expired["business_calls"] == 0 and expired["violation"] == "approval_binding_invalid"

    contenders = await asyncio.gather(
        *[
            _run_process(harness, f"approval-race-{suffix}", task_id, HECATE_M3_T2_APPROVAL_BARRIER=str(tmp_path))
            for suffix in ("a", "b")
        ]
    )
    results = [result for exit_code, result in contenders if exit_code == 0]
    assert len({row["pid"] for row in results}) == 2
    assert sorted(row["business_calls"] for row in results) == [0, 1], results
    assert {row["violation"] for row in results} == {None, "approval_binding_invalid"}
    binding = await approvals.get("approval-race")
    assert binding is not None and binding.consumed_by_invocation_id is not None

    _, revoked = await _run_process(harness, "approval-revoked-after-claim", task_id)
    binding = await approvals.get("approval-revoked-after-claim")
    assert binding is not None and binding.consumed_by_invocation_id is None
    assert revoked["business_calls"] == 0 and revoked["violation"] == "principal_revoked"
