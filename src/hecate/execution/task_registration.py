"""Recover platform Task/Run records from a committed durable submission."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.contracts.execution.identity import IdentityChain
from hecate.contracts.execution.references import BackendRef
from hecate.contracts.execution.request import TaskAuthorizationSnapshot
from hecate.execution.task_run_registry import TaskNotFoundError, TaskRunRegistry, TaskRunValidationError
from hecate.models.run import RunModel
from hecate.models.task import TaskModel


async def ensure_submission_registration(
    db: AsyncSession, task_ref: BackendRef, payload: dict[str, Any], *, sql_store: bool
) -> tuple[TaskModel, RunModel]:
    """Idempotently materialize the frozen submission; do not mint a retry."""
    if sql_store:
        from hecate_durable.storage.models import TaskStateRow

        await db.execute(
            select(TaskStateRow)
            .where(
                TaskStateRow.task_issuer == task_ref.issuer_domain,
                TaskStateRow.task_id == task_ref.id,
            )
            .with_for_update()
        )
    registry = TaskRunRegistry(db)
    workspace = uuid.UUID(payload["workspace_id"])
    chain = IdentityChain.from_dict(payload["identity_chain"])
    identity = chain.to_dict()
    task_id = uuid.UUID(task_ref.id)
    run_id = uuid.UUID(payload["platform_run_id"])
    deployment_id = uuid.UUID(payload["deployment_id"])
    backend_run_ref = BackendRef.from_dict(payload["backend_run_ref"])
    try:
        task = await registry.get_task(task_id, workspace)
    except TaskNotFoundError:
        try:
            task = await registry.create_task(
                task_id=task_id,
                goal=payload["goal"],
                initiator_ref=identity,
                workspace_id=workspace,
            )
        except IntegrityError as exc:
            # A concurrent registration of the same submission won the
            # primary-key race. The durable row lock serializes this on
            # PostgreSQL; backends without SELECT ... FOR UPDATE (the
            # SQLite test tier) leave a narrow window. The contract is
            # idempotent materialization — fall back to the winner's row
            # instead of surfacing a conflict.
            await db.rollback()
            try:
                task = await registry.get_task(task_id, workspace)
            except TaskNotFoundError:
                raise exc from None
    if task.initiator_ref != identity:
        raise TaskRunValidationError("registered task identity differs from the durable submission")
    try:
        run = await registry.get_run(run_id, workspace)
    except TaskNotFoundError:
        try:
            run = await registry.create_run(
                task_id=task_id,
                workspace_id=workspace,
                deployment_id=deployment_id,
                identity_chain=chain,
                backend_run_ref=backend_run_ref,
                run_id=run_id,
                authorization_snapshot=(
                    TaskAuthorizationSnapshot.from_dict(payload["authorization_snapshot"])
                    if payload.get("authorization_snapshot") is not None
                    else None
                ),
                authorization_surface=payload.get("authorization_surface"),
            )
        except IntegrityError as exc:
            # Same race as above, on the run row: converge on the winner.
            await db.rollback()
            try:
                run = await registry.get_run(run_id, workspace)
            except TaskNotFoundError:
                raise exc from None
            task = await registry.get_task(task_id, workspace)
    if (
        run.task_id != task_id
        or run.deployment_id != deployment_id
        or run.identity_chain != identity
        or run.backend_ref != backend_run_ref.to_dict()
    ):
        raise TaskRunValidationError("registered run binding differs from the durable submission")
    admitted_authorization = (run.execution_snapshot or {}).get("authorization_snapshot")
    if admitted_authorization != payload.get("authorization_snapshot"):
        # M1-T5a: the durable submission froze the task authorization
        # snapshot server-side. Registration is idempotent materialization,
        # so the registered run must carry the identical admitted snapshot —
        # a diverging row is tampering with frozen authorization and is
        # refused fail-closed instead of re-frozen or bypassed (covers both
        # the replay path and the primary-key race convergence above).
        raise TaskRunValidationError("registered run authorization snapshot differs from the durable submission")
    admitted_surface = (run.execution_snapshot or {}).get("authorization_surface")
    if admitted_surface != payload.get("authorization_surface"):
        # The frozen enforcement surface binds the snapshot's limits to the
        # admitted tool/destination bindings; it must be equally intact.
        raise TaskRunValidationError("registered run authorization surface differs from the durable submission")
    await db.commit()
    return task, run
