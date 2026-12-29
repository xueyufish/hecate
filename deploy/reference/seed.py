"""Populate a newly created reference source with synthetic recovery evidence."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import uuid
from datetime import UTC, datetime
from zipfile import ZipFile

from hecate_durable.storage.models import ActionIntentRow, ActionOutcomeRow, TaskStateRow
from sqlalchemy import text

from hecate.core.config import settings
from hecate.core.database import async_session_factory
from hecate.core.storage import (
    LOGICAL_AUDIT_ARCHIVE,
    LOGICAL_PRIMARY_DATA,
    LOGICAL_SKILL_PACKAGES,
    create_object_storage,
)
from hecate.models.agent import AgentModel
from hecate.models.agent_deployment import AccessMode, AgentDeploymentModel, BackendType
from hecate.models.agent_version import AgentVersionModel
from hecate.models.approval import ApprovalAuthorityModel
from hecate.models.evidence import EvidenceModel
from hecate.models.kill_switch import KillSwitchFreezeModel, KillSwitchScope
from hecate.models.organization import OrganizationModel
from hecate.models.run import RunModel
from hecate.models.skill import SkillModel
from hecate.models.skill_version import SkillVersionModel
from hecate.models.task import TaskModel
from hecate.models.user import UserModel
from hecate.models.workspace import WorkspaceModel
from hecate.ops.backup.reference import _deployment, reference_lock


def _zip() -> bytes:
    stream = io.BytesIO()
    with ZipFile(stream, "w") as archive:
        archive.writestr("SKILL.md", "---\nname: recovery-sample\ndescription: Synthetic sample\n---\nRecovery sample.")
        archive.writestr("references/sample.txt", "Synthetic reference")
    return stream.getvalue()


async def _seed() -> None:
    mode, project = _deployment()
    if mode != "source" or not project.startswith("hecate-source-"):
        raise RuntimeError("Disposable demo source required")
    now = datetime.now(UTC)
    owner, org, workspace, task, run, skill, evidence = (uuid.uuid4() for _ in range(7))
    prefix = str(workspace)
    package = _zip()
    skill_key = f"{prefix}/recovery-sample.zip"
    skill_digest = hashlib.sha256(package).hexdigest()
    primary = create_object_storage(LOGICAL_PRIMARY_DATA)
    offload_key = f"hecate-offload/{prefix}/{task}/{run}/{uuid.uuid4().hex}.bin"
    offload_body = b'{"message":"synthetic offload"}'
    offload_metadata = {
        "object_ref": offload_key,
        "content_digest": "sha256:" + hashlib.sha256(offload_body).hexdigest(),
        "size_bytes": len(offload_body),
        "offloaded": True,
        "schema_version": 1,
        "content_type": "application/json",
        "source_scopes": ["synthetic:read"],
        "untrusted_data": True,
        "preview": "",
        "receipt_release": "ordinary/v1",
    }
    artifact_key = f"{prefix}/artifacts/{evidence}"
    artifact = b"synthetic artifact"

    async with async_session_factory() as session:
        if await session.scalar(text("SELECT count(*) FROM evidences")):
            raise RuntimeError("The demo source already contains evidence")
        await primary.upload(artifact_key, artifact)
        await primary.upload(offload_key, offload_body, "application/json")
        await primary.upload(f"{offload_key}.meta.json", json.dumps(offload_metadata).encode(), "application/json")
        await create_object_storage(LOGICAL_SKILL_PACKAGES).upload(skill_key, package, "application/zip")
        if settings.AUDIT_ARCHIVE_ENABLED:
            await create_object_storage(LOGICAL_AUDIT_ARCHIVE).upload("synthetic.json", b"[]", "application/json")

        session.add(UserModel(id=owner, email="synthetic-recovery@example.invalid", hashed_password=uuid.uuid4().hex))
        session.add(OrganizationModel(id=org, name="Synthetic", slug=org.hex, owner_id=owner))
        session.add(WorkspaceModel(id=workspace, org_id=org, name="Synthetic", slug=workspace.hex))
        control = uuid.uuid4()
        session.add(WorkspaceModel(id=control, org_id=org, name="Synthetic dispatch control", slug=control.hex))
        await session.flush()
        session.add(
            SkillModel(
                id=skill,
                workspace_id=workspace,
                name="recovery-sample",
                description="Synthetic",
                source="project",
                instructions="Synthetic",
            )
        )
        await session.flush()
        session.add_all(
            (
                SkillVersionModel(
                    skill_id=skill,
                    version=1,
                    name="recovery-sample",
                    config_snapshot={},
                    content_hash=skill_digest,
                    workspace_id=workspace,
                    package_storage=LOGICAL_SKILL_PACKAGES,
                    package_object_key=skill_key,
                    package_sha256=skill_digest,
                ),
                EvidenceModel(
                    id=evidence,
                    session_id=uuid.uuid4(),
                    tool_name="synthetic",
                    workspace_id=workspace,
                    normalized_content={"result": offload_metadata},
                    provenance={
                        "source_scopes": ["synthetic:read"],
                        "artifact_object": {
                            "storage": LOGICAL_PRIMARY_DATA,
                            "object_key": artifact_key,
                            "sha256": hashlib.sha256(artifact).hexdigest(),
                        },
                    },
                ),
                ApprovalAuthorityModel(
                    approval_ref="synthetic-consumed",
                    principal_fingerprint="a" * 64,
                    tool_name="synthetic",
                    arguments_digest="b" * 64,
                    issued_at=now,
                    judgment="approved",
                    revoked=True,
                    consumed_by_invocation_id="synthetic-completed",
                ),
                KillSwitchFreezeModel(
                    workspace_id=workspace,
                    scope=KillSwitchScope.WORKSPACE,
                    target="workspace",
                    reason="Synthetic pause",
                    activated_by=owner,
                    activated_at=now,
                    activation_id="synthetic-freeze",
                ),
            )
        )
        agent = AgentModel(workspace_id=workspace, name="Synthetic recovery agent")
        session.add(agent)
        await session.flush()
        version = AgentVersionModel(
            agent_id=agent.id, workspace_id=workspace, version=1, config_snapshot={}, content_hash="c" * 64
        )
        session.add(version)
        await session.flush()
        deployment = AgentDeploymentModel(
            agent_id=agent.id,
            agent_version_id=version.id,
            workspace_id=workspace,
            backend_type=BackendType.BUILTIN,
            access_mode=AccessMode.IN_PROCESS,
            issuer_domain="hecate",
            axes_harness="hecate",
            axes_environment="none",
            axes_tool_execution="hecate_gateway",
        )
        session.add(deployment)
        await session.flush()
        states = (
            ("waiting_approval", task, run),
            ("running", uuid.uuid4(), uuid.uuid4()),
            ("succeeded", uuid.uuid4(), uuid.uuid4()),
            ("reconciliation_required", uuid.uuid4(), uuid.uuid4()),
        )
        for state, task_id, run_id in states:
            session.add(
                TaskModel(
                    id=task_id,
                    goal="Synthetic recovery task",
                    initiator_ref={},
                    workspace_id=workspace,
                    issuer_domain="hecate",
                )
            )
            await session.flush()
            session.add(
                RunModel(
                    id=run_id,
                    task_id=task_id,
                    deployment_id=deployment.id,
                    attempt_no=1,
                    workspace_id=workspace,
                    issuer_domain="hecate",
                    identity_chain={},
                    backend_ref={"kind": "run", "issuer_domain": "hecate", "id": str(run_id)},
                    projection={"state": state},
                )
            )
            session.add(
                TaskStateRow(
                    task_issuer="hecate",
                    task_id=str(task_id),
                    lifecycle_state=state,
                    revision=1,
                    recorded_at=now.isoformat(),
                    workspace_id=prefix,
                    run_id=str(run_id),
                    run_issuer="hecate",
                    created_at=now.isoformat(),
                    updated_at=now.isoformat(),
                )
            )
        for name, outcome in (("synthetic-completed", "succeeded"), ("synthetic-unknown", "unknown")):
            session.add(
                ActionIntentRow(
                    action_key=name,
                    action_name="synthetic",
                    arguments_digest="b" * 64,
                    side_effect_class="non_idempotent_write",
                    task_issuer="hecate",
                    task_id=str(task),
                    run_id=str(run),
                    run_issuer="hecate",
                    active=False,
                    claim_token=1,
                    created_at=now.isoformat(),
                    updated_at=now.isoformat(),
                )
            )
            await session.flush()
            session.add(ActionOutcomeRow(action_key=name, outcome=outcome, recorded_at=now.isoformat()))
        await session.commit()
    print(
        json.dumps(
            {
                "artifact": 1,
                "offload_pairs": 1,
                "skill_packages": 1,
                "consumed_approvals": 1,
                "succeeded_actions": 1,
                "pending_reconciliation": 1,
            }
        )
    )


def main() -> None:
    """Limit synthetic data creation to the guarded demo source."""
    logging.disable(logging.CRITICAL)
    with reference_lock(exclusive=True):
        asyncio.run(_seed())


if __name__ == "__main__":
    main()
