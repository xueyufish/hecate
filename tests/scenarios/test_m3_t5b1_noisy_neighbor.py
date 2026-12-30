"""Simultaneous budget and noisy-neighbor PostgreSQL workloads."""

from __future__ import annotations

import os

import pytest

from scripts.m3_t5b1.budget import budget_rounds
from scripts.m3_t5b1.probe import DATABASE_ENV
from scripts.m3_t5b1.stress import Load, run_load

pytestmark = pytest.mark.skipif(not os.environ.get(DATABASE_ENV), reason=f"requires a disposable {DATABASE_ENV}")


async def test_last_reservation_and_repeated_settlement() -> None:
    """Compare independent application processes and verify committed budget facts."""
    assert len(await budget_rounds(2)) == 2


async def test_noisy_neighbor_continues_to_make_progress() -> None:
    """Verify the healthy tenant's progress and quota accounting in three phases."""
    phases = await run_load(Load(seconds=0.7, warmup=0, quota_units=4), "noisy-neighbor")
    assert phases["competition"]["processes"] > 1
    assert phases["competition"]["tenants"]["tenant_1"]["quota_rejections"] > 0
    for phase in phases.values():
        assert phase["tenants"]["tenant_0"]["successes"] > 0
        assert not phase["timeouts"] and not phase["unexpected_errors"]
        for tenant in phase["tenants"].values():
            assert tenant["expected_usage"] == tenant["observed_usage"]
            assert not tenant["settled_row_difference"] and not tenant["open_reservations"]
