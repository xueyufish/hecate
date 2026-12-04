"""Ad-hoc workflow evaluation trigger — stable retirement refusal (M1-T3 / B).

``POST /api/evaluation/workflow-evaluations/{workflow_version}/runs``
queued graph-era evaluation runs against the retired graph stack. Graph
rows no longer define the target workspace and no queued run can ever
execute, so the trigger refuses up front: one stable 410 with the
``graph_workflow_retired`` envelope for every identity — system scope
included — with no resource resolution, no task or run rows, and no
background handoff. Historical queued runs (rows created before the
retirement) keep failing closed in the offline runner: the engine's
workflow path refuses per item with the same reason, tenanted by the
evaluation dataset's workspace instead of a graph row.
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.core.auth_context import AuthContext
from hecate.models.evaluation import (
    EvaluationDatasetModel,
    EvaluationItemModel,
    EvaluationRunModel,
    EvaluationScoreModel,
)
from hecate.models.organization import OrganizationModel
from hecate.models.workspace import WorkspaceModel
from hecate.models.workspace_member import WorkspaceMemberModel, WorkspaceRole
from hecate.ops.evaluation.engine import EvaluationEngine
from hecate.ops.evaluation.format_evaluators import ExactMatchEvaluator
from hecate.ops.evaluation.types import AnswerSource


async def _workspace_with_role(db: AsyncSession, name: str, role: WorkspaceRole) -> tuple[WorkspaceModel, AuthContext]:
    """Create org + workspace + member and return (workspace, context).

    Slugs carry a random suffix: API sessions commit through the shared
    connection, so rows survive a test's ``db_session`` rollback and slug
    collisions would leak between tests.
    """
    name = f"{name}-{uuid.uuid4().hex[:8]}"
    user_id = uuid.uuid4()
    org = OrganizationModel(name=f"Org {name}", slug=f"org-{name}", owner_id=user_id)
    db.add(org)
    await db.flush()
    ws = WorkspaceModel(org_id=org.id, name=name, slug=name)
    db.add(ws)
    await db.flush()
    db.add(WorkspaceMemberModel(user_id=user_id, workspace_id=ws.id, role=role))
    await db.flush()
    await db.commit()
    ctx = AuthContext(
        user_id=user_id,
        org_id=org.id,
        workspace_id=ws.id,
        role=role,
        auth_method="jwt",
        api_key_scope=None,
    )
    return ws, ctx


def _system_context(workspace_id: uuid.UUID | None = None) -> AuthContext:
    """Deploy-time bootstrap identity: the only cross-workspace bypass."""
    return AuthContext(
        user_id=uuid.uuid4(),
        org_id=None,
        workspace_id=workspace_id,
        role=None,
        auth_method="api_key",
        api_key_scope="system",
    )


def _no_workspace_context() -> AuthContext:
    """Authenticated but with no active workspace (never system scope)."""
    return AuthContext(
        user_id=uuid.uuid4(),
        org_id=None,
        workspace_id=None,
        role=None,
        auth_method="jwt",
        api_key_scope=None,
    )


@contextlib.asynccontextmanager
async def _client_as(client: AsyncClient, ctx: AuthContext) -> AsyncIterator[AsyncClient]:
    """Yield a client authenticating as ``ctx``; restore the app override."""
    from hecate.core.deps_workspace import get_auth_context
    from hecate.main import app

    async def override_auth() -> AuthContext:
        return ctx

    saved = app.dependency_overrides.get(get_auth_context)
    app.dependency_overrides[get_auth_context] = override_auth
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            yield http
    finally:
        if saved is None:
            app.dependency_overrides.pop(get_auth_context, None)
        else:
            app.dependency_overrides[get_auth_context] = saved


def _body() -> dict[str, Any]:
    """A well-shaped trigger body pointing at nonexistent resources."""
    return {
        "workflow_id": str(uuid.uuid4()),
        "dataset_id": str(uuid.uuid4()),
        "evaluators": ["exact_match"],
    }


async def _task_and_run_counts(db: AsyncSession) -> tuple[int, int]:
    from hecate.models.evaluation import EvaluationTaskModel

    tasks = (await db.execute(select(func.count()).select_from(EvaluationTaskModel))).scalar_one()
    runs = (await db.execute(select(func.count()).select_from(EvaluationRunModel))).scalar_one()
    return int(tasks), int(runs)


@pytest.mark.parametrize(
    "identity_kind",
    ["editor", "system", "no_workspace"],
)
async def test_trigger_refuses_retired_graph_target_for_every_identity(
    client: AsyncClient,
    db_session: AsyncSession,
    identity_kind: str,
) -> None:
    """One stable 410 for every identity — no resolution, no rows."""
    ws, editor_ctx = await _workspace_with_role(db_session, "ws-owner", WorkspaceRole.EDITOR)
    ctx = {
        "editor": editor_ctx,
        "system": _system_context(),
        "no_workspace": _no_workspace_context(),
    }[identity_kind]
    async with _client_as(client, ctx) as http:
        response = await http.post("/api/evaluation/workflow-evaluations/2/runs", json=_body())
    assert response.status_code == 410, response.text
    error = response.json()["detail"]["error"]
    assert error["code"] == "graph_workflow_retired"
    assert "graph_workflow_retired" in error["message"]
    tasks, runs = await _task_and_run_counts(db_session)
    assert (tasks, runs) == (0, 0)


async def test_refusal_stays_constant_for_foreign_and_missing_resources(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """The refusal does not resolve resources: existing, foreign, and
    missing identifiers get the identical 410 (no existence leaks)."""
    ws, editor_ctx = await _workspace_with_role(db_session, "ws-owner", WorkspaceRole.EDITOR)
    dataset = EvaluationDatasetModel(name=f"ds-{uuid.uuid4().hex[:8]}", workspace_id=ws.id)
    db_session.add(dataset)
    await db_session.commit()

    async with _client_as(client, editor_ctx) as http:
        existing = await http.post(
            "/api/evaluation/workflow-evaluations/1/runs",
            json={
                "workflow_id": str(uuid.uuid4()),
                "dataset_id": str(dataset.id),
                "evaluators": ["exact_match"],
            },
        )
        missing = await http.post(
            "/api/evaluation/workflow-evaluations/1/runs",
            json={
                "workflow_id": str(uuid.uuid4()),
                "dataset_id": str(uuid.uuid4()),
                "evaluators": ["exact_match"],
            },
        )
    assert existing.status_code == missing.status_code == 410
    assert existing.json() == missing.json()


async def test_queued_run_fails_closed_with_stable_reason_without_graph_rows(
    db_session: AsyncSession,
) -> None:
    """A historical queued run (row created before the retirement) refuses
    per item with the stable reason, tenanted by the dataset workspace —
    with no workflow row present at all, which the old graph read would
    have surfaced as a resolution error instead."""
    ws, _ = await _workspace_with_role(db_session, "ws-queued", WorkspaceRole.EDITOR)
    dataset = EvaluationDatasetModel(name=f"ds-{uuid.uuid4().hex[:8]}", workspace_id=ws.id)
    db_session.add(dataset)
    await db_session.flush()
    db_session.add(EvaluationItemModel(dataset_id=dataset.id, query="q1", expected_answer="answer"))
    run = EvaluationRunModel(
        dataset_id=dataset.id,
        status="pending",
        evaluator_configs=["exact_match"],
        workflow_id=uuid.uuid4(),
        workflow_version=1,
        repetitions=1,
        workspace_id=ws.id,
    )
    db_session.add(run)
    await db_session.commit()

    engine = EvaluationEngine(db_session)
    await engine.run(
        evaluators=[ExactMatchEvaluator()],
        dataset_id=dataset.id,
        answer_source=AnswerSource.WORKFLOW,
        workflow_id=run.workflow_id,
        workflow_version=1,
        repetitions=1,
        run=run,
    )

    assert run.status == "completed"
    from hecate.models.task import TaskModel

    anchor = await db_session.scalar(
        select(TaskModel).where(TaskModel.goal == f"Evaluation of workflow {run.workflow_id} (dataset {dataset.id})")
    )
    assert anchor is not None
    assert anchor.workspace_id == ws.id
    scores = (
        (await db_session.execute(select(EvaluationScoreModel).where(EvaluationScoreModel.run_id == run.id)))
        .scalars()
        .all()
    )
    assert scores, "the refused generation must surface as per-item failure scores"
    assert all("graph_workflow_retired" in (score.reasoning or "") for score in scores)
