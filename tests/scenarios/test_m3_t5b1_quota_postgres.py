"""Deterministic concurrent quota transactions on a disposable PostgreSQL database."""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from hecate.core.composition import runtime_port_adapter
from hecate.core.composition.governance import GovernedModelService, build_platform_governance
from hecate.core.config import settings
from hecate.models.quota import QuotaReservationModel
from hecate.ops.budget_reservations import MODEL_TOKEN_UNIT_SCALE
from hecate.ops.quota import QuotaService
from scripts.m3_t5b1.probe import DATABASE_ENV, add_quota, engine_for_probe, isolated_workspaces, overlap, usage_values

pytestmark = pytest.mark.skipif(not os.environ.get(DATABASE_ENV), reason=f"requires a disposable {DATABASE_ENV}")


@pytest.mark.parametrize(
    ("preseed", "operation", "rollback", "expected", "expected_alerts"),
    [
        (False, "record", False, 2, 1),
        (True, "record", False, 3, 1),
        (False, "record", True, 1, 0),
        (False, "remaining", False, 1, 0),
        (True, "reset", False, 0, 1),
        (False, "settle", False, 2, 0),
    ],
    ids=["first-write", "increment", "rollback", "ledger-read", "reset", "mixed-settlement"],
)
async def test_quota_transactions(preseed, operation, rollback, expected, expected_alerts):
    """Serialize usage writes and ledger reads across independent processes."""
    engine = engine_for_probe()
    try:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with isolated_workspaces(sessions, 1) as (workspace,):
            result = await overlap(sessions, workspace, preseed=preseed, operation=operation, rollback=rollback)
        assert result["usage"] == [expected], result
        assert result["alerts"] == expected_alerts, result
        assert result["blocked"], result
        if operation == "remaining":
            assert result["worker"]["outcome"] == 99, result
    finally:
        await engine.dispose()


@pytest.mark.parametrize("gate", [True, False], ids=["production-budget", "registered-compatibility"])
async def test_runtime_counts_each_provider_call_once(monkeypatch, gate: bool) -> None:
    """Verify committed SQL usage through the actual composition and runtime ports."""
    monkeypatch.setattr(settings, "QUOTA_ENABLED", gate)
    monkeypatch.setattr(runtime_port_adapter, "_quota_service_factory", QuotaService)

    class StubMeteredModel:
        calls = 0
        fail_stream = False

        async def chat(self, **_kwargs):
            self.calls += 1
            return SimpleNamespace(content="sample", usage={"total_tokens": 5})

        async def chat_stream(self, **_kwargs):
            self.calls += 1
            yield {"content": "sample"}
            if self.fail_stream:
                raise ConnectionError("controlled stream interruption")
            yield {"content": None, "usage": {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5}}

    model = StubMeteredModel()
    engine = engine_for_probe()
    try:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with isolated_workspaces(sessions, 1) as (workspace,):
            async with sessions.begin() as db:
                quota_id = await add_quota(db, workspace, 100)
            messages = [{"role": "user", "content": "synthetic input"}]
            config = {"model": "test", "max_tokens": 10}
            async with sessions.begin() as db:
                port = runtime_port_adapter.create_runtime_port(db, model, workspace_id=workspace)
                assert [chunk async for chunk in port.llm_invoke(messages, config)] == ["sample"]
                if gate:
                    governance = build_platform_governance(db, workspace_id=workspace)
                    await GovernedModelService(model, governance).chat(messages=messages, max_tokens=10)
                    model.fail_stream = True
                    with pytest.raises(ConnectionError, match="controlled stream interruption"):
                        _ = [chunk async for chunk in port.llm_invoke(messages, config)]
            async with sessions() as db:
                expected = (10 if gate else 5) * MODEL_TOKEN_UNIT_SCALE
                assert await usage_values(db, quota_id) == pytest.approx([expected], abs=1e-15)
                reservations = list(
                    await db.scalars(select(QuotaReservationModel).where(QuotaReservationModel.scope_id == workspace))
                )
                assert len(reservations) == (3 if gate else 0)
                assert sum(row.settled for row in reservations) == (2 if gate else 0)
                assert sum(row.unknown_hold for row in reservations) == (1 if gate else 0)
                assert model.calls == (3 if gate else 1)
    finally:
        await engine.dispose()


async def test_automatic_model_repair_uses_the_same_sql_quota(monkeypatch: pytest.MonkeyPatch) -> None:
    """Charge both the original inference and its repair through the actual RuntimePort."""
    from dataclasses import replace

    from hecate_deepagents import ExecutionLimits

    from hecate.execution.backend import RunState
    from tests.test_execution.test_deepagents_backend import _make_backend, _make_request, _wait_for_terminal

    monkeypatch.setattr(settings, "QUOTA_ENABLED", True)

    class StubRepairModel:
        calls = 0

        async def chat_stream(self, **_kwargs):
            self.calls += 1
            yield {"content": "invalid output" if self.calls == 1 else '{"answer": 5}'}
            yield {"content": None, "usage": {"prompt_tokens": 7, "completion_tokens": 4, "total_tokens": 11}}

    model = StubRepairModel()
    engine = engine_for_probe()
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with isolated_workspaces(sessions, 1) as (workspace,):
            async with sessions.begin() as db:
                quota_id = await add_quota(db, workspace, 100)
            async with sessions() as db:
                port = runtime_port_adapter.create_runtime_port(db, model, workspace_id=workspace)
                backend = _make_backend()
                request = _make_request(managed_stream=port.llm_invoke_structured)
                request = replace(
                    request,
                    input={**request.input, "output_schema": {"type": "object", "required": ["answer"]}},
                    backend_config_ns={
                        "deepagents": {
                            **request.backend_config_ns["deepagents"],
                            "limits": ExecutionLimits(max_model_calls=2),
                        },
                    },
                )
                receipt = backend.submit(request)
                assert backend.submit(request) == receipt
                assert await _wait_for_terminal(backend, receipt.run_ref) is RunState.SUCCEEDED
                assert backend.submit(request) == receipt
            async with sessions() as db:
                assert model.calls == 2
                assert await usage_values(db, quota_id) == pytest.approx([22 * MODEL_TOKEN_UNIT_SCALE])
                charges = list(
                    await db.scalars(select(QuotaReservationModel).where(QuotaReservationModel.scope_id == workspace))
                )
                assert len(charges) == 2
                assert all(charge.settled and charge.settled_usage_id is not None for charge in charges)
    finally:
        await engine.dispose()
