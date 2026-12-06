"""Approval one-time consumption contract: the memory double and the SQL
ledger must satisfy the same CAS semantics (M1-T3 / C review P2).

Shared assertions on the ``ApprovalLedger`` port: one consume wins, the
same invocation may re-bind, a different invocation conflicts, and two
racing consumers admit exactly one winner. The memory double is the stub
implementation from ``hecate_governance``; the SQL tiers run
``SqlApprovalLedger`` over SQLite (everywhere) and PostgreSQL (when
``DURABLE_TEST_POSTGRES_URL`` names a reachable database), mirroring the
durable-core dialect parameterization.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path
from threading import Barrier

import pytest
from hecate_governance.approval import (
    ActionRequest,
    ApprovalBinding,
    ApprovalJudgment,
    ConsumeStatus,
    MemoryApprovalLedger,
)
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from hecate.core.database import Base
from hecate.enterprise.governance_ledgers import SqlApprovalLedger

POSTGRES_URL = os.environ.get("DURABLE_TEST_POSTGRES_URL", "")


def _binding(ref: str) -> ApprovalBinding:
    return ApprovalBinding(
        approval_ref=ref,
        principal_fingerprint="fp" * 32,
        tool_name="stub_ticket",
        arguments_digest="d" * 64,
        target_resources=[],
        issued_at=datetime.now(UTC).isoformat(),
        one_time=True,
        judgment=ApprovalJudgment.PENDING,
        decided_by=None,
    )


def _request(invocation: str) -> ActionRequest:
    return ActionRequest(
        invocation_id=invocation,
        tool_name="stub_ticket",
        arguments_digest="d" * 64,
        target_resources=[],
        principal_fingerprint="fp" * 32,
    )


class _SqlLedgerHarness:
    """SqlApprovalLedger over independent SQLite connections (one file)."""

    def __init__(self, path: Path) -> None:
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
        self.factory = async_sessionmaker(self.engine, expire_on_commit=False)

    async def prepare(self) -> None:
        async with self.engine.begin() as connection:
            tables = [Base.metadata.tables[name] for name in ("approval_authority", "action_claims")]
            await connection.run_sync(lambda sync: Base.metadata.create_all(sync, tables=tables))

    def ledger(self) -> SqlApprovalLedger:
        return SqlApprovalLedger(None, session_factory=self.factory)

    async def dispose(self) -> None:
        await self.engine.dispose()


class _PostgresLedgerHarness(_SqlLedgerHarness):
    """SqlApprovalLedger over one dedicated PostgreSQL database."""

    def __init__(self, url: str) -> None:
        from sqlalchemy.engine import make_url

        admin = make_url(url).set(drivername="postgresql", database="postgres")
        self._admin_url = admin.render_as_string(hide_password=False)
        self._database = f"hecate_approval_contract_{uuid.uuid4().hex}"
        db_url = admin.set(drivername="postgresql+asyncpg", database=self._database)
        # The synchronous contract tests run preparation and each assertion
        # group in separate event loops.
        self.engine = create_async_engine(db_url, poolclass=NullPool)
        self.factory = async_sessionmaker(self.engine, expire_on_commit=False)

    async def prepare(self) -> None:
        import asyncpg

        conn = await asyncpg.connect(self._admin_url)
        try:
            await conn.execute(f'CREATE DATABASE "{self._database}"')  # noqa: S608 — internally generated name
        finally:
            await conn.close()
        try:
            await super().prepare()
        except Exception:
            await self.dispose()
            raise

    async def dispose(self) -> None:
        await self.engine.dispose()

        import asyncpg

        conn = await asyncpg.connect(self._admin_url)
        try:
            await conn.execute(f'DROP DATABASE "{self._database}"')  # noqa: S608 — internally generated name
        finally:
            await conn.close()


@pytest.fixture(params=["memory", "sqlite", "postgres"], ids=lambda d: d)
def ledger(request: pytest.FixtureRequest, tmp_path: Path):
    """The ApprovalLedger surface under test, prepared and disposed."""

    if request.param == "memory":
        yield MemoryApprovalLedger()
        return
    if request.param == "postgres":
        if not POSTGRES_URL:
            pytest.skip("DURABLE_TEST_POSTGRES_URL not configured")
        backend = _PostgresLedgerHarness(POSTGRES_URL)
    else:
        backend = _SqlLedgerHarness(tmp_path / "approval.db")
    asyncio.run(backend.prepare())
    try:
        yield backend.ledger()
    finally:
        asyncio.run(backend.dispose())


def _approved(ledger, ref: str) -> None:

    async def _save_and_decide() -> None:
        await ledger.save(_binding(ref))
        await ledger.decide(ref, approved=True, reason="contract", decided_by="tester")

    asyncio.run(_save_and_decide())


def test_one_time_consumption_binds_once_per_invocation(ledger) -> None:

    ref = "contract-approval-once"
    _approved(ledger, ref)

    async def _scenario() -> None:
        now = datetime.now(UTC)
        first = await ledger.consume(ref, _request("inv-1"), now=now)
        assert first.status is ConsumeStatus.CONSUMED, first
        binding = await ledger.get(ref)
        assert binding is not None and binding.consumed_by_invocation_id == "inv-1"

        # The same invocation recovering before dispatch rebinds honestly.
        rebind = await ledger.consume(ref, _request("inv-1"), now=now)
        assert rebind.status is ConsumeStatus.SAME_ACTION_REBOUND, rebind

        # A different invocation may never consume a spent approval.
        other = await ledger.consume(ref, _request("inv-2"), now=now)
        assert other.status is ConsumeStatus.CONFLICT, other

    asyncio.run(_scenario())


def test_racing_consumers_admit_exactly_one_winner(ledger) -> None:
    ref = "contract-approval-race"
    _approved(ledger, ref)

    async def _scenario() -> None:
        now = datetime.now(UTC)
        ready = Barrier(2, timeout=10)

        async def contend(invocation: str) -> ConsumeStatus:
            # Barrier in a worker thread: the two consumes race for the CAS.
            await asyncio.get_running_loop().run_in_executor(None, ready.wait)
            outcome = await ledger.consume(ref, _request(invocation), now=now)
            return outcome.status

        statuses = await asyncio.gather(contend("inv-A"), contend("inv-B"))
        assert sum(status is ConsumeStatus.CONSUMED for status in statuses) == 1, statuses
        losers = [status for status in statuses if status is not ConsumeStatus.CONSUMED]
        assert all(status is ConsumeStatus.CONFLICT for status in losers), statuses

    asyncio.run(_scenario())
