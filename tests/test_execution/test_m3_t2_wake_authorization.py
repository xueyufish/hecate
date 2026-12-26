"""Focused durable identity checks using only test-owned authority facts."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from hecate_durable.worker import DurableWorker
from hecate_governance.policy import PolicyContext
from sqlalchemy import update

from hecate.contracts.execution.durable import CommandState, ControlCommandKind, TaskLifecycleState
from hecate.execution.governance_revocation import PrincipalLifecycleRevocation
from hecate.execution.task_control import TaskControlService, TaskResultWithheldError
from hecate.execution.task_dispatcher import PlatformTaskDispatcher, TaskWaitingSignalError
from hecate.execution.wake_authorization import read_task_authority
from hecate.models.agent_principal import AgentPrincipalModel
from tests.test_execution.conftest import HARNESS_OWNER as OWNER
from tests.test_execution.conftest import HARNESS_WS as WS


@dataclass(slots=True)
class StubAuthority:
    workspace_id: UUID
    agent_id: UUID
    principal_id: UUID
    initiator_user_id: UUID | None
    sponsor_user_id: UUID | None
    observed_at: datetime
    valid_until: datetime | None
    principal_state: str = "active"
    initiator_state: str = "active"
    sponsor_state: str = "active"
    initiator_role: str = "editor"
    sponsor_role: str = "editor"


@pytest.fixture
async def protected_wait(harness, monkeypatch):
    principal_id = uuid4()
    sponsor_id = uuid4()
    now = datetime.now(UTC)
    authority = StubAuthority(
        WS, harness["agent_id"], principal_id, OWNER, sponsor_id, now, now + timedelta(minutes=10)
    )
    calls = []

    async def reader(db, *, workspace_id, agent_id, principal_id, initiator_user_id):
        calls.append((workspace_id, agent_id, principal_id, initiator_user_id))
        return authority

    monkeypatch.setattr("hecate.execution.wake_authorization._production_reader", lambda: reader)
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
    worker = DurableWorker(store, PlatformTaskDispatcher(store, harness["session_factory"]), leases=store.leases)
    async with harness["session_factory"]() as db:
        await db.execute(
            update(AgentPrincipalModel)
            .where(AgentPrincipalModel.agent_id == harness["agent_id"])
            .values(
                id=principal_id,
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
            db, store=store, recorder=store, backend="postgres", ledger_source="core", worker=worker
        )
        task = await service.submit(
            workspace_id=WS,
            user_id=OWNER,
            goal="account check",
            agent_id=harness["agent_id"],
            input={"messages": [{"role": "user", "content": "account check"}]},
            wait=True,
        )
        assert task.lifecycle_state == TaskLifecycleState.WAITING_INPUT.value
        task_id = UUID(task.task_ref.id)
        state = await asyncio.to_thread(store.get_task_state, task.task_ref)

        async def wake():
            return await service.issue_command(
                workspace_id=WS,
                task_id=task_id,
                kind=ControlCommandKind.PROVIDE_INPUT,
                issuer=str(sponsor_id),
                command_id="stable-input-wake",
                detail_ns={"wait_token": state.extra["wait"]["wait_token"]},
                payload={"confirmed": True},
                payload_schema_ref="test:provide-input/0",
            )

        yield authority, task, calls, wake, db, worker, store


async def test_temporary_role_or_evidence_loss_leaves_wait_retryable(protected_wait):
    authority, task, calls, wake, _, _, store = protected_wait
    authority.initiator_role = "viewer"
    refused = await wake()
    assert refused.record.state is CommandState.REQUESTED
    assert refused.detail == "initiator_role_insufficient"
    authority.initiator_role = "editor"
    authority.observed_at = datetime.now(UTC) - timedelta(minutes=5)
    assert (await wake()).detail == "identity_evidence_expired"
    state = await asyncio.to_thread(store.get_task_state, task.task_ref)
    assert state.lifecycle_state is TaskLifecycleState.WAITING_INPUT
    assert not state.extra["wait"]["consumed"]
    authority.observed_at = datetime.now(UTC)
    assert (await wake()).record.state is CommandState.APPLIED
    assert calls == [(WS, authority.agent_id, authority.principal_id, OWNER)] * 3


async def test_confirmed_sponsor_revocation_wins_over_an_unverified_initiator(protected_wait):
    authority, task, _, wake, _, _, store = protected_wait
    authority.initiator_state = "unverified"
    authority.sponsor_state = "revoked"
    refused = await wake()
    assert refused.record.state is CommandState.REJECTED
    assert refused.detail == "sponsor_revoked"
    authority.sponsor_state = authority.initiator_state = "active"
    assert (await wake()).record.state is CommandState.REJECTED
    state = await asyncio.to_thread(store.get_task_state, task.task_ref)
    assert state.lifecycle_state is TaskLifecycleState.FAILED
    assert state.extra["last_error"] == "sponsor_revoked"


async def test_revocation_after_wake_blocks_action_and_queued_continuation(protected_wait):
    authority, task, _, wake, db, worker, store = protected_wait
    assert (await wake()).record.state is CommandState.APPLIED
    authority.initiator_state = "revoked"
    context = PolicyContext(
        principal=None,
        tool_name="protected_write",
        arguments={},
        arguments_digest="a" * 64,
        workspace_id=str(WS),
        task_ref=task.task_ref.id,
    )
    reason = await PrincipalLifecycleRevocation(db).check_action(context)
    assert reason == "initiator_revoked"
    await worker.dispatch_once(task.task_ref)
    state = await asyncio.to_thread(store.get_task_state, task.task_ref)
    assert state.lifecycle_state is TaskLifecycleState.FAILED
    assert state.extra["last_error"] == "initiator_revoked"


async def test_protected_wait_fails_closed_without_provider(protected_wait, monkeypatch):
    _, task, _, wake, db, _, store = protected_wait
    monkeypatch.setattr("hecate.execution.wake_authorization._production_reader", lambda: None)
    verdict = await read_task_authority(db, workspace_id=WS, task_id=UUID(task.task_ref.id))
    assert verdict.reason == "revocation_unverified"
    assert (await wake()).record.state is CommandState.REQUESTED
    state = await asyncio.to_thread(store.get_task_state, task.task_ref)
    assert state.lifecycle_state is TaskLifecycleState.WAITING_INPUT
    assert not state.extra["wait"]["consumed"]


async def test_original_initiator_loses_result_access(protected_wait):
    authority, task, _, _, db, _, store = protected_wait
    service = TaskControlService(db, store=store, recorder=store, backend="postgres", ledger_source="core")
    task_id = UUID(task.task_ref.id)
    await service.assert_task_result_access(WS, task_id, OWNER)
    authority.initiator_state = "revoked"
    with pytest.raises(TaskResultWithheldError):
        await service.assert_task_result_access(WS, task_id, OWNER)


async def test_approval_resume_rechecks_identity_before_approval_authority(protected_wait):
    authority, task, calls, wake, db, worker, store = protected_wait
    assert (await wake()).record.state is CommandState.APPLIED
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
    authority.initiator_state = "revoked"
    issued = await TaskControlService(
        db, store=store, recorder=store, backend="postgres", ledger_source="core", worker=worker
    ).issue_command(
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
    assert calls[-1] == (WS, authority.agent_id, authority.principal_id, OWNER)
