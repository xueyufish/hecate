"""Explicit T2 cutover acceptance through the real PlatformTaskDispatcher.

Run this module by path after T1f lands and T2 connects the production
dispatcher. The preparation branch deliberately retains the original
dispatcher, so it cannot pass this acceptance yet. The normal preparation
suite exercises the same scenarios with the extracted methods assembled.
"""

import pytest

from tests.test_execution.test_attended_edge_wait import (
    _exercise_attended_edge_cancellation,
    _exercise_attended_edge_concurrency,
    _exercise_attended_edge_expiry,
    _exercise_attended_edge_failure,
    _exercise_attended_edge_http_boundary,
    _exercise_attended_edge_restart,
)
from tests.test_execution.test_fixed_process import harness as harness


@pytest.mark.parametrize(
    "exercise",
    [
        _exercise_attended_edge_restart,
        _exercise_attended_edge_expiry,
        _exercise_attended_edge_concurrency,
        _exercise_attended_edge_failure,
        _exercise_attended_edge_cancellation,
        _exercise_attended_edge_http_boundary,
    ],
    ids=["restart", "expiry", "callback-race", "failure", "cancellation", "http-authorization"],
)
async def test_attended_edge_production_dispatch(harness, monkeypatch, exercise):
    """Use the normal worker/dispatcher call chain without replacing methods."""
    await exercise(harness, monkeypatch)
