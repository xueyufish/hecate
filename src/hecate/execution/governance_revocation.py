"""Execution-owned principal lifecycle and kill switch view for action authorization.

The :class:`PrincipalLifecycleRevocation` answers the shared ``RevocationView``
contract for platform tool calls:

- ``is_revoked(principal)`` — the known-revocation view over the agent
  principal lifecycle (unchanged semantics: unknown → ``False``).
- ``check_action(context)`` — the M2-T4 contract: every scope the action is
  verifiably bound to (workspace, agent, deployment, the original task
  binding) is checked against the persisted kill switch state. A freeze on
  any bound scope denies; a freeze state that cannot be read denies as
  ``revocation_unverified``; an action bound to no tenant scope at all is
  left to the next policy layer. A view constructed without a session has
  no state source: it judges only the compatible ``is_revoked`` contract —
  exactly what the composition did before the freeze contract existed —
  and defers scope verification to assemblies that wire one.

Scope identities come only from server-verified facts: the ``PolicyContext``
built by the composition root (workspace, deployment, principal), the agent
this view was constructed for, and the platform task/run registry behind
``task_ref``. Request-carried assertions never widen the checked scopes.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import Any

from hecate_governance.policy import PolicyContext, RevocationView
from hecate_governance.principal import ActionPrincipal
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: ``check_action`` results (shared contract, section 6 of the task book).
PRINCIPAL_REVOKED = "principal_revoked"
KILL_SWITCH_WORKSPACE = "kill_switch_workspace"
KILL_SWITCH_AGENT = "kill_switch_agent"
KILL_SWITCH_DEPLOYMENT = "kill_switch_deployment"
REVOCATION_UNVERIFIED = "revocation_unverified"

KILL_SWITCH_REASONS = (KILL_SWITCH_WORKSPACE, KILL_SWITCH_AGENT, KILL_SWITCH_DEPLOYMENT)


@dataclass(frozen=True)
class FreezeVerdict:
    """The effective freeze state of one scope triple.

    ``reason`` is the broadest active freeze (workspace before agent before
    deployment) or ``None`` when nothing is frozen; ``scopes`` lists every
    active granularity so stacked freezes stay visible when one is released.
    """

    workspace_id: uuid.UUID | None
    agent_id: uuid.UUID | None
    deployment_id: uuid.UUID | None
    reason: str | None
    scopes: tuple[str, ...] = ()

    @property
    def frozen(self) -> bool:
        return self.reason is not None

    def to_dict(self) -> dict[str, Any]:
        """Return the whitelisted projection used by the management API."""
        return {
            "workspace_id": str(self.workspace_id) if self.workspace_id else None,
            "agent_id": str(self.agent_id) if self.agent_id else None,
            "deployment_id": str(self.deployment_id) if self.deployment_id else None,
            "frozen": self.frozen,
            "reason": self.reason,
            "active_scopes": list(self.scopes),
        }


class KillSwitchStateUnavailableError(RuntimeError):
    """The persisted freeze state could not be read; callers fail closed."""


async def read_freeze_verdict(
    db: AsyncSession,
    *,
    workspace_id: uuid.UUID | None,
    agent_id: uuid.UUID | None,
    deployment_id: uuid.UUID | None,
) -> FreezeVerdict:
    """Read the effective freeze state for one scope triple.

    Any scope the caller cannot name is simply not matched (nothing is
    frozen "for" an unnamed scope). A database failure raises
    :class:`KillSwitchStateUnavailableError` so authorization paths can deny
    closed instead of reading an outage as "not frozen".
    """

    from hecate.models.kill_switch import KillSwitchFreezeModel, KillSwitchScope

    if workspace_id is None:
        return FreezeVerdict(None, agent_id, deployment_id, None)
    conditions = [KillSwitchFreezeModel.scope == KillSwitchScope.WORKSPACE]
    if agent_id is not None:
        conditions.append(
            (KillSwitchFreezeModel.scope == KillSwitchScope.AGENT) & (KillSwitchFreezeModel.agent_id == agent_id)
        )
    if deployment_id is not None:
        conditions.append(
            (KillSwitchFreezeModel.scope == KillSwitchScope.DEPLOYMENT)
            & (KillSwitchFreezeModel.deployment_id == deployment_id)
        )
    statement = select(KillSwitchFreezeModel.scope).where(
        KillSwitchFreezeModel.workspace_id == workspace_id,
        KillSwitchFreezeModel.released_at.is_(None),
        KillSwitchFreezeModel.deleted.is_(False),
        or_(*conditions),
    )
    try:
        rows = (await db.execute(statement)).scalars().all()
    except Exception as exc:  # noqa: BLE001 — the caller decides how to fail closed
        raise KillSwitchStateUnavailableError("kill switch state could not be read") from exc
    active: dict[str, str] = {scope.value: scope.value for scope in rows}
    reason = next((name for name in ("workspace", "agent", "deployment") if name in active), None)
    if reason is None:
        return FreezeVerdict(workspace_id, agent_id, deployment_id, None)
    return FreezeVerdict(
        workspace_id,
        agent_id,
        deployment_id,
        f"kill_switch_{reason}",
        tuple(f"kill_switch_{name}" for name in ("workspace", "agent", "deployment") if name in active),
    )


async def list_workspace_freezes(db: AsyncSession, workspace_id: uuid.UUID) -> list[Any]:
    """Every currently active freeze row of one workspace (newest first)."""

    from hecate.models.kill_switch import KillSwitchFreezeModel

    rows = (
        (
            await db.execute(
                select(KillSwitchFreezeModel)
                .where(
                    KillSwitchFreezeModel.workspace_id == workspace_id,
                    KillSwitchFreezeModel.released_at.is_(None),
                    KillSwitchFreezeModel.deleted.is_(False),
                )
                .order_by(KillSwitchFreezeModel.activated_at.desc(), KillSwitchFreezeModel.id)
            )
        )
        .scalars()
        .all()
    )
    return list(rows)


def uuid_or_none(value: Any) -> uuid.UUID | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return uuid.UUID(str(value))
    except (ValueError, AttributeError, TypeError):
        return None


def freeze_summary(row: Any) -> dict[str, Any]:
    """Whitelisted projection of one freeze row for API responses."""

    return {
        "scope": row.scope.value,
        "agent_id": str(row.agent_id) if row.agent_id else None,
        "deployment_id": str(row.deployment_id) if row.deployment_id else None,
        "reason": row.reason,
        "activated_by": str(row.activated_by),
        "activated_at": row.activated_at.isoformat() if row.activated_at else None,
        "activation_id": row.activation_id,
        "released_at": row.released_at.isoformat() if row.released_at else None,
        "released_by": str(row.released_by) if row.released_by else None,
        "release_reason": row.release_reason,
        "release_id": row.release_id,
        "activation_count": row.activation_count,
    }


class PrincipalLifecycleRevocation(RevocationView):
    """Known-revocation view backed by the agent principal lifecycle and the kill switch."""

    def __init__(
        self,
        db: AsyncSession,
        agent_id: Any = None,
        *,
        workspace_id: Any = None,
        deployment_id: Any = None,
    ) -> None:
        self._db = db
        self._agent_id = agent_id
        self._workspace_id = workspace_id
        self._deployment_id = deployment_id

    async def is_revoked(self, principal: ActionPrincipal) -> bool:
        if self._agent_id is None or self._db is None:
            return False
        return await self._lifecycle_revoked(self._agent_id)

    async def _lifecycle_revoked(self, agent_id: Any) -> bool:
        """Whether the agent principal's lifecycle is ``revoked`` (known revocation only)."""

        from hecate.models.agent_principal import AgentPrincipalModel, PrincipalLifecycle

        result = await self._db.execute(
            select(AgentPrincipalModel.lifecycle).where(AgentPrincipalModel.agent_id == agent_id)
        )
        row = result.first()
        return row is not None and row.lifecycle == PrincipalLifecycle.REVOKED

    async def check_action(self, context: PolicyContext) -> str | None:
        """Deny revoked principals and any action bound to a frozen scope.

        The checked scopes are the server-verified ones: the context's
        workspace, the deployment and agent on the verified identity
        envelope, the agent this view was constructed for, and — when
        ``task_ref`` names a platform task — the agent and deployment that
        task's runs were admitted under. Every bound scope must be
        readable; a lookup failure is ``revocation_unverified``. An action
        bound to no tenant scope at all carries nothing this view can judge
        and passes to the next policy layer. A view without a session
        consults nothing: it defers to the compatible ``is_revoked``
        contract so db-less assemblies keep their pre-freeze semantics.
        """
        principal = context.principal
        principal_agent = principal.agent_principal if principal else None
        principal_deployment = principal.deployment_id if principal else None
        workspace = context.workspace_id or self._workspace_id
        agent = principal_agent or self._agent_id
        deployment = context.deployment_id or principal_deployment or self._deployment_id
        workspace_id, agent_id, deployment_id = map(uuid_or_none, (workspace, agent, deployment))
        if any(
            value and parsed is None
            for value, parsed in zip(
                (workspace, agent, deployment), (workspace_id, agent_id, deployment_id), strict=True
            )
        ):
            return REVOCATION_UNVERIFIED
        if principal_deployment and uuid_or_none(principal_deployment) != deployment_id:
            return REVOCATION_UNVERIFIED
        if self._db is None:
            # No state source: judge only the compatible ``is_revoked``
            # contract, as the db-less composition always has, and leave the
            # scope checks to assemblies that wire a readable session.
            return await super().check_action(context)
        authority_reason = None
        try:
            binding = await self._task_binding(context.task_ref)
            task_id = uuid_or_none(context.task_ref)
            if binding is None and task_id is not None:
                from hecate.models.task import TaskModel

                # Session identifiers can legitimately have no platform task.
                # A persisted task with missing attempts lost its execution binding.
                if await self._db.scalar(select(TaskModel.id).where(TaskModel.id == task_id)) is not None:
                    return REVOCATION_UNVERIFIED
            if binding is not None:
                bound_workspace, bound_deployment, bound_run = binding
                if workspace_id not in (None, bound_workspace) or deployment_id not in (None, bound_deployment):
                    return REVOCATION_UNVERIFIED
                workspace_id, deployment_id = bound_workspace, bound_deployment
                if task_id is not None:
                    from hecate.execution.wake_authorization import read_task_authority

                    authority = await read_task_authority(
                        self._db, workspace_id=workspace_id, task_id=task_id, run_id=bound_run
                    )
                    if authority.revoked:
                        return authority.reason
                    authority_reason = authority.reason
            if deployment_id is not None:
                owner = await self._deployment_owner(deployment_id)
                if owner is None:
                    return REVOCATION_UNVERIFIED
                owner_workspace, owner_agent = owner
                if workspace_id not in (None, owner_workspace) or agent_id not in (None, owner_agent):
                    return REVOCATION_UNVERIFIED
                workspace_id, agent_id = owner_workspace, owner_agent
            if agent_id is not None:
                if await self._lifecycle_revoked(agent_id):
                    return PRINCIPAL_REVOKED
                agent_workspace = await self._agent_workspace(agent_id)
                if agent_workspace is None or workspace_id not in (None, agent_workspace):
                    return REVOCATION_UNVERIFIED
                workspace_id = agent_workspace
            verdict = await read_freeze_verdict(
                self._db, workspace_id=workspace_id, agent_id=agent_id, deployment_id=deployment_id
            )
        except Exception:  # noqa: BLE001 — an unreadable binding or revocation is unverified
            logger.warning("action revocation state unreadable for workspace %s", workspace_id)
            return REVOCATION_UNVERIFIED
        return verdict.reason or authority_reason

    async def _task_binding(self, task_ref: str | None) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID] | None:
        """Load the persisted workspace and deployment of a platform task attempt."""
        task_id = uuid_or_none(task_ref)
        if task_id is None or self._db is None:
            return None
        from hecate.models.run import RunModel

        row = (
            await self._db.execute(
                select(RunModel.workspace_id, RunModel.deployment_id, RunModel.id)
                .where(RunModel.task_id == task_id, RunModel.deleted.is_(False))
                .order_by(RunModel.attempt_no.desc())
                .limit(1)
            )
        ).first()
        return (row.workspace_id, row.deployment_id, row.id) if row else None

    async def _deployment_owner(self, deployment_id: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID] | None:
        from hecate.models.agent_deployment import AgentDeploymentModel

        if self._db is None:
            return None
        row = (
            await self._db.execute(
                select(AgentDeploymentModel.workspace_id, AgentDeploymentModel.agent_id).where(
                    AgentDeploymentModel.id == deployment_id, AgentDeploymentModel.deleted.is_(False)
                )
            )
        ).first()
        return (row.workspace_id, row.agent_id) if row else None

    async def _agent_workspace(self, agent_id: uuid.UUID) -> uuid.UUID | None:
        from hecate.models.agent import AgentModel

        try:
            return (
                await self._db.execute(
                    select(AgentModel.workspace_id).where(AgentModel.id == agent_id, AgentModel.deleted.is_(False))
                )
            ).scalar_one_or_none()
        except Exception as exc:  # noqa: BLE001
            raise KillSwitchStateUnavailableError("agent workspace could not be read") from exc
