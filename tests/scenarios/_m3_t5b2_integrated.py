"""In-container probes for the joint reference restore (JD01–JD08, JD30).

``python -m tests.scenarios._m3_t5b2_integrated source|target`` runs inside the
reference ``maintenance`` service. The source phase creates tenant identities,
governed actions, a consumed approval, budget facts and an Artifact through the
production entries, records their fingerprints, then revokes the Principal, the
Sponsor, the Initiator and one reader's scope. The target phase re-reads every
fact after the restore, compares the fingerprints and re-judges authorization by
current facts. Only counts, booleans and fingerprints are printed.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
import uuid
from datetime import UTC, datetime

from hecate_durable.contracts.durable import ActionIntent, ActionOutcome, ActionOutcomeRecord, ToolSideEffectClass
from hecate_governance.action import target_resources_for
from hecate_governance.approval import ActionRequest, ApprovalBinding, ConsumeStatus
from hecate_governance.usage import ReservationStatus, SettleStatus, UsageRecord, UsageStatus
from sqlalchemy import select, update

FIXTURE_KEY = "heca51-jc/fixture.json"
SCOPE = "stock:read"
SUCCEEDED = "joint-succeeded"
PENDING = "joint-pending"
APPROVAL = "joint-approval"
ACTUAL = "joint-model-actual"
UNKNOWN = "joint-model-unknown"


def _fingerprint(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()[:16]


async def _tenant(factory, storage) -> dict:
    """Create three subjects, three principals, one Artifact and the governed facts."""
    from hecate.core.storage import LOGICAL_PRIMARY_DATA
    from hecate.models.agent import AgentModel
    from hecate.models.agent_deployment import AccessMode, AgentDeploymentModel, BackendType
    from hecate.models.agent_principal import AgentPrincipalModel
    from hecate.models.agent_version import AgentVersionModel
    from hecate.models.evidence import EvidenceModel
    from hecate.models.organization import OrganizationModel
    from hecate.models.user import UserModel
    from hecate.models.workspace import WorkspaceModel
    from hecate.models.workspace_member import WorkspaceMemberModel, WorkspaceRole

    owner, sponsor, initiator, org, workspace, evidence = (uuid.uuid4() for _ in range(6))
    agents = {role: uuid.uuid4() for role in ("revoked", "reader", "narrowed")}
    deployments: dict[str, uuid.UUID] = {}
    async with factory.begin() as db:
        db.add_all(
            UserModel(id=user, email=f"{user.hex}@example.invalid", hashed_password=uuid.uuid4().hex)
            for user in (owner, sponsor, initiator)
        )
        await db.flush()
        db.add_all(
            (
                OrganizationModel(id=org, owner_id=owner, name="Joint revocation", slug=org.hex),
                WorkspaceModel(id=workspace, org_id=org, name="Joint revocation", slug=workspace.hex),
            )
        )
        await db.flush()
        db.add_all(
            WorkspaceMemberModel(user_id=user, workspace_id=workspace, role=WorkspaceRole.ADMIN)
            for user in (owner, sponsor, initiator)
        )
        db.add(
            EvidenceModel(
                id=evidence,
                session_id=uuid.uuid4(),
                workspace_id=workspace,
                tool_name="stock",
                normalized_content={"quantity": "joint-quantity", "internal_note": "joint-private"},
                raw_content="joint-private",
                provenance={"source_scopes": [SCOPE], "artifact_release_fields": ["quantity"]},
            )
        )
        await db.commit()
    key = f"{workspace}/artifacts/{evidence}"
    body = json.dumps({"quantity": "joint-quantity"}).encode()
    await storage.upload(key, body, "application/json")
    async with factory.begin() as db:
        row = await db.get(EvidenceModel, evidence)
        row.provenance = {
            **row.provenance,
            "artifact_object": {
                "storage": LOGICAL_PRIMARY_DATA,
                "object_key": key,
                "sha256": hashlib.sha256(body).hexdigest(),
            },
        }
        await db.commit()
    for role in ("revoked", "reader", "narrowed"):
        async with factory.begin() as db:
            agent = AgentModel(workspace_id=workspace, name=f"Joint {role}", model_config_db={"model": "stub"})
            db.add(agent)
            await db.flush()
            version = AgentVersionModel(
                agent_id=agent.id,
                workspace_id=workspace,
                version=1,
                config_snapshot={"model": "stub"},
                content_hash="c" * 64,
            )
            db.add(version)
            await db.flush()
            principal = AgentPrincipalModel(
                id=agent.id,
                agent_id=agent.id,
                workspace_id=workspace,
                organization_id=org,
                owner_user_id=sponsor,
                sponsor_bound_at=datetime.now(UTC),
                extra_metadata={
                    "task_authorization": {
                        "max_grantable_scope": [SCOPE],
                        "source_scopes": [SCOPE] if role != "revoked" else [],
                        "egress_policy": {},
                    }
                },
            )
            deployment = AgentDeploymentModel(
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
            )
            db.add_all((principal, deployment))
            await db.flush()
            await db.commit()
            agents[role] = agent.id
            deployments[role] = deployment.id
    # The Artifact needs an accepted producer run: a succeeded platform run projecting the reference.
    producer_task, producer_run = uuid.uuid4(), uuid.uuid4()
    async with factory.begin() as db:
        from hecate.models.run import RunModel, RunOrigin
        from hecate.models.task import TaskModel

        db.add(
            TaskModel(
                id=producer_task,
                goal="Joint artifact producer",
                initiator_ref={},
                workspace_id=workspace,
                issuer_domain="hecate",
            )
        )
        await db.flush()
        db.add(
            RunModel(
                id=producer_run,
                task_id=producer_task,
                deployment_id=deployments["reader"],
                attempt_no=1,
                workspace_id=workspace,
                issuer_domain="hecate",
                origin=RunOrigin.PLATFORM,
                control_owner="platform",
                identity_chain={},
                backend_ref={"kind": "run", "issuer_domain": "hecate", "id": str(producer_run)},
                projection={
                    "state": "succeeded",
                    "artifacts": [{"kind": "artifact", "issuer_domain": "hecate", "id": str(evidence)}],
                },
            )
        )
        await db.commit()
    return {
        "owner": owner,
        "sponsor": sponsor,
        "initiator": initiator,
        "workspace": workspace,
        "evidence": evidence,
        "agents": agents,
    }


async def _governed_facts(factory, facts: dict) -> None:
    """Drive the durable ledger, the approval authority and the budget ledger through their public entries."""
    from hecate.core.composition.durable_platform import get_durable_suite
    from hecate.enterprise.governance_ledgers import SqlApprovalLedger
    from hecate.ops.budget_reservations import MODEL_TOKEN_UNIT_SCALE, QuotaBudgetLedger

    ledger = get_durable_suite().ledger
    intent = ActionIntent(SUCCEEDED, "joint.tool", "d" * 64, ToolSideEffectClass.NON_IDEMPOTENT_WRITE)
    await asyncio.to_thread(ledger.record_intent, intent)
    receipt = await asyncio.to_thread(ledger.claim, SUCCEEDED)
    assert receipt.claimed
    await asyncio.to_thread(
        ledger.record_outcome, ActionOutcomeRecord(SUCCEEDED, ActionOutcome.SUCCEEDED, result_digest="e" * 64)
    )
    await asyncio.to_thread(
        ledger.record_intent, ActionIntent(PENDING, "joint.tool", "d" * 64, ToolSideEffectClass.NON_IDEMPOTENT_WRITE)
    )
    assert (await asyncio.to_thread(ledger.claim, PENDING)).claimed
    now = datetime.now(UTC)
    approvals = SqlApprovalLedger(None, session_factory=factory)
    await approvals.save(
        ApprovalBinding(
            approval_ref=APPROVAL,
            principal_fingerprint="a" * 64,
            tool_name="joint.tool",
            arguments_digest="d" * 64,
            target_resources=target_resources_for({"sku": "joint"}),
            task_scope="joint-task",
            issued_at=now,
        )
    )
    await approvals.decide(APPROVAL, approved=True, reason="joint approval", decided_by="joint approver")
    consumed = await approvals.consume(
        APPROVAL,
        ActionRequest(
            invocation_id=SUCCEEDED,
            tool_name="joint.tool",
            arguments_digest="d" * 64,
            target_resources=target_resources_for({"sku": "joint"}),
            principal_fingerprint="a" * 64,
            task_scope="joint-task",
        ),
        now=now,
    )
    assert consumed.status is ConsumeStatus.CONSUMED
    budget = QuotaBudgetLedger(
        None, workspace_id=facts["workspace"], session_factory=factory, unit_scale=MODEL_TOKEN_UNIT_SCALE
    )
    assert (await budget.reserve(ACTUAL, 10)).status is ReservationStatus.RESERVED
    settled = await budget.settle(UsageRecord(ACTUAL, 5, UsageStatus.ACTUAL))
    assert settled.status is SettleStatus.SETTLED
    assert (await budget.reserve(UNKNOWN, 10)).status is ReservationStatus.RESERVED
    held = await budget.settle(UsageRecord(UNKNOWN, 0, UsageStatus.UNKNOWN, detail="outcome not established"))
    assert held.status is SettleStatus.SETTLED and await budget.hold_for_reconciliation(UNKNOWN)


async def _revoke(factory, facts: dict) -> None:
    """Revoke the Principal, remove the Sponsor and Initiator, and narrow one reader's scope."""
    from hecate.execution.principal_registry import PrincipalRegistry
    from hecate.models.agent_principal import AgentPrincipalModel, PrincipalLifecycle
    from hecate.models.workspace_member import WorkspaceMemberModel

    now = datetime.now(UTC)
    async with factory.begin() as db:
        await PrincipalRegistry(db).transition(
            facts["agents"]["revoked"],
            PrincipalLifecycle.REVOKED,
            workspace_id=facts["workspace"],
            actor_id=facts["owner"],
        )
        await db.execute(
            update(WorkspaceMemberModel)
            .where(
                WorkspaceMemberModel.workspace_id == facts["workspace"],
                WorkspaceMemberModel.user_id.in_((facts["sponsor"], facts["initiator"])),
            )
            .values(deleted=True, deleted_at=now)
        )
        narrowed = await db.get(AgentPrincipalModel, facts["agents"]["narrowed"])
        narrowed.extra_metadata = {
            "task_authorization": {**narrowed.extra_metadata["task_authorization"], "source_scopes": []}
        }
        await db.commit()


async def _snapshot(factory, facts: dict) -> dict:
    """Fingerprint every restored fact and read the current authorization states."""
    from hecate.core.composition.durable_platform import get_durable_suite
    from hecate.enterprise.governance_ledgers import SqlApprovalLedger
    from hecate.execution.entry_service import ArtifactInputError, read_artifact_projection
    from hecate.execution.principal_status import read_principal_authority
    from hecate.models.agent_principal import AgentPrincipalModel
    from hecate.models.workspace_member import WorkspaceMemberModel
    from hecate.ops.budget_reservations import MODEL_TOKEN_UNIT_SCALE, QuotaBudgetLedger

    ledger = get_durable_suite().ledger
    succeeded = await asyncio.to_thread(ledger.recovery, SUCCEEDED)
    pending = await asyncio.to_thread(ledger.recovery, PENDING)
    binding = await SqlApprovalLedger(None, session_factory=factory).get(APPROVAL)
    budget = QuotaBudgetLedger(
        None, workspace_id=facts["workspace"], session_factory=factory, unit_scale=MODEL_TOKEN_UNIT_SCALE
    )
    states = {key: await budget.reservation_state(key) for key in (ACTUAL, UNKNOWN)}
    usage = await budget.usage_for(ACTUAL)
    workspace = facts["workspace"]
    reference = {"kind": "artifact", "issuer_domain": "hecate", "id": str(facts["evidence"])}
    async with factory() as db:
        members = {
            role: await db.scalar(
                select(WorkspaceMemberModel.deleted).where(
                    WorkspaceMemberModel.workspace_id == workspace, WorkspaceMemberModel.user_id == facts[role]
                )
            )
            for role in ("sponsor", "initiator")
        }
        narrowed = (await db.get(AgentPrincipalModel, facts["agents"]["narrowed"])).extra_metadata[
            "task_authorization"
        ]["source_scopes"]
        principal = (await db.get(AgentPrincipalModel, facts["agents"]["revoked"])).lifecycle.value
        projection = await read_artifact_projection(db, workspace, [reference], [SCOPE])
        try:
            await read_artifact_projection(db, workspace, [reference], [])
        except ArtifactInputError:
            scope_refused = True
        else:
            scope_refused = False
        authority = {}
        for role in ("revoked", "reader", "narrowed"):
            snapshot = await read_principal_authority(
                db,
                workspace_id=workspace,
                agent_id=facts["agents"][role],
                principal_id=facts["agents"][role],
                initiator_user_id=facts["owner"],
            )
            authority[role] = snapshot.principal_state.value if snapshot is not None else None
    return {
        "identities": {key: _fingerprint(str(value)) for key, value in sorted(facts.items()) if key != "agents"}
        | {"agents": _fingerprint({role: str(value) for role, value in facts["agents"].items()})},
        "succeeded_pending": bool(succeeded.pending_reconciliation),
        "succeeded_outcome": succeeded.last_outcome.outcome.value if succeeded.last_outcome else None,
        "pending_reconciliation": bool(pending.pending_reconciliation),
        "pending_outcome": pending.last_outcome.outcome.value if pending.last_outcome else None,
        "approval_consumed_by": _fingerprint(binding.consumed_by_invocation_id if binding else None),
        "approval_one_time": bool(binding.one_time) if binding else None,
        "budget": {
            key: {
                fact: (state[fact] if state else None)
                for fact in ("released", "settled", "unknown_hold", "usage_status")
            }
            for key, state in states.items()
        },
        "budget_actual_units": usage.units if usage else None,
        "principal_lifecycle": principal,
        "sponsor_member_deleted": bool(members["sponsor"]),
        "initiator_member_deleted": bool(members["initiator"]),
        "narrowed_scopes": list(narrowed),
        "artifact_binding": _fingerprint(projection.binding),
        "artifact_without_scope_refused": scope_refused,
        "current_authority": authority,
    }


async def _source(storage) -> dict:
    from hecate.core.database import async_session_factory

    factory = async_session_factory
    facts = await _tenant(factory, storage)
    await _governed_facts(factory, facts)
    await _revoke(factory, facts)
    snapshot = await _snapshot(factory, facts)
    assert snapshot["succeeded_pending"] is False and snapshot["pending_reconciliation"] is True
    assert snapshot["principal_lifecycle"] == "revoked" and snapshot["artifact_without_scope_refused"]
    await storage.upload(
        FIXTURE_KEY,
        json.dumps(
            {
                "facts": {
                    key: {r: str(v) for r, v in val.items()} if key == "agents" else str(val)
                    for key, val in facts.items()
                }
            }
        ).encode(),
        "application/json",
    )
    return {"snapshot": snapshot}


async def _target(storage) -> dict:
    from hecate.core.composition.durable_platform import get_durable_suite
    from hecate.core.database import async_session_factory
    from hecate.ops.backup.reference import verify_dispatch_start

    await verify_dispatch_start()
    raw = json.loads(await storage.download(FIXTURE_KEY))
    facts = {key: (value if key == "agents" else uuid.UUID(value)) for key, value in raw["facts"].items()}
    facts["agents"] = {role: uuid.UUID(value) for role, value in raw["facts"]["agents"].items()}
    snapshot = await _snapshot(async_session_factory, facts)
    ledger = get_durable_suite().ledger
    redispatches = 0
    for key in (SUCCEEDED, PENDING):
        receipt = await asyncio.to_thread(ledger.claim, key)
        redispatches += bool(receipt.claimed)
    return {"snapshot": snapshot, "redispatch_attempts": 2, "redispatches": redispatches}


async def _probe(phase: str) -> None:
    from hecate.core.storage import LOGICAL_PRIMARY_DATA, create_object_storage

    storage = create_object_storage(LOGICAL_PRIMARY_DATA)
    result = await {"source": _source, "target": _target}[phase](storage)
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    asyncio.run(_probe(sys.argv[1]))
