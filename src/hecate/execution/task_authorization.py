"""Task-level static authorization: snapshot freezing and action-limit checks.

M1-T5a contract: the server freezes a :class:`TaskAuthorizationSnapshot`
from authoritative server context at submission/admission time (never from
request data); the run row carries it inside its frozen execution snapshot.
Before an action of the task is dispatched, its scopes and outbound
destinations are checked against the frozen limits: an action exceeding
``max_grantable_scope`` or violating ``egress_policy`` is hard-denied with
a structured denial receipt — no approval record is ever created — and
subsequent legal steps of the same task continue unaffected.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.contracts.execution.request import TaskAuthorizationSnapshot

__all__ = [
    "TaskActionDenial",
    "TaskAuthorizationGrant",
    "TaskAuthorizationPolicy",
    "TaskAuthorizationSurface",
    "TaskAuthorizedAccessPolicy",
    "PrincipalTaskAuthorizationPolicy",
    "check_task_action_authorization",
]

DENIAL_SCOPE_EXCEEDED = "scope_exceeds_max_grantable_scope"
DENIAL_EGRESS_HARD_DENY = "egress_destination_hard_denied"
DENIAL_EGRESS_NOT_ALLOWED = "egress_destination_not_allowed"


@dataclass(frozen=True)
class TaskAuthorizationSurface:
    """Server-side binding of action surfaces to authorization scopes.

    ``scope_tool_patterns`` maps an authorization scope to the tool-name
    glob patterns whose actions exercise that scope;
    ``destination_arg_keys`` names the argument keys that carry an
    outbound destination for the egress policy. The binding lives
    server-side (never client-reported) and is declared together with the
    snapshot it governs.
    """

    scope_tool_patterns: dict[str, tuple[str, ...]] = field(default_factory=dict)
    destination_arg_keys: tuple[str, ...] = ("url", "destination", "endpoint", "base_url")

    def to_dict(self) -> dict[str, Any]:
        """Serialize the binding as a JSON-safe dict for snapshot freezing."""
        return {
            "scope_tool_patterns": {scope: list(patterns) for scope, patterns in self.scope_tool_patterns.items()},
            "destination_arg_keys": list(self.destination_arg_keys),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TaskAuthorizationSurface:
        """Parse and validate the frozen wire representation; fail-closed on drift."""
        if not isinstance(data, dict) or set(data) != {"scope_tool_patterns", "destination_arg_keys"}:
            raise ValueError("authorization_surface must contain scope_tool_patterns and destination_arg_keys")
        patterns = data["scope_tool_patterns"]
        keys = data["destination_arg_keys"]
        if not isinstance(patterns, dict) or not isinstance(keys, list):
            raise ValueError("authorization_surface has invalid field types")
        parsed: dict[str, tuple[str, ...]] = {}
        for scope, scope_patterns in patterns.items():
            if (
                not isinstance(scope, str)
                or not isinstance(scope_patterns, list)
                or not all(isinstance(pattern, str) for pattern in scope_patterns)
            ):
                raise ValueError("scope_tool_patterns must map scope strings to pattern arrays")
            parsed[scope] = tuple(scope_patterns)
        if not all(isinstance(key, str) for key in keys):
            raise ValueError("destination_arg_keys must be an array of strings")
        return cls(scope_tool_patterns=parsed, destination_arg_keys=tuple(keys))


@dataclass(frozen=True)
class TaskAuthorizationGrant:
    """One server-derived authorization grant: frozen limits plus surface binding.

    ``snapshot`` is frozen into the run's execution snapshot at admission;
    ``surface`` is enforcement metadata the dispatch consults when checking
    actions against the frozen limits.
    """

    snapshot: TaskAuthorizationSnapshot
    surface: TaskAuthorizationSurface


@dataclass(frozen=True)
class TaskActionDenial:
    """Explicit pre-dispatch denial receipt for one action.

    ``code`` is a stable machine-readable category; ``reason`` names the
    violated limit and the offending action. A denial never produces an
    approval record.
    """

    code: str
    reason: str


class TaskAuthorizationPolicy(ABC):
    """Server-side source of task authorization grants.

    Derives the frozen snapshot from authoritative server context. Returns
    ``None`` when the context declares no task authorization: no snapshot
    is frozen and no task-authorization enforcement applies (legacy
    behavior for contexts that never opted in).
    """

    @abstractmethod
    async def derive(
        self,
        db: AsyncSession,
        *,
        workspace_id: Any,
        agent_id: Any,
        user_id: Any = None,
    ) -> TaskAuthorizationGrant | None:
        """Derive the grant for one agent in one workspace, or ``None``.

        ``user_id`` names the verified calling principal: two principals
        invoking the same agent derive their own grants (M1-T5a).
        """


class PrincipalTaskAuthorizationPolicy(TaskAuthorizationPolicy):
    """Derive grants from the agent principal's server-side authorization metadata.

    The governed principal row (``extra_metadata["task_authorization"]``)
    is platform-managed server configuration — operators and registration
    flows write it; task submissions can never influence it. Block shape::

        {
            "max_grantable_scope": ["docs:read"],
            "source_scopes": ["docs:read"],
            "egress_policy": {"allowed_destinations": [...],
                              "hard_deny_destinations": [...]},
            "scope_tool_patterns": {"docs:read": ["docs_*"]},
            "destination_arg_keys": ["url"],
            "principal_scopes": {"<user_id>": { ...same shape... }}
        }

    ``principal_scopes`` (M1-T5a) optionally overrides the LIMITS
    (snapshot: scopes and egress policy) per verified calling principal —
    two principals invoking the same agent carry their own frozen limits,
    while the surface binding stays the agent-level one. A missing block
    (or missing principal) yields ``None``: the authorization snapshot
    mechanism stays off for that agent.
    """

    async def derive(
        self,
        db: AsyncSession,
        *,
        workspace_id: Any,
        agent_id: Any,
        user_id: Any = None,
    ) -> TaskAuthorizationGrant | None:
        from hecate.models.agent_principal import AgentPrincipalModel

        principal = (
            await db.execute(
                select(AgentPrincipalModel).where(
                    AgentPrincipalModel.agent_id == agent_id,
                    AgentPrincipalModel.workspace_id == workspace_id,
                    AgentPrincipalModel.deleted.is_(False),
                )
            )
        ).scalar_one_or_none()
        block = (principal.extra_metadata or {}).get("task_authorization") if principal is not None else None
        if block is None:
            return None
        if not isinstance(block, dict):
            raise ValueError("task_authorization policy must be an object")
        # M1-T5a: the surface binding (tool↔scope patterns, destination
        # keys) is AGENT-level enforcement metadata shared by every calling
        # principal; a principal override replaces only the LIMITS
        # (snapshot), never the binding.
        base_block = block
        if user_id is not None:
            per_principal = base_block.get("principal_scopes")
            if isinstance(per_principal, dict):
                override = per_principal.get(str(user_id))
                if override is not None:
                    if not isinstance(override, dict):
                        raise ValueError("principal_scopes entries must be objects")
                    block = override
        default_surface = TaskAuthorizationSurface()
        surface_source = base_block if base_block is not block else block
        destination_keys = surface_source.get("destination_arg_keys") or block.get("destination_arg_keys")
        return TaskAuthorizationGrant(
            snapshot=TaskAuthorizationSnapshot.from_dict(
                {key: block.get(key) for key in ("max_grantable_scope", "source_scopes", "egress_policy")}
            ),
            surface=TaskAuthorizationSurface(
                scope_tool_patterns={
                    str(scope): tuple(str(pattern) for pattern in patterns)
                    for scope, patterns in (surface_source.get("scope_tool_patterns") or {}).items()
                },
                destination_arg_keys=(
                    tuple(str(key) for key in destination_keys)
                    if destination_keys
                    else default_surface.destination_arg_keys
                ),
            ),
        )


def check_task_action_authorization(
    snapshot: TaskAuthorizationSnapshot,
    surface: TaskAuthorizationSurface,
    tool_name: str,
    arguments: dict[str, Any] | None,
) -> TaskActionDenial | None:
    """Check one action against the frozen authorization limits.

    Returns a :class:`TaskActionDenial` receipt when the action must be
    hard-denied before dispatch, ``None`` when the action may proceed to
    the regular access policy. An action bound to server-declared scopes
    is denied when any required scope exceeds ``max_grantable_scope``
    (strict containment — the action's full scope surface must be
    granted). Destinations are checked against ``egress_policy``:
    ``hard_deny_destinations`` matches are always denied, and when an
    ``allowed_destinations`` list exists any unmatched destination is
    denied (allowlist means deny-by-default).
    """

    granted = set(snapshot.max_grantable_scope)
    required = sorted(
        {
            scope
            for scope, patterns in surface.scope_tool_patterns.items()
            if any(fnmatch.fnmatchcase(tool_name, pattern) for pattern in patterns)
        }
    )
    if required:
        exceeding = [scope for scope in required if scope not in granted]
        if exceeding:
            return TaskActionDenial(
                code=DENIAL_SCOPE_EXCEEDED,
                reason=(
                    f"action '{tool_name}' requires scope(s) {exceeding} outside max_grantable_scope {sorted(granted)}"
                ),
            )
    return _check_egress(snapshot.egress_policy, surface, arguments)


def _check_egress(
    egress_policy: dict[str, Any],
    surface: TaskAuthorizationSurface,
    arguments: dict[str, Any] | None,
) -> TaskActionDenial | None:
    policy = egress_policy or {}
    hard = policy.get("hard_deny_destinations", [])
    allowed = policy.get("allowed_destinations")
    for destination in _iter_destinations(arguments, set(surface.destination_arg_keys)):
        if any(fnmatch.fnmatchcase(destination, pattern) for pattern in hard):
            return TaskActionDenial(
                code=DENIAL_EGRESS_HARD_DENY,
                reason="destination matches egress_policy hard_deny_destinations",
            )
        if allowed is not None and not any(fnmatch.fnmatchcase(destination, pattern) for pattern in allowed):
            return TaskActionDenial(
                code=DENIAL_EGRESS_NOT_ALLOWED,
                reason="destination is outside egress_policy allowed_destinations",
            )
    return None


def _iter_destinations(arguments: dict[str, Any] | None, keys: set[str]) -> list[str]:
    """Collect named destination values throughout JSON action arguments."""
    found: list[str] = []
    pending: list[tuple[Any, bool]] = [(arguments, False)]
    while pending:
        value, is_destination = pending.pop()
        if isinstance(value, dict):
            pending.extend((item, key in keys) for key, item in reversed(value.items()))
        elif isinstance(value, list):
            pending.extend((item, is_destination) for item in reversed(value))
        elif is_destination and isinstance(value, str) and value:
            found.append(value)
    return found


class TaskAuthorizedAccessPolicy:
    """Hard-deny wrapper over the workspace tool access policy (S01).

    Evaluates the frozen task authorization limits BEFORE the wrapped
    policy: an action exceeding the snapshot returns ``DENY`` — never an
    approval request — with a structured denial receipt on the decision
    sink. Every other action delegates unchanged, so legal steps of the
    same task continue normally.
    """

    def __init__(
        self,
        inner: Any,
        snapshot: TaskAuthorizationSnapshot,
        surface: TaskAuthorizationSurface,
    ) -> None:
        self._inner = inner
        self._snapshot = snapshot
        self._surface = surface

    def evaluate(
        self,
        tool_meta: dict[str, Any],
        rules: list[Any],
        context: dict[str, Any],
        arguments: dict[str, Any] | None = None,
    ) -> Any:
        from hecate_runtime.decision_sink import decision_emitter
        from hecate_runtime.tool_access import AccessDecision

        tool_name = context.get("tool_name", "") or tool_meta.get("name", "")
        denial = check_task_action_authorization(self._snapshot, self._surface, tool_name, arguments)
        if denial is not None:
            args_hash = ""
            if arguments:
                args_hash = hashlib.sha256(
                    json.dumps(arguments, sort_keys=True, default=str).encode(),
                ).hexdigest()
            decision_emitter.emit(
                decision_emitter.build_event(
                    agent_id=context.get("agent_id"),
                    workspace_id=context.get("workspace_id"),
                    tool_name=tool_name,
                    decision=AccessDecision.DENY.value,
                    reason=f"task_authorization: {denial.code}: {denial.reason}",
                    arguments_hash=args_hash,
                    session_id=context.get("session_id"),
                    on_behalf_of_user=context.get("on_behalf_of_user"),
                )
            )
            return AccessDecision.DENY
        if self._inner is None:
            return None
        return self._inner.evaluate(tool_meta, rules, context, arguments)


def principal_source_scope_provider() -> Any:
    """Server-side resolver of a consolidation unit's historical source scopes (M1-T5a S07).

    Use the originating engine sessions of transcript messages in the
    review window, including runs admitted before the window.
    """

    async def resolve(db: Any, unit: Any, window_start: Any, window_end: Any) -> list[str]:
        from hecate.models.agent_deployment import AgentDeploymentModel
        from hecate.models.memory import RecallMessageModel
        from hecate.models.run import RunModel

        transcripts = select(RecallMessageModel.session_id).where(
            ~RecallMessageModel.deleted,
            RecallMessageModel.workspace_id == unit.workspace_id,
            RecallMessageModel.agent_id == unit.agent_id,
            RecallMessageModel.created_at > window_start,
            RecallMessageModel.created_at <= window_end,
        )
        if unit.user_id is not None:
            transcripts = transcripts.where(RecallMessageModel.user_id == unit.user_id)
        session_ids = {str(value) for value in (await db.scalars(transcripts.distinct())).all()}
        if not session_ids:
            return []

        stmt = (
            select(RunModel.execution_snapshot)
            .join(AgentDeploymentModel, AgentDeploymentModel.id == RunModel.deployment_id)
            .where(
                RunModel.workspace_id == unit.workspace_id,
                AgentDeploymentModel.agent_id == unit.agent_id,
                RunModel.backend_ref["id"].as_string().in_(session_ids),
            )
        )
        snapshots = (await db.scalars(stmt)).all()
        scopes: set[str] = set()
        for snapshot in snapshots:
            stored = (snapshot or {}).get("authorization_snapshot")
            if stored is not None:
                scopes.update(TaskAuthorizationSnapshot.from_dict(stored).source_scopes)
        return sorted(scopes)

    return resolve
