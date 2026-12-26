"""Workspace-scoped operational projection of unresolved durable writes."""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID

from hecate_durable.storage import SqlDurableStore
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.contracts.execution.durable import TaskLifecycleState, TaskStateRecord
from hecate.execution.governance_revocation import uuid_or_none
from hecate.models.run import RunModel
from hecate.models.task import TaskModel


class ReconciliationLedgerUnavailableError(RuntimeError):
    """An authoritative reconciliation query could not be completed."""


def reconciliation_task_summary(record: TaskStateRecord) -> dict[str, Any]:
    """Project the original lifecycle and failure diagnosis without changing them."""
    return {
        "task_ref": record.task_ref.to_dict(),
        "lifecycle_state": record.lifecycle_state.value,
        "revision": record.revision,
        "recorded_at": record.recorded_at,
        "last_error": record.extra.get("last_error"),
        "dispatch_attempts": record.extra.get("dispatch_attempts"),
    }


async def list_reconciliation(
    db: AsyncSession, store: SqlDurableStore, workspace_id: UUID
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Join tenant-scoped ledger pages to live platform ownership."""
    tasks: dict[tuple[str, str], dict[str, Any]] = {}
    actions: list[dict[str, Any]] = []
    try:
        task_cursor = None
        while True:
            records, task_cursor = await asyncio.to_thread(
                store.list_task_page,
                {TaskLifecycleState.RECONCILIATION_REQUIRED},
                after=task_cursor,
                workspace_id=str(workspace_id),
            )
            task_ids = [task_id for record in records if (task_id := uuid_or_none(record.task_ref.id)) is not None]
            owners = (
                (
                    await db.execute(
                        select(TaskModel.id, TaskModel.issuer_domain).where(
                            TaskModel.id.in_(task_ids),
                            TaskModel.workspace_id == workspace_id,
                            TaskModel.deleted.is_(False),
                        )
                    )
                ).all()
                if task_ids
                else []
            )
            owned_refs = {(issuer, str(task_id)) for task_id, issuer in owners}
            for record in records:
                key = (record.task_ref.issuer_domain, record.task_ref.id)
                if key in owned_refs:
                    tasks[key] = reconciliation_task_summary(record)
            if task_cursor is None:
                break

        action_cursor = None
        while page := await asyncio.to_thread(
            store.list_pending_reconciliation_actions, str(workspace_id), after=action_cursor
        ):
            run_ids = {key for _, run_ref, _ in page if (key := uuid_or_none(run_ref.id)) is not None}
            rows = (
                (
                    await db.execute(
                        select(RunModel.id, RunModel.issuer_domain, TaskModel.id, TaskModel.issuer_domain)
                        .join(TaskModel, TaskModel.id == RunModel.task_id)
                        .where(
                            RunModel.id.in_(run_ids),
                            RunModel.workspace_id == workspace_id,
                            RunModel.deleted.is_(False),
                            TaskModel.workspace_id == workspace_id,
                            TaskModel.deleted.is_(False),
                        )
                    )
                ).all()
                if run_ids
                else []
            )
            ownership = {
                (run_issuer, str(run_id)): (task_issuer, str(task_id))
                for run_id, run_issuer, task_id, task_issuer in rows
            }
            for record, run_ref, action in page:
                task_key = (record.task_ref.issuer_domain, record.task_ref.id)
                if ownership.get((run_ref.issuer_domain, run_ref.id)) != task_key:
                    continue
                tasks.setdefault(task_key, reconciliation_task_summary(record))
                actions.append({"task_id": record.task_ref.id, "run_id": run_ref.id, **action})
            action_cursor = page[-1][2]["action_key"]
    except (OSError, SQLAlchemyError) as exc:
        raise ReconciliationLedgerUnavailableError("Reconciliation records are temporarily unavailable.") from exc
    return list(tasks.values()), actions
