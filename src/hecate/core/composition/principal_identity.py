"""Connect trusted enterprise workload proof to the principal registry."""

from __future__ import annotations

import logging
from inspect import iscoroutinefunction
from uuid import UUID

from hecate_runtime.errors import ExecutionStoppedError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.enterprise.auth.workload_identity import verify_workload_identity
from hecate.execution.principal_registry import PrincipalRegistry, VerifiedWorkloadBinding
from hecate.execution.principal_status import AuthorityState, read_execution_binding, read_principal_authority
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


class ChannelExecutionAuthority:
    """Verify a resolved execution target without taking activation locks."""

    def __init__(
        self,
        db: AsyncSession,
        *,
        workspace_id: UUID,
        agent_id: UUID,
        initiator_user_id: UUID | None = None,
        channel_id: UUID | None = None,
        require_principal: bool = False,
    ) -> None:
        self._db = db
        self._workspace_id = workspace_id
        self._agent_id = agent_id
        self._initiator_user_id = initiator_user_id
        self._channel_id = channel_id
        self._require_principal = require_principal or channel_id is not None
        self.principal_id: UUID | None = None

    async def check(self) -> None:
        """Refuse execution unless the current trusted binding remains eligible."""
        bind = self._db.bind
        try:
            if bind is not None and bind.dialect.name == "postgresql":
                async with AsyncSession(bind=bind) as db:
                    await self._check(db)
            else:
                await self._check(self._db)
        except SQLAlchemyError as exc:
            raise ChannelExecutionDeniedError() from exc

    async def _check(self, db: AsyncSession) -> None:
        if self._channel_id is not None:
            with db.no_autoflush:
                live_channel = await db.scalar(
                    select(ChannelModel.id).where(
                        ChannelModel.id == self._channel_id,
                        ChannelModel.agent_id == self._agent_id,
                        ChannelModel.workspace_id == self._workspace_id,
                        ChannelModel.status == "active",
                        ChannelModel.deleted.is_(False),
                    )
                )
            if live_channel is None:
                raise ChannelExecutionDeniedError
        row = await read_execution_binding(db, workspace_id=self._workspace_id, agent_id=self._agent_id)
        if row is None:
            raise ChannelExecutionDeniedError()
        published_version, principal_id = row
        if principal_id is None:
            if self._require_principal or published_version is not None or self.principal_id is not None:
                raise ChannelExecutionDeniedError()
            return
        if self.principal_id is not None and self.principal_id != principal_id:
            raise ChannelExecutionDeniedError()
        facts = await read_principal_authority(
            db,
            workspace_id=self._workspace_id,
            agent_id=self._agent_id,
            principal_id=principal_id,
            initiator_user_id=self._initiator_user_id,
        )
        if (
            facts.principal_state is not AuthorityState.ACTIVE
            or facts.sponsor_state is not AuthorityState.ACTIVE
            or self._initiator_user_id is not None
            and facts.initiator_state is not AuthorityState.ACTIVE
        ):
            raise ChannelExecutionDeniedError()
        self.principal_id = principal_id


class ChannelExecutionDeniedError(ExecutionStoppedError):
    """The resolved production identity cannot authorize new execution."""

    def __init__(self) -> None:
        super().__init__("authority_unavailable", "Agent execution authority unavailable")


class AuthorityToolRegistry:
    """Check authority before dispatching any registered tool."""

    def __init__(self, registry, authority: ChannelExecutionAuthority) -> None:
        self._registry = registry
        self._authority = authority

    def __getattr__(self, name):
        return getattr(self._registry, name)

    async def execute(self, name, args, context=None):
        """Recheck authority at ordinary tool dispatch."""
        await self._authority.check()
        return await self._registry.execute(name, args, context)

    async def execute_with_receipt_binding(self, name, args, context, bind):
        """Recheck authority and preserve the registry's receipt protocol."""
        await self._authority.check()
        dispatch = getattr(self._registry, "execute_with_receipt_binding", None)
        if not iscoroutinefunction(dispatch):
            return await self._registry.execute(name, args, context)
        return await dispatch(name, args, context, bind)

    async def execute_sandbox(self, name, args, context=None):
        """Recheck authority before entering the sandbox."""
        await self._authority.check()
        return await self._registry.execute_sandbox(name, args, context)


class AuthorityModelService:
    """Recheck the current binding before using a channel model service."""

    def __init__(self, service, authority: ChannelExecutionAuthority) -> None:
        self._service = service
        self._authority = authority

    async def chat(self, **kwargs):
        """Authorize the model round and result delivery."""
        await self._authority.check()
        if self._authority.principal_id is not None:
            kwargs["before_dispatch"] = self._authority.check
        result = await self._service.chat(**kwargs)
        await self._authority.check()
        return result

    async def chat_stream(self, **kwargs):
        """Check authority before starting and before yielding each chunk."""
        await self._authority.check()
        if self._authority.principal_id is not None:
            kwargs["before_dispatch"] = self._authority.check
        async for chunk in self._service.chat_stream(**kwargs):
            await self._authority.check()
            yield chunk
