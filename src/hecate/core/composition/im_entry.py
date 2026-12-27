"""IM message-bus execution adapter over the platform entry service (step5d).

``IMMessageBus`` consumes an injected object exposing ``execute(...)``.
This adapter is that seam in production: per message it opens a session,
resolves the target agent, and delegates to the shared
``EntryExecutionService`` so IM executions get the same assembly
(tools, guardrail bundle, event/checkpoint stores) and Task/Run
correlation as the HTTP and MCP chat entries. Correlation is fail-open.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

logger = logging.getLogger(__name__)


class IMEntryExecutionAdapter:
    """Workflow-service seam for the IM message bus over the entry service."""

    def __init__(self, entry_name: str = "im-chat") -> None:
        self._entry_name = entry_name

    async def execute(self, **kwargs: Any) -> Any:
        from hecate_llm.service import llm_service
        from sqlalchemy import select

        from hecate.core.composition.entry_assembly import (
            build_tool_registry,
            get_shared_event_store,
            load_agent_tools,
        )
        from hecate.core.composition.guardrail_platform import assemble_guardrails
        from hecate.core.composition.principal_identity import (
            AuthorityModelService,
            AuthorityToolRegistry,
            ChannelExecutionAuthority,
            ChannelExecutionDeniedError,
        )
        from hecate.core.composition.runtime_port_adapter import create_runtime_port
        from hecate.core.database import async_session_factory
        from hecate.execution.entry_service import CorrelationInput, EntryExecutionService
        from hecate.models.agent import AgentModel

        authority = kwargs.pop("execution_authority", None)
        agent_id = kwargs.get("agent_id")
        workspace_id = kwargs.get("workspace_id")
        session_id = kwargs.get("session_id") or uuid.uuid4()
        session_id = session_id if isinstance(session_id, uuid.UUID) else uuid.UUID(str(session_id))
        kwargs["session_id"] = session_id
        agent = None
        agent_uuid: uuid.UUID | None = None
        if agent_id is not None:
            agent_uuid = agent_id if isinstance(agent_id, uuid.UUID) else uuid.UUID(str(agent_id))

        async with async_session_factory() as db:
            if agent_uuid is not None:
                row = await db.execute(select(AgentModel).where(AgentModel.id == agent_uuid, ~AgentModel.deleted))
                agent = row.scalar_one_or_none()
            effective_workspace = workspace_id if workspace_id is not None else (agent.workspace_id if agent else None)
            if agent_uuid is not None:
                if agent is None or effective_workspace != agent.workspace_id:
                    raise ChannelExecutionDeniedError()
                if authority is None:
                    authority = ChannelExecutionAuthority(db, workspace_id=agent.workspace_id, agent_id=agent.id)
                await authority.check()

            tool_registry = None
            effective_tools: list[dict[str, Any]] = []
            bundle = None
            event_store = None
            if agent is not None and agent.tools:
                event_store = get_shared_event_store()
                tool_registry = build_tool_registry(
                    db,
                    skill_ref_manifest=getattr(agent, "_resolved_ref_manifest", None),
                    workspace_id=agent.workspace_id,
                )
                effective_tools = await load_agent_tools(db, agent.tools or [], workspace_id=agent.workspace_id)
                if effective_tools:
                    bundle = await assemble_guardrails(
                        db,
                        workspace_id=agent.workspace_id,
                        agent_id=agent.id,
                        guardrail_config=getattr(agent, "guardrail_config", None),
                        event_store=event_store,
                        session_id=session_id,
                        user_id=kwargs.get("user_id"),
                        dlp_scanner=None,
                    )

            port = create_runtime_port(
                db,
                AuthorityModelService(llm_service, authority) if authority is not None else llm_service,
                tool_registry=AuthorityToolRegistry(tool_registry, authority)
                if tool_registry is not None and authority is not None
                else tool_registry,
                execution_check=authority.check if authority is not None else None,
                workspace_id=effective_workspace,
                agent_id=agent.id if agent else None,
                identity={
                    "actor": str(kwargs["user_id"])
                    if kwargs.get("user_id")
                    else (f"agent:{agent.id}" if agent else ""),
                    "agent_principal": str(agent.id) if agent else None,
                },
            )
            entry = EntryExecutionService(
                port=port,
                entry_name=self._entry_name,
                db=db,
                event_store=event_store,
                access_policy=bundle.access_policy if bundle else None,
                approval_callback=bundle.approval_callback if bundle else None,
                tool_policy_rules=bundle.rules if bundle else None,
                middleware_chains=bundle.middleware_chains if bundle else None,
                denial_tracker=bundle.denial_tracker if bundle else None,
            )
            correlation = CorrelationInput(
                workspace_id=effective_workspace,
                agent_id=agent.id if agent is not None else agent_uuid,
                user_id=kwargs.get("user_id"),
                session_id=session_id,
                goal=next(
                    (m.get("content", "")[:200] for m in kwargs.get("messages", []) if m.get("content")),
                    None,
                ),
            )
            outcome = await entry.execute(
                correlation=correlation,
                **kwargs,
            )
            if authority is not None:
                await authority.check()
            if not outcome.correlated:
                logger.warning(
                    "IM entry correlation missing (%s)",
                    outcome.correlation.reason,
                )
            await db.commit()
            return outcome.result
