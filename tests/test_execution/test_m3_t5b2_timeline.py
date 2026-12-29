"""Unit coverage for timing evidence and descriptive statistics."""

import json
from datetime import UTC, datetime, timedelta

from scripts.m3_t5b2.report import OUTPUT_ENV, record_timeline
from scripts.m3_t5b2.statistics import Distribution, summarize
from scripts.m3_t5b2.timeline import Interval, Point, Stamp, denial_window, elapsed


def test_same_clock_monotonic_interval_and_probe_window():
    """Wall-clock adjustments do not contaminate elapsed host time."""
    wall = datetime(2026, 1, 1, tzinfo=UTC)
    first = Stamp(wall, "host", 10_000_000)
    last = Stamp(wall - timedelta(seconds=30), "host", 25_000_000)
    assert elapsed(first, last).milliseconds == 15
    assert denial_window(first, last).milliseconds == 15
    assert elapsed(last, first) == Interval(reason="negative_interval")


def test_cross_clock_order_and_error():
    """Only timestamp pairs with a credible order yield an interval."""
    wall = datetime(2026, 1, 1, tzinfo=UTC)
    start = Stamp(wall, "directory", utc_error_ms=4)
    assert elapsed(start, None) == Interval(reason="missing_observation")
    assert elapsed(start, Stamp(wall, "platform")) == Interval(reason="clock_error_unknown")
    assert elapsed(start, Stamp(wall + timedelta(milliseconds=5), "platform", utc_error_ms=3)) == Interval(
        reason="order_uncertain"
    )
    assert elapsed(start, Stamp(wall + timedelta(milliseconds=20), "platform", utc_error_ms=3)) == Interval(20, 7)
    assert elapsed(start, Stamp(wall - timedelta(milliseconds=5), "platform", utc_error_ms=3)) == Interval(
        reason="negative_interval"
    )


def test_distributions_keep_missing_and_timed_out_observations():
    """Quantiles come only from measured sample values."""
    rows = [Interval(value) for value in range(1, 21)]
    rows.extend([Interval(reason="timeout"), Interval(reason="clock_error_unknown")])
    assert summarize(rows) == Distribution(20, 1, 1, 10, 19, 20, 20)
    assert summarize([Interval(reason="order_uncertain")]) == Distribution(0, 1, 0, None, None, None, None)


def test_timed_out_probe_persists_partial_timeline(tmp_path, monkeypatch):
    """Retain committed facts before a probe times out."""
    monkeypatch.setenv(OUTPUT_ENV, str(tmp_path))
    committed = Stamp.local()
    record_timeline(
        subject="principal",
        load="L2",
        points={Point.COMMITTED: committed},
        wake_allowed=None,
        dispatch_allowed=None,
        probe_interval_ms=25,
        probe_failure="timeout",
    )
    row = json.loads((tmp_path / "timeline.jsonl").read_text(encoding="utf-8"))
    assert row["points"]["t2"] == committed.utc.isoformat()
    assert row["points"]["t3"] is None
    assert row["metrics"]["execution_visibility"]["reason"] == "timeout"
    assert row["metrics"]["directory_delivery"]["reason"] == "missing_observation"
