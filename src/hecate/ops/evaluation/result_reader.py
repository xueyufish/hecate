"""Resolve authoritative built-in evaluation evidence for agent publication."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.core.canonical_hash import canonical_hash
from hecate.models.agent_version import AgentVersionModel
from hecate.models.evaluation import (
    EvaluationDatasetModel,
    EvaluationDatasetVersionModel,
    EvaluationItemModel,
    EvaluationRunModel,
    EvaluationScoreModel,
    EvaluationTaskModel,
    RunStatus,
)
from hecate.models.organization import OrganizationModel
from hecate.models.tool import ToolModel
from hecate.models.user import UserModel
from hecate.models.workspace import WorkspaceModel
from hecate.models.workspace_member import WorkspaceMemberModel, WorkspaceRole
from hecate.ops.evaluation.evidence import ScopedEvidence, load_scoped_evidence, stored_utc
from hecate.ops.evaluation.publish_gate import REGRESSION_DELTA, GateResult, GateSignalConfig, GateSignalResult
from hecate.ops.evaluation.result_envelope import (
    EvaluationCoverageV1,
    EvaluationExecutorV1,
    EvaluationProvenanceV1,
    EvaluationResultEnvelopeV1,
    EvaluationScopeV1,
    VerifiedScoreV1,
)
from hecate.ops.evaluation.snapshot import build_snapshot, compute_content_hash, serialize_snapshot_item

_VALIDITY = timedelta(days=7)


@dataclass(frozen=True, slots=True)
class ResultEvidence:
    """Verified envelope or a publication-safe reason for rejection."""

    envelope: EvaluationResultEnvelopeV1 | None = None
    reason: str | None = None
    drift: dict[str, Any] | None = None
    coverage_detail: dict[str, Any] | None = None
    executor_valid_until: datetime | None = None

    def recheck_expiry(self, now: datetime) -> ResultEvidence:
        """Revalidate time-sensitive evidence after a potentially blocking operation."""
        if self.envelope is None:
            return self
        if not self.envelope.is_current(now):
            return ResultEvidence(reason="evaluation_evidence_expired")
        if self.executor_valid_until is not None and self.executor_valid_until <= now:
            return ResultEvidence(reason="evaluation_executor_unavailable")
        return self


class _UnverifiedError(ValueError):
    def __init__(self, reason: str, drift: dict[str, Any] | None = None) -> None:
        super().__init__(reason)
        self.drift = drift


def _require(condition: object, reason: str) -> None:
    if not condition:
        raise _UnverifiedError(reason)


def _asset_snapshot(target: AgentVersionModel) -> dict[str, Any]:
    pinned_refs = target.pinned_refs or []
    workflow = next((ref for ref in pinned_refs if ref.get("resource_type") == "workflow"), None)
    config = dict(target.config_snapshot)
    if workflow:
        config["workflow_id"] = workflow.get("resource_id")
    return {
        "config": config,
        "pinned_refs": pinned_refs,
        "ref_manifest": target.ref_manifest or [],
        "workflow_version": workflow.get("version") if workflow else None,
    }


def _snapshot_entries(run: EvaluationRunModel) -> tuple[list[dict], str]:
    snapshot = run.dataset_snapshot or {}
    entries = snapshot["items"]
    content_hash = compute_content_hash(entries)
    _require(content_hash == snapshot.get("hash"), "evaluation_snapshot_hash_mismatch")
    scope = run.evaluation_scope or {}
    ids = {UUID(entry["id"]) for entry in entries}
    selected = {UUID(item_id) for item_id in scope["item_ids"]}
    exemptions = {UUID(entry["id"]) for entry in entries if entry.get("known_bad") is True}
    _require(len(ids) == len(entries) and selected <= ids, "evaluation_scope_snapshot_mismatch")
    _require(
        selected & exemptions == {UUID(item_id) for item_id in scope["exempted_item_ids"]},
        "evaluation_scope_exemptions_mismatch",
    )
    return entries, content_hash


async def _tenant_and_actor(db: AsyncSession, run: EvaluationRunModel, *, lock: bool) -> tuple[UUID, datetime | None]:
    tenancy = (
        select(WorkspaceModel.org_id)
        .join(OrganizationModel, OrganizationModel.id == WorkspaceModel.org_id)
        .where(WorkspaceModel.id == run.workspace_id, ~WorkspaceModel.deleted, ~OrganizationModel.deleted)
    )
    organization = await db.scalar(tenancy.with_for_update(read=True) if lock else tenancy)
    if organization is None:
        raise _UnverifiedError("evaluation_tenant_unavailable")
    subject = (
        select(UserModel)
        .join(WorkspaceMemberModel, WorkspaceMemberModel.user_id == UserModel.id)
        .where(
            UserModel.id == run.evidence_actor_id,
            ~UserModel.deleted,
            UserModel.active,
            ~UserModel.local_restricted,
            UserModel.scim_disabled_at.is_(None),
            WorkspaceMemberModel.workspace_id == run.workspace_id,
            ~WorkspaceMemberModel.deleted,
            WorkspaceMemberModel.role.in_((WorkspaceRole.ADMIN, WorkspaceRole.EDITOR)),
        )
        .execution_options(populate_existing=True)
    )
    actor = await db.scalar(subject.with_for_update(read=True) if lock else subject)
    if actor is None:
        raise _UnverifiedError("evaluation_executor_unavailable")
    if actor.scim_organization_id is None:
        return organization, None
    valid_until = stored_utc(actor.scim_valid_until) if actor.scim_valid_until is not None else None
    _require(
        actor.scim_organization_id == organization
        and valid_until is not None
        and valid_until > datetime.now(UTC)
        and (
            actor.scim_last_restriction_at is None
            or run.started_at is not None
            and stored_utc(actor.scim_last_restriction_at) < stored_utc(run.started_at)
        ),
        "evaluation_executor_unavailable",
    )
    return organization, valid_until


async def tool_configuration_digest(db: AsyncSession, run: EvaluationRunModel, *, lock: bool = False) -> str | None:
    """Fingerprint the workspace tool rows used by version-bound execution."""
    from hecate.core.composition.memory_policy import narrowed_tool_names

    raw_names = (run.agent_snapshot or {}).get("config", {}).get("tools") or []
    if not raw_names:
        return canonical_hash([])
    if run.agent_id is None:
        return None
    names = set(await narrowed_tool_names(db, run.workspace_id, run.agent_id, raw_names))
    statement = (
        select(ToolModel)
        .where(ToolModel.name.in_(names), ToolModel.workspace_id == run.workspace_id, ~ToolModel.deleted)
        .order_by(ToolModel.name, ToolModel.id)
        .execution_options(populate_existing=True)
    )
    rows = (await db.scalars(statement.with_for_update(read=True) if lock else statement)).all()
    if names != {row.name for row in rows} or len(rows) != len(names):
        return None
    return canonical_hash(
        [
            {
                "id": row.id,
                "name": row.name,
                "source": row.source,
                "description": row.description,
                "parameters": row.parameters,
                "updated_at": stored_utc(row.updated_at),
            }
            for row in rows
        ]
    )


def _envelope(
    run: EvaluationRunModel,
    evidence: ScopedEvidence,
    organization: UUID,
    entries: list[dict],
    tool_digest: str,
) -> EvaluationResultEnvelopeV1:
    if (
        run.agent_id is None
        or run.agent_version is None
        or run.agent_config_hash is None
        or run.agent_snapshot is None
        or run.started_at is None
        or run.completed_at is None
        or run.evidence_actor_id is None
        or run.task_id is None
        or run.status != RunStatus.COMPLETED.value
    ):
        raise _UnverifiedError("evaluation_binding_incomplete")
    threshold = (run.summary or {}).get("threshold")
    if threshold is not None and (type(threshold) not in (int, float) or not math.isfinite(threshold)):
        raise _UnverifiedError("invalid_evaluation_threshold")
    scope = run.evaluation_scope or {}
    metrics = tuple(
        VerifiedScoreV1(evidence_id=score_id, item_id=UUID(item), metric=metric, value=value)
        for score_id, (item, metric, value) in zip(evidence.score_ids, evidence.scores, strict=True)
    )
    snapshot_digest = canonical_hash(entries)
    config = run.agent_snapshot["config"]
    return EvaluationResultEnvelopeV1(
        schema_version=1,
        result_id=run.id,
        workspace_id=run.workspace_id,
        organization_id=organization,
        asset_type="agent",
        asset_id=run.agent_id,
        asset_version=run.agent_version,
        asset_config_digest=run.agent_config_hash,
        dataset_id=run.dataset_id,
        dataset_version=run.dataset_version_id or snapshot_digest,
        dataset_snapshot_digest=snapshot_digest,
        evaluation_scope=EvaluationScopeV1(
            item_ids=tuple(UUID(item) for item in scope["item_ids"]),
            required_metrics=tuple(scope["required_metrics"]),
            exempted_item_ids=tuple(UUID(item) for item in scope["exempted_item_ids"]),
        ),
        evaluator_config_digest=canonical_hash({"evaluators": run.evaluator_configs, "threshold": threshold}),
        model_config_digest=canonical_hash(config.get("model_config") or {}),
        tool_config_digest=tool_digest,
        producer="builtin",
        executor_identity=EvaluationExecutorV1(service="builtin_offline_runner", actor_user_id=run.evidence_actor_id),
        execution_status="completed",
        started_at=stored_utc(run.started_at),
        completed_at=stored_utc(run.completed_at),
        valid_until=stored_utc(run.completed_at) + _VALIDITY,
        threshold=threshold,
        metrics=metrics,
        coverage=EvaluationCoverageV1(
            required_items=evidence.signal.detail["required_items"],
            exempted_items=evidence.signal.detail["exempted_items"],
            verified_scores=len(metrics),
        ),
        evidence_refs=tuple(evidence.score_ids),
        provenance=EvaluationProvenanceV1(
            task_id=run.task_id,
            answer_source="agent",
            validity_policy="builtin_v1_7_days",
            execution_definition_digest=canonical_hash(run.agent_snapshot),
        ),
    )


async def seal_builtin_result(
    db: AsyncSession, run: EvaluationRunModel, evidence: ScopedEvidence, tool_digest: str | None
) -> None:
    """Persist a new complete result alongside its scores."""
    if run.result_envelope is not None:
        raise ValueError("a sealed evaluation cannot be replaced")
    if run.agent_version is None or run.evidence_actor_id is None or not evidence.signal.passed or tool_digest is None:
        return
    try:
        organization, _ = await _tenant_and_actor(db, run, lock=False)
        entries, _ = _snapshot_entries(run)
        envelope = _envelope(run, evidence, organization, entries, tool_digest)
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return
    run.result_envelope = envelope.model_dump(mode="json")


async def _dataset_drift(
    db: AsyncSession, run: EvaluationRunModel, *, candidate: bool, check_drift: bool
) -> dict[str, Any] | None:
    entries, content_hash = _snapshot_entries(run)
    dataset = await db.scalar(
        select(EvaluationDatasetModel.id)
        .where(
            EvaluationDatasetModel.id == run.dataset_id,
            EvaluationDatasetModel.workspace_id == run.workspace_id,
            ~EvaluationDatasetModel.deleted,
        )
        .with_for_update(read=True)
    )
    _require(dataset is not None, "evaluation_dataset_unavailable")
    if run.dataset_version_id is not None:
        version = await db.scalar(
            select(EvaluationDatasetVersionModel)
            .where(
                EvaluationDatasetVersionModel.id == run.dataset_version_id,
                EvaluationDatasetVersionModel.dataset_id == run.dataset_id,
                EvaluationDatasetVersionModel.workspace_id == run.workspace_id,
                ~EvaluationDatasetVersionModel.deleted,
            )
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
        _require(
            version is not None
            and version.content_hash == content_hash
            and canonical_hash(version.items) == canonical_hash(entries)
            and str(version.id) == (run.dataset_snapshot or {}).get("dataset_version_id"),
            "evaluation_dataset_version_mismatch",
        )
    # Live candidates and named candidates checked for drift depend on the
    # absence of new rows. The item rows and dataset lock cannot exclude inserts.
    needs_live_set = candidate and (run.dataset_version_id is None or check_drift)
    if needs_live_set and db.get_bind().dialect.name == "postgresql":
        await db.execute(text("LOCK TABLE evaluation_items IN SHARE MODE"))
    items = list(
        (
            await db.scalars(
                select(EvaluationItemModel)
                .where(
                    EvaluationItemModel.dataset_id == run.dataset_id,
                    EvaluationItemModel.workspace_id == run.workspace_id,
                    ~EvaluationItemModel.deleted,
                )
                .order_by(EvaluationItemModel.created_at, EvaluationItemModel.id)
                .with_for_update(read=True)
                .execution_options(populate_existing=True)
            )
        ).all()
    )
    live_ids = {str(item.id) for item in items}
    _require(all(entry["id"] in live_ids for entry in entries), "evaluation_dataset_item_unavailable")
    if not candidate:
        return None
    live_entries, live_hash = build_snapshot(items)
    drift = {"snapshot_hash": content_hash, "current_hash": live_hash} if content_hash != live_hash else None
    if run.dataset_version_id is None and canonical_hash(live_entries) != canonical_hash(entries):
        raise _UnverifiedError("evaluation_dataset_snapshot_stale", drift)
    return drift if check_drift else None


async def read_publication_evidence(
    db: AsyncSession,
    target: AgentVersionModel | None,
    *,
    candidate: bool,
    check_drift: bool = False,
) -> ResultEvidence:
    """Read the latest completed run and verify it under the publication transaction."""
    if target is None:
        return ResultEvidence(reason="missing_matching_evaluation")
    try:
        async with db.begin_nested():
            run = await db.scalar(
                select(EvaluationRunModel)
                .where(
                    EvaluationRunModel.agent_id == target.agent_id,
                    EvaluationRunModel.agent_version == target.version,
                    EvaluationRunModel.workspace_id == target.workspace_id,
                    EvaluationRunModel.status == RunStatus.COMPLETED.value,
                    ~EvaluationRunModel.deleted,
                )
                .order_by(EvaluationRunModel.completed_at.desc(), EvaluationRunModel.id.desc())
                .limit(1)
                .with_for_update(read=True)
                .execution_options(populate_existing=True)
            )
            if run is None:
                return ResultEvidence(reason="missing_matching_evaluation")
            if run.result_envelope is None:
                evidence = await load_scoped_evidence(db, run)
                detail = evidence.signal.detail if not evidence.signal.passed else None
                return ResultEvidence(reason="unverified_historical_evaluation", coverage_detail=detail)
            envelope = EvaluationResultEnvelopeV1.model_validate_json(json.dumps(run.result_envelope))
            now = datetime.now(UTC)
            if not envelope.is_current(now):
                reason = (
                    "evaluation_evidence_expired" if envelope.valid_until <= now else "evaluation_completed_in_future"
                )
                return ResultEvidence(reason=reason)
            organization, executor_valid_until = await _tenant_and_actor(db, run, lock=True)
            task = await db.scalar(
                select(EvaluationTaskModel.id)
                .where(
                    EvaluationTaskModel.id == run.task_id,
                    EvaluationTaskModel.workspace_id == run.workspace_id,
                    ~EvaluationTaskModel.deleted,
                )
                .with_for_update(read=True)
            )
            _require(task is not None, "evaluation_task_unavailable")
            _require(
                canonical_hash(run.agent_snapshot) == canonical_hash(_asset_snapshot(target))
                and run.agent_config_hash == target.content_hash
                and canonical_hash(target.config_snapshot) == target.content_hash,
                "evaluation_asset_configuration_mismatch",
            )
            drift = await _dataset_drift(db, run, candidate=candidate, check_drift=check_drift)
            evidence = await load_scoped_evidence(db, run, lock=True)
            if not evidence.signal.passed:
                return ResultEvidence(reason=evidence.signal.detail["reason"], coverage_detail=evidence.signal.detail)
            entries, _ = _snapshot_entries(run)
            tool_digest = await tool_configuration_digest(db, run, lock=True)
            if tool_digest is None or tool_digest != envelope.tool_config_digest:
                return ResultEvidence(reason="evaluation_tool_configuration_mismatch")
            _require(
                envelope == _envelope(run, evidence, organization, entries, tool_digest), "evaluation_envelope_mismatch"
            )
            return ResultEvidence(envelope=envelope, drift=drift, executor_valid_until=executor_valid_until)
    except _UnverifiedError as exc:
        return ResultEvidence(reason=str(exc), drift=exc.drift)
    except (ValueError, TypeError, AttributeError, KeyError, OverflowError):
        return ResultEvidence(reason="invalid_evaluation_envelope")
    except SQLAlchemyError:
        return ResultEvidence(reason="evaluation_evidence_unavailable")


async def evaluate_legacy_gate(
    db: AsyncSession,
    config: GateSignalConfig,
    candidate_run: EvaluationRunModel | None,
    baseline_run: EvaluationRunModel | None,
    live_dataset_hash: str | None,
) -> GateResult:
    """Evaluate a legacy run for compatibility callers.

    Always returns a populated :class:`GateResult` — the publish service
    uses the verdict to render the report and (under ``require``) decide
    whether to reject with 409.
    """
    if config.mode == "off":
        return GateResult(
            mode="off",
            signals=[],
            deterministic_pass_rate=None,
            deterministic_metric_averages={},
            dataset_drift=None,
            has_deterministic_scores=False,
        )

    averages, has_det = await _deterministic_metric_averages(db, candidate_run)
    drift = _legacy_dataset_drift(candidate_run, live_dataset_hash) if config.block_on_drift else None
    signals: list[GateSignalResult] = []

    if config.min_pass_rate is not None:
        if not has_det:
            signals.append(
                GateSignalResult(
                    name="min_pass_rate",
                    enabled=True,
                    passed=False,
                    detail={"reason": "no_deterministic_scores", "min_pass_rate": config.min_pass_rate},
                )
            )
        else:
            threshold = _threshold(candidate_run)
            if threshold is None:
                signals.append(
                    GateSignalResult(
                        name="min_pass_rate",
                        enabled=True,
                        passed=False,
                        detail={
                            "reason": "no_threshold",
                            "min_pass_rate": config.min_pass_rate,
                        },
                    )
                )
            else:
                pass_rate, _passed, _active = await _per_item_deterministic_passes(db, candidate_run, threshold)
                signals.append(
                    GateSignalResult(
                        name="min_pass_rate",
                        enabled=True,
                        passed=pass_rate >= config.min_pass_rate,
                        detail={
                            "min_pass_rate": config.min_pass_rate,
                            "deterministic_pass_rate": pass_rate,
                            "threshold": threshold,
                        },
                    )
                )

    if config.block_on_regression:
        if not has_det:
            signals.append(
                GateSignalResult(
                    name="block_on_regression",
                    enabled=True,
                    passed=False,
                    detail={"reason": "no_deterministic_scores"},
                )
            )
        else:
            regressions = await _deterministic_regressions(db, averages, baseline_run)
            signals.append(
                GateSignalResult(
                    name="block_on_regression",
                    enabled=True,
                    passed=not regressions,
                    detail={"regressions": regressions},
                )
            )

    if config.block_on_drift:
        signals.append(
            GateSignalResult(
                name="block_on_drift",
                enabled=True,
                passed=drift is None,
                detail=drift or {},
            )
        )

    if config.require_run:
        signals.append(
            GateSignalResult(
                name="require_run",
                enabled=True,
                passed=candidate_run is not None,
                detail={"candidate_run_id": str(candidate_run.id) if candidate_run else None},
            )
        )

    if config.require_dataset_version:
        signals.append(
            GateSignalResult(
                name="require_dataset_version",
                enabled=True,
                passed=candidate_run is not None and candidate_run.dataset_version_id is not None,
                detail={
                    "dataset_version_id": (
                        str(candidate_run.dataset_version_id)
                        if candidate_run and candidate_run.dataset_version_id
                        else None
                    )
                },
            )
        )

    pass_rate_out: float | None = None
    if config.min_pass_rate is not None and has_det:
        for signal in signals:
            if signal.name == "min_pass_rate" and "deterministic_pass_rate" in signal.detail:
                pass_rate_out = float(signal.detail["deterministic_pass_rate"])
                break

    return GateResult(
        mode=config.mode,
        signals=signals,
        deterministic_pass_rate=pass_rate_out,
        deterministic_metric_averages=averages if has_det else {},
        dataset_drift=drift,
        has_deterministic_scores=has_det,
    )


# --- Deterministic scoring (the core invariant) -----------------------------


def _threshold(run: EvaluationRunModel | None) -> float | None:
    """The effective threshold persisted on the run summary (D9)."""
    if run is None:
        return None
    value = (run.summary or {}).get("threshold")
    return None if value is None else float(value)


async def _deterministic_metric_averages(
    db: AsyncSession,
    run: EvaluationRunModel | None,
) -> tuple[dict[str, float], bool]:
    """Average of ``source='deterministic'`` scores per metric (negative values excluded)."""
    if run is None:
        return {}, False
    stmt = select(
        EvaluationScoreModel.metric_name,
        EvaluationScoreModel.value,
    ).where(
        EvaluationScoreModel.run_id == run.id,
        EvaluationScoreModel.source == "deterministic",
        EvaluationScoreModel.value >= 0,
    )
    rows = (await db.execute(stmt)).all()
    if not rows:
        return {}, False
    by_metric: dict[str, list[float]] = {}
    for metric_name, value in rows:
        by_metric.setdefault(metric_name, []).append(float(value))
    return {metric: sum(values) / len(values) for metric, values in by_metric.items()}, True


async def _per_item_deterministic_passes(
    db: AsyncSession,
    run: EvaluationRunModel,
    threshold: float,
) -> tuple[float, int, int]:
    """Compute ``(pass_rate, passed_items, active_items)`` over deterministic scores.

    An item passes when every deterministic score on it meets the
    threshold; ``active_items`` is the count of items that received at
    least one deterministic score.
    """
    stmt = select(
        EvaluationScoreModel.item_id,
        EvaluationScoreModel.value,
    ).where(
        EvaluationScoreModel.run_id == run.id,
        EvaluationScoreModel.source == "deterministic",
        EvaluationScoreModel.value >= 0,
    )
    rows = (await db.execute(stmt)).all()
    by_item: dict[UUID, list[float]] = {}
    for item_id, value in rows:
        by_item.setdefault(item_id, []).append(float(value))
    if not by_item:
        return 0.0, 0, 0
    passed = sum(1 for values in by_item.values() if all(v >= threshold for v in values))
    active = len(by_item)
    return (passed / active) if active else 0.0, passed, active


async def _deterministic_regressions(
    db: AsyncSession,
    candidate_averages: dict[str, float],
    baseline_run: EvaluationRunModel | None,
) -> list[dict]:
    """Compare deterministic metric averages versus the baseline run."""
    if baseline_run is None:
        return []
    baseline_avgs, _ = await _deterministic_metric_averages(db, baseline_run)
    regressions: list[dict] = []
    for metric, baseline_value in baseline_avgs.items():
        candidate_value = candidate_averages.get(metric)
        if candidate_value is None:
            continue
        if candidate_value < baseline_value * (1.0 - REGRESSION_DELTA):
            regressions.append(
                {
                    "metric_name": metric,
                    "baseline": baseline_value,
                    "candidate": candidate_value,
                    "drop": baseline_value - candidate_value,
                }
            )
    return regressions


# --- Drift -----------------------------------------------------------------


def _legacy_dataset_drift(run: EvaluationRunModel | None, live_dataset_hash: str | None) -> dict | None:
    """Compute ``dataset_drift`` between the run's snapshot and the live dataset."""
    if run is None:
        return None
    snapshot = run.dataset_snapshot or {}
    snapshot_hash = snapshot.get("hash")
    if not snapshot_hash or live_dataset_hash is None:
        return None
    if snapshot_hash == live_dataset_hash:
        return None
    snapshot_ids = {str(row.get("id")) for row in snapshot.get("items", []) if row.get("id")}
    # ``changed_item_ids`` is the symmetric difference of snapshot and
    # live item sets; the full live-id set is fetched by the caller if
    # it wants a more precise list — gate only needs to know it
    # diverged, not what changed.
    return {
        "snapshot_hash": str(snapshot_hash),
        "current_hash": str(live_dataset_hash),
        "snapshot_item_count": len(snapshot_ids),
    }


async def live_dataset_hash(db: AsyncSession, dataset_id: UUID) -> str:
    """Content hash of the dataset's live items (matches runner snapshot hash)."""
    stmt = (
        select(EvaluationItemModel)
        .where(
            EvaluationItemModel.dataset_id == dataset_id,
            ~EvaluationItemModel.deleted,
        )
        .order_by(EvaluationItemModel.created_at.asc(), EvaluationItemModel.id.asc())
    )
    items = list((await db.execute(stmt)).scalars().all())
    return compute_content_hash([serialize_snapshot_item(item) for item in items])
