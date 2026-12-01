"""Graph-era schedule retirement (M1-T2 review P1).

Graph-era scheduled workflows executed only on the retired graph stack.
This module is the migration and stable-reason surface for them:

- :func:`migrate_graph_schedules` accepts BASELINE-generated records as
  they are (rows created before the graph stack was removed), migrates
  each schedule whose workflow has a declared equivalent fixed process —
  the versioned handler binding (name, version, digest) is stamped into
  the row's ``execution_config`` so the schedule keeps running at its
  PINNED version, however many handler versions are published later —
  and persistently deactivates every remaining graph-era schedule with
  the stable reason ``graph_workflow_retired``.
- Execution history stays readable and its cancellations keep working:
  nothing is deleted or rewritten.
- The runtime backstop lives in ``WorkflowExecutor``: a target without a
  pinned handler binding is refused with the same stable reason and
  flagged ``retired``, so the trigger persists the deactivation instead
  of projecting the next run.

A pinned declaration is the SAME contract the task dispatcher enforces
for fixed processes: ``{"name", "version", "digest", "inputs"}`` with a
positive integer version and a nonblank digest.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.models.scheduled_task import ScheduledTaskModel, ScheduleState

__all__ = [
    "GRAPH_SCHEDULE_RETIRED",
    "is_graph_schedule",
    "migrate_graph_schedules",
    "retired_schedule_mark",
]

# The graph-stack retirement reason is shared with the entry admission
# (``hecate.execution.controller_entry.GRAPH_MODE_RETIRED``): one stable,
# auditable string across every refusal surface.
GRAPH_SCHEDULE_RETIRED = "graph_workflow_retired"


def is_graph_schedule(task: ScheduledTaskModel) -> bool:
    """Whether the row is a graph-era schedule (workflow target)."""
    return task.workflow_id is not None


def retired_schedule_mark(task: ScheduledTaskModel, *, now: datetime | None = None) -> dict[str, Any]:
    """The persisted retirement record stamped into ``execution_config``."""
    return {
        "reason": GRAPH_SCHEDULE_RETIRED,
        "workflow_id": str(task.workflow_id) if task.workflow_id is not None else None,
        "at": (now or datetime.now(UTC)).isoformat(),
    }


def _pinned_facts(declaration: dict[str, Any]) -> dict[str, Any]:
    return {
        "handler": declaration["name"],
        "handler_version": declaration["version"],
        "handler_digest": declaration["digest"],
    }


async def _confirm_dispatch_identity(db: AsyncSession, task: ScheduledTaskModel, agent_id: Any) -> str | None:
    """Confirm the trigger's same-tenant dispatchable identity (execution-owned).

    Delegates to the execution domain's dispatch contract; returns a
    correctable refusal reason or ``None`` for a confirmed identity.
    """

    # Lazy sibling-domain import: the ops domain must not import the
    # execution domain at module level (tests/test_layering_domain.py).
    from hecate.execution.fixed_process import confirm_dispatch_identity

    return await confirm_dispatch_identity(db, task.workspace_id, agent_id)


async def migrate_graph_schedules(
    db: AsyncSession,
    *,
    bindings: Mapping[Any, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """One-shot retirement of graph-era schedules over legacy records.

    Args:
        db: The migration session (commits the report's writes).
        bindings: The equivalence mapping manifest keyed by workflow id
            (``uuid.UUID`` or its string form) → either a bare handler
            declaration (``{"name", "version", "digest", "inputs"}``) or
            the mapping wrapper ``{"handler": {...}, "agent_id": ...}`` —
            the dispatch agent whose confirmed deployment and tenant the
            durable Task/Run submission binds to. A migrated schedule
            keeps running at the DECLARED version — the pin is persisted
            on the row, so a later handler publication never re-binds it.
        now: Clock injection for deterministic records.

    Returns:
        ``{"migrated": [...], "deactivated": [...], "kept": [...],
        "needs_identity": [...]}`` — one entry per touched row with its id
        and what happened. Rows that already pin a handler binding are
        kept untouched (their pinned version is preserved); rows without
        an equivalent binding are deactivated with the stable reason. A
        mapped row without a confirmed same-tenant dispatch identity is
        NOT pinned — it lands under ``needs_identity`` with a correctable
        reason so a fixed manifest migrates it on the next run.
    """
    # Lazy sibling-domain import: the ops domain must not import the
    # execution domain at module level (tests/test_layering_domain.py).
    from hecate.execution.fixed_process import normalize_handler_declaration

    normalized_bindings: dict[str, dict[str, Any]] = {}
    binding_agents: dict[str, uuid.UUID | None] = {}
    for key, raw in (bindings or {}).items():
        handler_raw: Any = raw
        agent_raw: Any = None
        if isinstance(raw, Mapping) and "handler" in raw and "name" not in raw:
            handler_raw = raw.get("handler")
            agent_raw = raw.get("agent_id")
        normalized_bindings[str(key)] = normalize_handler_declaration(handler_raw, source=f"binding {key}")
        binding_agents[str(key)] = uuid.UUID(str(agent_raw)) if agent_raw else None

    result = await db.execute(
        select(ScheduledTaskModel).where(
            ScheduledTaskModel.workflow_id.isnot(None),
            ScheduledTaskModel.deleted.is_(False),
        )
    )
    report: dict[str, list[dict[str, Any]]] = {
        "migrated": [],
        "deactivated": [],
        "kept": [],
        "needs_identity": [],
    }
    stamp = (now or datetime.now(UTC)).isoformat()
    for task in result.scalars().all():
        config = dict(task.execution_config or {})
        pinned = config.get("handler")
        if pinned is not None:
            # Already migrated or handler-bound from birth: the recorded
            # pin is authoritative and stays exactly as recorded.
            facts = _pinned_facts(normalize_handler_declaration(pinned, source=f"schedule {task.id}"))
            report["kept"].append({"id": str(task.id), "handler": facts})
            continue
        declared = normalized_bindings.get(str(task.workflow_id))
        if declared is not None:
            agent_for = binding_agents.get(str(task.workflow_id)) or task.agent_id
            refusal = await _confirm_dispatch_identity(db, task, agent_for)
            if refusal is not None:
                # Correctable upgrade conclusion: the row is NOT pinned —
                # fix the manifest (a same-tenant dispatchable agent with
                # its default deployment) and re-run the upgrade. The row
                # stays as-is; if it fires first, the trigger refuses with
                # the stable retired reason and deactivates it.
                report["needs_identity"].append({"id": str(task.id), "reason": refusal})
                continue
            config["handler"] = declared
            config.setdefault("migrated_from_graph_schedule", {"workflow_id": str(task.workflow_id), "at": stamp})
            task.execution_config = config
            # The confirmed dispatch agent binds the migrated trigger to
            # the durable Task/Run submission (deployment and tenant
            # confirmed at submit time).
            task.agent_id = agent_for
            report["migrated"].append(
                {
                    "id": str(task.id),
                    "handler": _pinned_facts(declared),
                    "agent_id": str(agent_for),
                }
            )
            continue
        config["retired"] = retired_schedule_mark(task, now=now) if config.get("retired") is None else config["retired"]
        task.execution_config = config
        task.enabled = False
        task.state = ScheduleState.PAUSED.value
        task.next_run_at = None
        report["deactivated"].append({"id": str(task.id), "reason": GRAPH_SCHEDULE_RETIRED})
    await db.commit()
    return report
