"""Best-effort observations from committed built-in evaluations."""

from __future__ import annotations

import logging
import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID, uuid5

logger = logging.getLogger(__name__)

_EVENT_NAMESPACE = UUID("8c266075-f39a-4605-a970-6bbfa38ef2ce")


@dataclass(frozen=True, slots=True)
class EvaluationObservationV1:
    """A low-cardinality, non-authoritative evaluation observation."""

    schema_version: Literal[1]
    event_id: UUID
    occurred_at: datetime
    evaluation_name: str
    score_value: float
    score_label: str | None
    evaluation_source: Literal["builtin"]

    def __post_init__(self) -> None:
        """Validate the public observation fields at runtime."""
        if type(self.schema_version) is not int or self.schema_version != 1:
            raise ValueError("unsupported observation schema version")
        if not isinstance(self.event_id, UUID) or not self.event_id.int:
            raise ValueError("invalid observation event ID")
        if not isinstance(self.occurred_at, datetime) or self.occurred_at.utcoffset() != timedelta(0):
            raise ValueError("observation completion time must be UTC")
        if self.evaluation_name != "deterministic_pass_rate" or self.evaluation_source != "builtin":
            raise ValueError("unsupported observation metric or source")
        if (
            type(self.score_value) not in (int, float)
            or not 0 <= self.score_value <= 1
            or not math.isfinite(self.score_value)
        ):
            raise ValueError("invalid deterministic pass rate")
        if self.score_label not in (None, "pass", "fail"):
            raise ValueError("invalid observation score label")


EvaluationObserver = Callable[[EvaluationObservationV1], None]

_observer: EvaluationObserver | None = None


def install_evaluation_observer(observer: EvaluationObserver | None) -> None:
    """Replace the process observation callback or remove it with None.

    Callbacks must return immediately and hand off any remote export.
    """
    global _observer
    _observer = observer


def emit_evaluation_observation(event: EvaluationObservationV1) -> None:
    """Deliver an observation without letting callback failures affect callers."""
    observer = _observer
    if observer is None:
        return
    try:
        observer(event)
    except Exception:  # noqa: BLE001
        logger.warning("Evaluation observer dropped a completion event")


def deterministic_pass_rate_observation(
    result_id: UUID,
    completed_at: datetime,
    rate: float,
) -> EvaluationObservationV1:
    """Project a complete score into a stable observation without exposing the run ID."""
    return EvaluationObservationV1(
        schema_version=1,
        event_id=uuid5(_EVENT_NAMESPACE, f"{result_id}:deterministic_pass_rate"),
        occurred_at=completed_at,
        evaluation_name="deterministic_pass_rate",
        score_value=rate,
        score_label=None,
        evaluation_source="builtin",
    )
