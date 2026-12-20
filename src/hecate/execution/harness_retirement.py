"""Read-only retirement inventory for platform autonomous execution."""

from __future__ import annotations

import asyncio
import uuid
from collections import Counter
from typing import Any

from hecate_durable.contracts.durable import TERMINAL_TASK_STATES
from hecate_durable.runtime_hook import SqlAcceptedDecisionStore
from hecate_runtime.accepted_decision import RunRef
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.models.run import RunModel


async def controller_retirement_inventory(db: AsyncSession, store: Any, workspace_id: uuid.UUID) -> dict[str, Any]:
    """Count admitted work and classify its current durable recovery obligation.

    Call from an already-authorized workspace maintenance context. The inventory
    reads task metadata, run snapshots and verified decision identities. It never
    projects task inputs, model content, approval details or ledger payloads.
    """
    classes: Counter[str] = Counter()
    waits: Counter[str] = Counter()
    states: Counter[str] = Counter()
    tasks = await asyncio.to_thread(store.list_tasks)
    for task in tasks:
        extra = task.extra or {}
        if extra.get("workspace_id") != str(workspace_id):
            continue
        state = task.lifecycle_state
        states[state.value] += 1
        wait = extra.get("wait") or {}
        if isinstance(wait, dict) and wait.get("consumed") is not True and wait.get("contract_ref"):
            contract = wait.get("contract_ref") or {}
            waits[str(contract.get("kind") or "unclassified")] += 1
        if state in TERMINAL_TASK_STATES:
            classes["historical_terminal"] += 1
            continue
        if state.value == "reconciliation_required":
            classes["manual_reconciliation"] += 1
            continue
        try:
            input_data = await asyncio.to_thread(store.get_task_input, task.task_ref) or {}
            ref = await asyncio.to_thread(store.run_for_task, task.task_ref)
            if ref is None:
                classes["manual_review_missing_run"] += 1
                continue
            run = await db.scalar(
                select(RunModel).where(RunModel.workspace_id == workspace_id, RunModel.id == uuid.UUID(ref.id))
            )
            if run is None:
                classes["manual_review_missing_run"] += 1
                continue
            snapshot = run.execution_snapshot or {}
            binding = snapshot.get("harness_binding") or {}
            if binding.get("harness_type") == "deepagents":
                classes["frozen_harness"] += 1
                continue
            decisions = await asyncio.to_thread(
                SqlAcceptedDecisionStore(store).list_run_sync, RunRef(ref.issuer_domain, ref.id)
            )
            if decisions:
                if any(decision.accepted_output.get("surface", "").startswith("deepagents") for decision in decisions):
                    classes["manual_review_missing_binding"] += 1
                else:
                    classes["continue_original_controller_chain"] += 1
            elif input_data.get("controller_loop") is True and state.value == "queued" and not wait:
                classes["controller_queued_migration_candidate"] += 1
            elif input_data.get("controller_loop") is True:
                classes["manual_review_active_controller"] += 1
            else:
                classes["manual_review_other_execution"] += 1
        except Exception:  # noqa: BLE001 — an unreadable record cannot establish retirement readiness
            classes["manual_review_unreadable"] += 1
    return {
        "workspace_id": str(workspace_id),
        "states": dict(states),
        "classifications": dict(classes),
        "unconsumed_waits": dict(waits),
        "requires_retirement_review": any(
            count and category not in ("historical_terminal", "frozen_harness") for category, count in classes.items()
        ),
    }
