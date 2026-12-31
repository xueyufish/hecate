"""Verify tenant budget and artifact isolation on the same real restored stack."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import uuid
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

import pytest

FIXTURE_KEY = "heca48-jc23/fixture.json"
AUDIT_IMAGE = "HECATE_M3_T5B1_JOINT_IMAGE"
SCOPE = "stock:read"
LIMIT = 0.07
TOKENS = {"north": 5, "south": 7}
# A hold released before the backup; its late unknown outcome is replayed after the restore.
LATE_KEY = "model-late-{}"
LATE_TOKENS = 2000
LATE_ACTUAL_TOKENS = 3
# Reservation attempts seeded before the backup (M3-T5b-1-R2): a retried logical
# call (released, then reserved again), an unknown hold, a settled figure and a
# revised one. Each carries the attempt identity the ledger minted, which must
# survive the restore so late evidence keeps landing on its own attempt.
RETRY_KEY = "model-retry-{}"
RETRY_FIRST, RETRY_SECOND, RETRY_LATE = 400, 300, 100
HOLD_KEY = "model-hold-{}"
HOLD_TOKENS, HOLD_ACTUAL = 200, 50
SETTLED_KEY = "model-settled-{}"
SETTLED_RESERVED, SETTLED_ACTUAL = 100, 60
REVISED_KEY = "model-revised-{}"
REVISED_RESERVED, REVISED_ESTIMATED, REVISED_ACTUAL, REVISED_FINAL = 100, 40, 25, 30
# Usage charged by the seeded attempts: 60 settled + 25 revised (the estimate was corrected down).
SEEDED_USAGE_TOKENS = SETTLED_ACTUAL + REVISED_ACTUAL
# Usage charged after the restore through the restored identities.
RESTORED_ATTEMPT_TOKENS = RETRY_LATE * 2 + HOLD_ACTUAL + (REVISED_FINAL - REVISED_ACTUAL)


def _attempt_keys(label: str) -> set[str]:
    return {RETRY_KEY.format(label), HOLD_KEY.format(label), SETTLED_KEY.format(label), REVISED_KEY.format(label)}


@pytest.mark.skipif(not os.getenv(AUDIT_IMAGE), reason="Requires a reference image with dev dependencies")
@pytest.mark.timeout(1200)
def test_concurrent_tenants_after_reference_restore(tmp_path):
    """Back up and restore PostgreSQL and MinIO, then overlap real tenant requests."""
    from scripts.m3_t5a_recovery import Project, private_env

    image = os.environ[AUDIT_IMAGE]
    source = Project("hecate-source-" + uuid.uuid4().hex, tmp_path / "source.env")
    exchange = tmp_path / "rehearsal"
    target = Project("hecate-restore-" + uuid.uuid4().hex, exchange / "target.env")
    root = Path(__file__).resolve().parents[2]
    source.fresh()
    target.fresh()
    private_env(source.env_file, mode="source", image=image, audit=True)

    def probe(project, phase):
        result = project.compose(
            "run",
            "--rm",
            "--no-deps",
            "-T",
            "--volume",
            f"{root / 'tests'}:/app/tests:ro",
            "maintenance",
            "python",
            "-m",
            "tests.scenarios.test_m3_t5b1_s02_recovery",
            phase,
            check=False,
        )
        if result.returncode:
            detail = result.stderr
            for line in project.env_file.read_text(encoding="utf-8").splitlines():
                name, value = line.split("=", 1)
                if name.endswith(("PASSWORD", "SECRET")):
                    detail = detail.replace(value, "[redacted]")
            pytest.fail(f"{phase} returned {result.returncode}: {detail.splitlines()[-30:]}")
        return json.loads(result.stdout.strip().splitlines()[-1])

    try:
        source.compose("up", "-d", "--wait", "--no-build", "hecate")
        source.compose("stop", "hecate")
        source.maintenance("python", "deploy/reference/seed.py")
        backed_up = probe(source, "source")
        result = subprocess.run(  # noqa: S603
            [
                sys.executable,
                str(root / "scripts/m3_t5a_recovery.py"),
                "--work-dir",
                str(exchange),
                "--source-project",
                source.name,
                "--source-env",
                str(source.env_file),
                "--target-project",
                target.name,
                "--image",
                image,
                "--audit",
                "--release",
                "--accept-unresolved",
            ],
            capture_output=True,
            text=True,
            timeout=950,
            check=False,
        )
        report = json.loads(result.stdout)
        assert result.returncode == 0, report
        assert report["backup"]["database_counts"] == report["restore"]["database_counts"]
        assert report["restore"]["reference_counts"]["artifact_objects"] == 3
        assert report["guard_before_restore"] == report["guard_after_restart"] == "process_exit_without_asgi_startup"
        assert report["released_startup"] == "healthy"
        target.compose("stop", "hecate")
        restored = probe(target, "target")
        assert restored["before"] == backed_up
        assert restored["provider_tokens"] == TOKENS
        assert restored["budget_denials"] == 2
        assert restored["scope_denials"] == 2
        assert restored["foreign_denials"] == 2
        from hecate.ops.budget_reservations import MODEL_TOKEN_UNIT_SCALE

        for label in TOKENS:
            late = restored["late_settlement"][label]
            assert late["headroom"] - late["after_hold"] == pytest.approx(LATE_TOKENS * MODEL_TOKEN_UNIT_SCALE)
            assert late["after_actual"] == pytest.approx(late["headroom"] - LATE_ACTUAL_TOKENS * MODEL_TOKEN_UNIT_SCALE)
            assert late["charged"] == pytest.approx(
                (10 + SEEDED_USAGE_TOKENS + TOKENS[label] + LATE_ACTUAL_TOKENS) * MODEL_TOKEN_UNIT_SCALE
            )
        # The attempt identities survived the backup and restore: every late or
        # replayed receipt landed on its own attempt, unbound evidence was refused
        # on the reopened key, and no identity crossed the tenant boundary.
        for attempts in restored["attempts"].values():
            assert attempts["identity_kept"] is True
            assert attempts["unbound_refused"] is True
            assert attempts["foreign_refused"] is True
            assert attempts["replays"] == ["idempotent_confirmed"] * 3
            assert attempts["retry"] == ["settled", "settled"]
            assert attempts["hold"] == "held_for_reconciliation"
            assert attempts["hold_settlement"] == "settled"
            assert attempts["revised"] == "revised"
            assert attempts["charged"] == pytest.approx(RESTORED_ATTEMPT_TOKENS * MODEL_TOKEN_UNIT_SCALE)
    finally:
        try:
            if target.env_file.is_file():
                target.compose("--profile", "*", "down", "--volumes", "--remove-orphans")
        finally:
            source.compose("--profile", "*", "down", "--volumes", "--remove-orphans")


async def _seed_tenant(factory, label):
    from hecate.models.agent import AgentModel
    from hecate.models.agent_deployment import AccessMode, AgentDeploymentModel, BackendType
    from hecate.models.agent_principal import AgentPrincipalModel
    from hecate.models.agent_version import AgentVersionModel
    from hecate.models.evidence import EvidenceModel
    from hecate.models.organization import OrganizationModel
    from hecate.models.quota import QuotaModel
    from hecate.models.tool import ToolModel
    from hecate.models.tool_policy import ToolPolicyModel
    from hecate.models.user import UserModel
    from hecate.models.workspace import WorkspaceModel
    from hecate.models.workspace_member import WorkspaceMemberModel, WorkspaceRole
    from hecate.tools.tool.builtin import BUILTIN_TOOL_DEFINITIONS

    owner, org, workspace, evidence = (uuid.uuid4() for _ in range(4))
    identity = {"owner": str(owner), "org": str(org), "workspace": str(workspace)}
    async with factory() as db:
        db.add(UserModel(id=owner, email=f"heca48-{label}@example.invalid", hashed_password=uuid.uuid4().hex))
        await db.flush()
        db.add(OrganizationModel(id=org, owner_id=owner, name=label, slug=org.hex))
        await db.flush()
        db.add(WorkspaceModel(id=workspace, org_id=org, name=label, slug=workspace.hex))
        await db.flush()
        db.add_all(
            [
                WorkspaceMemberModel(workspace_id=workspace, user_id=owner, role=WorkspaceRole.EDITOR),
                EvidenceModel(
                    id=evidence,
                    session_id=uuid.uuid4(),
                    workspace_id=workspace,
                    tool_name="stock",
                    normalized_content={"quantity": f"{label}-stock", "internal_note": f"{label}-private"},
                    raw_content=f"{label}-private",
                    provenance={"source_scopes": [SCOPE], "artifact_release_fields": ["quantity"]},
                ),
                QuotaModel(
                    name=f"{label} monthly",
                    resource_type="cost",
                    scope="workspace",
                    scope_id=workspace,
                    workspace_id=workspace,
                    limit_value=LIMIT,
                    window_type="monthly",
                ),
                ToolPolicyModel(workspace_id=workspace, tool_pattern="write_file", rule_action="allow"),
            ]
        )
        definition = BUILTIN_TOOL_DEFINITIONS["write_file"]
        db.add(
            ToolModel(
                workspace_id=workspace,
                name="write_file",
                description=definition["description"],
                parameters=definition["parameters"],
                source="builtin",
                risk_level=definition["risk_level"],
            )
        )

        for role in ("producer", "reader", "revoked"):
            tools = ["write_file"] if role == "producer" else []
            agent = AgentModel(
                workspace_id=workspace, name=f"{label}-{role}", tools=tools, model_config_db={"model": "stub"}
            )
            db.add(agent)
            await db.flush()
            version = AgentVersionModel(
                agent_id=agent.id,
                workspace_id=workspace,
                version=1,
                config_snapshot={"model": "stub", "tools": tools},
                content_hash="b" * 64,
            )
            db.add(version)
            await db.flush()
            db.add(
                AgentPrincipalModel(
                    id=agent.id,
                    agent_id=agent.id,
                    workspace_id=workspace,
                    organization_id=org,
                    owner_user_id=owner,
                    sponsor_bound_at=datetime.now(UTC),
                    extra_metadata={
                        "task_authorization": {
                            "max_grantable_scope": [SCOPE],
                            "source_scopes": [SCOPE] if role == "reader" else [],
                            "egress_policy": {},
                        }
                    },
                )
            )
            db.add(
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
                )
            )
            identity[role] = str(agent.id)
        await db.commit()

    return {
        **identity,
        "label": label,
        "reference": {"kind": "artifact", "issuer_domain": "hecate", "id": str(evidence)},
    }


def _chat(entry, tenant, role, prompt, refs=()):
    from hecate.enterprise.auth.token import create_access_token
    from hecate.models.workspace_member import WorkspaceRole

    owner, org, workspace = (uuid.UUID(tenant[key]) for key in ("owner", "org", "workspace"))
    token = create_access_token(owner, org, workspace, WorkspaceRole.EDITOR.value)
    return entry.client.post(
        f"/v1/agents/{tenant[role]}/chat/completions",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "max_tokens": 4096,
            "messages": [{"role": "user", "content": prompt}],
            "input_artifact_refs": list(refs),
        },
    )


async def _meter(factory, tenant):
    from sqlalchemy import select

    from hecate.models.quota import QuotaModel, QuotaReservationModel, QuotaUsageModel

    workspace = uuid.UUID(tenant["workspace"])
    async with factory() as db:
        rows = list(await db.scalars(select(QuotaReservationModel).where(QuotaReservationModel.scope_id == workspace)))
        usage, quota = (
            await db.execute(
                select(QuotaUsageModel, QuotaModel)
                .join(QuotaModel, QuotaModel.id == QuotaUsageModel.quota_id)
                .where(QuotaUsageModel.workspace_id == workspace)
            )
        ).one()
    assert quota.limit_value == LIMIT and quota.workspace_id == quota.scope_id == workspace
    for row in rows:
        assert row.invocation_key.startswith("model-") and row.resource_type == "cost"
        if row.settled:
            assert row.settled_usage_id == usage.id
    # A retried key owns several rows; the keyed view keeps one per key, and the
    # seeded attempts are read attempt by attempt through _attempt_facts.
    attempt_keys = _attempt_keys(tenant["label"])
    return (
        usage.id,
        usage.used_value,
        {row.invocation_key: row for row in rows if row.invocation_key not in attempt_keys},
    )


async def _seed_attempts(ledger, label: str) -> None:
    """Create one of every attempt shape the restore has to keep apart."""
    from hecate_governance.usage import ReleaseStatus, ReservationStatus, SettleStatus, UsageRecord, UsageStatus

    def record(key: str, units: int, status: UsageStatus, reservation_id: str | None = None) -> UsageRecord:
        return UsageRecord(key, units, status, reservation_id=reservation_id)

    retry = RETRY_KEY.format(label)
    first = await ledger.reserve(retry, RETRY_FIRST)
    assert first.status is ReservationStatus.RESERVED and first.reservation_id
    assert await ledger.release(retry) is ReleaseStatus.RELEASED
    second = await ledger.reserve(retry, RETRY_SECOND)
    assert second.status is ReservationStatus.RESERVED and second.reservation_id != first.reservation_id
    hold = HOLD_KEY.format(label)
    reserved = await ledger.reserve(hold, HOLD_TOKENS)
    assert reserved.status is ReservationStatus.RESERVED
    settled = await ledger.settle(record(hold, 0, UsageStatus.UNKNOWN, reserved.reservation_id))
    assert settled.status is SettleStatus.SETTLED
    closed = SETTLED_KEY.format(label)
    reserved = await ledger.reserve(closed, SETTLED_RESERVED)
    assert reserved.status is ReservationStatus.RESERVED
    settled = await ledger.settle(record(closed, SETTLED_ACTUAL, UsageStatus.ACTUAL, reserved.reservation_id))
    assert settled.status is SettleStatus.SETTLED
    revised = REVISED_KEY.format(label)
    reserved = await ledger.reserve(revised, REVISED_RESERVED)
    assert reserved.status is ReservationStatus.RESERVED
    estimated = await ledger.settle(record(revised, REVISED_ESTIMATED, UsageStatus.ESTIMATED, reserved.reservation_id))
    assert estimated.status is SettleStatus.SETTLED
    corrected = await ledger.settle(record(revised, REVISED_ACTUAL, UsageStatus.ACTUAL, reserved.reservation_id))
    assert corrected.status is SettleStatus.REVISED


async def _attempt_facts(factory, tenant) -> list[dict]:
    """A deterministic, JSON-safe view of every seeded attempt for the before/after comparison."""
    from hecate.ops.budget_reservations import MODEL_TOKEN_UNIT_SCALE, QuotaBudgetLedger

    label = tenant["label"]
    facts = []
    async with factory() as db:
        ledger = QuotaBudgetLedger(db, workspace_id=uuid.UUID(tenant["workspace"]), unit_scale=MODEL_TOKEN_UNIT_SCALE)
        for key in sorted(_attempt_keys(label)):
            for state in await ledger.attempt_states(key):
                facts.append(
                    {
                        "invocation_key": key,
                        "reservation_id": state["reservation_id"],
                        "released": state["released"],
                        "settled": state["settled"],
                        "unknown_hold": state["unknown_hold"],
                        "usage_status": state["usage_status"],
                        "units": state["units"],
                    }
                )
    return sorted(facts, key=lambda fact: (fact["invocation_key"], fact["reservation_id"]))


async def _seed(harness, storage, patch, entry):
    from hecate_governance.usage import ReleaseStatus, ReservationStatus

    from hecate.core.storage import LOGICAL_PRIMARY_DATA
    from hecate.execution.entry_service import read_artifact_projection
    from hecate.models.evidence import EvidenceModel
    from hecate.ops.budget_reservations import MODEL_TOKEN_UNIT_SCALE, QuotaBudgetLedger
    from hecate.tools.tool.builtin import BuiltInToolExecutor
    from tests.test_execution.test_unified_entry_cross_surface import RESULT, StubReportProvider

    factory = harness["session_factory"]
    tenants = {label: await _seed_tenant(factory, label) for label in TOKENS}

    async def write_report(self, args):
        reference = tenants[args["content"]]["reference"]
        return json.dumps({"message": RESULT, "declared_artifacts": [reference]})

    def respond(messages, tools):
        if any(message["role"] == "tool" for message in messages):
            return RESULT, None, None
        label = next(message["content"] for message in messages if message["role"] == "user")
        assert "write_file" in {tool["function"]["name"] for tool in tools}
        return None, "write_file", {"path": "stock.txt", "content": label}

    patch.setattr(BuiltInToolExecutor, "_write_file", write_report)
    patch.setattr(StubReportProvider, "_response", staticmethod(respond))
    backed_up = {}
    for label, tenant in tenants.items():
        result = await _chat(entry, tenant, "producer", label)
        assert result.status_code == 200 and RESULT in result.text
        reference = tenant["reference"]
        workspace = uuid.UUID(tenant["workspace"])
        key = f"{workspace}/artifacts/{reference['id']}"
        content = json.dumps({"quantity": f"{label}-stock"}).encode()
        await storage.upload(key, content, "application/json")
        async with factory() as db:
            evidence = await db.get(EvidenceModel, uuid.UUID(reference["id"]))
            evidence.provenance = {
                **evidence.provenance,
                "artifact_object": {
                    "storage": LOGICAL_PRIMARY_DATA,
                    "object_key": key,
                    "sha256": sha256(content).hexdigest(),
                },
            }
            await db.commit()
            projected = await read_artifact_projection(db, workspace, [reference], [SCOPE])
            # A hold released before the backup (proven unexecuted at the time)
            # must survive the restore as released, then accept a late outcome.
            ledger = QuotaBudgetLedger(db, workspace_id=workspace, unit_scale=MODEL_TOKEN_UNIT_SCALE)
            assert (await ledger.reserve(LATE_KEY.format(label), LATE_TOKENS)).status is ReservationStatus.RESERVED
            assert await ledger.release(LATE_KEY.format(label)) is ReleaseStatus.RELEASED
            await _seed_attempts(ledger, label)
            await db.commit()
        usage_id, used, reservations = await _meter(factory, tenant)
        settled = sorted(key for key, row in reservations.items() if row.settled)
        assert len(settled) == 2 and used == pytest.approx((10 + SEEDED_USAGE_TOKENS) * MODEL_TOKEN_UNIT_SCALE)
        backed_up[label] = {
            "binding": projected.binding,
            "usage_id": str(usage_id),
            "used": used,
            "settled": settled,
            "released": sorted(key for key, row in reservations.items() if row.released),
            "attempts": await _attempt_facts(factory, tenant),
        }
        assert backed_up[label]["released"] == [LATE_KEY.format(label)]
        tenant["object_key"] = key

    await storage.upload(
        FIXTURE_KEY, json.dumps({"tenants": tenants, "before": backed_up}).encode(), "application/json"
    )
    return backed_up


async def _after_restore(harness, storage, patch, entry):
    from hecate_governance.usage import ReleaseStatus, SettleStatus, UsageRecord, UsageStatus

    from hecate.execution.entry_service import read_artifact_projection
    from hecate.ops.budget_reservations import MODEL_TOKEN_UNIT_SCALE, QuotaBudgetLedger
    from tests.test_execution.test_unified_entry_cross_surface import StubReportProvider

    factory = harness["session_factory"]
    state = json.loads(await storage.download(FIXTURE_KEY))
    tenants, before = state["tenants"], state["before"]
    reached = {label: asyncio.Event() for label in tenants}
    release = asyncio.Event()
    observed = {}
    baseline = {}

    for label, tenant in tenants.items():
        assert json.loads(await storage.download(tenant["object_key"])) == {"quantity": f"{label}-stock"}
        async with factory() as db:
            projected = await read_artifact_projection(
                db, uuid.UUID(tenant["workspace"]), [tenant["reference"]], [SCOPE]
            )
        usage_id, used, reservations = await _meter(factory, tenant)
        settled = sorted(key for key, row in reservations.items() if row.settled)
        released = sorted(key for key, row in reservations.items() if row.released)
        assert all(row.settled or row.released for row in reservations.values())
        assert all(not reservations[key].unknown_hold for key in released)
        baseline[label] = {
            "binding": projected.binding,
            "usage_id": str(usage_id),
            "used": used,
            "settled": settled,
            "released": released,
            "attempts": await _attempt_facts(factory, tenant),
        }
    assert before == baseline

    original_chat = StubReportProvider.chat
    original_stream = StubReportProvider.chat_stream

    def respond(messages, tools):
        return "Restored authorized stock", None, None

    async def provider_usage(messages):
        label = next(message["content"] for message in messages if message["role"] == "user")
        assert label in tenants and label not in observed
        _, _, reservations = await _meter(factory, tenants[label])
        [invocation] = [key for key, row in reservations.items() if not row.settled and not row.released]
        payload = json.dumps(messages)
        assert f"{label}-stock" in payload
        assert all(f"{tenant}-private" not in payload for tenant in tenants)
        assert all(f"{tenant}-stock" not in payload for tenant in tenants if tenant != label)
        observed[label] = invocation
        reached[label].set()
        await asyncio.wait_for(release.wait(), 40)
        tokens = TOKENS[label]
        return {"prompt_tokens": tokens - 2, "completion_tokens": 2, "total_tokens": tokens}

    async def chat(self, **kwargs):
        usage = await provider_usage(kwargs["messages"])
        result = await original_chat(self, **kwargs)
        result.usage = usage
        return result

    async def stream(self, **kwargs):
        usage = await provider_usage(kwargs["messages"])
        async for delta in original_stream(self, **kwargs):
            yield {**delta, "usage": usage} if delta.get("usage") else delta

    patch.setattr(StubReportProvider, "_response", staticmethod(respond))
    patch.setattr(StubReportProvider, "chat", chat)
    patch.setattr(StubReportProvider, "chat_stream", stream)

    async def winner(label, tenant):
        response = await _chat(entry, tenant, "reader", label, [tenant["reference"]])
        assert response.status_code == 200 and "Restored authorized stock" in response.text, (
            response.status_code,
            response.text[:500],
        )

    async with asyncio.TaskGroup() as tasks:
        for label, tenant in tenants.items():
            tasks.create_task(winner(label, tenant))
        try:
            await asyncio.wait_for(asyncio.gather(*(event.wait() for event in reached.values())), 30)
            competing, revoked, foreign = await asyncio.wait_for(
                asyncio.gather(
                    asyncio.gather(
                        *(
                            _chat(entry, tenant, "reader", "competing", [tenant["reference"]])
                            for tenant in tenants.values()
                        )
                    ),
                    asyncio.gather(
                        *(
                            _chat(entry, tenant, "revoked", "revoked", [tenant["reference"]])
                            for tenant in tenants.values()
                        )
                    ),
                    asyncio.gather(
                        *(
                            _chat(entry, tenant, "reader", "foreign", [other["reference"]])
                            for label, tenant in tenants.items()
                            for other_label, other in tenants.items()
                            if label != other_label
                        )
                    ),
                ),
                25,
            )
            assert all("budget_exhausted" in response.text for response in competing)
            assert all(
                response.status_code == 409 and "artifact_binding_unverified" in response.text
                for response in [*revoked, *foreign]
            )
        finally:
            release.set()

    for label, tenant in tenants.items():
        usage_id, used, reservations = await _meter(factory, tenant)
        expected = TOKENS[label] * MODEL_TOKEN_UNIT_SCALE
        assert str(usage_id) == before[label]["usage_id"]
        assert set(reservations) == {*before[label]["settled"], *before[label]["released"], observed[label]}
        assert used - before[label]["used"] == pytest.approx(expected)
        actual = reservations[observed[label]]
        assert actual.settled and not actual.unknown_hold and actual.usage_status == "actual"
        assert actual.settled_units == pytest.approx(expected)

    # The hold released before the backup accepts its late unknown outcome on the
    # restored stack: the hold returns and binds budget, a plain release cannot
    # free it, and one trusted figure closes it exactly once.
    late = {}
    for label, tenant in tenants.items():
        workspace = uuid.UUID(tenant["workspace"])
        key = LATE_KEY.format(label)
        async with factory() as db:
            ledger = QuotaBudgetLedger(db, workspace_id=workspace, unit_scale=MODEL_TOKEN_UNIT_SCALE)
            restored = await ledger.reservation_state(key)
            assert restored["released"] and not restored["unknown_hold"] and restored["usage_status"] is None
            headroom = await ledger.remaining()
            outcome = await ledger.settle(UsageRecord(key, 0, UsageStatus.UNKNOWN, "late after restore"))
            await db.commit()
            assert outcome.status is SettleStatus.SETTLED
        held = await _late_state(factory, tenant, key)
        assert (held["released"], held["unknown_hold"], held["usage_status"]) == (False, True, "unknown")
        after_hold = await _late_remaining(factory, tenant)
        assert headroom - after_hold == pytest.approx(LATE_TOKENS * MODEL_TOKEN_UNIT_SCALE)
        async with factory() as db:
            ledger = QuotaBudgetLedger(db, workspace_id=workspace, unit_scale=MODEL_TOKEN_UNIT_SCALE)
            assert await ledger.release(key) is ReleaseStatus.HELD_FOR_RECONCILIATION
            final = UsageRecord(key, LATE_ACTUAL_TOKENS, UsageStatus.ACTUAL)
            assert (await ledger.settle(final)).status is SettleStatus.SETTLED
            await db.commit()
        async with factory() as db:
            ledger = QuotaBudgetLedger(db, workspace_id=workspace, unit_scale=MODEL_TOKEN_UNIT_SCALE)
            assert (await ledger.settle(final)).status is SettleStatus.IDEMPOTENT_CONFIRMED
            await db.commit()
        usage_id, used, reservations = await _meter(factory, tenant)
        assert str(usage_id) == before[label]["usage_id"]
        closed = reservations[key]
        assert closed.settled and not closed.unknown_hold and closed.usage_status == "actual"
        assert closed.settled_units == pytest.approx(LATE_ACTUAL_TOKENS * MODEL_TOKEN_UNIT_SCALE)
        late[label] = {
            "headroom": headroom,
            "after_hold": after_hold,
            "after_actual": await _late_remaining(factory, tenant),
            "charged": used,
        }

    attempts = {
        label: await _verify_attempts_restored(factory, before, label, tenant) for label, tenant in tenants.items()
    }
    return {
        "before": baseline,
        "provider_tokens": TOKENS,
        "budget_denials": len(competing),
        "scope_denials": len(revoked),
        "foreign_denials": len(foreign),
        "late_settlement": late,
        "attempts": attempts,
    }


async def _verify_attempts_restored(factory, before, label: str, tenant) -> dict:
    """Settle the restored attempts through their restored identities and prove each stayed apart."""
    from hecate_governance.usage import SettleStatus, UsageRecord, UsageStatus

    from hecate.ops.budget_reservations import MODEL_TOKEN_UNIT_SCALE, QuotaBudgetLedger

    workspace = uuid.UUID(tenant["workspace"])
    facts = before[label]["attempts"]
    identity_kept = await _attempt_facts(factory, tenant) == facts
    assert identity_kept, "the restore kept every attempt row and identity"
    by_key: dict[str, list[dict]] = {}
    for fact in facts:
        by_key.setdefault(fact["invocation_key"], []).append(fact)
    retry = RETRY_KEY.format(label)
    first = next(fact for fact in by_key[retry] if fact["released"])
    second = next(fact for fact in by_key[retry] if not fact["released"])
    [hold] = by_key[HOLD_KEY.format(label)]
    [closed] = by_key[SETTLED_KEY.format(label)]
    [revised] = by_key[REVISED_KEY.format(label)]
    other_label = next(name for name in TOKENS if name != label)
    foreign = next(
        fact["reservation_id"]
        for fact in before[other_label]["attempts"]
        if fact["invocation_key"] == RETRY_KEY.format(other_label) and not fact["released"]
    )
    replays: list[str] = []

    def record(key: str, units: int, status: UsageStatus, reservation_id: str) -> UsageRecord:
        return UsageRecord(key, units, status, reservation_id=reservation_id)

    _, used_before, _ = await _meter(factory, tenant)
    async with factory() as db:
        ledger = QuotaBudgetLedger(db, workspace_id=workspace, unit_scale=MODEL_TOKEN_UNIT_SCALE)
        unbound = await ledger.settle(UsageRecord(retry, RETRY_LATE, UsageStatus.ACTUAL))
        foreign_outcome = await ledger.settle(record(retry, RETRY_LATE, UsageStatus.ACTUAL, foreign))
        retry_outcomes = [
            (await ledger.settle(record(retry, RETRY_LATE, UsageStatus.ACTUAL, first["reservation_id"]))).status,
            (await ledger.settle(record(retry, RETRY_LATE, UsageStatus.ACTUAL, second["reservation_id"]))).status,
        ]
        replays.append(
            (await ledger.settle(record(retry, RETRY_LATE, UsageStatus.ACTUAL, first["reservation_id"]))).status.value
        )
        hold_release = await ledger.release(HOLD_KEY.format(label))
        hold_outcome = (
            await ledger.settle(record(HOLD_KEY.format(label), HOLD_ACTUAL, UsageStatus.ACTUAL, hold["reservation_id"]))
        ).status
        replays.append(
            (
                await ledger.settle(
                    record(SETTLED_KEY.format(label), SETTLED_ACTUAL, UsageStatus.ACTUAL, closed["reservation_id"])
                )
            ).status.value
        )
        replays.append(
            (
                await ledger.settle(
                    record(REVISED_KEY.format(label), REVISED_ACTUAL, UsageStatus.ACTUAL, revised["reservation_id"])
                )
            ).status.value
        )
        revised_outcome = (
            await ledger.settle(
                record(REVISED_KEY.format(label), REVISED_FINAL, UsageStatus.ACTUAL, revised["reservation_id"])
            )
        ).status
        await db.commit()
    _, used_after, _ = await _meter(factory, tenant)
    after = await _attempt_facts(factory, tenant)
    assert all(fact["settled"] for fact in after), after
    assert all(not (fact["released"] and fact["unknown_hold"]) for fact in after), after
    return {
        "identity_kept": identity_kept,
        "unbound_refused": unbound.status is SettleStatus.CONFLICT,
        "foreign_refused": foreign_outcome.status is SettleStatus.CONFLICT,
        "retry": [outcome.value for outcome in retry_outcomes],
        "hold": hold_release.value,
        "hold_settlement": hold_outcome.value,
        "replays": sorted(replays),
        "revised": revised_outcome.value,
        "charged": used_after - used_before,
    }


def _late_ledger(tenant, db):
    from hecate.ops.budget_reservations import MODEL_TOKEN_UNIT_SCALE, QuotaBudgetLedger

    return QuotaBudgetLedger(db, workspace_id=uuid.UUID(tenant["workspace"]), unit_scale=MODEL_TOKEN_UNIT_SCALE)


async def _late_state(factory, tenant, key: str) -> dict:
    async with factory() as db:
        return await _late_ledger(tenant, db).reservation_state(key)


async def _late_remaining(factory, tenant) -> float:
    async with factory() as db:
        return await _late_ledger(tenant, db).remaining()


async def _probe(phase):
    from hecate.core.composition.durable_platform import get_durable_suite
    from hecate.core.config import settings
    from hecate.core.database import async_session_factory
    from hecate.core.storage import LOGICAL_PRIMARY_DATA, create_object_storage
    from hecate.ops.backup.reference import verify_dispatch_start
    from tests.test_execution.test_unified_entry_cross_surface import report_entry_context

    if phase == "target":
        await verify_dispatch_start()
    harness = {"session_factory": async_session_factory, "store": get_durable_suite().store}
    storage = create_object_storage(LOGICAL_PRIMARY_DATA)
    action = {"source": _seed, "target": _after_restore}[phase]
    with pytest.MonkeyPatch.context() as patch:
        async with report_entry_context(harness, patch, seed_producer=False) as entry:
            patch.setattr(settings, "DEEPAGENTS_HARNESS_ENABLED", False)
            patch.setattr(settings, "QUOTA_ENABLED", True)
            return await action(harness, storage, patch, entry)


if __name__ == "__main__":
    print(json.dumps(asyncio.run(_probe(sys.argv[1]))))
