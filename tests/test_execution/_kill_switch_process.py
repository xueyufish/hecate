"""Kill switch drills in a fresh interpreter against the harness database.

``python -m tests.test_execution._kill_switch_process <mode> ...`` with the
database bound through the environment (see ``_agent_child_db``):

``probe <workspace-id> <agent-id>``   read the freeze state and the dispatch
                                      gate's answer from an independent
                                      process (a restarted service).
``dispatch <workspace-id> <task-id> <agent-id>``
                                      run one worker dispatch cycle with the
                                      platform claim gate; a dispatched task
                                      appends a line to the marker file named
                                      by ``HECATE_KILL_SWITCH_MARKER``.
``claim-and-die <task-id>``           claim the dispatch lease, move the task
                                      to running and exit without cleanup
                                      (exit code 73) — a worker that died
                                      mid-dispatch.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from datetime import datetime
from pathlib import Path


def _marker() -> Path:
    return Path(os.environ["HECATE_KILL_SWITCH_MARKER"])


async def main() -> None:
    from hecate_durable.storage.lease import LeaseManager
    from hecate_durable.worker import DurableWorker
    from hecate_governance.policy import PolicyContext
    from sqlalchemy import select

    from hecate.contracts.execution.durable import TaskLifecycleState
    from hecate.execution.governance_revocation import PrincipalLifecycleRevocation, read_freeze_verdict
    from hecate.execution.kill_switch import KillSwitchDispatchGate
    from hecate.execution.task_control import task_ref_of
    from hecate.models.agent_deployment import AgentDeploymentModel
    from tests.test_execution._agent_child_db import backend_name, open_store_and_sessions

    mode = sys.argv[1]
    store, engine, session_factory = open_store_and_sessions()

    class _Dispatcher:
        """Records one execution and completes the task; dies on request."""

        def __init__(self, die: bool) -> None:
            self.die = die

        async def __call__(self, task_ref, record, lease) -> None:
            if self.die:
                os._exit(73)
            with _marker().open("a", encoding="utf-8") as handle:
                handle.write(f"{task_ref.id}\n")
            # Sync-psycopg store calls must run off the event-loop thread
            # (see the harness note in tests/test_execution/conftest.py).
            await asyncio.to_thread(store.apply_task_state, task_ref, TaskLifecycleState.SUCCEEDED)

    try:
        if mode == "probe":
            workspace_id, agent_id = uuid.UUID(sys.argv[2]), uuid.UUID(sys.argv[3])
            async with session_factory() as db:
                deployment_id = (
                    (
                        await db.execute(
                            select(AgentDeploymentModel.id).where(
                                AgentDeploymentModel.agent_id == agent_id, AgentDeploymentModel.is_default.is_(True)
                            )
                        )
                    )
                    .scalars()
                    .first()
                )
                verdict = await read_freeze_verdict(
                    db, workspace_id=workspace_id, agent_id=agent_id, deployment_id=deployment_id
                )
                action = await PrincipalLifecycleRevocation(db, agent_id).check_action(
                    PolicyContext(
                        principal=None,
                        tool_name="biz_tool",
                        arguments={},
                        arguments_digest="d" * 64,
                        workspace_id=str(workspace_id),
                        deployment_id=str(deployment_id),
                    )
                )
            report = {
                "backend": backend_name(),
                "frozen": verdict.frozen,
                "reason": verdict.reason,
                "scopes": list(verdict.scopes),
                "check_action": action,
            }
        elif mode == "dispatch":
            workspace_id, task_id, agent_id = uuid.UUID(sys.argv[2]), uuid.UUID(sys.argv[3]), uuid.UUID(sys.argv[4])
            task_ref = task_ref_of(task_id)
            gate = KillSwitchDispatchGate(store, session_factory)
            record = await asyncio.to_thread(store.get_task_state, task_ref)
            gate_answer = await gate(record) if record is not None else None
            worker = DurableWorker(store, _Dispatcher(die=False), leases=store.leases, claim_gate=gate)
            dispatched = await worker.dispatch_once(task_ref)
            state = await asyncio.to_thread(store.get_task_state, task_ref)
            report = {
                "backend": backend_name(),
                "gate": gate_answer,
                "dispatched": dispatched,
                "state": state.lifecycle_state.value if state else None,
                "workspace_id": str(workspace_id),
            }
        elif mode == "claim-and-die":
            task_ref = task_ref_of(uuid.UUID(sys.argv[2]))
            # Use the same clock as the replacement worker to simulate expiry.
            now = datetime.fromisoformat(os.environ["HECATE_KILL_SWITCH_CLOCK"])
            store.leases = LeaseManager(store.session_factory, clock=lambda: now)
            worker = DurableWorker(store, _Dispatcher(die=True), leases=store.leases)
            await worker.dispatch_once(task_ref)
            report = {"backend": backend_name(), "unexpected": "dispatch returned"}
        else:
            raise SystemExit(f"unknown mode {mode!r}")
        print(json.dumps(report))
    finally:
        await engine.dispose()
        store.dispose()


if __name__ == "__main__":
    asyncio.run(main())
