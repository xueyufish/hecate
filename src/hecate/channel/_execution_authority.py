"""Recheck production authority at the channel execution boundaries."""

from __future__ import annotations

from uuid import UUID

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.core.auth_context import AuthContext
from hecate.core.composition.principal_identity import ChannelExecutionAuthority, ChannelExecutionDeniedError
from hecate.models.agent import AgentModel


async def authorize_http_agent(
    db: AsyncSession, ctx: AuthContext, agent: AgentModel, *, channel_id: UUID | None = None
) -> ChannelExecutionAuthority:
    """Bind the already scoped HTTP caller and agent to live checks."""
    if not ctx.is_system_scope and (not ctx.is_workspace_member or ctx.workspace_id != agent.workspace_id):
        raise HTTPException(status_code=404, detail="Agent not found")
    authority = ChannelExecutionAuthority(
        db,
        workspace_id=agent.workspace_id,
        agent_id=agent.id,
        initiator_user_id=None if ctx.is_system_scope else ctx.user_id,
        channel_id=channel_id,
    )
    await check_http_authority(authority)
    return authority


async def check_http_authority(authority: ChannelExecutionAuthority) -> None:
    """Return an identity-neutral refusal before sending HTTP headers."""
    try:
        await authority.check()
    except ChannelExecutionDeniedError as exc:
        raise HTTPException(status_code=403, detail="Agent execution authority unavailable") from exc
