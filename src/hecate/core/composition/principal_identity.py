"""Connect trusted enterprise workload proof to the principal registry."""

from __future__ import annotations

import logging
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.enterprise.auth.workload_identity import verify_workload_identity
from hecate.execution.principal_registry import PrincipalRegistry, VerifiedWorkloadBinding
from hecate.execution.registry_support import registry_audit
from hecate.models.agent import AgentModel
from hecate.models.channels import ChannelModel

logger = logging.getLogger(__name__)


async def _verified_binding(
    token: str, organization_id: UUID, workspace_id: UUID, agent_id: UUID
) -> VerifiedWorkloadBinding:
    proof = await verify_workload_identity(
        token, organization_id=organization_id, workspace_id=workspace_id, agent_id=agent_id
    )
    return VerifiedWorkloadBinding(
        proof.issuer, proof.subject, proof.organization_id, proof.workspace_id, proof.agent_id, proof.valid_until
    )


async def register_enterprise_principal(
    db: AsyncSession,
    *,
    workload_token: str,
    organization_id: UUID,
    workspace_id: UUID,
    agent_id: UUID,
    sponsor_id: UUID,
    actor_id: UUID,
) -> UUID:
    """Register an enterprise principal from verified workload evidence."""
    workload = await _verified_binding(workload_token, organization_id, workspace_id, agent_id)
    principal = await PrincipalRegistry(db).register(
        agent_id, organization_id, sponsor_id, workspace_id=workspace_id, registered_by=actor_id, workload=workload
    )
    return principal.id


async def refresh_enterprise_principal(
    db: AsyncSession,
    *,
    workload_token: str,
    organization_id: UUID,
    workspace_id: UUID,
    agent_id: UUID,
    principal_id: UUID,
    actor_id: UUID,
    allow_rebind: bool = False,
) -> None:
    """Refresh the evidence or explicitly authorize an enterprise rebind."""
    workload = await _verified_binding(workload_token, organization_id, workspace_id, agent_id)
    await PrincipalRegistry(db).bind_workload(
        principal_id, workspace_id=workspace_id, actor_id=actor_id, workload=workload, allow_rebind=allow_rebind
    )


async def resolve_enterprise_principal(
    db: AsyncSession, *, workload_token: str, organization_id: UUID, workspace_id: UUID, agent_id: UUID
) -> UUID:
    """Resolve trusted provider evidence for the authorized tenant and agent."""
    workload = await _verified_binding(workload_token, organization_id, workspace_id, agent_id)
    return await PrincipalRegistry(db).resolve_workload(workload)


class PublishedChannelAuthorityError(ValueError):
    """Principal and Sponsor authority do not permit public activation."""


async def require_published_channel_authority(
    db: AsyncSession, *, workspace_id: UUID, agent_id: UUID, actor_id: UUID | None
) -> None:
    """Hold the principal and sponsor authority through channel activation."""
    reasons = await PrincipalRegistry(db).activation_denials(agent_id, workspace_id)
    if not reasons:
        return
    reason = ",".join(reasons)
    logger.warning(
        "Publishing channel activation rejected",
        extra={"workspace_id": str(workspace_id), "agent_id": str(agent_id), "reason_codes": reasons},
    )
    await registry_audit(
        db,
        workspace_id=workspace_id,
        actor=actor_id,
        action="AGENT_CHANNEL_ACTIVATION_REJECTED",
        resource_type="agent",
        resource_id=agent_id,
        detail={"reason": reason},
        success=False,
    )
    raise PublishedChannelAuthorityError(f"channel activation refused ({reason})")


async def lock_channel_agent(db: AsyncSession, *, workspace_id: UUID, agent_id: UUID) -> None:
    """Serialize changes to the public agent pointer and its channel bindings."""
    locked_id = await db.scalar(
        select(AgentModel.id)
        .where(AgentModel.id == agent_id, AgentModel.workspace_id == workspace_id, AgentModel.deleted.is_(False))
        .with_for_update()
    )
    if locked_id is None:
        raise ValueError("Agent not found in the publishing workspace")


async def require_following_channel_authority(
    db: AsyncSession, *, workspace_id: UUID, agent_id: UUID, actor_id: UUID | None
) -> None:
    """Recheck active channels before promoting a version they will serve."""
    await lock_channel_agent(db, workspace_id=workspace_id, agent_id=agent_id)
    active_channel = await db.scalar(
        select(ChannelModel.id)
        .where(
            ChannelModel.agent_id == agent_id,
            ChannelModel.workspace_id == workspace_id,
            ChannelModel.status == "active",
            ChannelModel.bind_mode == "published",
            ChannelModel.deleted.is_(False),
        )
        .limit(1)
    )
    if active_channel is not None:
        await require_published_channel_authority(db, workspace_id=workspace_id, agent_id=agent_id, actor_id=actor_id)
