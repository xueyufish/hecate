"""Summarize observed intervals without folding missing samples into quantiles."""

from collections.abc import Sequence
from dataclasses import dataclass
from math import ceil

from .timeline import Interval


@dataclass(frozen=True)
class Distribution:
    """Nearest-rank quantiles with counts for each observation outcome."""

    count: int
    unknown: int
    timeout: int
    p50_ms: float | None
    p95_ms: float | None
    p99_ms: float | None
    max_ms: float | None


def summarize(samples: Sequence[Interval]) -> Distribution:
    """Report descriptive quantiles for this run, including small samples."""
    values = sorted(sample.milliseconds for sample in samples if sample.milliseconds is not None)
    timeout = sum(sample.reason == "timeout" for sample in samples)

    def percentile(fraction: float) -> float | None:
        return values[ceil(len(values) * fraction) - 1] if values else None

    return Distribution(
        len(values),
        len(samples) - len(values) - timeout,
        timeout,
        percentile(0.50),
        percentile(0.95),
        percentile(0.99),
        values[-1] if values else None,
    )
