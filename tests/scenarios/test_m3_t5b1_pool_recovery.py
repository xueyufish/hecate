"""PostgreSQL connection exhaustion and transactional recovery."""

from __future__ import annotations

import os

import pytest

from scripts.m3_t5b1.pool import pool_recovery
from scripts.m3_t5b1.probe import DATABASE_ENV


@pytest.mark.skipif(not os.environ.get(DATABASE_ENV), reason=f"requires a disposable {DATABASE_ENV}")
async def test_pool_recovers_after_three_exhaustion_rounds() -> None:
    """Return checked-out connections after timeout, cancellation and rollback."""
    report = await pool_recovery(3)
    assert report["connection_timeouts"] == 3
    assert report["checkouts"] == report["checkins"]
    assert report["lock_timeout_sqlstate"] == "55P03"
