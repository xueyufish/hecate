"""Versioned contract for verified built-in publication evidence."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictInt, StrictStr, field_validator, model_validator

Digest = Annotated[StrictStr, Field(pattern=r"^[0-9a-f]{64}$")]
Version = Annotated[StrictInt, Field(gt=0)]
FiniteScore = Annotated[float, Field(strict=True, allow_inf_nan=False)]


class _Contract(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")


class EvaluationScopeV1(_Contract):
    """Frozen deterministic requirements and exclusions."""

    item_ids: tuple[UUID, ...]
    required_metrics: tuple[Annotated[StrictStr, Field(min_length=1)], ...]
    exempted_item_ids: tuple[UUID, ...]

    @model_validator(mode="after")
    def validate_scope(self) -> EvaluationScopeV1:
        """Require a complete set of distinct active items and metrics."""
        items = set(self.item_ids)
        exemptions = set(self.exempted_item_ids)
        if (
            len(items) != len(self.item_ids)
            or len(exemptions) != len(self.exempted_item_ids)
            or not exemptions <= items
            or not items - exemptions
            or not self.required_metrics
            or len(set(self.required_metrics)) != len(self.required_metrics)
        ):
            raise ValueError("invalid evaluation scope")
        return self


class VerifiedScoreV1(_Contract):
    """A verified score and its authoritative row reference."""

    evidence_id: UUID
    item_id: UUID
    metric: Annotated[StrictStr, Field(min_length=1)]
    value: FiniteScore


class EvaluationCoverageV1(_Contract):
    """Actual verified deterministic coverage."""

    required_items: Version
    exempted_items: Annotated[StrictInt, Field(ge=0)]
    verified_scores: Version


class EvaluationExecutorV1(_Contract):
    """Platform runner and the authenticated user authorizing execution."""

    service: Literal["builtin_offline_runner"]
    actor_user_id: UUID


class EvaluationProvenanceV1(_Contract):
    """Authority and policy facts recorded at completion."""

    task_id: UUID
    answer_source: Literal["agent"]
    validity_policy: Literal["builtin_v1_7_days"]
    execution_definition_digest: Digest


class EvaluationResultEnvelopeV1(_Contract):
    """Immutable evidence for a completed, version-bound agent evaluation."""

    schema_version: Literal[1]
    result_id: UUID
    workspace_id: UUID
    organization_id: UUID
    asset_type: Literal["agent"]
    asset_id: UUID
    asset_version: Version
    asset_config_digest: Digest
    dataset_id: UUID
    dataset_version: UUID | Digest
    dataset_snapshot_digest: Digest
    evaluation_scope: EvaluationScopeV1
    evaluator_config_digest: Digest
    model_config_digest: Digest
    tool_config_digest: Digest
    producer: Literal["builtin"]
    executor_identity: EvaluationExecutorV1
    execution_status: Literal["completed"]
    started_at: AwareDatetime
    completed_at: AwareDatetime
    valid_until: AwareDatetime
    threshold: FiniteScore | None
    metrics: tuple[VerifiedScoreV1, ...]
    coverage: EvaluationCoverageV1
    evidence_refs: tuple[UUID, ...]
    provenance: EvaluationProvenanceV1

    @field_validator("schema_version", mode="before")
    @classmethod
    def validate_schema_version(cls, value: object) -> object:
        """Reject alternate versions and booleans."""
        if type(value) is not int or value != 1:
            raise ValueError("unsupported result schema")
        return value

    @model_validator(mode="after")
    def validate_evidence(self) -> EvaluationResultEnvelopeV1:
        """Require a valid window and exactly one score for every required pair."""
        if not self.started_at <= self.completed_at < self.valid_until:
            raise ValueError("invalid result time window")
        scope = self.evaluation_scope
        active = set(scope.item_ids) - set(scope.exempted_item_ids)
        required_metrics = set(scope.required_metrics)
        pairs = {(score.item_id, score.metric) for score in self.metrics}
        references = {score.evidence_id for score in self.metrics}
        if (
            len(pairs) != len(self.metrics)
            or len(pairs) != len(active) * len(required_metrics)
            or any(item not in active or metric not in required_metrics for item, metric in pairs)
            or len(references) != len(self.metrics)
            or len(self.evidence_refs) != len(references)
            or set(self.evidence_refs) != references
            or self.coverage.required_items != len(active)
            or self.coverage.exempted_items != len(scope.exempted_item_ids)
            or self.coverage.verified_scores != len(self.metrics)
        ):
            raise ValueError("invalid deterministic coverage")
        return self

    def is_current(self, now: datetime) -> bool:
        """Check the immutable completion and validity window at point of use."""
        return self.completed_at <= now < self.valid_until
