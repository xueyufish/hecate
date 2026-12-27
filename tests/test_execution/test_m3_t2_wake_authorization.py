"""Production authority integration for durable waits and action dispatch."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from hecate_durable.worker import DurableWorker
from hecate_governance.policy import PolicyContext
from sqlalchemy import update

from hecate.contracts.execution.durable import (
    ActionIntent,
    CommandState,
    ControlCommandKind,
    TaskLifecycleState,
    ToolSideEffectClass,
)
from hecate.execution.governance_revocation import PrincipalLifecycleRevocation
from hecate.execution.kill_switch import KillSwitchService
from hecate.execution.task_control import TaskControlService, TaskResultWithheldError
from hecate.execution.task_dispatcher import PlatformTaskDispatcher, TaskWaitingSignalError
from hecate.execution.wake_authorization import read_task_authority
from hecate.models.agent_principal import AgentPrincipalModel
from hecate.models.run import RunModel
from hecate.models.user import UserModel
from hecate.models.workspace_member import WorkspaceMemberModel, WorkspaceRole
from tests.test_execution.conftest import HARNESS_ORG as ORG
from tests.test_execution.conftest import HARNESS_OWNER as OWNER
from tests.test_execution.conftest import HARNESS_WS as WS


@pytest.fixture
async def enterprise_wait(harness, monkeypatch):
    principal_id, sponsor_id = uuid4(), uuid4()
    execution_count = 0

    async def execute(self, db, context, **kwargs):
        nonlocal execution_count
        execution_count += 1
        if execution_count == 1:
            raise TaskWaitingSignalError(
                ControlCommandKind.PROVIDE_INPUT, {"reason": "confirmation"}, expires_in_seconds=1800
            )
        return {"status": "succeeded", "content": "finished"}

    monkeypatch.setattr(PlatformTaskDispatcher, "_execute", execute)
    store = harness["store"]
    dispatcher = PlatformTaskDispatcher(store, harness["session_factory"])
    worker = DurableWorker(
        store,
        dispatcher,
        leases=store.leases,
        claim_gate=dispatcher.can_claim_authority_hold,
        clock=lambda: datetime.now(UTC) + timedelta(seconds=10),
    )
    async with harness["session_factory"]() as db:
        db.add(UserModel(id=sponsor_id, email="sponsor@example.com", hashed_password=uuid4().hex))
        await db.flush()
        db.add_all(
            [
                WorkspaceMemberModel(workspace_id=WS, user_id=sponsor_id, role=WorkspaceRole.ADMIN),
            ]
        )
        await db.execute(
            update(AgentPrincipalModel)
            .where(AgentPrincipalModel.agent_id == harness["agent_id"])
            .values(
                id=principal_id,
                owner_user_id=sponsor_id,
                sponsor_bound_at=datetime.now(UTC),
                extra_metadata={
                    "task_authorization": {
                        "max_grantable_scope": [],
                        "source_scopes": [],
                        "egress_policy": {},
                    }
                },
            )
        )
        await db.commit()
        service = TaskControlService(
            db,
            store=store,
            recorder=store,
            backend="postgres",
            ledger_source="core",
            worker=worker,
            dispatcher=dispatcher,
        )

        async def submit(*, system: bool = False, verified: bool = False, wait: bool | None = None):
            task = await service.submit(
                workspace_id=WS,
                user_id=None if system else OWNER,
                goal="account check",
                agent_id=harness["agent_id"],
                input={
                    "messages": [{"role": "user", "content": "account check"}],
                    **(
                        {"schedule_trigger": {"schedule_id": str(uuid4()), "fired_at": datetime.now(UTC).isoformat()}}
                        if system
                        else {}
                    ),
                },
                _verified_schedule_trigger=verified,
                wait=not system if wait is None else wait,
            )
            return task

        async def wake(task):
            state = await asyncio.to_thread(store.get_task_state, task.task_ref)
            return await service.issue_command(
                workspace_id=WS,
                task_id=UUID(task.task_ref.id),
                kind=ControlCommandKind.PROVIDE_INPUT,
                issuer=str(sponsor_id),
                command_id="stable-input-wake",
                detail_ns={"wait_token": state.extra["wait"]["wait_token"]},
                payload={"confirmed": True},
                payload_schema_ref="test:provide-input/0",
            )

        yield db, store, worker, service, sponsor_id, principal_id, submit, wake


async def _membership(db, user_id, **values):
    await db.execute(
        update(WorkspaceMemberModel)
        .where(WorkspaceMemberModel.workspace_id == WS, WorkspaceMemberModel.user_id == user_id)
        .values(**values)
    )
    await db.commit()


async def _user(db, user_id, **values):
    await db.execute(update(UserModel).where(UserModel.id == user_id).values(**values))
    await db.commit()


async def test_joint_scim_sponsor_authority_controls_initial_dispatch_and_durable_wake(
    enterprise_wait, harness, monkeypatch
):
    from fastapi import FastAPI
    from hecate_enterprise.scim.authority import DirectoryProof
    from hecate_enterprise.scim.users import router as scim_router
    from httpx import ASGITransport, AsyncClient

    from hecate.core.auth_context import AuthContext
    from hecate.core.composition.principal_identity import ChannelExecutionAuthority, ChannelExecutionDeniedError
    from hecate.core.config import settings
    from hecate.core.database import get_db
    from hecate.core.deps_workspace import get_auth_context
    from hecate.models.channels import ChannelModel

    db, store, worker, _, sponsor_id, _, submit, wake = enterprise_wait
    channel = ChannelModel(workspace_id=WS, agent_id=harness["agent_id"], name="joint-api", type="api", status="active")
    db.add(channel)
    await db.flush()
    channel_authority = ChannelExecutionAuthority(
        db, workspace_id=WS, agent_id=harness["agent_id"], initiator_user_id=OWNER, channel_id=channel.id
    )
    await _membership(db, OWNER, role=WorkspaceRole.ADMIN)
    await _user(db, sponsor_id, external_id="joint-durable-sponsor")
    monkeypatch.setattr(settings, "SCIM_ENABLED", True)
    monkeypatch.setattr(settings, "SCIM_ORGANIZATION_ID", ORG)
    monkeypatch.setattr(settings, "SCIM_BEARER_TOKEN", "joint-durable-directory")
    monkeypatch.setattr(settings, "SCIM_LEGACY_BINDINGS", {sponsor_id: "joint-durable-sponsor"})

    async def session():
        yield db
        await db.commit()

    app = FastAPI()
    app.include_router(scim_router)
    app.dependency_overrides[get_db] = session
    app.dependency_overrides[get_auth_context] = lambda: AuthContext(OWNER, ORG, WS, WorkspaceRole.ADMIN, "jwt", None)
    path = f"/scim/v2/Users/{sponsor_id}"
    headers = {"Authorization": "Bearer joint-durable-directory"}
    source_version = 2
    effective_at = datetime.now(UTC)

    async def lookup(org, subject):
        assert (org, subject) == (ORG, "joint-durable-sponsor")
        return DirectoryProof(
            organization_id=org,
            subject=subject,
            version=source_version,
            active=True,
            effective_at=effective_at,
            valid_until=effective_at + timedelta(minutes=5),
        )

    monkeypatch.setattr("hecate_enterprise.scim.authority._lookup_proof", lookup)

    task = await submit()
    held = store.get_task_state(task.task_ref)
    assert held.lifecycle_state is TaskLifecycleState.QUEUED
    assert held.extra["authority_hold_reason"] == "sponsor_unverified"
    assert "wait" not in held.extra
    with pytest.raises(ChannelExecutionDeniedError):
        await channel_authority.check()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        claim = await client.post(f"{path}/legacy-enrollment", json={"confirm": True})
        assert claim.status_code == 200 and claim.json() == {"state": "enrolled"}, claim.text
        assert not await worker.dispatch_once(task.task_ref)
        confirmation = f"{path}/authority-confirmation"
        assert (await client.post(confirmation, headers=headers)).json() == {"decision": "accepted"}
        await channel_authority.check()
        assert await worker.dispatch_once(task.task_ref)
        assert store.get_task_state(task.task_ref).lifecycle_state is TaskLifecycleState.WAITING_INPUT

        await _user(db, sponsor_id, scim_valid_until=datetime.now(UTC) - timedelta(seconds=1))
        for duplicate_or_old_version in (2, 1):
            source_version = duplicate_or_old_version
            assert (await client.post(confirmation, headers=headers)).json() == {"decision": "replayed_or_older"}
            assert (await wake(task)).detail == "identity_evidence_expired"
            assert not store.get_task_state(task.task_ref).extra["wait"]["consumed"]
        source_version = 3
        assert (await client.post(confirmation, headers=headers)).json() == {"decision": "accepted"}

        disabled = await client.patch(
            path, headers=headers, json={"Operations": [{"op": "replace", "path": "active", "value": False}]}
        )
        assert disabled.status_code == 200 and disabled.json()["active"] is False
        replay = await client.post(f"{path}/legacy-enrollment", json={"confirm": True})
        assert replay.status_code == 200 and replay.json() == {"state": "enrolled"}
        assert (await client.post(confirmation, headers=headers)).json() == {"decision": "replayed_or_older"}
        with pytest.raises(ChannelExecutionDeniedError):
            await channel_authority.check()
        from hecate_enterprise.scim.restrictions import set_local_restriction

        effective_at = datetime.now(UTC)
        source_version = 4
        second = await client.put(
            path, headers=headers, json={"userName": "joint-sponsor@example.com", "active": False}
        )
        assert second.status_code == 200 and second.json()["active"] is False
        assert (await client.post(confirmation, headers=headers)).json() == {"decision": "precedes_restriction"}
        before = store.get_task_state(task.task_ref)
        for directory_restored in (False, True):
            with pytest.raises(ChannelExecutionDeniedError):
                await channel_authority.check()
            refused = await wake(task)
            assert refused.detail == "sponsor_suspended"
            assert refused.record.state is CommandState.REQUESTED
            state = store.get_task_state(task.task_ref)
            assert not state.extra["wait"]["consumed"]
            assert state.extra["dispatch_starts"] == before.extra["dispatch_starts"]
            if not directory_restored:
                assert await set_local_restriction(db, sponsor_id, restricted=True, operator_id=OWNER, audit_org_id=ORG)
                await db.commit()
                effective_at = datetime.now(UTC)
                assert (await client.post(confirmation, headers=headers)).json() == {"decision": "accepted"}
        assert await set_local_restriction(db, sponsor_id, restricted=False, operator_id=OWNER, audit_org_id=ORG)
        await db.commit()
        await channel_authority.check()
        assert (await wake(task)).record.state is CommandState.APPLIED
        assert store.get_task_state(task.task_ref).extra["wait"]["consumed"]
        assert store.run_for_task(task.task_ref) == task.run_ref


async def test_legacy_wait_checks_disabled_original_initiator(enterprise_wait):
    db, store, _, _, _, principal_id, submit, wake = enterprise_wait
    task = await submit()
    await db.execute(
        update(AgentPrincipalModel).where(AgentPrincipalModel.id == principal_id).values(sponsor_bound_at=None)
    )
    await db.execute(update(RunModel).where(RunModel.task_id == UUID(task.task_ref.id)).values(execution_snapshot={}))
    await _user(db, OWNER, active=False)

    refused = await wake(task)

    assert refused.detail == "initiator_suspended"
    assert refused.record.state is CommandState.REQUESTED
    state = await asyncio.to_thread(store.get_task_state, task.task_ref)
    assert not state.extra["wait"]["consumed"]


@pytest.mark.parametrize("mode", ["sync", "async", "inline", "no-lease"])
async def test_initial_dispatch_holds_disabled_sponsor(enterprise_wait, monkeypatch, mode):
    db, store, _, service, sponsor_id, _, submit, _ = enterprise_wait
    await _user(db, sponsor_id, active=False)
    calls = []
    background = []

    async def execute(*args, **kwargs):
        calls.append(kwargs)
        return {"status": "succeeded", "content": "done"}

    monkeypatch.setattr(PlatformTaskDispatcher, "_execute", execute)
    if mode in ("async", "no-lease"):
        monkeypatch.setattr("hecate.execution.task_control._spawn_background", background.append)
    if mode == "inline":
        service._worker = None

    task = await submit(wait=mode in ("inline", "sync"))
    if mode == "async":
        assert len(background) == 1
        await background.pop()
    if mode == "no-lease":
        background.pop().close()
        record = await asyncio.to_thread(store.get_task_state, task.task_ref)
        assert record.revision == 0
        await asyncio.to_thread(store.apply_task_state, task.task_ref, TaskLifecycleState.RUNNING)
        await service._dispatcher(task.task_ref, record, None, db=db)

    state = await asyncio.to_thread(store.get_task_state, task.task_ref)
    assert state.lifecycle_state is TaskLifecycleState.QUEUED
    assert state.extra["authority_hold_reason"] == "sponsor_suspended"
    assert state.extra["dispatch_starts"] == 0
    assert "wait" not in state.extra
    assert calls == []


async def test_authority_hold_rechecks_without_another_dispatch_revision(enterprise_wait):
    db, store, worker, _, sponsor_id, _, submit, _ = enterprise_wait
    await _user(db, sponsor_id, active=False)
    task = await submit()
    held = await asyncio.to_thread(store.get_task_state, task.task_ref)

    assert not await worker.dispatch_once(task.task_ref)
    assert (await asyncio.to_thread(store.get_task_state, task.task_ref)).revision == held.revision

    await _user(db, sponsor_id, active=True)
    assert await worker.dispatch_once(task.task_ref)
    state = await asyncio.to_thread(store.get_task_state, task.task_ref)
    assert state.lifecycle_state is TaskLifecycleState.WAITING_INPUT
    assert state.extra["wait"]["consumed"] is False
    assert store.run_for_task(task.task_ref) == task.run_ref


async def test_role_downgrade_and_expired_idp_evidence_leave_wait_retryable(enterprise_wait):
    db, store, _, _, _, principal_id, submit, wake = enterprise_wait
    task = await submit()
    assert task.lifecycle_state == TaskLifecycleState.WAITING_INPUT.value
    await _membership(db, OWNER, role=WorkspaceRole.VIEWER)
    assert (await wake(task)).detail == "initiator_role_insufficient"
    await _membership(db, OWNER, role=WorkspaceRole.EDITOR)
    await db.execute(
        update(AgentPrincipalModel)
        .where(AgentPrincipalModel.id == principal_id)
        .values(
            identity_provider="test-idp",
            idp_subject="workload",
            idp_valid_until=datetime.now(UTC) - timedelta(seconds=1),
        )
    )
    await db.commit()
    refused = await wake(task)
    assert refused.record.state is CommandState.REQUESTED
    assert refused.detail == "identity_evidence_expired"
    await asyncio.to_thread(
        store.record_intent_ex,
        ActionIntent("expired-authority-write", "external_write", "a" * 64, ToolSideEffectClass.NON_IDEMPOTENT_WRITE),
        task_ref=task.task_ref,
        run_ref=task.run_ref,
        execution_id="expired-authority-write",
    )
    claim, _ = await asyncio.to_thread(store.claim_ex, "expired-authority-write", holder="previous-executor")
    assert claim.claimed
    pending = await asyncio.to_thread(store.list_pending_reconciliation_actions, str(WS))
    assert len(pending) == 1
    assert pending[0][2]["action_key"] == "expired-authority-write"
    state = await asyncio.to_thread(store.get_task_state, task.task_ref)
    assert state.lifecycle_state is TaskLifecycleState.WAITING_INPUT
    assert not state.extra["wait"]["consumed"]
    await db.execute(
        update(AgentPrincipalModel)
        .where(AgentPrincipalModel.id == principal_id)
        .values(idp_valid_until=datetime.now(UTC) + timedelta(minutes=2))
    )
    await db.commit()
    assert (await wake(task)).record.state is CommandState.APPLIED


async def test_confirmed_sponsor_revocation_wins_over_expired_initiator_evidence(enterprise_wait):
    db, store, _, _, sponsor_id, _, submit, wake = enterprise_wait
    task = await submit()
    await _user(db, OWNER, scim_organization_id=ORG, scim_valid_until=datetime.now(UTC) - timedelta(seconds=1))
    await _membership(db, sponsor_id, deleted=True, deleted_at=datetime.now(UTC))
    refused = await wake(task)
    assert refused.record.state is CommandState.REJECTED
    assert refused.detail == "sponsor_revoked"
    await _membership(db, sponsor_id, deleted=False, deleted_at=None)
    await _user(db, OWNER, scim_valid_until=datetime.now(UTC) + timedelta(minutes=2))
    assert (await wake(task)).record.state is CommandState.REJECTED
    state = await asyncio.to_thread(store.get_task_state, task.task_ref)
    assert state.lifecycle_state is TaskLifecycleState.FAILED
    assert state.extra["last_error"] == "sponsor_revoked"


async def test_revocation_after_wake_blocks_action_and_queued_continuation(enterprise_wait):
    db, store, worker, service, _, _, submit, wake = enterprise_wait
    task = await submit()
    assert (await wake(task)).record.state is CommandState.APPLIED
    await service.assert_task_result_access(WS, UUID(task.task_ref.id), OWNER)
    await _membership(db, OWNER, deleted=True, deleted_at=datetime.now(UTC))
    context = PolicyContext(
        principal=None,
        tool_name="protected_write",
        arguments={},
        arguments_digest="a" * 64,
        workspace_id=str(WS),
        task_ref=task.task_ref.id,
    )
    assert await PrincipalLifecycleRevocation(db).check_action(context) == "initiator_revoked"
    await worker.dispatch_once(task.task_ref)
    state = await asyncio.to_thread(store.get_task_state, task.task_ref)
    assert state.lifecycle_state is TaskLifecycleState.FAILED
    assert state.extra["last_error"] == "initiator_revoked"
    with pytest.raises(TaskResultWithheldError):
        await service.assert_task_result_access(WS, UUID(task.task_ref.id), OWNER)


async def test_action_gate_holds_registered_task_without_a_live_run(enterprise_wait):
    db, _, _, _, _, _, submit, _ = enterprise_wait
    task = await submit()
    await db.execute(update(RunModel).where(RunModel.task_id == UUID(task.task_ref.id)).values(deleted=True))
    await db.commit()

    context = PolicyContext(
        principal=None,
        tool_name="protected_write",
        arguments={},
        arguments_digest="a" * 64,
        workspace_id=str(WS),
        task_ref=task.task_ref.id,
    )
    assert await PrincipalLifecycleRevocation(db).check_action(context) == "revocation_unverified"


async def test_protected_wait_fails_closed_without_sponsor_binding(enterprise_wait):
    db, store, _, _, _, principal_id, submit, wake = enterprise_wait
    task = await submit()
    await db.execute(
        update(AgentPrincipalModel).where(AgentPrincipalModel.id == principal_id).values(sponsor_bound_at=None)
    )
    await db.commit()
    assert (await wake(task)).detail == "principal_unverified"
    state = await asyncio.to_thread(store.get_task_state, task.task_ref)
    assert state.lifecycle_state is TaskLifecycleState.WAITING_INPUT
    assert not state.extra["wait"]["consumed"]


async def test_system_work_requires_trusted_trigger_and_current_sponsor(enterprise_wait, monkeypatch):
    db, _, _, _, sponsor_id, _, submit, _ = enterprise_wait
    monkeypatch.setattr("hecate.execution.task_control._spawn_background", lambda coroutine: coroutine.close())
    forged = await submit(system=True)
    admitted = await submit(system=True, verified=True)

    async def check(task):
        return await read_task_authority(db, workspace_id=WS, task_id=UUID(task.task_ref.id))

    assert (await check(forged)).reason == "initiator_unverified"
    assert (await check(admitted)).reason is None
    await _user(db, sponsor_id, active=False)

    context = PolicyContext(
        principal=None,
        tool_name="protected_write",
        arguments={},
        arguments_digest="a" * 64,
        workspace_id=str(WS),
        task_ref=admitted.task_ref.id,
    )
    assert await PrincipalLifecycleRevocation(db).check_action(context) == "sponsor_suspended"


async def test_approval_resume_rechecks_identity_before_approval_authority(enterprise_wait):
    db, store, _, service, _, _, submit, wake = enterprise_wait
    task = await submit()
    assert (await wake(task)).record.state is CommandState.APPLIED
    await asyncio.to_thread(store.apply_task_state, task.task_ref, TaskLifecycleState.RUNNING)
    await asyncio.to_thread(
        store.apply_task_state,
        task.task_ref,
        TaskLifecycleState.WAITING_APPROVAL,
        extra_update={
            "wait": {
                "wake_kind": "resume",
                "wait_token": "test-approval-wait",
                "consumed": False,
                "wait_expires_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
                "contract_ref": {"approval_ref": "test-approved-action"},
            }
        },
    )
    await _membership(db, OWNER, deleted=True, deleted_at=datetime.now(UTC))
    issued = await service.issue_command(
        workspace_id=WS,
        task_id=UUID(task.task_ref.id),
        kind=ControlCommandKind.RESUME,
        issuer="approval-resumer-in-test",
        detail_ns={"wait_token": "test-approval-wait"},
    )
    state = await asyncio.to_thread(store.get_task_state, task.task_ref)
    assert issued.record.state is CommandState.REJECTED and issued.detail == "initiator_revoked"
    assert state.lifecycle_state is TaskLifecycleState.FAILED
    assert not state.extra["wait"]["consumed"]


@pytest.mark.parametrize("scope", ["workspace", "agent", "deployment"])
async def test_freeze_with_sponsor_suspension_and_revocation(enterprise_wait, scope):
    db, _, _, _, sponsor_id, _, submit, _ = enterprise_wait
    task = await submit()
    run = await db.get(RunModel, UUID(task.run_ref.id))
    target = {}
    if scope == "agent":
        from hecate.models.agent_deployment import AgentDeploymentModel

        deployment = await db.get(AgentDeploymentModel, run.deployment_id)
        target = {"agent_id": deployment.agent_id}
    if scope == "deployment":
        target = {"deployment_id": run.deployment_id}
    await KillSwitchService(db).activate(
        workspace_id=WS,
        actor_id=sponsor_id,
        scope=scope,
        reason="acceptance freeze",
        operation_id=f"test-freeze-{scope}",
        **target,
    )
    context = PolicyContext(
        principal=None,
        tool_name="protected_write",
        arguments={},
        arguments_digest="a" * 64,
        workspace_id=str(WS),
        task_ref=task.task_ref.id,
    )
    gate = PrincipalLifecycleRevocation(db)
    await _user(db, sponsor_id, active=False)
    assert await gate.check_action(context) == f"kill_switch_{scope}"
    await _membership(db, sponsor_id, deleted=True, deleted_at=datetime.now(UTC))
    assert await gate.check_action(context) == "sponsor_revoked"
