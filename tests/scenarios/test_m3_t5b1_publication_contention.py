"""Measured PostgreSQL publication contention scenarios."""

from __future__ import annotations

import os

import pytest

from scripts.m3_t5b1.probe import DATABASE_ENV
from scripts.m3_t5b1.publication import publication_contention


@pytest.mark.skipif(not os.environ.get(DATABASE_ENV), reason=f"requires a disposable {DATABASE_ENV}")
async def test_live_and_named_publication_lock_scope() -> None:
    """Observe both tenant writers waiting and restore progress on commit and rollback."""
    results = await publication_contention()
    assert results["L4"]["publication_outcome"] == "committed"
    assert results["L5"]["publication_waited_on_score"]
    assert results["L6"]["publication_outcome"] == "validation_rollback"
