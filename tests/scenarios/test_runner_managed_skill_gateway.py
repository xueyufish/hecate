"""A signed Runner wheel dispatches a committed Skill through the production Gateway."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from hecate_durable.storage import SqlDurableStore
from hecate_durable.storage.lease import task_dispatch_lease_key
from hecate_durable.storage.models import LeaseRow
from hecate_runner.artifact_signing import DEEPAGENTS_BACKEND_TYPE, DEEPAGENTS_COMPAT_VERSION, sign_manifest
from hecate_runner.managed import managed_run_ref, managed_task_ref
from hecate_runner.skill_dispatch import MANAGED_SKILL_INPUT_SCHEMA, MANAGED_SKILL_TOOL
from hecate_runtime.action_ledger import tool_arguments_digest

from hecate.contracts.execution.identity import IdentityChain, WorkloadIdentity
from hecate.contracts.execution.references import deployment_ref, run_ref, task_ref
from hecate.core.config import settings
from hecate.core.storage import InMemoryObjectStorage
from hecate.execution.managed_channel import ManagedDeliveryService, issue_channel_credential_for
from hecate.execution.task_run_registry import TaskRunRegistry
from hecate.models.agent import AgentModel
from hecate.models.agent_deployment import AccessMode, AgentDeploymentModel, BackendType
from hecate.models.agent_principal import AgentPrincipalModel
from hecate.models.agent_version import AgentVersionModel
from hecate.models.gateway_target import GatewayTargetCreateSchema, GatewayTargetKind
from hecate.models.skill import SkillModel
from hecate.models.tool import ToolModel
from hecate.tools.gateway.targets import GatewayTargetService
from hecate.tools.skill.package import archive_skill_package, parse_skill_package
from hecate.tools.skill.versioning import SkillVersionService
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


async def _seed_agent(db, endpoint: str, monkeypatch) -> tuple[AgentModel, AgentDeploymentModel, dict, dict]:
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
print(json.dumps(call({CONNECTOR!r}, {{'record': sys.argv[1]}})))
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
    run.execution_snapshot = snapshot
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


@pytest.mark.parametrize("revoke_before_recovery", [False, True])
async def test_signed_managed_runner_executes_frozen_skill_once(
    controlled_image,
    sc08_stack,
    isolated_worker_image,
    runner_constraints,
    wheel_dist,
    tmp_path,
    monkeypatch,
    caplog,
    revoke_before_recovery,
) -> None:
    caplog.set_level("INFO", logger="hecate.execution.runner_skill")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("HECATE_TEST_HOST_SENTINEL", "test-host-only")
    sessions = sc08_stack["session_factory"]
    monkeypatch.setattr("hecate.core.database.async_session_factory", sessions)
    tool_messages = []
    requests = []
    model_turns = []
    finish_model = asyncio.Event()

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
                    db, f"http://127.0.0.1:{reference_socket.sockets[0].getsockname()[1]}", monkeypatch
                )
            host_url = os.getenv("HECATE_TEST_MANAGED_SKILL_HOST_DATABASE") or (
                f"sqlite:///{(tmp_path / 'skill-host.db').as_posix()}"
            )
            ledger_url = os.getenv("HECATE_TEST_MANAGED_SKILL_LEDGER_DATABASE") or host_url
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
                deepagents={"isolated_worker_image": isolated_worker_image, "offload_threshold_bytes": 1},
                sign_profile=_sign,
            )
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
            approval = await asyncio.to_thread(runner.approve_wait, wait["wait_token"], "approve-managed-skill")
            if not revoke_before_recovery:
                runner = await asyncio.to_thread(runner.restart, kill_previous=True)
            result = await sc08._issue_wake(
                sc08_stack,
                task_id,
                command_id="wake-managed-skill",
                wait_token=wait["wait_token"],
                approval_ref=approval,
            )
            assert result.detail == "command persisted for managed host delivery"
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
            assert "fixture-private" not in json.dumps(tool_messages)
            assert requests == [b"GET /lookup/approved HTTP/1.1"]
            assert fallback_calls == []

            store = SqlDurableStore(host_url)
            try:
                local_task = managed_task_ref(delivery_id)
                if revoke_before_recovery:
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
                else:
                    expected = "succeeded"
                async with asyncio.timeout(20):
                    while store.get_task_state(local_task).lifecycle_state.value != expected:
                        await asyncio.sleep(0.05)
                if revoke_before_recovery:
                    assert len(model_turns) == earlier_model_calls
                    assert requests == [b"GET /lookup/approved HTTP/1.1"]
                assert not any((runner.profile_dir / "offload").rglob("*.json"))
                recovery = store.recovery(invocation)
                assert recovery.last_outcome.outcome.value == "succeeded"
                run = store.run_for_task(managed_task_ref(delivery_id))
                origin = managed_run_ref(delivery_id)
                assert origin.id == original_run
                assert run != origin
                (action,) = store.list_run_actions(origin)
                assert action["execution_id"] == invocation
                assert action["result_payload"] == {"status": "ok"}
            finally:
                store.dispose()
    finally:
        finish_model.set()
        if runner is not None:
            runner.stop(kill=True)
        if business is not None:
            runner_harness.stop_business_api(business)
        platform.should_exit = True
        await platform_task
