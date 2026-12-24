"""M2-T3 decision chain on isolated PostgreSQL: approval concurrency and evidence.

The in-memory/SQLite tiers pin the chain's order; this module exercises the
same boundary against the SQL authorities under real row locks:

- two dispatches racing for one approved binding admit exactly one business
  call, the loser is refused, and every judgment leaves exactly one committed
  evidence row;
- an evidence store that cannot be written refuses the dispatch (a controlled
  action never runs without its authoritative evidence).

Skipped unless ``DURABLE_TEST_POSTGRES_URL`` names a reachable PostgreSQL.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from hecate_governance.action import target_resources_for, tool_arguments_digest
from hecate_governance.approval import ApprovalBinding
from hecate_governance.claims import OutcomeUnknownError
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from hecate.core.composition.governance import (
    GovernanceDeniedError,
    GovernanceMode,
    GovernanceService,
    PlatformGovernance,
)
from hecate.core.database import Base
from hecate.enterprise.governance_ledgers import SqlActionClaimLedger, SqlApprovalLedger
from hecate.models.tool_decision import ToolDecisionQuerySchema
from hecate.ops.tool_decisions import SqlDecisionEvidenceWriter, ToolDecisionService
from hecate.tools.policy.environment import EnvironmentCeiling, EnvironmentTier
from hecate.tools.policy.governance_adapter import PipelinePolicyProfile

POSTGRES_URL = os.environ.get("DURABLE_TEST_POSTGRES_URL", "")

WRITE = "inventory.write"
ASK_RULE: dict[str, Any] = {"action": "ask", "tool_pattern": "inventory.write", "priority": 5}
ALLOW_RULE: dict[str, Any] = {"action": "allow", "tool_pattern": "inventory.write", "priority": 1}
IDENTITY = {"actor": "agent:7"}

pytestmark = [
    pytest.mark.skipif(not POSTGRES_URL, reason="DURABLE_TEST_POSTGRES_URL not configured"),
    pytest.mark.timeout(180),
]


class _PostgresHarness:
    """One dedicated PostgreSQL database hosting the three SQL authorities."""

    def __init__(self, url: str) -> None:
        admin = make_url(url).set(drivername="postgresql", database="postgres")
        self._admin_url = admin.render_as_string(hide_password=False)
        self._database = f"hecate_policy_chain_{uuid.uuid4().hex}"
        db_url = admin.set(drivername="postgresql+asyncpg", database=self._database)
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
            async with self.engine.begin() as connection:
                tables = [
                    Base.metadata.tables[name] for name in ("approval_authority", "action_claims", "tool_decisions")
                ]
                await connection.run_sync(lambda sync: Base.metadata.create_all(sync, tables=tables))
        except Exception:
            await self.dispose()
            raise

    async def dispose(self) -> None:
        await self.engine.dispose()

        import asyncpg

        conn = await asyncpg.connect(self._admin_url)
        try:
            await conn.execute(f'DROP DATABASE IF EXISTS "{self._database}"')  # noqa: S608 — generated name
        finally:
            await conn.close()

    def governance(self, rules: list[dict[str, Any]], **kwargs: Any) -> PlatformGovernance:
        ledger = SqlApprovalLedger(None, session_factory=self.factory)
        claims = SqlActionClaimLedger(None, session_factory=self.factory)
        return PlatformGovernance(
            GovernanceService(PipelinePolicyProfile(rules=rules), approval_ledger=ledger),
            GovernanceMode.ENFORCED,
            action_claims=claims,
            identity=dict(IDENTITY),
            evidence_writer=SqlDecisionEvidenceWriter(session_factory=self.factory),
            **kwargs,
        )

    async def approved_binding(self, arguments: dict[str, Any], ref: str) -> None:
        principal = PlatformGovernance.build_principal({}, IDENTITY)
        ledger = SqlApprovalLedger(None, session_factory=self.factory)
        await ledger.save(
            ApprovalBinding(
                approval_ref=ref,
                principal_fingerprint=principal.fingerprint(),
                tool_name=WRITE,
                arguments_digest=tool_arguments_digest(arguments),
                target_resources=target_resources_for(arguments),
                issued_at=datetime.now(UTC) - timedelta(minutes=1),
            )
        )
        await ledger.decide(ref, approved=True, reason="ok", decided_by="approver")

    async def evidence_rows(self, action_refs: tuple[str, ...]) -> list[tuple[str, str, str]]:
        async with self.factory() as session:
            rows = (
                await session.execute(
                    text(
                        "SELECT action_ref, decision, decision_layer FROM tool_decisions "
                        "WHERE action_ref = ANY(:refs) ORDER BY action_ref"
                    ),
                    {"refs": list(action_refs)},
                )
            ).all()
        return [(row[0], row[1], row[2]) for row in rows]


class _Registry:
    def __init__(self) -> None:
        self.calls = 0

    async def describe(self, name: str) -> dict[str, Any]:
        return {"name": name, "risk_level": "low"}

    async def execute(self, name: str, args: dict, context: dict | None = None) -> Any:
        self.calls += 1
        await asyncio.sleep(0.05)  # widen the race window on the real row lock
        return {"status": "ok"}


@pytest.fixture()
async def pg() -> Any:
    harness = _PostgresHarness(POSTGRES_URL)
    await harness.prepare()
    try:
        yield harness
    finally:
        await harness.dispose()


@pytest.mark.parametrize("needs_input", [False, True], ids=["two-approvals", "input-required"])
async def test_late_claim_cannot_consume_or_replace_the_winning_decision(
    pg: _PostgresHarness, needs_input: bool
) -> None:
    """Pause the second request after its empty read until the first has committed."""
    read_done = asyncio.Event()
    resume = asyncio.Event()

    class PausedRegistry(_Registry):
        async def describe(self, name: str) -> dict[str, Any]:
            read_done.set()
            await resume.wait()
            return await super().describe(name)

    class InputGuard:
        async def check(self, name, arguments, context):
            return {"status": "input_required", "contract": {"fields": ["order_ref"]}}

    args = {"sku": "42"}
    await pg.approved_binding(args, "approval-a")
    await pg.approved_binding(args, "approval-b")
    environment = EnvironmentCeiling(EnvironmentTier.MANAGED, "ws", "agent:7", managed_tools=frozenset({WRITE}))
    rules = [ALLOW_RULE] if needs_input else [ASK_RULE]
    winner = pg.governance(rules, workspace_id="ws", environment=environment)
    other = pg.governance(rules, workspace_id="ws", environment=environment)
    if needs_input:
        other = other.with_field_guard(InputGuard())
    first, second = _Registry(), PausedRegistry()
    context = {"invocation_id": "same-external-action"}
    async with asyncio.TaskGroup() as group:
        late = group.create_task(other.execute_tool(second, WRITE, args, {**context, "approval_ref": "approval-b"}))
        await asyncio.wait_for(read_done.wait(), timeout=10)
        result = await winner.execute_tool(first, WRITE, args, {**context, "approval_ref": "approval-a"})
        resume.set()
    assert late.result() == result == {"status": "ok"}
    assert (first.calls, second.calls) == (1, 0)
    key = winner._claim_key(WRITE, args, context)
    approvals = SqlApprovalLedger(None, session_factory=pg.factory)
    a, b = await approvals.get("approval-a"), await approvals.get("approval-b")
    assert a is not None and a.consumed_by_invocation_id == (None if needs_input else key)
    assert b is not None and b.consumed_by_invocation_id is None
    service = ToolDecisionService(session_factory=pg.factory)
    original = await service.reverify(key, PipelinePolicyProfile(rules=rules))
    assert original.original_decision == "allow"
    rows, count = await service.query(ToolDecisionQuerySchema(action_ref=key))
    assert count == 3
    assert {row.evidence_origin: row.decision for row in rows} == {
        "platform-boundary": "allow",
        "platform-claim-attempt": "input_required" if needs_input else "require_approval",
        "platform-receipt-release": "allow",
    }


async def test_in_flight_claim_does_not_spend_the_losing_approval(pg: _PostgresHarness) -> None:
    """Both requests see an empty ledger. The owner is still dispatching when the other claims."""
    other_read = asyncio.Event()
    dispatching = asyncio.Event()
    finish = asyncio.Event()

    class OwnerRegistry(_Registry):
        async def execute(self, name, args, context=None):
            dispatching.set()
            await finish.wait()
            return await super().execute(name, args, context)

    class OtherRegistry(_Registry):
        async def describe(self, name):
            other_read.set()
            await dispatching.wait()
            return await super().describe(name)

    args = {"sku": "42"}
    await pg.approved_binding(args, "first")
    await pg.approved_binding(args, "second")
    first, second = OwnerRegistry(), OtherRegistry()
    owner, other = pg.governance([ASK_RULE]), pg.governance([ASK_RULE])
    context = {"invocation_id": "in-flight"}

    async def contend() -> None:
        with pytest.raises(OutcomeUnknownError):
            await other.execute_tool(second, WRITE, args, {**context, "approval_ref": "second"})

    async with asyncio.timeout(15), asyncio.TaskGroup() as group:
        loser = group.create_task(contend())
        await other_read.wait()
        winner = group.create_task(owner.execute_tool(first, WRITE, args, {**context, "approval_ref": "first"}))
        await loser
        finish.set()
    assert winner.result() == {"status": "ok"}
    assert (first.calls, second.calls) == (1, 0)
    ledger = SqlApprovalLedger(None, session_factory=pg.factory)
    binding = await ledger.get("second")
    assert binding is not None and binding.consumed_by_invocation_id is None


async def test_racing_dispatches_consume_one_approval_and_record_every_judgment(pg: _PostgresHarness) -> None:
    arguments = {"sku": "42"}
    await pg.approved_binding(arguments, "appr-race")
    governance = pg.governance([ASK_RULE])
    registry = _Registry()
    outcomes = await asyncio.gather(
        *[
            governance.execute_tool(
                registry, WRITE, arguments, {"ledger_owned": True, "invocation_id": inv, "approval_ref": "appr-race"}
            )
            for inv in ("inv-a", "inv-b", "inv-c")
        ],
        return_exceptions=True,
    )
    allowed = [item for item in outcomes if not isinstance(item, BaseException)]
    refused = [item for item in outcomes if isinstance(item, GovernanceDeniedError)]
    # Exactly one business call; the losers are explicit refusals (never an
    # unknown-outcome stop, because the claim was never taken for them).
    assert registry.calls == 1 and len(allowed) == 1
    assert len(refused) == 2 and all("approval binding invalid" in item.reason for item in refused)
    rows = await pg.evidence_rows(("inv-a", "inv-b", "inv-c"))
    assert len(rows) == 3
    assert sorted(row[1] for row in rows) == ["allow", "deny", "deny"]
    assert {row[2] for row in rows if row[1] == "deny"} == {"approval"}
    # The approval was consumed by the one winning invocation.
    ledger = SqlApprovalLedger(None, session_factory=pg.factory)
    binding = await ledger.get("appr-race")
    assert binding is not None and binding.consumed_by_invocation_id in {"inv-a", "inv-b", "inv-c"}
    assert [row for row in rows if row[1] == "allow"][0][0] == binding.consumed_by_invocation_id


async def test_an_unwritable_evidence_store_refuses_the_dispatch_on_postgres(pg: _PostgresHarness) -> None:
    governance = pg.governance([ALLOW_RULE])
    registry = _Registry()
    assert await governance.execute_tool(registry, WRITE, {"sku": "1"}, {"agent_id": "7"}) == {"status": "ok"}
    async with pg.factory() as session:
        await session.execute(text("ALTER TABLE tool_decisions RENAME TO tool_decisions_offline"))
        await session.commit()
    try:
        with pytest.raises(GovernanceDeniedError, match="evidence could not be persisted") as denied:
            await governance.execute_tool(registry, WRITE, {"sku": "2"}, {"agent_id": "7"})
        assert denied.value.violation is not None and denied.value.violation.value == "evidence_unwritable"
        assert registry.calls == 1
    finally:
        async with pg.factory() as session:
            await session.execute(text("ALTER TABLE tool_decisions_offline RENAME TO tool_decisions"))
            await session.commit()


async def test_concurrent_evidence_writers_commit_distinct_rows(pg: _PostgresHarness) -> None:
    from hecate.tools.policy.decision_evidence import DecisionEvidence

    writer = SqlDecisionEvidenceWriter(session_factory=pg.factory)
    refs = tuple(f"inv-{index}" for index in range(20))
    await asyncio.gather(
        *(
            writer.persist_required(
                DecisionEvidence(
                    tool_name=WRITE,
                    decision="allow",
                    layer="dispatch",
                    policy_version="tool-pipeline-1:x",
                    policy_digest="d" * 64,
                    arguments_hash="a" * 64,
                    action_ref=ref,
                ).as_event()
            )
            for ref in refs
        )
    )
    assert len(await pg.evidence_rows(refs)) == 20
