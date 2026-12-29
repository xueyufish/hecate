"""A signed Runner wheel dispatches a committed Skill through the production Gateway."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import traceback
import uuid
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from hecate_durable.credential_guard import redact_plaintext_credentials
from hecate_durable.storage import SqlDurableStore
from hecate_durable.storage.lease import task_dispatch_lease_key
from hecate_durable.storage.models import ActionIntentRow, LeaseRow, LocalApprovalRow
from hecate_runner.artifact_signing import DEEPAGENTS_BACKEND_TYPE, DEEPAGENTS_COMPAT_VERSION, sign_manifest
from hecate_runner.managed import managed_run_ref, managed_task_ref
from hecate_runner.skill_dispatch import MANAGED_SKILL_INPUT_SCHEMA, MANAGED_SKILL_TOOL
from hecate_runtime.action_ledger import tool_arguments_digest
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url

from hecate.contracts.execution.identity import IdentityChain, WorkloadIdentity
from hecate.contracts.execution.references import deployment_ref, run_ref, task_ref
from hecate.core.composition.runtime_port_adapter import _ProductionRuntimePort
from hecate.core.config import settings
from hecate.core.storage import InMemoryObjectStorage
from hecate.execution import runner_skill
from hecate.execution.managed_channel import ManagedDeliveryService, issue_channel_credential_for
from hecate.execution.principal_registry import PrincipalRegistry
from hecate.execution.task_run_registry import TaskRunRegistry
from hecate.models.agent import AgentModel
from hecate.models.agent_deployment import AccessMode, AgentDeploymentModel, BackendType
from hecate.models.agent_principal import AgentPrincipalModel
from hecate.models.agent_version import AgentVersionModel
from hecate.models.gateway_target import GatewayTargetCreateSchema, GatewayTargetKind
from hecate.models.run import RunModel
from hecate.models.skill import ControllerSkillCatalogModel, SkillModel
from hecate.models.tool import ToolModel
from hecate.tools.gateway.targets import GatewayTargetService
from hecate.tools.skill.loader import SkillNotAdvertisedError
from hecate.tools.skill.package import archive_skill_package, parse_skill_package
from hecate.tools.skill.versioning import SkillVersionService
from hecate.tools.tool.registry import ToolRegistry
from tests.scenarios import test_sc08_deepagents_managed_chain as sc08

# These dependencies belong to the shared fixture, including when pytest
# resolves it in this module.
from tests.scenarios.test_sc08_deepagents_managed_chain import auth_context as auth_context
from tests.scenarios.test_sc08_deepagents_managed_chain import (
    isolated_worker_image as isolated_worker_image,
)
from tests.scenarios.test_sc08_deepagents_managed_chain import (
    runner_constraints as runner_constraints,
)
from tests.scenarios.test_sc08_deepagents_managed_chain import (
    sc08_stack as sc08_stack,
)
from tests.scenarios.test_sc08_deepagents_managed_chain import (
    wheel_dist as wheel_dist,
)
from tests.scenarios.tools import runner_harness
from tests.scenarios.tools.managed_platform import ADMIN, ISSUER, SECRET, WS, serve_over_tcp
from tests.test_tools.test_skill_package_governance import _zip

pytestmark = sc08.pytestmark
CONNECTOR = "managed_records__lookup"
APPROVED_ARGS = {"domain": "domain_a", "argv": ["approved"]}


def _sign(profile: Path) -> Path:
    path = profile / "agent-manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest.update(
        backend_type=DEEPAGENTS_BACKEND_TYPE,
        backend_compat_version=DEEPAGENTS_COMPAT_VERSION,
        publisher_ref="scenario-skill-publisher",
        signature_ref="signature.json",
    )
    path.write_text(json.dumps(manifest), encoding="utf-8")
    key = Ed25519PrivateKey.generate()
    envelope = sign_manifest(
        manifest,
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()),
        publisher_ref=manifest["publisher_ref"],
        key_id="scenario-key",
    )
    (profile / "signature.json").write_text(json.dumps(envelope), encoding="utf-8")
    trust = profile / "artifact-trust.json"
    trust.write_text(
        json.dumps(
            {
                "artifact_trust_version": "1",
                "publishers": {
                    manifest["publisher_ref"]: {
                        "keys": [
                            {
                                "key_id": "scenario-key",
                                "public_key": key.public_key()
                                .public_bytes(
                                    serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
                                )
                                .decode(),
                            }
                        ]
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    return trust


def _install_approval_audit(host_url: str) -> None:
    store = SqlDurableStore(host_url)
    try:
        with store.session_factory() as session:
            session.execute(
                text(
                    "CREATE TABLE IF NOT EXISTS test_skill_approval_audit "
                    "(approval_ref TEXT NOT NULL, invocation_id TEXT NOT NULL)"
                )
            )
            if session.get_bind().dialect.name == "postgresql":
                session.execute(
                    text(
                        "CREATE OR REPLACE FUNCTION test_skill_approval_audit_insert() RETURNS trigger "
                        "LANGUAGE plpgsql AS $$ BEGIN INSERT INTO test_skill_approval_audit "
                        "VALUES (NEW.approval_ref, NEW.consumed_by_invocation_id); RETURN NEW; END; $$"
                    )
                )
                session.execute(
                    text(
                        "CREATE OR REPLACE TRIGGER test_skill_approval_transition AFTER UPDATE "
                        "ON durable_local_approvals FOR EACH ROW WHEN "
                        "(OLD.consumed_by_invocation_id IS NULL AND NEW.consumed_by_invocation_id IS NOT NULL) "
                        "EXECUTE FUNCTION test_skill_approval_audit_insert()"
                    )
                )
            else:
                session.execute(
                    text(
                        "CREATE TRIGGER IF NOT EXISTS test_skill_approval_transition AFTER UPDATE "
                        "ON durable_local_approvals WHEN "
                        "OLD.consumed_by_invocation_id IS NULL AND NEW.consumed_by_invocation_id IS NOT NULL "
                        "BEGIN INSERT INTO test_skill_approval_audit "
                        "VALUES (NEW.approval_ref, NEW.consumed_by_invocation_id); END"
                    )
                )
            session.commit()
    finally:
        store.dispose()


def _approval_transitions(store: SqlDurableStore, approval_ref: str) -> list[str]:
    with store.session_factory() as session:
        return list(
            session.scalars(
                text("SELECT invocation_id FROM test_skill_approval_audit WHERE approval_ref = :approval_ref"),
                {"approval_ref": approval_ref},
            )
        )


def _record_failure_evidence(
    *,
    scenario: str,
    run_id: str,
    phase: str,
    database_type: str,
    approval_transitions: int | None,
    elapsed_seconds: float,
    exc: BaseException,
    sandbox_dispatches: int,
    sandbox_exit_codes: list[int],
    http_requests: int,
    model_tool_messages: int,
    worker_image: str,
    directory: Path | None = None,
) -> Path | None:
    """Persist redacted failure metadata without exposing protected payloads."""
    try:
        evidence = {
            "scenario": scenario,
            "run_id": run_id,
            "phase": phase,
            "database_type": database_type,
            "approval_transitions": approval_transitions,
            "elapsed_seconds": elapsed_seconds,
            "exception_type": type(exc).__name__,
            "frames": [
                {"file": Path(frame.filename).name, "line": frame.lineno, "function": frame.name}
                for frame in traceback.extract_tb(exc.__traceback__)
            ],
            "sandbox_dispatches": sandbox_dispatches,
            "sandbox_exit_codes": sandbox_exit_codes,
            "http_requests": http_requests,
            "model_tool_messages": model_tool_messages,
            "worker_image": worker_image,
        }

        def git_output(*args: str) -> bytes | None:
            try:
                completed = subprocess.run(["git", *args], capture_output=True, check=False, timeout=5)
                return completed.stdout if completed.returncode == 0 else None
            except (OSError, subprocess.TimeoutExpired):
                return None

        head = git_output("rev-parse", "HEAD")
        tree = git_output("rev-parse", "HEAD^{tree}")
        delta = git_output("diff", "--binary", "HEAD")
        evidence["head"] = head.decode("ascii").strip() if head else None
        evidence["head_tree"] = tree.decode("ascii").strip() if tree else None
        evidence["tracked_delta_sha256"] = hashlib.sha256(delta).hexdigest() if delta is not None else None
        target_dir = directory or (Path(".pytest_cache") / "managed-skill-failures")
        target_dir.mkdir(parents=True, exist_ok=True)
        path = target_dir / f"{scenario}-{run_id}.json"
        with path.open("x", encoding="utf-8") as output:
            json.dump(evidence, output, indent=2)
        return path
    except OSError:
        return None


def test_failure_evidence_redacts_secrets_and_preserves_distinct_runs(tmp_path: Path) -> None:
    """Failure diagnostics preserve distinct runs and omit secret exception text."""
    secret_payload = "postgresql://user:super-secret-pass@localhost/db fixture-private-token"
    try:
        raise AssertionError(secret_payload)
    except AssertionError as first_exc:
        first_path = _record_failure_evidence(
            scenario="controlled_failure",
            run_id="run-1",
            phase="observe_delivery",
            database_type="sqlite",
            approval_transitions=None,
            elapsed_seconds=1.25,
            exc=first_exc,
            sandbox_dispatches=1,
            sandbox_exit_codes=[0],
            http_requests=1,
            model_tool_messages=0,
            worker_image="sha256:test",
            directory=tmp_path,
        )
    try:
        raise TimeoutError(secret_payload)
    except TimeoutError as second_exc:
        second_path = _record_failure_evidence(
            scenario="controlled_failure",
            run_id="run-2",
            phase="approval_and_wake",
            database_type="postgresql",
            approval_transitions=0,
            elapsed_seconds=2.5,
            exc=second_exc,
            sandbox_dispatches=0,
            sandbox_exit_codes=[],
            http_requests=0,
            model_tool_messages=0,
            worker_image="sha256:test",
            directory=tmp_path,
        )

    assert first_path is not None and second_path is not None
    assert first_path != second_path
    assert first_path.is_file() and second_path.is_file()
    first_text = first_path.read_text(encoding="utf-8")
    second_text = second_path.read_text(encoding="utf-8")
    for text_body in (first_text, second_text):
        assert "super-secret-pass" not in text_body
        assert "fixture-private-token" not in text_body
        assert "postgresql://user:" not in text_body
    first_data = json.loads(first_text)
    second_data = json.loads(second_text)
    assert first_data["exception_type"] == "AssertionError"
    assert first_data["approval_transitions"] is None
    assert second_data["exception_type"] == "TimeoutError"
    assert second_data["approval_transitions"] == 0
    assert first_data["head"] and first_data["head_tree"] and first_data["tracked_delta_sha256"]


def test_approval_audit_distinguishes_zero_and_committed_transition(tmp_path: Path) -> None:
    """Approval audit trigger records zero before consumption and one on commit."""
    db_url = f"sqlite:///{(tmp_path / 'audit.db').as_posix()}"
    store = SqlDurableStore(db_url)
    try:
        LocalApprovalRow.metadata.create_all(store.engine)
        _install_approval_audit(db_url)
        with store.session_factory() as session:
            session.add(
                LocalApprovalRow(
                    approval_ref="appr-1",
                    principal_fingerprint="fp-1",
                    tool_name=MANAGED_SKILL_TOOL,
                    arguments_digest="digest-1",
                    issued_at=datetime.now(UTC).isoformat(),
                    decided_by="reviewer",
                    consumed_by_invocation_id=None,
                )
            )
            session.commit()
        assert _approval_transitions(store, "appr-1") == []
        with store.session_factory() as session:
            row = session.scalar(select(LocalApprovalRow).where(LocalApprovalRow.approval_ref == "appr-1"))
            assert row is not None
            row.consumed_by_invocation_id = "inv-1"
            session.commit()
        assert _approval_transitions(store, "appr-1") == ["inv-1"]
        with store.session_factory() as session:
            row = session.scalar(select(LocalApprovalRow).where(LocalApprovalRow.approval_ref == "appr-1"))
            assert row is not None
            row.consumed_by_invocation_id = "inv-1"
            session.commit()
        assert _approval_transitions(store, "appr-1") == ["inv-1"]
    finally:
        store.dispose()


async def _reply(writer: asyncio.StreamWriter, body: dict) -> None:
    payload = json.dumps(body).encode()
    writer.write(
        f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(payload)}\r\n"
        "Connection: close\r\n\r\n".encode()
        + payload
    )
    try:
        await writer.drain()
    finally:
        writer.close()
        await writer.wait_closed()


async def _seed_agent(
    db, endpoint: str, monkeypatch, *, fail_script: bool = False, stdout: str | None = None
) -> tuple[AgentModel, AgentDeploymentModel, dict, dict]:
    package = parse_skill_package(
        _zip(
            (
                "pkg-skill/SKILL.md",
                f"---\nname: pkg-skill\ndescription: Managed record lookup\nallowed-tools: {CONNECTOR}\n---\n"
                "Retrieve permitted eligibility.",
            ),
            (
                "pkg-skill/scripts/main.py",
                f"""
import json, os, socket, sys
from hecate_gateway import call
assert {{name for _, name in socket.if_nameindex()}} == {{'lo'}}
assert 'HECATE_TEST_HOST_SENTINEL' not in os.environ
assert sys.argv[1:] == ['approved']
result = call({CONNECTOR!r}, {{'record': sys.argv[1]}})
print(json.dumps(result) if {stdout!r} is None else {stdout!r})
raise SystemExit({3 if fail_script else 0})
""",
            ),
            root=False,
        )
    )
    storage = InMemoryObjectStorage()
    monkeypatch.setattr("hecate.tools.skill.versioning.create_object_storage", lambda _: storage)
    skill = SkillModel(
        name="pkg-skill",
        description="Managed record lookup",
        instructions="Retrieve permitted eligibility.",
        source="user",
        provider="user",
        workspace_id=WS,
        allowed_tools=[CONNECTOR],
        scripts=["scripts/main.py"],
    )
    db.add(skill)
    await db.flush()
    archive = await archive_skill_package(package, workspace_id=WS, skill_id=skill.id, storage=storage)
    version = await SkillVersionService(db).commit(skill.id, package=archive, package_manifest=package.members)
    script = {
        "skill_version": f"{skill.id}:{version['version']}",
        "package_sha256": package.sha256,
        "script": "pkg-skill/scripts/main.py",
    }
    agent = AgentModel(workspace_id=WS, name="Managed Skill reference agent")
    db.add(agent)
    await db.flush()
    target = await GatewayTargetService(db).create_target(
        GatewayTargetCreateSchema(
            name="managed_records",
            kind=GatewayTargetKind.REST,
            base_url=endpoint,
            workspace_id=WS,
            spec={"x-hecate-controlled": True},
        )
    )
    db.add(
        ToolModel(
            name=CONNECTOR,
            description="Read the allowed eligibility flag",
            source="rest",
            workspace_id=WS,
            target_id=target.id,
            parameters={
                "type": "object",
                "properties": {"record": {"type": "string"}},
                "required": ["record"],
                "x-gateway": {"method": "GET", "path": "/lookup/{record}", "path_params": ["record"]},
            },
        )
    )
    version = AgentVersionModel(
        agent_id=agent.id,
        workspace_id=WS,
        version=1,
        content_hash="a" * 64,
        config_snapshot={"skills": [skill.name], "tools": [MANAGED_SKILL_TOOL, CONNECTOR]},
        ref_manifest=[
            {
                "resource_type": "skill",
                "resource_id": skill.name,
                "skill_id": str(skill.id),
                "version": 1,
                "package_sha256": package.sha256,
            }
        ],
    )
    db.add(version)
    await db.flush()
    deployment = AgentDeploymentModel(
        agent_id=agent.id,
        agent_version_id=version.id,
        workspace_id=WS,
        backend_type=BackendType.BUILTIN,
        access_mode=AccessMode.IN_PROCESS,
        issuer_domain="hecate",
        capability_snapshot={},
        axes_harness="hecate",
        axes_environment="none",
        axes_tool_execution="hecate_gateway",
        is_default=True,
    )
    limits = {
        "max_grantable_scope": ["records:read"],
        "source_scopes": ["records:read"],
        "egress_policy": {"allowed_destinations": [endpoint]},
    }
    surface = {
        "scope_tool_patterns": {"records:read": [MANAGED_SKILL_TOOL, CONNECTOR]},
        "destination_arg_keys": ["destination"],
    }
    db.add_all(
        [
            deployment,
            AgentPrincipalModel(
                id=agent.id,
                agent_id=agent.id,
                workspace_id=WS,
                organization_id=WS,
                owner_user_id=ADMIN,
                extra_metadata={"task_authorization": {**limits, **surface}},
            ),
        ]
    )
    await db.flush()
    await PrincipalRegistry(db).replace_sponsor(agent.id, workspace_id=WS, sponsor_id=ADMIN, actor_id=ADMIN)
    await db.commit()
    monkeypatch.setattr(settings, "GATEWAY_NARROW_TOOLS", {str(WS): [CONNECTOR]})
    monkeypatch.setattr(
        settings,
        "GATEWAY_RESOURCE_GRANTS",
        {
            CONNECTOR: [
                {
                    "target_id": str(target.id),
                    "workspace_id": str(WS),
                    "destination": endpoint,
                    "operation": "GET /lookup/{record}",
                    "actor": str(ADMIN),
                    "agent_principal": str(agent.id),
                    "deployment_id": str(deployment.id),
                    "on_behalf_of": None,
                    "delegation_id": None,
                    "environment": "T0",
                    "arguments_digest": tool_arguments_digest({"record": "approved"}),
                    "action": "read",
                    "expires_at": (datetime.now(UTC) + timedelta(minutes=10)).isoformat(),
                    "release_fields": ["eligible"],
                }
            ]
        },
    )
    return agent, deployment, script, {"authorization_snapshot": limits, "authorization_surface": surface}


async def _deliver(db, agent, deployment, snapshot, enrollment) -> tuple[uuid.UUID, str]:
    chain = IdentityChain(
        initiator=str(ADMIN),
        principal_id=str(agent.id),
        workload=WorkloadIdentity(deployment_ref("hecate", str(deployment.id)), "hecate:managed"),
        audience="hecate:managed-channel",
    )
    registry = TaskRunRegistry(db)
    task = await registry.create_task(goal="Check the record", initiator_ref=chain.to_dict(), workspace_id=WS)
    run = await registry.create_run(
        task_id=task.id,
        workspace_id=WS,
        deployment_id=deployment.id,
        identity_chain=chain,
        backend_run_ref=run_ref("hecate", str(uuid.uuid4())),
    )
    run.execution_snapshot = {**run.execution_snapshot, **snapshot}
    delivery = await ManagedDeliveryService(db).queue_delivery(
        workspace_id=WS,
        enrollment_id=enrollment,
        delivery_id=uuid.uuid4(),
        task_ref=task_ref("hecate", str(task.id)).to_dict(),
        run_ref=run_ref("hecate", str(run.id)).to_dict(),
        input_payload={"input": {"prompt": "Look up the approved record."}},
    )
    await db.commit()
    return task.id, str(delivery.id)


@pytest.mark.parametrize(
    ("fault", "error"),
    [
        ("tool_missing", "frozen tool surface"),
        ("gateway_missing", "Gateway tools"),
        ("version", "manifest pin"),
        ("digest", "manifest pin"),
        ("script", "Task catalog"),
        ("deleted", "immutable AgentVersion"),
        ("wrong_agent", "immutable AgentVersion"),
        ("wrong_workspace", "immutable AgentVersion"),
        ("catalog_drift", "ownership mismatch"),
        ("legacy_with_catalog", None),
        ("legacy_without_catalog", "lost its Skill catalog"),
    ],
)
async def test_managed_skill_preserves_original_frozen_surface(sc08_stack, monkeypatch, fault, error):
    async with sc08_stack["session_factory"]() as db:
        agent, deployment, binding, authorization = await _seed_agent(db, "http://127.0.0.1:9", monkeypatch)
        chain = IdentityChain(
            initiator=str(ADMIN),
            principal_id=str(agent.id),
            workload=WorkloadIdentity(deployment_ref("hecate", str(deployment.id)), "hecate:managed"),
            audience="hecate:managed-channel",
        )
        registry = TaskRunRegistry(db)
        task = await registry.create_task(goal="Read the record", initiator_ref=chain.to_dict(), workspace_id=WS)
        run = await registry.create_run(
            task_id=task.id,
            workspace_id=WS,
            deployment_id=deployment.id,
            identity_chain=chain,
            backend_run_ref=run_ref("hecate", str(uuid.uuid4())),
        )
        arguments = {**binding, "argv": []}
        version = await db.get(AgentVersionModel, deployment.agent_version_id)
        if fault in {"catalog_drift", "legacy_with_catalog"}:
            await runner_skill._frozen_skill_surface(db, run, deployment, arguments)
        if fault in {"tool_missing", "gateway_missing"}:
            tools = [] if fault == "tool_missing" else [MANAGED_SKILL_TOOL]
            version.config_snapshot = {**version.config_snapshot, "tools": tools}
            run.execution_snapshot = {**run.execution_snapshot, "config_snapshot": version.config_snapshot}
        elif fault == "version":
            arguments["skill_version"] = arguments["skill_version"].rsplit(":", 1)[0] + ":2"
        elif fault == "digest":
            arguments["package_sha256"] = "d" * 64
        elif fault == "script":
            arguments["script"] = "pkg-skill/scripts/other.py"
        elif fault == "deleted":
            version.deleted = True
        elif fault == "wrong_agent":
            version.agent_id = uuid.uuid4()
        elif fault == "wrong_workspace":
            version.workspace_id = uuid.uuid4()
        elif fault == "catalog_drift":
            catalog = await db.scalar(
                select(ControllerSkillCatalogModel).where(ControllerSkillCatalogModel.task_id == task.id)
            )
            alternate_version = AgentVersionModel(
                agent_id=agent.id,
                workspace_id=WS,
                version=2,
                content_hash="b" * 64,
                config_snapshot=version.config_snapshot,
                ref_manifest=version.ref_manifest,
            )
            db.add(alternate_version)
            await db.flush()
            catalog.agent_version_id = alternate_version.id
            await db.flush()
        elif fault.startswith("legacy"):
            run.execution_snapshot = authorization
        # Ownership faults simulate corrupted reads without writing an invalid
        # FK to the fixture database. Other cases exercise real catalog rows.
        with db.no_autoflush:
            if error:
                with pytest.raises(
                    (PermissionError, runner_skill.SkillCatalogFreezeError, SkillNotAdvertisedError), match=error
                ):
                    await runner_skill._frozen_skill_surface(db, run, deployment, arguments)
            else:
                loader, _ = await runner_skill._frozen_skill_surface(db, run, deployment, arguments)
                assert (await loader.resolve_script_bundle(arguments)).version == binding["skill_version"]
        if fault == "catalog_drift":
            assert catalog.agent_version_id == alternate_version.id


@pytest.fixture
def controlled_image() -> None:
    docker = shutil.which("docker")
    if (
        docker is None
        or subprocess.run(
            [docker, "image", "inspect", "python:3.12-slim-bookworm"],
            capture_output=True,
            check=False,
            timeout=10,
        ).returncode
    ):
        pytest.skip("controlled Python image is unavailable")


@pytest.mark.parametrize(
    "fault",
    [
        "none",
        "restart",
        "first_release",
        "final_release",
        "takeover_first_release",
        "takeover_final_release",
        "schema_valid",
        "schema_decimal_valid",
        "schema_precision",
        "schema_duplicate",
        "schema_rejected",
        "schema_and_revoked",
        "schema_and_takeover",
        "shrink",
        "race",
        "version_drift",
        "unknown",
        "failed",
        "pre_dispatch",
    ],
)
async def test_signed_managed_runner_executes_frozen_skill_once(
    controlled_image,
    sc08_stack,
    isolated_worker_image,
    runner_constraints,
    wheel_dist,
    tmp_path,
    monkeypatch,
    caplog,
    record_property,
    fault,
) -> None:
    started_at = monotonic()
    run_id = uuid.uuid4().hex
    phase = "setup"
    database_type = "unknown"
    consumed_by = None
    revoke_before_recovery = fault == "restart"
    takeover_fault = fault in {"takeover_first_release", "takeover_final_release", "schema_and_takeover"}
    withheld = fault in {
        "first_release",
        "final_release",
        "shrink",
        "race",
        "schema_rejected",
        "schema_and_revoked",
        "schema_precision",
        "schema_duplicate",
    }
    refused = fault in {"pre_dispatch", "version_drift"}
    stops_without_result = takeover_fault or withheld or refused or fault in {"unknown", "failed"}
    caplog.set_level("INFO", logger="hecate.execution.runner_skill")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("HECATE_TEST_HOST_SENTINEL", "test-host-only")
    sessions = sc08_stack["session_factory"]
    monkeypatch.setattr("hecate.core.database.async_session_factory", sessions)
    tool_messages = []
    requests = []
    model_turns = []
    finish_model = asyncio.Event()

    sandbox_dispatches = []
    exits = []
    original_dispatch = ToolRegistry.execute_sandbox
    original_release = _ProductionRuntimePort.authorize_tool_receipt
    release_count = 0
    takeover_evidence = {}
    takeover = None

    async def authorize_release(self, name, args, context=None):
        nonlocal release_count, takeover
        if name == MANAGED_SKILL_TOOL:
            release_count += 1
            if (
                fault == "first_release"
                and release_count == 1
                or fault in {"final_release", "schema_and_revoked"}
                and release_count == 2
            ):
                monkeypatch.setattr(settings, "GATEWAY_RESOURCE_GRANTS", {})
            if fault == "shrink" and release_count == 2:
                narrowed = deepcopy(settings.GATEWAY_RESOURCE_GRANTS)
                narrowed[CONNECTOR][0]["release_fields"] = []
                monkeypatch.setattr(settings, "GATEWAY_RESOURCE_GRANTS", narrowed)
        released = await original_release(self, name, args, context)
        takeover_release = 1 if fault == "takeover_first_release" else 2
        if name == MANAGED_SKILL_TOOL and takeover_fault and release_count == takeover_release:
            assert released and exits == [0] and len(requests) == 1
            local_task = managed_task_ref(delivery_id)
            lease_key = task_dispatch_lease_key(local_task.issuer_domain, local_task.id)
            store = SqlDurableStore(host_url)
            try:
                with store.session_factory() as session:
                    prior = session.get(LeaseRow, lease_key)
                    intent = session.get(ActionIntentRow, invocation)
                    assert prior is not None and intent is not None and intent.active
                    holder, token = prior.holder, prior.fencing_token
                    takeover_evidence["claim_token"] = intent.claim_token
                assert store.leases.release(lease_key, holder, fencing_token=token)
                next_holder = holder if fault == "takeover_final_release" else "test-successor"
                takeover = store.leases.acquire(lease_key, next_holder, 120)
                assert takeover is not None and takeover.fencing_token > token
                takeover_evidence.update(original_token=token, new_token=takeover.fencing_token)
            finally:
                store.dispose()
        return released

    async def dispatch(self, name, args, context=None):
        if name == MANAGED_SKILL_TOOL:
            sandbox_dispatches.append(args["script"])
        result = await original_dispatch(self, name, args, context)
        if name == MANAGED_SKILL_TOOL:
            exits.append(result["exit_code"])
            if fault == "unknown":
                raise TimeoutError("test lost Sandbox completion")
        return result

    monkeypatch.setattr(_ProductionRuntimePort, "authorize_tool_receipt", authorize_release)
    monkeypatch.setattr(ToolRegistry, "execute_sandbox", dispatch)

    original_verify = runner_skill._LiveSkillAuthority.verify
    if fault == "pre_dispatch":

        async def revoke_then_verify(self):
            async with self.sessions() as session:
                principal = await session.get(AgentPrincipalModel, self.agent_id)
                principal.extra_metadata = {}
                await session.commit()
            await original_verify(self)

        monkeypatch.setattr(runner_skill._LiveSkillAuthority, "verify", revoke_then_verify)

    if fault == "race":
        watch_task = None
        end_watch = asyncio.Event()

        async def verify(self):
            if asyncio.current_task() is watch_task and end_watch.is_set():
                raise PermissionError("test authority lost when execution completed")
            await original_verify(self)

        class WaitForBoth:
            def __getattr__(self, name):
                return getattr(asyncio, name)

            async def wait(self, tasks, *, return_when):
                nonlocal watch_task
                assert return_when == asyncio.FIRST_COMPLETED
                execution, watch_task = tasks
                await execution
                assert exits == [0]
                end_watch.set()
                return await asyncio.wait(tasks)

        monkeypatch.setattr(runner_skill._LiveSkillAuthority, "verify", verify)
        monkeypatch.setattr(runner_skill, "asyncio", WaitForBoth())

    async def reference(reader, writer):
        data = await reader.readuntil(b"\r\n\r\n")
        requests.append(data.split(b"\r\n", 1)[0])
        await _reply(writer, {"eligible": True, "source_data": "fixture-private"})

    async def model(reader, writer):
        headers = (await reader.readuntil(b"\r\n\r\n")).decode("ascii")
        length = next(
            int(line.split(":", 1)[1]) for line in headers.splitlines() if line.lower().startswith("content-length:")
        )
        payload = json.loads(await reader.readexactly(length))
        model_turns.append(payload)
        tool_messages.extend(item for item in payload["messages"] if item.get("role") == "tool")
        if tool_messages:
            if revoke_before_recovery:
                await finish_model.wait()
            await _reply(writer, {"content": "Eligibility answered"})
        else:
            await _reply(
                writer,
                {
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "skill-proposal",
                            "type": "function",
                            "function": {"name": MANAGED_SKILL_TOOL, "arguments": json.dumps(APPROVED_ARGS)},
                        }
                    ],
                },
            )

    reference_socket = await asyncio.start_server(reference, "127.0.0.1", 0)
    model_socket = await asyncio.start_server(model, "127.0.0.1", 0)
    await sc08_stack["admit"]()
    platform, platform_task, base_url = await serve_over_tcp(sc08_stack["app"])
    runner = business = None
    try:
        async with reference_socket, model_socket:
            async with sessions() as db:
                agent, deployment, binding, snapshot = await _seed_agent(
                    db,
                    f"http://127.0.0.1:{reference_socket.sockets[0].getsockname()[1]}",
                    monkeypatch,
                    fail_script=fault == "failed",
                    stdout={
                        "schema_decimal_valid": '{"eligible": true, "amount": 0.29}',
                        "schema_precision": '{"eligible": true, "quantity": 1.0000000000000001}',
                        "schema_duplicate": '{"eligible": true, "quantity": "old", "quantity": 1}',
                    }.get(fault),
                )
            host_url = os.getenv("HECATE_TEST_MANAGED_SKILL_HOST_DATABASE") or (
                f"sqlite:///{(tmp_path / 'skill-host.db').as_posix()}"
            )
            database_type = make_url(host_url).get_backend_name()
            ledger_url = os.getenv("HECATE_TEST_MANAGED_SKILL_LEDGER_DATABASE") or host_url
            custom_offload = tmp_path / "custom-offload"
            offload_config = {"offload_dir": str(custom_offload)} if withheld or takeover_fault else {}

            def sign_profile(profile: Path) -> Path:
                if fault.startswith("schema_"):
                    config_path = profile / "runner.json"
                    config = json.loads(config_path.read_text(encoding="utf-8"))
                    schema = {"not": {}}
                    if fault == "schema_valid":
                        schema = {
                            "type": "object",
                            "required": ["eligible"],
                            "properties": {"eligible": {"type": "boolean"}},
                            "additionalProperties": False,
                        }
                    if fault == "schema_decimal_valid":
                        schema = {
                            "type": "object",
                            "required": ["eligible", "amount"],
                            "properties": {
                                "eligible": {"type": "boolean"},
                                "amount": {"type": "number", "multipleOf": 0.01},
                            },
                            "additionalProperties": False,
                        }
                    if fault in {"schema_precision", "schema_duplicate"}:
                        schema = {
                            "type": "object",
                            "required": ["eligible", "quantity"],
                            "properties": {
                                "eligible": {"type": "boolean"},
                                "quantity": {"type": "integer", "maximum": 1},
                            },
                            "additionalProperties": False,
                        }
                    config["tool_output_schemas"] = {MANAGED_SKILL_TOOL: schema}
                    config_path.write_text(json.dumps(config), encoding="utf-8")
                return _sign(profile)

            phase = "start_runner"
            runner, business, fallback_calls = await asyncio.to_thread(
                runner_harness.start_runner,
                tmp_path,
                durable=True,
                durable_database_url=host_url,
                tool_allowlist=[MANAGED_SKILL_TOOL],
                manifest_tools=[
                    {"name": MANAGED_SKILL_TOOL, "schema_ref": "schemas/skill.json", "permission": "approval_required"}
                ],
                tool_schemas={"schemas/skill.json": {**MANAGED_SKILL_INPUT_SCHEMA, "x-hecate-managed-skill": binding}},
                control_plane=sc08._control_plane(base_url),
                managed_secret=SECRET,
                dist_dir=wheel_dist,
                constraints_file=runner_constraints,
                model={
                    "backend": "endpoint",
                    "endpoint": f"http://127.0.0.1:{model_socket.sockets[0].getsockname()[1]}/invoke",
                },
                harness="deepagents",
                deepagents={
                    "isolated_worker_image": isolated_worker_image,
                    "offload_threshold_bytes": 1,
                    **offload_config,
                },
                sign_profile=sign_profile,
            )
            if ledger_url != host_url:
                reader = create_engine(ledger_url)
                try:
                    with reader.connect() as connection:
                        assert connection.scalar(text("SELECT current_user")) != make_url(host_url).username
                        assert connection.scalar(text("SELECT has_table_privilege('durable_action_intent', 'SELECT')"))
                        assert not connection.scalar(
                            text("SELECT has_table_privilege('durable_action_intent', 'UPDATE')")
                        )
                finally:
                    reader.dispose()
            enrollment = await sc08._wait_enrollment(sessions)
            monkeypatch.setenv("HECATE_MANAGED_SKILL_STORES", json.dumps({str(enrollment): ledger_url}))
            await sc08._opt_in(sessions, enrollment)
            async with sessions() as db:
                task_id, delivery_id = await _deliver(db, agent, deployment, snapshot, enrollment)
            waiting = await sc08._wait_local_waiting(sc08_stack, runner, delivery_id)
            assert requests == []
            wait = waiting["wait"]
            invocation = wait["contract_ref"]["invocation_id"]
            original_run = waiting["run"]
            token = issue_channel_credential_for(
                SECRET,
                issuer_domain=ISSUER,
                host_id=sc08._control_plane(base_url)["host_id"],
                workspace_id=WS,
                ttl_seconds=120,
            )
            local_run = managed_run_ref(delivery_id).to_dict()
            wire = {
                "version": 1,
                "local_task_ref": managed_task_ref(delivery_id).to_dict(),
                "local_run_ref": local_run,
                "origin_run_ref": local_run,
                "invocation_id": invocation,
                "config_fingerprint": "0" * 64,
            }
            async with httpx.AsyncClient(
                base_url=base_url, headers={"Authorization": "ManagedBearer " + json.dumps(token)}
            ) as client:
                pending = await client.post("/managed/host/skill-script", json=wire)
                assert pending.json() == {"status": "authorization"}
                wrong_task = {**wire, "local_task_ref": managed_task_ref(str(uuid.uuid4())).to_dict()}
                assert (await client.post("/managed/host/skill-script", json=wrong_task)).json() == {
                    "status": "authorization"
                }
                forged = await client.post("/managed/host/skill-script", json={**wire, "fencing_token": 1})
                assert forged.status_code == 422
            assert requests == []
            offload = custom_offload if offload_config else runner.profile_dir / "offload"
            offload.mkdir(parents=True, exist_ok=True)
            probe = offload / "fixture" / "known-copy.bin"
            probe.parent.mkdir()
            probe.write_bytes(b"detection probe")

            def offload_files():
                root = Path("\\\\?\\" + str(offload.resolve())) if os.name == "nt" else offload
                return {path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()}

            assert offload_files() == {"fixture/known-copy.bin"}
            probe.unlink()
            assert offload_files() == set()

            if fault == "version_drift":
                async with sessions() as db:
                    run = await db.scalar(select(RunModel).where(RunModel.task_id == task_id))
                    assert run is not None
                    frozen = AgentVersionModel(
                        agent_id=agent.id,
                        workspace_id=WS,
                        version=2,
                        content_hash="b" * 64,
                        config_snapshot={"skills": [], "tools": []},
                        ref_manifest=[],
                    )
                    db.add(frozen)
                    await db.flush()
                    run.execution_snapshot = {
                        **run.execution_snapshot,
                        "agent_version_id": str(frozen.id),
                        "config_snapshot": frozen.config_snapshot,
                        "ref_manifest": frozen.ref_manifest,
                    }
                    await db.commit()
            phase = "approval_and_wake"
            _install_approval_audit(host_url)
            approval = await asyncio.to_thread(
                runner.approve_wait, wait["wait_token"], f"approve-managed-skill-{delivery_id}"
            )
            if not revoke_before_recovery:
                runner = await asyncio.to_thread(runner.restart, kill_previous=True)
            result = await sc08._issue_wake(
                sc08_stack,
                task_id,
                command_id=f"wake-managed-skill-{delivery_id}",
                wait_token=wait["wait_token"],
                approval_ref=approval,
            )
            assert result.detail == "command persisted for managed host delivery"
            phase = "observe_delivery"
            if not stops_without_result:
                async with asyncio.timeout(45):
                    while not tool_messages:
                        state = await sc08._host_lifecycle_snapshot(runner, delivery_id)
                        assert state is None or state["lifecycle"] not in (
                            "failed",
                            "cancelled",
                            "reconciliation_required",
                        ), state
                        await asyncio.sleep(0.15)
                assert '"eligible": true' in tool_messages[-1]["content"]
                if fault == "schema_decimal_valid":
                    assert '"amount": 0.29' in tool_messages[-1]["content"]
                assert "fixture-private" not in json.dumps(tool_messages)
                assert "object_ref" not in tool_messages[-1]["content"]

            store = SqlDurableStore(host_url)
            try:
                local_task = managed_task_ref(delivery_id)
                if takeover_fault:
                    origin = managed_run_ref(delivery_id)
                    async with asyncio.timeout(45):
                        while True:
                            late = [
                                event.payload
                                for event in store.read_events(origin, limit=500).events
                                if (
                                    event.payload.get("event_type") == "late_outcome_rejected"
                                    and event.payload.get("action_key") == invocation
                                )
                            ]
                            if late:
                                break
                            await asyncio.sleep(0.05)
                    assert takeover is not None
                    expected_fences, _ = redact_plaintext_credentials(
                        {
                            "stale_dispatch_token": takeover_evidence["original_token"],
                            "current_claim_token": takeover_evidence["claim_token"],
                        }
                    )
                    for name, value in expected_fences.items():
                        assert late[-1][name] == value
                    assert late[-1]["outcome"] == "succeeded"
                    assert store.recovery(invocation).last_outcome is None
                    assert store.get_task_state(local_task).lifecycle_state.value == "running"
                    assert not tool_messages and offload_files() == set()
                    await asyncio.to_thread(runner.stop, kill=True)
                    assert store.leases.release(
                        takeover.lease_key, takeover.holder, fencing_token=takeover.fencing_token
                    )
                    runner = await asyncio.to_thread(runner.restart, kill_previous=True)
                    expected = "reconciliation_required"
                elif revoke_before_recovery:
                    earlier_model_calls = len(model_turns)
                    await asyncio.to_thread(runner.stop, kill=True)
                    monkeypatch.setattr(settings, "GATEWAY_RESOURCE_GRANTS", {})
                    lease_key = task_dispatch_lease_key(local_task.issuer_domain, local_task.id)
                    # Release only the dead worker's lease, with the exact fence.
                    with store.session_factory() as session:
                        prior = session.get(LeaseRow, lease_key)
                        assert prior is not None
                        holder, token = prior.holder, prior.fencing_token
                    assert store.leases.release(lease_key, holder, fencing_token=token)
                    runner = await asyncio.to_thread(runner.restart, kill_previous=True)
                    expected = "reconciliation_required"
                elif stops_without_result:
                    expected = "reconciliation_required"
                else:
                    expected = "succeeded"
                async with asyncio.timeout(45):
                    while True:
                        lifecycle = store.get_task_state(local_task).lifecycle_state.value
                        if lifecycle in {"succeeded", "reconciliation_required", "failed", "cancelled"}:
                            assert lifecycle == expected, (lifecycle, requests)
                            break
                        await asyncio.sleep(0.05)
                if revoke_before_recovery:
                    assert len(model_turns) == earlier_model_calls
                    assert requests == [b"GET /lookup/approved HTTP/1.1"]
                assert requests == ([] if refused else [b"GET /lookup/approved HTTP/1.1"])
                assert fallback_calls == []
                assert sandbox_dispatches == ([] if refused else [binding["script"]])
                assert exits == ([] if refused else [3 if fault == "failed" else 0])
                assert offload_files() == set()
                recovery = store.recovery(invocation)
                expected_action = (
                    "failed" if refused or fault == "failed" else "unknown" if fault == "unknown" else "succeeded"
                )
                if takeover_fault:
                    assert recovery.last_outcome is None
                else:
                    assert recovery.last_outcome.outcome.value == expected_action
                if withheld or takeover_fault:
                    assert not tool_messages
                    assert "fixture-private" not in caplog.text
                    assert '"eligible": true' not in caplog.text
                    runner_log = (runner.workdir / "runner.log").read_text(encoding="utf-8", errors="replace")
                    assert "fixture-private" not in runner_log
                    assert '"eligible": true' not in runner_log
                run = store.run_for_task(managed_task_ref(delivery_id))
                origin = managed_run_ref(delivery_id)
                assert origin.id == original_run
                assert run != origin
                (action,) = store.list_run_actions(origin)
                assert action["execution_id"] == invocation
                if not stops_without_result or withheld:
                    assert action["result_payload"] == {"status": "succeeded_withheld" if withheld else "ok"}
                if stops_without_result:
                    assert "fixture-private" not in json.dumps(action["result_payload"])
                    assert '"eligible": true' not in json.dumps(action["result_payload"])
                with store.session_factory() as session:
                    approval_row = session.scalar(
                        select(LocalApprovalRow).where(LocalApprovalRow.approval_ref == approval)
                    )
                    assert approval_row is not None
                    assert approval_row.consumed_by_invocation_id == invocation
                if fault in {"first_release", "schema_rejected"}:
                    await asyncio.to_thread(runner.stop, kill=True)
                    prior_model_turns = len(model_turns)
                    runner = await asyncio.to_thread(runner.restart, kill_previous=True)
                    assert (await sc08._host_lifecycle_snapshot(runner, delivery_id))["lifecycle"] == expected
                    assert len(model_turns) == prior_model_turns
                    assert exits == [0]
                    assert len(requests) == 1
                    assert offload_files() == set()
                phase = "verify_approval_transitions"
                consumed_by = _approval_transitions(store, approval)
                assert consumed_by == [invocation]
                if takeover_fault or fault.startswith("schema_"):
                    observation = {
                        **takeover_evidence,
                        "execution_id": invocation,
                        "sandbox_exit_codes": exits,
                        "downstream_requests": len(requests),
                        "authoritative_outcome": recovery.last_outcome.outcome.value if recovery.last_outcome else None,
                        "task_lifecycle": lifecycle,
                        "model_tool_messages": len(tool_messages),
                        "offload_files": len(offload_files()),
                        "approval_consumption_attempts": None,
                        "approval_binding_verified": consumed_by == [invocation],
                        "consumed_approvals": len(consumed_by),
                        "sandbox_dispatches": len(sandbox_dispatches),
                    }
                    record_property("managed_skill_observation", json.dumps(observation))
            finally:
                store.dispose()
    except Exception as exc:
        _record_failure_evidence(
            scenario=fault,
            run_id=run_id,
            phase=phase,
            database_type=database_type,
            approval_transitions=len(consumed_by) if consumed_by is not None else None,
            elapsed_seconds=monotonic() - started_at,
            exc=exc,
            sandbox_dispatches=len(sandbox_dispatches),
            sandbox_exit_codes=exits,
            http_requests=len(requests),
            model_tool_messages=len(tool_messages),
            worker_image=isolated_worker_image,
        )
        raise
    finally:
        finish_model.set()
        if runner is not None:
            runner.stop(kill=True)
        if business is not None:
            runner_harness.stop_business_api(business)
        platform.should_exit = True
        await platform_task
