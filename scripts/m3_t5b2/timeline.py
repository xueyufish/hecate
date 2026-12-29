"""Represent revocation observations and calculate bounded propagation intervals."""

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from time import get_clock_info, perf_counter_ns


class Point(StrEnum):
    """Clock observations for a single authority change."""

    EFFECTIVE = "t0"
    RECEIVED = "t1"
    COMMITTED = "t2"
    OBSERVED = "t3"
    WAKE_DENIED = "t4"
    DISPATCH_DENIED = "t5"
    RECONCILED = "t6"


METRICS = {
    "directory_delivery": (Point.EFFECTIVE, Point.RECEIVED),
    "platform_commit": (Point.RECEIVED, Point.COMMITTED),
    "execution_visibility": (Point.COMMITTED, Point.OBSERVED),
    "wake_denial": (Point.EFFECTIVE, Point.WAKE_DENIED),
    "dispatch_denial": (Point.EFFECTIVE, Point.DISPATCH_DENIED),
    "committed_to_wake_denial": (Point.COMMITTED, Point.WAKE_DENIED),
    "committed_to_dispatch_denial": (Point.COMMITTED, Point.DISPATCH_DENIED),
    "reconciliation_observation": (Point.COMMITTED, Point.RECONCILED),
}


@dataclass(frozen=True)
class Stamp:
    """UTC evidence and, where comparable, a real monotonic clock reading."""

    utc: datetime
    domain: str
    monotonic_ns: int | None = None
    utc_error_ms: float | None = None

    @classmethod
    def local(cls) -> "Stamp":
        """Capture a clock shared by processes on the same reference host."""
        return cls(datetime.now(UTC), "reference_host", perf_counter_ns())


@dataclass(frozen=True)
class Interval:
    """An observed interval, its measurement error, or a stable missing reason."""

    milliseconds: float | None = None
    error_ms: float | None = None
    reason: str | None = None


def elapsed(start: Stamp | None, end: Stamp | None) -> Interval:
    """Measure only comparable, causally ordered observations."""
    if start is None or end is None:
        return Interval(reason="missing_observation")
    if start.domain == end.domain and start.monotonic_ns is not None and end.monotonic_ns is not None:
        distance = (end.monotonic_ns - start.monotonic_ns) / 1_000_000
        error = 2 * get_clock_info("perf_counter").resolution * 1000
    else:
        if start.utc.utcoffset() is None or end.utc.utcoffset() is None:
            return Interval(reason="timezone_missing")
        if start.utc_error_ms is None or end.utc_error_ms is None:
            return Interval(reason="clock_error_unknown")
        error = start.utc_error_ms + end.utc_error_ms
        distance = (end.utc - start.utc).total_seconds() * 1000
    if distance < 0:
        return Interval(reason="negative_interval")
    if distance < error:
        return Interval(reason="order_uncertain")
    return Interval(distance, error)


def denial_window(last_allowed: Stamp | None, first_denied: Stamp | None) -> Interval:
    """Bound the gap between the final allowed and first denied probes."""
    return elapsed(last_allowed, first_denied)
