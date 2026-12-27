"""Publication quality policy for verified deterministic evaluation evidence."""

from __future__ import annotations

import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from hecate.models.evaluation import EvaluationRunModel
    from hecate.ops.evaluation.result_envelope import EvaluationResultEnvelopeV1
    from hecate.ops.evaluation.result_reader import ResultEvidence

# Match the regression margin used in :meth:`EvaluationEngine._build_summary`
# so the gate and the on-run report speak the same regression semantics.
REGRESSION_DELTA = 0.05


# --- Configuration schema --------------------------------------------------


@dataclass(frozen=True)
class GateSignalConfig:
    """Resolved gate configuration (parse of the workflow's evaluation_gate JSON).

    Absent configuration (``raw is None``) is mapped to ``mode='off'``
    and short-circuits the gate; the publish service treats it as
    "no gate configured" and preserves the legacy publish contract.
    """

    mode: str  # "off" | "warn" | "require"
    min_pass_rate: float | None
    block_on_regression: bool
    block_on_drift: bool
    require_run: bool
    require_dataset_version: bool


@dataclass
class GateSignalResult:
    """One signal's verdict."""

    name: str
    enabled: bool
    passed: bool
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass
class GateResult:
    """Outcome of evaluating a gate against a candidate run."""

    mode: str
    signals: list[GateSignalResult]
    deterministic_pass_rate: float | None
    deterministic_metric_averages: dict[str, float]
    dataset_drift: dict | None
    has_deterministic_scores: bool

    @property
    def enabled(self) -> bool:
        return self.mode in ("warn", "require")

    @property
    def blocking(self) -> bool:
        return self.mode == "require" and any(not s.passed for s in self.signals)

    @property
    def quality_waivable(self) -> bool:
        """Allow waivers only for quality failures computed from complete evidence."""
        failures = [signal for signal in self.signals if not signal.passed]
        return self.blocking and all(signal.detail.get("quality_failure") is True for signal in failures)


# --- Configuration helpers -------------------------------------------------


def resolve_gate_config(raw: dict | None) -> GateSignalConfig:
    """Normalize the workflow's ``evaluation_gate`` JSON.

    Unknown modes raise ``ValueError`` so the workflow update path
    never silently disables a configured gate.
    """
    if raw is None:
        return GateSignalConfig(
            mode="off",
            min_pass_rate=None,
            block_on_regression=False,
            block_on_drift=False,
            require_run=False,
            require_dataset_version=False,
        )
    mode = str(raw.get("mode") or "").strip()
    if mode not in ("warn", "require"):
        msg = f"evaluation_gate.mode must be 'warn' or 'require', got {mode!r}"
        raise ValueError(msg)
    min_pass_rate = raw.get("min_pass_rate")
    return GateSignalConfig(
        mode=mode,
        min_pass_rate=float(min_pass_rate) if min_pass_rate is not None else None,
        block_on_regression=bool(raw.get("block_on_regression") or False),
        block_on_drift=bool(raw.get("block_on_drift") or False),
        require_run=bool(raw.get("require_run") or False),
        require_dataset_version=bool(raw.get("require_dataset_version") or False),
    )


def validate_gate_config(raw: dict) -> None:
    """Service-layer validation for an incoming ``evaluation_gate`` JSON.

    Used by the workflow update path: the Pydantic schema enforces the
    ``mode='require' needs at least one signal`` rule, but raw JSON on a
    stored column or an admin-only update should still be re-checked.
    """
    config = resolve_gate_config(raw)
    if config.mode == "require" and not any(
        (
            config.min_pass_rate is not None,
            config.block_on_regression,
            config.block_on_drift,
            config.require_run,
            config.require_dataset_version,
        )
    ):
        msg = "evaluation_gate mode='require' needs at least one enabled signal"
        raise ValueError(msg)


# --- Core evaluation -------------------------------------------------------


async def evaluate_gate(
    db: AsyncSession,
    config: GateSignalConfig,
    candidate_run: EvaluationRunModel | None,
    baseline_run: EvaluationRunModel | None,
    live_dataset_hash: str | None,
) -> GateResult:
    """Evaluate pre-envelope reports with the legacy read adapter."""
    from hecate.ops.evaluation.result_reader import evaluate_legacy_gate

    return await evaluate_legacy_gate(db, config, candidate_run, baseline_run, live_dataset_hash)


async def live_dataset_hash(db: AsyncSession, dataset_id: uuid.UUID) -> str:
    """Read the content-only dataset hash for compatibility callers."""
    from hecate.ops.evaluation.result_reader import live_dataset_hash as read_hash

    return await read_hash(db, dataset_id)


def _metric_averages(envelope: EvaluationResultEnvelopeV1) -> dict[str, float]:
    values: dict[str, list[float]] = defaultdict(list)
    for score in envelope.metrics:
        values[score.metric].append(score.value)
    return {metric: sum(scores) / len(scores) for metric, scores in values.items()}


def _pass_rate(envelope: EvaluationResultEnvelopeV1, threshold: float) -> float:
    passes: dict[uuid.UUID, bool] = {}
    for score in envelope.metrics:
        passes[score.item_id] = passes.get(score.item_id, True) and score.value >= threshold
    return sum(passes.values()) / envelope.coverage.required_items


def evaluate_publication_gate(
    config: GateSignalConfig,
    candidate: ResultEvidence,
    baseline: ResultEvidence | None,
) -> GateResult:
    """Decide publication using verified evidence and explicit verification failures."""
    envelope = candidate.envelope
    signals = [
        GateSignalResult(
            "version_binding",
            True,
            envelope is not None,
            {
                "candidate_run_id": str(envelope.result_id) if envelope else None,
                "reason": candidate.reason,
            },
        ),
        GateSignalResult(
            "evidence_coverage",
            True,
            envelope is not None,
            envelope.coverage.model_dump() if envelope else candidate.coverage_detail or {"reason": candidate.reason},
        ),
    ]
    averages = _metric_averages(envelope) if envelope else {}
    rate = None
    if config.min_pass_rate is not None:
        threshold = envelope.threshold if envelope else None
        detail: dict[str, Any] = {"min_pass_rate": config.min_pass_rate}
        if envelope is None:
            detail["reason"] = candidate.reason
        elif threshold is None:
            detail["reason"] = "no_threshold"
        else:
            rate = _pass_rate(envelope, threshold)
            detail.update(
                threshold=threshold, deterministic_pass_rate=rate, quality_failure=rate < config.min_pass_rate
            )
        signals.append(
            GateSignalResult("min_pass_rate", True, rate is not None and rate >= config.min_pass_rate, detail)
        )

    if config.block_on_regression:
        baseline_envelope = baseline.envelope if baseline else None
        if envelope is None or baseline_envelope is None:
            baseline_reason = baseline.reason if baseline else None
            reason = (
                "incomplete_candidate_evidence"
                if envelope is None
                else "missing_matching_baseline"
                if baseline_reason in (None, "missing_matching_evaluation")
                else "incomplete_baseline_evidence"
            )
            detail = {"reason": reason, "baseline_evidence_reason": baseline_reason}
            signals.append(GateSignalResult("block_on_regression", True, False, detail))
        elif set(averages) != set(baseline_envelope.evaluation_scope.required_metrics):
            signals.append(
                GateSignalResult("block_on_regression", True, False, {"reason": "incompatible_evaluation_metrics"})
            )
        else:
            regressions = [
                {
                    "metric_name": name,
                    "baseline": current,
                    "candidate": averages[name],
                    "drop": current - averages[name],
                }
                for name, current in _metric_averages(baseline_envelope).items()
                if averages[name] < current * (1.0 - REGRESSION_DELTA)
            ]
            signals.append(
                GateSignalResult(
                    "block_on_regression",
                    True,
                    not regressions,
                    {"regressions": regressions, "quality_failure": bool(regressions)},
                )
            )

    if config.block_on_drift:
        detail = candidate.drift or ({"reason": candidate.reason} if envelope is None else {})
        signals.append(GateSignalResult("block_on_drift", True, envelope is not None and not candidate.drift, detail))
    if config.require_run:
        signals.append(GateSignalResult("require_run", True, envelope is not None, {"reason": candidate.reason}))
    if config.require_dataset_version:
        dataset_version = envelope.dataset_version if envelope else None
        named_version = isinstance(dataset_version, uuid.UUID)
        signals.append(
            GateSignalResult(
                "require_dataset_version",
                True,
                named_version,
                {"dataset_version_id": str(dataset_version) if named_version else None},
            )
        )
    return GateResult(config.mode, signals, rate, averages, candidate.drift, envelope is not None)


def result_to_report_payload(result: GateResult, bypassed: bool) -> dict:
    """Render the ``gate`` block embedded in ``evaluation_report``."""
    payload: dict = {
        "mode": result.mode,
        "bypassed_by_force": bypassed,
        "deterministic_pass_rate": result.deterministic_pass_rate,
        "deterministic_metric_averages": result.deterministic_metric_averages,
        "signals": [
            {
                "name": signal.name,
                "enabled": signal.enabled,
                "passed": signal.passed,
                "detail": signal.detail,
            }
            for signal in result.signals
        ],
    }
    for signal in result.signals:
        if signal.name == "block_on_regression" and signal.detail.get("regressions"):
            payload["regressions"] = signal.detail["regressions"]
    return payload
