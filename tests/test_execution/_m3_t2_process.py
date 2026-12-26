"""Independent PostgreSQL processes for the M3-T2 reconciliation drill."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID

import httpx
from hecate_durable.storage.lease import LeaseHandle, LeaseManager, StaleFenceError
from hecate_durable.storage.store import LateOutcomeError
from hecate_durable.worker import DurableWorker

from hecate.contracts.execution.durable import (
    ActionIntent,
    ActionOutcome,
    ActionOutcomeRecord,
    ControlCommandKind,
    ToolSideEffectClass,
)
from hecate.execution import wake_authorization
from hecate.execution.task_control import TaskControlService, task_ref_of
from hecate.execution.task_dispatcher import PlatformTaskDispatcher
from hecate.models.user import UserModel
from tests.test_execution._agent_child_db import open_store_and_sessions

CRASH_EXIT = 73
ACTION_KEY = "m3-t2-controlled-write"


async def main() -> None:
    """Claim and crash, recover under a new fence, or present a stale receipt."""
    mode, raw_task_id = sys.argv[1:]
    task_ref = task_ref_of(UUID(raw_task_id))
    passed_clock = datetime.fromisoformat(os.environ["HECATE_M3_T2_LEASE_CLOCK"])
    store, engine, sessions = open_store_and_sessions()
    store.leases = LeaseManager(store.session_factory, clock=lambda: passed_clock)
    try:
        if mode.startswith("approval-"):
            from tests.test_execution._m3_t2_approval_process import run_approval

            payload = await asyncio.to_thread(store.get_task_input, task_ref)
            assert payload is not None
            await run_approval(sessions, mode, raw_task_id, payload)
            return
        if mode == "wake-with-initiator-status":

            async def reader(db, *, workspace_id, agent_id, principal_id, initiator_user_id):
                user = await db.get(UserModel, initiator_user_id)
                now = datetime.now(UTC)
                return SimpleNamespace(
                    workspace_id=workspace_id,
                    agent_id=agent_id,
                    principal_id=principal_id,
                    initiator_user_id=initiator_user_id,
                    sponsor_user_id=UUID(int=42),
                    principal_state="active",
                    initiator_state="active" if user is not None and user.active else "revoked",
                    sponsor_state="active",
                    initiator_role="editor",
                    sponsor_role="editor",
                    observed_at=now,
                    valid_until=now + timedelta(seconds=30),
                )

            wake_authorization._production_reader = lambda: reader
            state = await asyncio.to_thread(store.get_task_state, task_ref)
            payload = await asyncio.to_thread(store.get_task_input, task_ref)
            assert state is not None and payload is not None
            async with sessions() as db:
                service = TaskControlService(db, store=store, recorder=store, backend="postgres", ledger_source="core")
                issued = await service.issue_command(
                    workspace_id=UUID(payload["workspace_id"]),
                    task_id=UUID(raw_task_id),
                    kind=ControlCommandKind.PROVIDE_INPUT,
                    issuer="verified-operator-in-test",
                    command_id="m3t2-new-process-wake",
                    detail_ns={"wait_token": state.extra["wait"]["wait_token"]},
                )
            final = await asyncio.to_thread(store.get_task_state, task_ref)
            assert final is not None
            print(
                json.dumps(
                    {
                        "pid": os.getpid(),
                        "command": issued.record.state.value,
                        "state": final.lifecycle_state.value,
                        "reason": final.extra.get("last_error"),
                        "wait_consumed": final.extra["wait"]["consumed"],
                    }
                )
            )
            return
        if mode == "write-and-exit":

            async def dispatch(dispatch_task_ref, record, lease):
                run_ref = await asyncio.to_thread(store.run_for_task, dispatch_task_ref)
                assert run_ref is not None
                await asyncio.to_thread(
                    store.record_intent_ex,
                    ActionIntent(ACTION_KEY, "controlled_write", "a" * 64, ToolSideEffectClass.NON_IDEMPOTENT_WRITE),
                    task_ref=dispatch_task_ref,
                    run_ref=run_ref,
                    execution_id=ACTION_KEY,
                    lease=lease,
                )
                receipt, claim_token = await asyncio.to_thread(
                    store.claim_ex, ACTION_KEY, holder=lease.holder, lease=lease
                )
                assert receipt.claimed and claim_token is not None
                async with httpx.AsyncClient(trust_env=False, timeout=10) as client:
                    response = await client.post(os.environ["HECATE_M3_T2_WRITE_URL"])
                    response.raise_for_status()
                print(
                    json.dumps(
                        {
                            "pid": os.getpid(),
                            "lease": {
                                "lease_key": lease.lease_key,
                                "holder": lease.holder,
                                "fencing_token": lease.fencing_token,
                                "expires_at": lease.expires_at,
                            },
                            "claim_token": claim_token,
                            "http_status": response.status_code,
                        }
                    ),
                    flush=True,
                )
                os._exit(CRASH_EXIT)

            worker = DurableWorker(store, dispatch, leases=store.leases)
            await worker.dispatch_once(task_ref)
            raise RuntimeError("the worker did not reach the crash point")
        if mode == "complete-control":

            class ControlDispatcher(PlatformTaskDispatcher):
                async def _execute(self, db, context, **kwargs):
                    return {"status": "succeeded", "content": "unrelated control completed"}

            worker = DurableWorker(store, ControlDispatcher(store, sessions), leases=store.leases)
            await worker.dispatch_once(task_ref)
            state = await asyncio.to_thread(store.get_task_state, task_ref)
            assert state is not None
            print(json.dumps({"pid": os.getpid(), "state": state.lifecycle_state.value}))
            return
        if mode == "recover":
            worker = DurableWorker(store, PlatformTaskDispatcher(store, sessions), leases=store.leases)
            await worker.reconcile()
            state = await asyncio.to_thread(store.get_task_state, task_ref)
            assert state is not None
            print(
                json.dumps(
                    {
                        "pid": os.getpid(),
                        "state": state.lifecycle_state.value,
                        "reason": state.extra.get("last_error"),
                        "dispatch_starts": state.extra.get("dispatch_starts"),
                    }
                )
            )
            return
        if mode == "late-receipt":
            original = json.loads(os.environ["HECATE_M3_T2_ORIGINAL_LEASE"])
            lease = LeaseHandle(**original["lease"])
            try:
                await asyncio.to_thread(store.claim_ex, ACTION_KEY, holder=lease.holder, lease=lease)
            except StaleFenceError:
                pass
            else:
                raise RuntimeError("an old worker unexpectedly reached action claim")
            try:
                await asyncio.to_thread(
                    store.record_outcome_ex,
                    ActionOutcomeRecord(ACTION_KEY, ActionOutcome.SUCCEEDED),
                    claim_token=original["claim_token"],
                    dispatch_lease=lease,
                    dispatch_task_ref=task_ref,
                )
            except (LateOutcomeError, StaleFenceError):
                print(json.dumps({"pid": os.getpid(), "late_receipt_rejected": True, "old_claim_rejected": True}))
                return
            raise RuntimeError("an old worker unexpectedly settled the action")
        raise ValueError("unknown drill mode")
    finally:
        await engine.dispose()
        store.dispose()


if __name__ == "__main__":
    asyncio.run(main())
