"""Map a committed, content-free evaluation observation to an OpenTelemetry log event."""

from __future__ import annotations

import logging
from collections import OrderedDict
from datetime import datetime, timedelta
from threading import Lock
from typing import TYPE_CHECKING, Any
from uuid import UUID

from hecate.ops.telemetry.genai import SCOPE, VERSION

if TYPE_CHECKING:
    from hecate.ops.evaluation.observation import EvaluationObservationV1

logger = logging.getLogger(__name__)
EVENT_NAME = "gen_ai.evaluation.result"
_EPOCH = datetime.fromisoformat("1970-01-01T00:00:00+00:00")


class EvaluationEventEmitter:
    """Map the public V1 contract and deduplicate recent committed events."""

    def __init__(self, logger_provider: Any, *, capacity: int = 1024) -> None:
        self._logger = logger_provider.get_logger(SCOPE, VERSION)
        self._seen: OrderedDict[UUID, None] = OrderedDict()
        self._capacity = max(1, capacity)
        self._lock = Lock()

    def __call__(self, event: EvaluationObservationV1) -> None:
        """Validate and export a committed score without forwarding its business ID."""
        try:
            version = event.schema_version
            if (
                type(version) is not int
                or version != 1
                or event.evaluation_name != "deterministic_pass_rate"
                or event.evaluation_source != "builtin"
                or not isinstance(event.event_id, UUID)
                or not event.event_id.int
                or not isinstance(event.occurred_at, datetime)
                or event.occurred_at.utcoffset() != timedelta(0)
                or type(event.score_value) not in (int, float)
                or not 0 <= event.score_value <= 1
                or event.score_label not in (None, "pass", "fail")
            ):
                logger.debug("Invalid evaluation observation")
                return
            attributes = {
                "gen_ai.evaluation.name": "deterministic_pass_rate",
                "gen_ai.evaluation.score.value": float(event.score_value),
            }
            if event.score_label is not None:
                attributes["gen_ai.evaluation.score.label"] = event.score_label
            timestamp = (event.occurred_at - _EPOCH) // timedelta(microseconds=1) * 1_000
            with self._lock:
                if event.event_id in self._seen:
                    return
                self._seen[event.event_id] = None
                if len(self._seen) > self._capacity:
                    self._seen.popitem(last=False)
            from opentelemetry.context import Context

            # The V1 event has no link to the operation whose output was evaluated.
            self._logger.emit(event_name=EVENT_NAME, timestamp=timestamp, attributes=attributes, context=Context())
        except Exception:
            logger.debug("Evaluation observation export failed")
