"""Two tenants reusing the same downstream correlation stay isolated under concurrent load (JD29)."""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from hecate.models.agent import AgentModel
from hecate.models.agent_deployment import AccessMode, AgentDeploymentModel, BackendType
from hecate.models.agent_principal import AgentPrincipalModel
from hecate.models.agent_version import AgentVersionModel
from hecate.models.evidence import EvidenceModel
from hecate.models.organization import OrganizationModel
from hecate.models.quota import QuotaReservationModel
from hecate.models.user import UserModel
from hecate.models.workspace import WorkspaceModel
from hecate.models.workspace_member import WorkspaceMemberModel, WorkspaceRole
from hecate.ops.budget_reservations import MODEL_TOKEN_UNIT_SCALE, QuotaBudgetLedger
from scripts.m3_t5b2.reconciliation import (
    Action,
    ApprovalContract,
    Authorization,
    Dispatch,
    Evidence,
    Finding,
    LedgerState,
    Receipt,
    bound_rows,
    reconcile,
)
from scripts.m3_t5b2.report import record_joint, record_reconciliation
from tests.scenarios._m3_t5b2_process import CRASH_EXIT, committed_consumptions, ensure_consumption_audit
from tests.scenarios._m3_t5b2_reference_service import ReferenceService
from tests.test_execution._m3_t2_approval_process import save_approval
from tests.test_execution.conftest import HARNESS_WS as WS
from tests.test_execution.conftest import harness as harness
from tests.test_execution.test_m3_t5b2_postgres import _revoke, _run_child, _service, _submit
from tests.test_execution.test_m3_t5b2_postgres import authority as authority

pytestmark = [
    pytest.mark.skipif(
        not os.environ.get("HECATE_STEP6_POSTGRES_URL"), reason="requires isolated HECATE_STEP6_POSTGRES_URL"
    ),
    pytest.mark.timeout(400),
]
CORRELATION = "shared-business-correlation"
APPROVALS = ("m3-t5b2-isolated-a", "m3-t5b2-isolated-b")


async def _second_tenant(sessions) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """Register an unrelated organization, workspace, owner, principal and deployment in the same store."""
    owner, org, workspace = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    async with sessions.begin() as db:
        db.add_all(
            (
                UserModel(id=owner, email=f"{owner.hex}@example.com", hashed_password=uuid.uuid4().hex),
                OrganizationModel(id=org, name="Isolated org", slug=org.hex, owner_id=owner),
                WorkspaceModel(id=workspace, org_id=org, name="Isolated workspace", slug=workspace.hex),
            )
        )
        await db.flush()
        db.add(WorkspaceMemberModel(user_id=owner, workspace_id=workspace, role=WorkspaceRole.ADMIN))
        agent = AgentModel(workspace_id=workspace, name="Isolated agent")
        db.add(agent)
        await db.flush()
        version = AgentVersionModel(
            agent_id=agent.id, version=1, config_snapshot={"model": "stub"}, content_hash="a" * 64
        )
        db.add(version)
        await db.flush()
        db.add_all(
            (
                AgentPrincipalModel(
                    agent_id=agent.id,
                    workspace_id=workspace,
                    organization_id=org,
                    owner_user_id=owner,
                    sponsor_bound_at=datetime.now(UTC),
                ),
                AgentDeploymentModel(
                    agent_id=agent.id,
                    agent_version_id=version.id,
                    workspace_id=workspace,
                    backend_type=BackendType.BUILTIN,
                    access_mode=AccessMode.IN_PROCESS,
                    issuer_domain="hecate",
                    capability_snapshot={},
                    axes_harness="hecate",
                    axes_environment="none",
                    axes_tool_execution="hecate_gateway",
                    is_default=True,
                ),
            )
        )
    return workspace, agent.id, owner


async def _submit_in(harness, workspace, agent_id, owner):
    async with harness["session_factory"]() as db:
        return await _service(db, harness).submit(
            workspace_id=workspace,
            agent_id=agent_id,
            user_id=owner,
            goal="isolated rehearsal",
            input={"messages": [{"role": "user", "content": "reference action"}]},
        )


async def _reservations(sessions, workspace) -> dict:
    ledger = QuotaBudgetLedger(
        None, workspace_id=workspace, session_factory=sessions, unit_scale=MODEL_TOKEN_UNIT_SCALE
    )
    async with sessions() as db:
        keys = list(
            await db.scalars(
                select(QuotaReservationModel.invocation_key).where(QuotaReservationModel.scope_id == workspace)
            )
        )
    states = {}
    for key in keys:
        states[key] = await ledger.reservation_state(key)
    return {"keys": sorted(keys), "states": states, "ledger": ledger}


async def _write(submitted, workspace, approval, label, tmp_path):
    """Prepare one governed write for one tenant against its own reference downstream."""
    task_id = submitted.task_ref.id
    binding = Action(str(workspace), task_id, submitted.run_ref.id, uuid.uuid4().hex, CORRELATION)
    business = ReferenceService(tmp_path / f"reference-{label}.sqlite", binding)
    observed = tmp_path / f"events-{label}.jsonl"
    server = await business.serve()
    port = server.sockets[0].getsockname()[1]
    config = {
        "url": f"http://127.0.0.1:{port}/{CORRELATION}",
        "action": binding.action,
        "run": binding.run,
        "events": str(observed),
        "approval": approval,
        "meter_model": True,
    }
    return business, server, observed, config, binding


async def test_same_local_identifiers_stay_isolated(harness, authority, tmp_path):
    """JD29: revocation, budget, Artifact and reconciliation facts of one tenant never leak into another."""
    admin, sponsor = authority
    sessions = harness["session_factory"]
    store = harness["store"]
    await ensure_consumption_audit(sessions)
    workspace_b, agent_b, owner_b = await _second_tenant(sessions)
    submitted_a = await _submit(harness)
    submitted_b = await _submit_in(harness, workspace_b, agent_b, owner_b)
    await save_approval(sessions, submitted_a.task_ref.id, APPROVALS[0])
    await save_approval(sessions, submitted_b.task_ref.id, APPROVALS[1])
    business_a, server_a, events_a, config_a, binding_a = await _write(submitted_a, WS, APPROVALS[0], "a", tmp_path)
    business_b, server_b, events_b, config_b, binding_b = await _write(
        submitted_b, workspace_b, APPROVALS[1], "b", tmp_path
    )
    assert binding_a.correlation == binding_b.correlation and binding_a.action != binding_b.action
    stop = asyncio.Event()
    reads: list[float] = []

    async def load():
        while not stop.is_set():
            async with sessions() as db:
                await db.execute(
                    select(WorkspaceMemberModel.role).where(WorkspaceMemberModel.workspace_id == workspace_b)
                )
            reads.append(1.0)
            await asyncio.sleep(0)

    loader = asyncio.create_task(load())
    try:
        async with server_a, server_b:
            (a_exit, crashed_a), (b_exit, crashed_b) = await asyncio.gather(
                _run_child(harness, "write", submitted_a.task_ref.id, **config_a),
                _run_child(harness, "write", submitted_b.task_ref.id, **config_b),
            )
            assert a_exit == b_exit == CRASH_EXIT and crashed_a["receipt_lost"] and crashed_b["receipt_lost"]
            assert crashed_a["pid"] != crashed_b["pid"]
            budget_a, budget_b = await asyncio.gather(_reservations(sessions, WS), _reservations(sessions, workspace_b))
            assert len(budget_a["keys"]) == len(budget_b["keys"]) == 1 and budget_a["keys"] != budget_b["keys"]
            # Only tenant A's principal is revoked; tenant B keeps its own authority.
            await _revoke(harness, "principal", admin, sponsor)
            harness["clock"].advance(600)
            (ra_exit, recovered_a), (rb_exit, recovered_b) = await asyncio.gather(
                _run_child(harness, "recover", submitted_a.task_ref.id, **config_a),
                _run_child(harness, "recover", submitted_b.task_ref.id, **config_b),
            )
            assert ra_exit == rb_exit == 0 and recovered_a["pid"] != recovered_b["pid"]
            assert recovered_a["reason"] == "principal_revoked" and recovered_b["reason"] != "principal_revoked"
            async with sessions.begin() as db:
                projection = await _service(db, harness).pending_reconciliation(WS, actor_user_id=admin)
    finally:
        stop.set()
        await loader
    assert reads, "the concurrent load did not run"
    assert projection and any(
        (row["task_id"], row["action_key"]) == (binding_a.task, binding_a.action) for row in projection["actions"]
    )
    assert all(
        (row["task_id"], row["action_key"]) != (binding_b.task, binding_b.action) for row in projection["actions"]
    )
    after_a = await asyncio.to_thread(store.recovery, binding_a.action)
    after_b = await asyncio.to_thread(store.recovery, binding_b.action)
    assert after_a.pending_reconciliation and after_b.pending_reconciliation
    consumed = await asyncio.gather(*(committed_consumptions(sessions, ref) for ref in APPROVALS))
    assert all(len(rows) == 1 for rows in consumed) and consumed[0] != consumed[1]
    requests_a, effects_a, dispatch_a = business_a.snapshot()
    requests_b, effects_b, dispatch_b = business_b.snapshot()
    assert dispatch_a == {crashed_a["dispatch"]} and dispatch_b == {crashed_b["dispatch"]}
    assert len(requests_a) == len(effects_a) == len(requests_b) == len(effects_b) == 1
    # The shared correlation never joins rows across tenants: each binding sees exactly its own request and effect.
    mixed = [*requests_a, *requests_b]
    assert bound_rows(binding_a, mixed) == tuple(event for _, event in requests_a)
    assert bound_rows(binding_b, mixed) == tuple(event for _, event in requests_b)
    assert set(bound_rows(binding_a, mixed)).isdisjoint(bound_rows(binding_b, mixed))
    rows_a = [json.loads(line) for line in events_a.read_text(encoding="utf-8").splitlines()]
    rows_b = [json.loads(line) for line in events_b.read_text(encoding="utf-8").splitlines()]
    for binding, events, recovered, requests, effects, consumptions in (
        (binding_a, rows_a, recovered_a, requests_a, effects_a, consumed[0]),
        (binding_b, rows_b, recovered_b, requests_b, effects_b, consumed[1]),
    ):
        report = Evidence(
            binding,
            LedgerState.PENDING,
            Receipt.ABSENT,
            late_receipt_rejected=True,
            dispatches=tuple(
                Dispatch(row["event"], Authorization.DENIED if row["recovery"] else Authorization.ALLOWED)
                for row in events
                if row["kind"] == "dispatch"
            ),
            approval_checks=sum(row["kind"] == "approval_check" for row in events),
            requests=bound_rows(binding, requests),
            commits=bound_rows(binding, effects),
            approval_consumptions=len(consumptions),
            dispatcher_starts=recovered["dispatch_starts"],
            projection_pending=True,
            approval_contract=ApprovalContract.ONE_TIME,
        )
        result = reconcile(report)
        assert result.findings == (Finding.PENDING,) and result.dispatch_attempts == result.downstream_commits == 1
        record_reconciliation(
            report,
            original_worker_exited=True,
            takeover_verified=True,
            budget={"model_calls": 1, "reservations": 1, "settled": 1},
        )
    # Budget ledgers are scoped: tenant B cannot observe tenant A's reservation through its own ledger.
    key_a = budget_a["keys"][0]
    assert await budget_b["ledger"].reservation_state(key_a) is None
    assert (await _reservations(sessions, WS))["keys"] == [key_a]
    assert (await _reservations(sessions, workspace_b))["keys"] == budget_b["keys"]
    # An Artifact of tenant A cannot be bound by tenant B.
    from hecate.execution.entry_service import ArtifactInputError, read_artifact_projection

    artifact = uuid.uuid4()
    async with sessions.begin() as db:
        db.add(
            EvidenceModel(
                id=artifact,
                session_id=uuid.uuid4(),
                workspace_id=WS,
                tool_name="stock",
                normalized_content={"quantity": "tenant-a-quantity"},
                raw_content="tenant-a-private",
                provenance={"source_scopes": ["stock:read"], "artifact_release_fields": ["quantity"]},
            )
        )
    reference = {"kind": "artifact", "issuer_domain": "hecate", "id": str(artifact)}
    async with sessions() as db:
        with pytest.raises(ArtifactInputError):
            await read_artifact_projection(db, workspace_b, [reference], ["stock:read"])
    record_joint(
        "JD29",
        tenant=str(WS),
        tenants=2,
        shared_correlation=1,
        identity_isolated=True,
        budget_isolated=True,
        artifact_isolated=True,
        reconciliation_isolated=True,
        load_reads=len(reads),
        downstream_commits=2,
    )
