"""M1-T2 upgrade entry: retire graph-era schedules over a mapping manifest.

This module is THE executable upgrade entry for the graph-schedule batch
disposal. Run it once per deployment upgrade against the real schedule
table with the operator's equivalence mapping manifest::

    python -m hecate.execution.scheduling.upgrade --mapping mapping.json

The manifest maps legacy workflow ids to the approved fixed-process
binding, optionally with the dispatch agent for the durable Task/Run
identity::

    {
      "<workflow-uuid>": {
        "handler": {"name": "ticket_flow", "version": 1, "digest": "...", "inputs": {}},
        "agent_id": "<agent-uuid>"
      }
    }

Records whose workflow id is present in the manifest bind the approved
handler version (the pin persists on the row, so later publications never
re-bind it). Every other graph-era record is deactivated with the stable
``graph_workflow_retired`` reason. Execution history rows are never
touched: reads and applicable cancellation survive the upgrade.
Use an empty JSON object when no legacy workflow has an approved equivalent.
Fixed-process schedules require ``HECATE_DURABLE_BACKEND=postgres``.

The entry is idempotent and restart-safe: re-running it keeps
already-pinned rows exactly as pinned and reports them under ``kept``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import uuid
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

__all__ = [
    "load_mapping",
    "main",
    "run_upgrade",
    "upgrade_graph_schedules",
    "validate_mapping",
]


def validate_mapping(raw: Any) -> dict[str, dict[str, Any]]:
    """Validate one mapping manifest; raise ``ValueError`` on drift.

    Keys must be workflow UUIDs; values are either bare handler
    declarations or the ``{"handler": ..., "agent_id": ...}`` wrapper.
    Everything about the manifest is checked BEFORE any row is touched,
    so a malformed manifest upgrades nothing.
    """

    if not isinstance(raw, Mapping):
        raise ValueError("mapping manifest must be an object")
    validated: dict[str, dict[str, Any]] = {}
    for key, value in raw.items():
        try:
            workflow_id = uuid.UUID(str(key))
        except ValueError as exc:
            raise ValueError(f"mapping key {key!r} is not a workflow UUID") from exc
        if not isinstance(value, Mapping):
            raise ValueError(f"mapping entry for {workflow_id} must be an object")
        entry = dict(value)
        if "handler" not in entry and "name" not in entry:
            raise ValueError(f"mapping entry for {workflow_id} needs a handler declaration")
        if "agent_id" in entry and entry["agent_id"] is not None:
            try:
                entry["agent_id"] = str(uuid.UUID(str(entry["agent_id"])))
            except ValueError as exc:
                raise ValueError(f"mapping entry for {workflow_id} has a non-UUID agent_id") from exc
        canonical_id = str(workflow_id)
        if canonical_id in validated:
            raise ValueError(f"duplicate workflow UUID {workflow_id} in mapping")
        validated[canonical_id] = entry
    return validated


def load_mapping(path: str | Path) -> dict[str, dict[str, Any]]:
    """Load and validate a mapping manifest from one JSON file."""

    text = Path(path).read_text(encoding="utf-8")
    return validate_mapping(json.loads(text))


async def upgrade_graph_schedules(
    db: Any,
    mapping: Mapping[Any, Any],
    *,
    now: datetime | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Run the batch disposal over one session (the upgrade transaction)."""

    from hecate.execution.scheduling.retirement import migrate_graph_schedules

    validated = validate_mapping(dict(mapping))
    return await migrate_graph_schedules(db, bindings=validated, now=now)


async def run_upgrade(
    mapping: Mapping[Any, Any],
    *,
    session_factory: Any | None = None,
    now: datetime | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """The upgrade entry run: one session, one manifest, one report."""

    if session_factory is None:
        from hecate.core.database import async_session_factory as session_factory
    async with session_factory() as db:
        return await upgrade_graph_schedules(db, mapping, now=now)


def main(argv: list[str] | None = None, *, session_factory: Any | None = None) -> int:
    """CLI entry (``python -m hecate.execution.scheduling.upgrade --mapping FILE``)."""

    parser = argparse.ArgumentParser(description="Retire graph-era schedules over a mapping manifest")
    parser.add_argument("--mapping", required=True, help="JSON mapping manifest (workflow id → handler binding)")
    args = parser.parse_args(argv)
    mapping = load_mapping(args.mapping)
    report = asyncio.run(run_upgrade(mapping, session_factory=session_factory))
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
