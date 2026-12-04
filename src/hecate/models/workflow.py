"""Retired graph workflow ORM models (zombie tables, pending C-package drop).

Graph execution (Pregel stack) was retired in M1-T2; no production code
writes new graph definitions. The retained entries below still READ these
rows for audit, refusal, and frozen-definition semantics:

- ``studio/agents/versioning.py`` pins workflow versions when committing
  graph-era agent definitions (frozen bindings stay resolvable);
- ``core/composition/agent_execution_port.py`` validates frozen
  workflow-mode definitions before the stable ``graph_workflow_retired``
  refusal;
- ``ops/evaluation/engine.py`` resolves the workflow row for workspace
  admission before refusing graph-era evaluation, and resolves
  ``current_version`` for historical run rows;
- ``ops/scheduling/service.py`` checks explicit workflow bindings stay
  live rows of the owning workspace;
- ``tools/skill_registry/registry.py`` resolves workflow skill
  references (name/mode metadata for existing skill rows);
- ``ops/api/evaluation_tasks.py`` resolves the workflow row to scope the
  workspace of ad-hoc graph-era evaluation tasks (execution refuses).

Writes: none — the last graph-table write path (agent import) was
removed in M1-T3 / B. Physical table drop belongs to the C package.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import JSON

from hecate.models.base import BaseModel


class WorkflowModel(BaseModel):
    """ORM model for workflows — the top-level workflow entity.

    Key fields:

    - **workspace_id** — tenant scope. Defaults to the zero UUID for P1
      single-workspace mode; reserved for P3 multi-tenancy support.
    - **name** — human-readable workflow name.
    - **current_version** — the latest version number (auto-incremented).
    - **execution_mode** — ``"conversational"`` for multi-turn workflows,
      ``"task"`` for single-shot headless execution.
    - **published_version** — version number currently published to production,
      or ``None`` if never published.
    - **evaluation_gate** — nullable JSON publish-gate configuration (7.3a);
      ``NULL`` = gate off. Shape: ``{"mode": "warn"|"require", "min_pass_rate",
      "block_on_regression", "block_on_drift", "require_run",
      "require_dataset_version"}``.
    """

    __tablename__ = "workflows"

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        nullable=False,
        default=uuid.UUID("00000000-0000-0000-0000-000000000000"),
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    current_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    execution_mode: Mapped[str] = mapped_column(String(20), nullable=False, default="conversational")
    published_version: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    evaluation_gate: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=None)

    __table_args__ = (Index("idx_workflows_workspace", "workspace_id", "deleted"),)


class WorkflowVersionModel(BaseModel):
    """ORM model for workflow versions — immutable snapshots of graph definitions.

    Key fields:

    - **workflow_id** — references the parent WorkflowModel.
    - **version** — monotonically increasing version number.
    - **graph_dsl** — JSONB column storing the raw graph DSL definition.
    - **compiled_graph** — JSONB column storing the compiled graph output.
    - **change_summary** — optional description of what changed in this version.
    - **labels** — deployment labels (e.g., ``["production"]``, ``["staging"]``).

    Note: This model inherits BaseModel but versions are immutable — once
    created, graph_dsl and compiled_graph never change.
    """

    __tablename__ = "workflow_versions"

    workflow_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workflows.id"),
        nullable=False,
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    graph_dsl: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    compiled_graph: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    change_summary: Mapped[str] = mapped_column(Text, nullable=False, default="")
    labels: Mapped[list] = mapped_column(JSON, default=list)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        nullable=False,
        default=lambda: uuid.UUID("00000000-0000-0000-0000-000000000000"),
    )

    __table_args__ = (
        Index("idx_workflow_versions_workflow", "workflow_id"),
        Index("idx_workflow_versions_unique", "workflow_id", "version", unique=True),
        Index("idx_workflow_versions_workspace", "workspace_id", "deleted"),
    )


class WorkflowRunModel(BaseModel):
    """ORM model for workflow test run history.

    Persists test run results so users can review past execution outcomes,
    including per-node status, timing, and errors.

    Key fields:

    - **workflow_id** — references the parent WorkflowModel.
    - **run_id** — unique identifier for this test run (generated at execution time).
    - **status** — execution status: ``completed`` or ``error``.
    - **mock** — whether the run used mock LLM responses.
    - **input_data** — the input payload used for the run.
    - **node_results** — JSON array of per-node execution results.
    - **total_duration_ms** — total wall-clock time in milliseconds.
    - **error** — error message if the run failed.
    """

    __tablename__ = "workflow_runs"

    workflow_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workflows.id"),
        nullable=False,
    )
    run_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    status: Mapped[str] = mapped_column(String(50), nullable=False)
    mock: Mapped[bool] = mapped_column(nullable=False, default=True)
    input_data: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    node_results: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    total_duration_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        nullable=False,
        default=lambda: uuid.UUID("00000000-0000-0000-0000-000000000000"),
    )

    __table_args__ = (
        Index("idx_workflow_runs_workflow", "workflow_id"),
        Index("idx_workflow_runs_workspace", "workspace_id", "deleted"),
    )


# --- Pydantic Schemas ---
# The graph-era CRUD Pydantic schemas were removed with their last
# consumer (the Studio workflow API, M1-T2). EvaluationGateConfigSchema
# moved to hecate.models.agent (M1-T3 / B): the publish gate is an
# agent-publishing concern, and the graph-era evaluation_gate column
# keeps storing the same JSON shape.
