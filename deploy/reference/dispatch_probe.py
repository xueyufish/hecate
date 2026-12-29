"""Exercise recovered production ledger decisions against a synthetic MinIO sink."""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import UTC, datetime

from hecate_durable.contracts.durable import ActionIntent, ActionOutcome, ActionOutcomeRecord, ToolSideEffectClass
from hecate_governance.approval import ActionRequest, ConsumeStatus
from sqlalchemy import select

from hecate.core.composition.durable_platform import get_durable_suite
from hecate.core.database import async_session_factory
from hecate.core.storage import LOGICAL_PRIMARY_DATA, create_object_storage
from hecate.enterprise.governance_ledgers import SqlApprovalLedger
from hecate.execution.governance_revocation import read_freeze_verdict
from hecate.models.kill_switch import KillSwitchFreezeModel
from hecate.models.workspace import WorkspaceModel
from hecate.ops.backup.reference import reference_lock, verify_dispatch_start
from hecate.ops.backup.reference_db import ReferenceBackupError


async def _probe() -> None:
    await verify_dispatch_start()
    ledger = get_durable_suite().ledger
    storage = create_object_storage(LOGICAL_PRIMARY_DATA)
    observations = "_hecate_rehearsal_dispatch/"
    if await storage.list_objects(observations):
        raise RuntimeError("Fresh synthetic downstream required")
    async with async_session_factory() as db:
        frozen_workspace = (
            await db.scalars(
                select(KillSwitchFreezeModel.workspace_id).where(
                    KillSwitchFreezeModel.activation_id == "synthetic-freeze"
                )
            )
        ).one()
        control_workspace = (
            await db.scalars(select(WorkspaceModel.id).where(WorkspaceModel.name == "Synthetic dispatch control"))
        ).one()
        frozen = await read_freeze_verdict(db, workspace_id=frozen_workspace, agent_id=None, deployment_id=None)
        control = await read_freeze_verdict(db, workspace_id=control_workspace, agent_id=None, deployment_id=None)
        approval = await SqlApprovalLedger(db).consume(
            "synthetic-consumed",
            ActionRequest("synthetic-reconsume", "synthetic", "b" * 64, (), "a" * 64),
            now=datetime.now(UTC),
        )
    if not frozen.frozen or control.frozen or approval.status != ConsumeStatus.REVOKED:
        raise RuntimeError("Recovered authorization state was not enforced")
    if approval.binding is None or approval.binding.consumed_by_invocation_id != "synthetic-completed":
        raise RuntimeError("Restored approval consumption changed")

    effects = 0

    async def dispatch(key: str) -> bool:
        nonlocal effects
        receipt = await asyncio.to_thread(ledger.claim, key)
        if not receipt.claimed:
            return False
        payload = b"synthetic downstream receipt"
        await storage.upload(f"{observations}{key}", payload)
        effects += 1
        await asyncio.to_thread(
            ledger.record_outcome,
            ActionOutcomeRecord(key, ActionOutcome.SUCCEEDED, result_digest=hashlib.sha256(payload).hexdigest()),
        )
        return True

    completed, unknown = "synthetic-completed", "synthetic-unknown"
    if await dispatch(completed) or await dispatch(unknown):
        raise RuntimeError("A recovered action was dispatched again")
    if not (await asyncio.to_thread(ledger.recovery, unknown)).pending_reconciliation:
        raise RuntimeError("Unknown effect lost its reconciliation state")
    fresh = "synthetic-fresh"
    await asyncio.to_thread(
        ledger.record_intent, ActionIntent(fresh, "synthetic", "b" * 64, ToolSideEffectClass.NON_IDEMPOTENT_WRITE)
    )
    if not await dispatch(fresh) or await dispatch(fresh):
        raise RuntimeError("Fresh action did not dispatch exactly once")
    observed = await storage.list_objects(observations)
    if effects != 1 or {obj.key for obj in observed} != {f"{observations}{fresh}"}:
        raise RuntimeError("Unexpected synthetic downstream dispatch count")
    print(
        json.dumps(
            {
                "fresh_dispatch": 1,
                "duplicate_dispatches": 0,
                "pending_reconciliation": True,
                "approval_reconsumed": False,
                "revoked_approval_refused": True,
                "freeze_preserved": True,
            }
        )
    )


def main() -> int:
    """Use the same release guard as the application before touching the sink."""
    with reference_lock(exclusive=False):
        try:
            asyncio.run(_probe())
        except ReferenceBackupError as error:
            print(json.dumps({"reason": str(error), "status": "unverified"}))
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
