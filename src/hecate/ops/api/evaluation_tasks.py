"""Evaluation task API endpoints (7.2c Online/Offline Evaluation Tasks).

- ``POST /api/evaluation/tasks`` — create a task (offline or online)
- ``GET /api/evaluation/tasks`` — list tasks (paginated, filterable)
- ``GET /api/evaluation/tasks/{task_id}`` — get a task
- ``PUT /api/evaluation/tasks/{task_id}`` — update a task
- ``DELETE /api/evaluation/tasks/{task_id}`` — soft-delete a task
- ``POST /api/evaluation/tasks/{task_id}/enable`` — enable an online task
- ``POST /api/evaluation/tasks/{task_id}/disable`` — disable an online task
- ``POST /api/evaluation/tasks/{task_id}/runs`` — queue an offline run (202)
- ``GET /api/evaluation/tasks/{task_id}/runs`` — list a task's runs
- ``POST /api/evaluation/workflow-evaluations/{workflow_version}/runs`` —
  shortcut: create an ad-hoc workflow-evaluation task + queue a run (7.3)
- ``GET /api/evaluation/scores`` — query online scores (paginated, filterable)

Task mutations (create / update / delete / enable / disable) sit behind
the task write boundary: creation requires an explicit active workspace
(even for system scope), mutations of existing tasks resolve visibility
before the EDITOR role floor, and the service always receives the
resolved task's real workspace.

Offline run execution follows the queued-run handoff flow: the handler persists a
``queued`` run row, commits, spawns the background runner, and returns 202.
"""

from __future__ import annotations

import logging
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.core.auth_context import AuthContext
from hecate.core.deps import get_db
from hecate.core.deps_workspace import (
    WorkspaceRole,
    WorkspaceRoleRequiredError,
    ensure_workspace_role,
    get_auth_context,
)
from hecate.models.evaluation import (
    EvaluationRunReadSchema,
    EvaluationTaskCreateSchema,
    EvaluationTaskModel,
    EvaluationTaskReadSchema,
    EvaluationTaskScoreReadSchema,
    EvaluationTaskUpdateSchema,
)
from hecate.ops.api.evaluation import _forbidden, _no_workspace
from hecate.ops.evaluation.tasks.runner import (
    OfflineTaskRunner,
)
from hecate.ops.evaluation.tasks.service import (
    EvaluationTaskNotFoundError,
    EvaluationTaskService,
    EvaluationTaskValidationError,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/evaluation", tags=["evaluation"])


def _task_to_dict(task: EvaluationTaskModel) -> dict:
    return EvaluationTaskReadSchema.model_validate(task).model_dump(mode="json")


@router.post("/tasks", status_code=status.HTTP_201_CREATED)
async def create_task(
    data: EvaluationTaskCreateSchema,
    db: Annotated[AsyncSession, Depends(get_db)],
    ctx: Annotated[AuthContext, Depends(get_auth_context)],
) -> dict:
    """Create an evaluation task in ``active`` state.

    Scoped behind the task write boundary: creation requires an explicit
    active workspace (even for system scope) and an EDITOR role floor,
    both checked before the service is invoked — otherwise the model's
    zero-UUID default would silently bind the row.
    """
    if ctx.workspace_id is None:
        raise _no_workspace()
    try:
        ensure_workspace_role(ctx, WorkspaceRole.EDITOR)
    except WorkspaceRoleRequiredError as e:
        raise _forbidden(e) from e
    svc = EvaluationTaskService(db)
    try:
        task = await svc.create_task(data, workspace_id=ctx.workspace_id)
    except EvaluationTaskValidationError as exc:
        raise _validation_error(str(exc)) from exc
    return _task_to_dict(task)


@router.get("/tasks")
async def list_tasks(
    db: Annotated[AsyncSession, Depends(get_db)],
    ctx: Annotated[AuthContext, Depends(get_auth_context)],
    task_type: Annotated[str | None, Query(pattern="^(offline|online)$")] = None,
    task_status: Annotated[str | None, Query(alias="status", pattern="^(active|disabled)$")] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> dict:
    """List evaluation tasks, newest first.

    Scoped behind the task read boundary: a viewer role floor applies,
    and only explicit system scope reads across workspaces.
    """
    try:
        ensure_workspace_role(ctx, WorkspaceRole.VIEWER)
    except WorkspaceRoleRequiredError as e:
        raise _forbidden(e) from e
    svc = EvaluationTaskService(db)
    tasks, total = await svc.list_tasks(
        workspace_id=None if ctx.is_system_scope else ctx.workspace_id,
        task_type=task_type,
        status=task_status,
        page=page,
        page_size=page_size,
    )
    return {"items": [_task_to_dict(t) for t in tasks], "total": total}


@router.get("/tasks/{task_id}")
async def get_task(
    task_id: uuid.UUID,
    db: Annotated[AsyncSession, Depends(get_db)],
    ctx: Annotated[AuthContext, Depends(get_auth_context)],
) -> dict:
    """Get a single evaluation task."""
    task = await _get_task_for_read(ctx, task_id, db)
    try:
        ensure_workspace_role(ctx, WorkspaceRole.VIEWER)
    except WorkspaceRoleRequiredError as e:
        raise _forbidden(e) from e
    return _task_to_dict(task)


@router.put("/tasks/{task_id}")
async def update_task(
    task_id: uuid.UUID,
    data: EvaluationTaskUpdateSchema,
    db: Annotated[AsyncSession, Depends(get_db)],
    ctx: Annotated[AuthContext, Depends(get_auth_context)],
) -> dict:
    """Update an evaluation task (partial; merged config is re-validated).

    Scoped behind the task write boundary: the task resolves through the
    task read boundary first (ownership before role), then an EDITOR
    floor applies and the service operates on the task's real workspace
    — system scope included, never a ``None`` equality fallback.
    """
    task = await _get_task_for_read(ctx, task_id, db)
    try:
        ensure_workspace_role(ctx, WorkspaceRole.EDITOR)
    except WorkspaceRoleRequiredError as e:
        raise _forbidden(e) from e
    svc = EvaluationTaskService(db)
    try:
        updated = await svc.update_task(task_id, workspace_id=task.workspace_id, data=data)
    except EvaluationTaskNotFoundError as exc:
        raise _not_found() from exc
    except EvaluationTaskValidationError as exc:
        raise _validation_error(str(exc)) from exc
    return _task_to_dict(updated)


@router.delete("/tasks/{task_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_task(
    task_id: uuid.UUID,
    db: Annotated[AsyncSession, Depends(get_db)],
    ctx: Annotated[AuthContext, Depends(get_auth_context)],
) -> None:
    """Soft-delete an evaluation task.

    Scoped behind the task write boundary like update: visibility first,
    then the EDITOR floor; produced runs and scores are retained.
    """
    task = await _get_task_for_read(ctx, task_id, db)
    try:
        ensure_workspace_role(ctx, WorkspaceRole.EDITOR)
    except WorkspaceRoleRequiredError as e:
        raise _forbidden(e) from e
    svc = EvaluationTaskService(db)
    try:
        await svc.delete_task(task_id, workspace_id=task.workspace_id)
    except EvaluationTaskNotFoundError as exc:
        raise _not_found() from exc


@router.post("/tasks/{task_id}/enable")
async def enable_task(
    task_id: uuid.UUID,
    db: Annotated[AsyncSession, Depends(get_db)],
    ctx: Annotated[AuthContext, Depends(get_auth_context)],
) -> dict:
    """Enable an online task (evaluators re-validated at enable time).

    Scoped behind the task write boundary: visibility resolves through
    the task read boundary, then the EDITOR floor applies; the service
    operates on the task's real workspace.
    """
    task = await _get_task_for_read(ctx, task_id, db)
    try:
        ensure_workspace_role(ctx, WorkspaceRole.EDITOR)
    except WorkspaceRoleRequiredError as e:
        raise _forbidden(e) from e
    svc = EvaluationTaskService(db)
    try:
        enabled = await svc.enable_task(task_id, workspace_id=task.workspace_id)
    except EvaluationTaskNotFoundError as exc:
        raise _not_found() from exc
    except EvaluationTaskValidationError as exc:
        raise _validation_error(str(exc)) from exc
    return _task_to_dict(enabled)


@router.post("/tasks/{task_id}/disable")
async def disable_task(
    task_id: uuid.UUID,
    db: Annotated[AsyncSession, Depends(get_db)],
    ctx: Annotated[AuthContext, Depends(get_auth_context)],
) -> dict:
    """Disable an online task; produced scores remain queryable.

    Scoped behind the task write boundary: visibility resolves through
    the task read boundary, then the EDITOR floor applies; the service
    operates on the task's real workspace.
    """
    task = await _get_task_for_read(ctx, task_id, db)
    try:
        ensure_workspace_role(ctx, WorkspaceRole.EDITOR)
    except WorkspaceRoleRequiredError as e:
        raise _forbidden(e) from e
    svc = EvaluationTaskService(db)
    try:
        disabled = await svc.disable_task(task_id, workspace_id=task.workspace_id)
    except EvaluationTaskNotFoundError as exc:
        raise _not_found() from exc
    except EvaluationTaskValidationError as exc:
        raise _validation_error(str(exc)) from exc
    return _task_to_dict(disabled)


@router.post("/tasks/{task_id}/runs", status_code=status.HTTP_202_ACCEPTED)
async def trigger_task_run(
    task_id: uuid.UUID,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db)],
    ctx: Annotated[AuthContext, Depends(get_auth_context)],
) -> dict:
    """Queue an asynchronous offline run and return 202 immediately.

    Scoped behind the task trigger boundary: visibility resolves through
    the task read boundary first, then the EDITOR floor applies — before
    task validation, run creation, the request-session commit, and the
    background handoff. The service operates on the task's real
    workspace, so explicit system scope may trigger by task ID across
    workspaces.
    """
    task = await _get_task_for_read(ctx, task_id, db)
    try:
        ensure_workspace_role(ctx, WorkspaceRole.EDITOR)
    except WorkspaceRoleRequiredError as e:
        raise _forbidden(e) from e
    svc = EvaluationTaskService(db)
    try:
        run = await svc.trigger_run(
            task_id,
            workspace_id=task.workspace_id,
            evidence_actor_id=ctx.user_id if not ctx.is_system_scope else None,
        )
    except EvaluationTaskNotFoundError as exc:
        raise _not_found() from exc
    except EvaluationTaskValidationError as exc:
        raise _validation_error(str(exc)) from exc

    # The background runner opens its own session — the queued row must be
    # committed before the handoff.
    await db.commit()
    await OfflineTaskRunner(db).run_in_background(run.id, task_id)
    return {"run_id": str(run.id), "status": run.status}


@router.get("/tasks/{task_id}/runs")
async def list_task_runs(
    task_id: uuid.UUID,
    db: Annotated[AsyncSession, Depends(get_db)],
    ctx: Annotated[AuthContext, Depends(get_auth_context)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> dict:
    """List a task's runs, newest first, with summaries when computed.

    Runs are constrained to the task's real workspace behind the task
    read boundary; only explicit system scope reads across workspaces.
    """
    svc = EvaluationTaskService(db)
    task = await _get_task_for_read(ctx, task_id, db)
    try:
        ensure_workspace_role(ctx, WorkspaceRole.VIEWER)
    except WorkspaceRoleRequiredError as e:
        raise _forbidden(e) from e
    try:
        runs, total = await svc.list_task_runs(
            task_id,
            workspace_id=task.workspace_id,
            page=page,
            page_size=page_size,
        )
    except EvaluationTaskNotFoundError as exc:
        raise _not_found() from exc
    return {
        "items": [EvaluationRunReadSchema.model_validate(r).model_dump(mode="json") for r in runs],
        "total": total,
    }


@router.get("/scores")
async def list_scores(
    db: Annotated[AsyncSession, Depends(get_db)],
    ctx: Annotated[AuthContext, Depends(get_auth_context)],
    task_id: uuid.UUID | None = None,
    target_id: uuid.UUID | None = None,
    session_id: uuid.UUID | None = None,
    metric_name: str | None = None,
    score_status: Annotated[str | None, Query(alias="status", pattern="^(completed|error)$")] = None,
    source: str | None = Query(None, max_length=20),
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> dict:
    """Query online task scores with optional filters, oldest first.

    Scoped behind the task read boundary: without ``task_id`` the query
    is workspace-scoped and requires an explicit active workspace (even
    for system scope); with ``task_id`` the task resolves through the
    task read boundary and scores are constrained to its real workspace.
    """
    svc = EvaluationTaskService(db)
    if task_id is not None:
        task = await _get_task_for_read(ctx, task_id, db)
        try:
            ensure_workspace_role(ctx, WorkspaceRole.VIEWER)
        except WorkspaceRoleRequiredError as e:
            raise _forbidden(e) from e
        workspace_filter: uuid.UUID = task.workspace_id
    else:
        if ctx.workspace_id is None:
            raise _no_workspace()
        try:
            ensure_workspace_role(ctx, WorkspaceRole.VIEWER)
        except WorkspaceRoleRequiredError as e:
            raise _forbidden(e) from e
        workspace_filter = ctx.workspace_id
    scores, total = await svc.list_scores(
        workspace_id=workspace_filter,
        task_id=task_id,
        target_id=target_id,
        session_id=session_id,
        metric_name=metric_name,
        status=score_status,
        source=source,
        page=page,
        page_size=page_size,
    )
    return {
        "items": [EvaluationTaskScoreReadSchema.model_validate(s).model_dump(mode="json") for s in scores],
        "total": total,
    }


class WorkflowEvaluationTriggerRequest(BaseModel):
    """Request payload for the workflow-evaluation shortcut endpoint."""

    model_config = ConfigDict(extra="forbid")

    workflow_id: uuid.UUID
    dataset_id: uuid.UUID
    evaluators: list[str] = Field(..., min_length=1)
    threshold: float | None = Field(default=None, ge=0.0, le=1.0)
    baseline_run_id: uuid.UUID | None = None
    regression_threshold: float | None = Field(default=None, gt=0.0, le=1.0)
    repetitions: int | None = Field(default=None, ge=1, le=100)
    max_total_executions: int | None = Field(default=None, ge=1, le=1_000_000)
    max_in_flight: int | None = Field(default=None, ge=1, le=64)
    # 7.3b: pin the run to a named dataset version. When present, the
    # runner freezes and executes the version's items rather than the
    # live dataset; trigger rejects unknown / foreign-workspace versions
    # without creating the run row.
    dataset_version_id: uuid.UUID | None = None


@router.post(
    "/workflow-evaluations/{workflow_version}/runs",
    status_code=status.HTTP_410_GONE,
)
async def trigger_workflow_evaluation(
    workflow_version: int,
    body: WorkflowEvaluationTriggerRequest,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db)],
    ctx: Annotated[AuthContext, Depends(get_auth_context)],
) -> dict:
    """Retired with the graph stack (M1-T2 / M1-T3 / B).

    The endpoint queued ad-hoc runs of graph-era workflow evaluations;
    every queued run refused at execution with the stable retirement
    reason. Graph rows no longer define the target workspace, so the
    trigger refuses up front: one stable 410 for every identity, with
    no resource resolution and no rows created. Historical queued runs
    (rows created before the retirement) keep failing closed in the
    offline runner with the same reason.
    """
    del workflow_version, body, response, db, ctx
    raise HTTPException(
        status_code=status.HTTP_410_GONE,
        detail={
            "error": {
                "code": "graph_workflow_retired",
                "message": "ad-hoc workflow evaluation executed only on the retired graph stack "
                "(reason: graph_workflow_retired)",
                "details": None,
            }
        },
    )


def _not_found() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail={"error": {"code": "NOT_FOUND", "message": "Evaluation task not found", "details": None}},
    )


async def _get_task_for_read(
    ctx: AuthContext,
    task_id: uuid.UUID,
    db: AsyncSession,
) -> EvaluationTaskModel:
    """Resolve task visibility before callers enforce the workspace role."""
    if not ctx.is_system_scope and ctx.workspace_id is None:
        raise _not_found()
    result = await db.execute(
        select(EvaluationTaskModel).where(
            EvaluationTaskModel.id == task_id,
            ~EvaluationTaskModel.deleted,
        )
    )
    task = result.scalar_one_or_none()
    if task is None or (not ctx.is_system_scope and task.workspace_id != ctx.workspace_id):
        raise _not_found()
    return task


def _validation_error(message: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail={"error": {"code": "INVALID_REQUEST", "message": message, "details": None}},
    )
