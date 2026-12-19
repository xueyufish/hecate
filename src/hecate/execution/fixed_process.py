"""Versioned-handler fixed processes (M1-T2; review blocker P1).

A fixed process is a model-free business run bound EXPLICITLY to a versioned
handler function (``hecate.execution.versioned_handlers``). The binding
facts — handler name, version and digest — are persisted into the Task/Run
record BEFORE the first dispatch, and every recovery resolves by the
RECORDED binding: a handler published under a new version never re-binds a
run that pinned an older one, and a redefinition at the same version is a
digest conflict that fails closed instead of silently reinterpreting a
committed run.

The handler is a plain async (or sync) callable ``handler(inputs, context)``
returning a JSON-serializable result dict. ``context`` is a
:class:`FixedProcessContext`: the declared inputs and the governed write
seam ``execute_tool`` — external writes flow through the same tool
execution machinery as agent runs (policies, approvals and the Action
Ledger). The handler names every write with a STABLE business call id; the
execution identity derives from (task, call id), so a recovery replay of
the same logical write resolves its prior receipt from the ledger instead
of writing twice.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from hecate_runtime.errors import ExecutionStoppedError

from hecate.execution.versioned_handlers import (
    HandlerRedefinitionError,
    UnknownHandlerError,
    VersionedHandlerRegistry,
    default_handler_registry,
)

__all__ = [
    "FixedProcessContext",
    "FixedProcessError",
    "HandlerRedefinitionError",
    "UnknownHandlerError",
    "execute_fixed_process",
    "normalize_handler_declaration",
    "pinned_binding_facts",
    "resolve_pinned_binding",
]


class FixedProcessError(RuntimeError):
    """A fixed process failed in a way the run must record, not hide."""


def normalize_handler_declaration(raw: Any, *, source: str) -> dict[str, Any]:
    """Validate a handler binding declaration into its canonical shape.

    Returns ``{"name", "version", "digest", "inputs"}`` — the caller's
    declaration (the ``digest`` is the registry binding's pinned digest,
    what ``HandlerBinding.to_dict()`` reports). Raises ``ValueError`` on
    any malformed field: a bad declaration must never half-pin a record.
    """
    if not isinstance(raw, dict):
        raise ValueError(f"{source} handler declaration must be an object")
    name = raw.get("name")
    version = raw.get("version")
    digest = raw.get("digest")
    inputs = raw.get("inputs")
    if not isinstance(name, str) or not name.strip() or name != name.strip():
        raise ValueError(f"{source} handler declaration needs a nonblank name")
    if type(version) is not int or version < 1:
        raise ValueError(f"{source} handler declaration needs a positive integer version")
    if not isinstance(digest, str) or not digest:
        raise ValueError(f"{source} handler digest must be a nonblank string")
    if inputs is not None and not isinstance(inputs, dict):
        raise ValueError(f"{source} handler inputs must be an object")
    return {
        "name": name,
        "version": version,
        "digest": digest,
        "inputs": dict(inputs) if isinstance(inputs, dict) else {},
    }


@dataclass
class FixedProcessContext:
    """What a versioned handler sees while running one fixed process.

    Attributes:
        inputs: The declared inputs block from the task's ``handler``
            declaration (model-free: no chat messages).
        task_ref: The task identity the run records writes under.
        run_ref: The attempt identity executing this process.
        workspace_id: Tenant scope for governed writes.
        execute_tool: Governed write seam — ``(name, arguments, call_id)``
            going through the platform tool execution (policies, approvals,
            Action Ledger). ``call_id`` is the handler's STABLE business
            identity for the write: recovery derives the execution identity
            from (task, call_id) and resolves prior receipts from the
            ledger, so external writes happen exactly once across restarts
            and re-dispatches.
        should_cancel: Cooperative cancel probe (awaitable); handlers check
            it between steps and return early with ``{"status": "cancelled"}``.
    """

    inputs: dict[str, Any]
    task_ref: Any
    run_ref: Any
    workspace_id: Any
    execute_tool: Callable[[str, dict[str, Any], str], Awaitable[Any]]
    should_cancel: Callable[[], Awaitable[bool]]

    attended_edge: Callable[..., Awaitable[dict[str, Any]]] | None = None

    async def await_attended_edge(
        self,
        *,
        step_id: str,
        request_id: str,
        subject: str,
        result_schema: dict[str, Any],
        deadline: str,
    ) -> dict[str, Any]:
        """Suspend this handler until its authorized edge request is settled."""
        if self.attended_edge is None:
            raise FixedProcessError("fixed process host does not support attended edge waits")
        return await self.attended_edge(
            step_id=step_id,
            request_id=request_id,
            subject=subject,
            result_schema=result_schema,
            deadline=deadline,
        )


def pinned_binding_facts(name: str, version: int, digest: str) -> dict[str, Any]:
    """Record-facing binding facts frozen before the first dispatch."""
    return {"handler": name, "handler_version": version, "handler_digest": digest}


def resolve_pinned_binding(
    registry: VersionedHandlerRegistry,
    recorded: dict[str, Any],
) -> Any:
    """Resolve the handler by its RECORDED binding facts (recovery path).

    The recorded name/version are authoritative — a newly published
    version never re-binds this run. A digest mismatch between the record
    and the registry means the pinned definition is gone (redefined or
    unregistered): fail closed with the stable redefinition refusal.
    """
    name = recorded.get("handler")
    version = recorded.get("handler_version")
    digest = recorded.get("handler_digest")
    if not isinstance(name, str) or type(version) is not int:
        raise FixedProcessError("recorded handler binding is incomplete (reason: graph_workflow_retired)")
    try:
        binding = registry.resolve(name, version)
    except UnknownHandlerError as exc:
        raise HandlerRedefinitionError(
            f"handler {name!r} version {version} recorded by this run is no longer registered"
        ) from exc
    if digest and binding.digest != digest:
        raise HandlerRedefinitionError(f"handler {name!r} version {version} no longer matches the recorded digest")
    return binding


def _normalize_result(result: Any) -> dict[str, Any]:
    if result is None:
        return {"status": "succeeded", "content": ""}
    if isinstance(result, dict):
        out = dict(result)
        out.setdefault("status", "succeeded")
        return out
    return {"status": "succeeded", "content": str(result)}


async def _cancel_now(probe: Callable[[], Any]) -> bool:
    value = probe()
    if hasattr(value, "__await__"):
        value = await value
    return bool(value)


async def execute_fixed_process(
    registry: VersionedHandlerRegistry,
    recorded: dict[str, Any],
    inputs: dict[str, Any],
    context: FixedProcessContext,
) -> dict[str, Any]:
    """Run one pinned handler to its outcome dict.

    ``recorded`` is the binding frozen in the Task/Run record. The handler's
    return value is normalized to ``{"status", "content", ...}``; an
    exception is recorded as a failed run with the stable error detail, and
    a cooperative cancel surfaces as ``cancelled``.
    """
    from hecate.execution.task_dispatcher import TaskWaitingSignalError

    binding = resolve_pinned_binding(registry, recorded)
    try:
        result = binding.func(inputs, context)
        if hasattr(result, "__await__"):
            result = await result
    except (ExecutionStoppedError, TaskWaitingSignalError):
        # An indeterminate governed write (needs_review /
        # reconciliation_required) stops the run for the platform to record;
        # it must never degrade into a plain handler-failure outcome.
        raise
    except Exception as exc:  # noqa: BLE001 — a handler failure is a run fact
        return {"status": "failed", "content": "", "error": f"handler {binding.name} failed: {exc}"}
    outcome = _normalize_result(result)
    if outcome.get("status") == "succeeded" and await _cancel_now(context.should_cancel):
        # A cancel observed during the handler wins over a late success.
        return {"status": "cancelled", "content": outcome.get("content", ""), "error": "cancelled during fixed process"}
    return outcome


# The default registry is the production consumer the review asked for:
# schedules and tasks pin bindings against it, and recovery re-resolves
# from it by the recorded facts.
default_fixed_process_registry: VersionedHandlerRegistry = default_handler_registry


async def confirm_dispatch_identity(
    db: Any, workspace_id: Any, agent_id: Any, *, require_active_principal: bool = False
) -> str | None:
    """Confirm the trigger's same-tenant dispatchable identity + default deployment.

    Returns a correctable refusal reason, or ``None`` when the trigger has
    a confirmed identity to enter the durable Task/Run dispatch under
    (the same confirmation ``TaskControlService.submit`` enforces). The
    deployment registry tables are execution-owned, so the confirmation
    lives here with the dispatch contract.
    """

    import uuid as _uuid

    from sqlalchemy import select

    from hecate.models.agent import AgentModel
    from hecate.models.agent_deployment import AgentDeploymentModel

    if agent_id is None:
        return "mapping_identity_unconfirmed: no dispatch agent on the row or in the manifest"
    agent = await db.get(AgentModel, _uuid.UUID(str(agent_id)))
    if agent is None or agent.deleted:
        return f"mapping_identity_unconfirmed: agent {agent_id} does not resolve"
    if workspace_id is None or agent.workspace_id != workspace_id:
        return f"mapping_agent_wrong_tenant: agent {agent_id} is not in the schedule workspace"
    deployments = (
        await db.scalars(
            select(AgentDeploymentModel).where(
                AgentDeploymentModel.agent_id == agent.id,
                AgentDeploymentModel.workspace_id == workspace_id,
                AgentDeploymentModel.is_default.is_(True),
                AgentDeploymentModel.deleted.is_(False),
            )
        )
    ).all()
    deployment = deployments[0] if len(deployments) == 1 else None
    if deployment is None or deployment.backend_type != "builtin" or deployment.access_mode != "in_process":
        return f"mapping_agent_not_dispatchable: agent {agent_id} has no builtin/in_process default deployment"
    if require_active_principal:
        from hecate.models.agent_principal import AgentPrincipalModel, PrincipalLifecycle
        from hecate.models.agent_version import AgentVersionModel

        version = await db.get(AgentVersionModel, deployment.agent_version_id)
        if version is None or version.deleted or version.agent_id != agent.id:
            return "mapping_agent_version_unavailable: deployment version does not resolve to its agent"
        principals = (
            await db.scalars(
                select(AgentPrincipalModel).where(
                    AgentPrincipalModel.agent_id == agent.id,
                    AgentPrincipalModel.workspace_id == workspace_id,
                    AgentPrincipalModel.deleted.is_(False),
                )
            )
        ).all()
        if len(principals) != 1 or principals[0].lifecycle is not PrincipalLifecycle.ACTIVE:
            return "mapping_agent_principal_unavailable: agent needs an active execution principal"
    return None
