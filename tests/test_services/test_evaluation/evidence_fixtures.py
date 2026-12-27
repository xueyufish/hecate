"""Post-execution fixtures for the versioned evidence boundary."""

from __future__ import annotations

from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.models.evaluation import EvaluationItemModel, EvaluationRunModel, EvaluationTaskModel
from hecate.models.user import UserModel
from hecate.models.workspace_member import WorkspaceMemberModel, WorkspaceRole
from hecate.ops.evaluation.evidence import load_scoped_evidence
from hecate.ops.evaluation.result_reader import seal_builtin_result, tool_configuration_digest
from hecate.ops.evaluation.snapshot import build_snapshot

_ACTOR_ID = UUID(int=1)


async def enroll_evidence_actor(db: AsyncSession, workspace_id: UUID, actor_id: UUID = _ACTOR_ID) -> UUID:
    """Create the workspace identity that authorizes the fixture runs."""
    if await db.get(UserModel, actor_id) is None:
        db.add(UserModel(id=actor_id, email=f"{actor_id}@example.test", hashed_password="unused"))
    if (
        await db.scalar(
            select(WorkspaceMemberModel.id).where(
                WorkspaceMemberModel.user_id == actor_id, WorkspaceMemberModel.workspace_id == workspace_id
            )
        )
        is None
    ):
        db.add(WorkspaceMemberModel(user_id=actor_id, workspace_id=workspace_id, role=WorkspaceRole.EDITOR))
    await db.flush()
    return actor_id


async def seal_fixture_run(db: AsyncSession, run: EvaluationRunModel) -> None:
    """Finalize a newly simulated built-in run using the production sealer."""
    if not run.agent_snapshot or not run.evaluation_scope:
        return
    run.evidence_actor_id = await enroll_evidence_actor(db, run.workspace_id)
    if run.task_id is None:
        task = EvaluationTaskModel(
            task_type="offline",
            name=f"evidence-fixture-{uuid4()}",
            workspace_id=run.workspace_id,
            config={"dataset_id": str(run.dataset_id), "answer_source": "agent"},
        )
        db.add(task)
        await db.flush()
        run.task_id = task.id
    snapshot = dict(run.agent_snapshot)
    snapshot.setdefault("pinned_refs", [])
    snapshot.setdefault("workflow_version", None)
    run.agent_snapshot = snapshot
    if run.dataset_snapshot is None:
        items = list(
            (
                await db.scalars(
                    select(EvaluationItemModel)
                    .where(EvaluationItemModel.dataset_id == run.dataset_id, ~EvaluationItemModel.deleted)
                    .order_by(EvaluationItemModel.created_at, EvaluationItemModel.id)
                )
            ).all()
        )
        entries, digest = build_snapshot(items)
        run.dataset_snapshot = {"items": entries, "hash": digest}
        run.evaluation_scope = {**run.evaluation_scope, "dataset_snapshot_hash": digest}
    await db.flush()
    await seal_builtin_result(db, run, await load_scoped_evidence(db, run), await tool_configuration_digest(db, run))
    await db.flush()
