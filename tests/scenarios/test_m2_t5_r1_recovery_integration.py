"""Validate shared Artifact delivery across the public reference recovery rehearsal."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

FIXTURE_KEY = "heca47-joint/fixture.json"


@pytest.mark.skipif(
    not os.getenv("HECATE_M2_T5_R1_JOINT_IMAGE"), reason="Requires a built reference image with dev dependencies"
)
@pytest.mark.timeout(1200)
def test_joint_artifact_recovery(tmp_path):
    """Exercise the production entries against the database and objects restored by M3-T5a."""
    from ipaddress import IPv4Network, ip_network

    image = os.environ["HECATE_M2_T5_R1_JOINT_IMAGE"]
    source_env = tmp_path / "source.env"
    exchange = tmp_path / "rehearsal"
    target_env = exchange / "target.env"
    source = "hecate-source-" + uuid.uuid4().hex
    target = "hecate-restore-" + uuid.uuid4().hex
    root = Path(__file__).resolve().parents[2]
    tests = f"{root / 'tests'}:/app/tests:ro"

    def docker(*args, check=True):
        result = subprocess.run(  # noqa: S603, S607
            ["docker", *args],
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        if check:
            assert result.returncode == 0, f"Docker {args[0]} returned {result.returncode}"
        return result

    networks = docker("network", "ls", "--quiet").stdout.split()
    subnets = docker("network", "inspect", "--format", "{{range .IPAM.Config}}{{println .Subnet}}{{end}}", *networks)
    occupied = [ip_network(value) for value in subnets.stdout.split()]
    start = uuid.uuid4().bytes[0]
    candidates = (IPv4Network(f"10.241.{(start + offset) % 256}.0/24") for offset in range(256))
    subnet = next(candidate for candidate in candidates if not any(candidate.overlaps(item) for item in occupied))
    for project in (source, target):
        label = f"label=com.docker.compose.project={project}"
        assert not docker("ps", "--all", "--quiet", "--filter", label).stdout
        assert not docker("volume", "ls", "--quiet", "--filter", label).stdout
        assert not docker("network", "ls", "--quiet", "--filter", label).stdout
    source_settings = {
        "REFERENCE_DB_PASSWORD": uuid.uuid4().hex,
        "REFERENCE_MINIO_USER": "hecate" + uuid.uuid4().hex,
        "REFERENCE_MINIO_PASSWORD": uuid.uuid4().hex,
        "REFERENCE_JWT_SECRET": uuid.uuid4().hex + uuid.uuid4().hex,
        "REFERENCE_AUDIT_ARCHIVE": "true",
        "REFERENCE_HTTP_PORT": "0",
        "REFERENCE_NETWORK_SUBNET": str(subnet),
        "HECATE_REFERENCE_MODE": "source",
        "HECATE_REFERENCE_IMAGE": image,
    }
    with source_env.open("x", encoding="utf-8") as file:
        file.writelines(f"{key}={value}\n" for key, value in source_settings.items())

    def compose(project, *args, check=True):
        env_file = source_env if project == source else target_env
        return docker(
            "compose",
            "--project-name",
            project,
            "--env-file",
            str(env_file),
            "-f",
            str(root / "deploy/reference/compose.yml"),
            *args,
            check=check,
        )

    def credentials(env_file):
        for line in env_file.read_text(encoding="utf-8").splitlines():
            key, value = line.split("=", 1)
            if key.endswith(("PASSWORD", "SECRET")):
                yield value

    def probe(project, phase):
        result = compose(
            project,
            "run",
            "--rm",
            "--no-deps",
            "-T",
            "--volume",
            tests,
            "maintenance",
            "python",
            "-m",
            "tests.scenarios.test_m2_t5_r1_recovery_integration",
            phase,
            check=False,
        )
        diagnostic = result.stderr
        for value in credentials(source_env if project == source else target_env):
            diagnostic = diagnostic.replace(value, "[redacted]")
        diagnostic = diagnostic.replace("s02-private-original", "[redacted]")
        assert result.returncode == 0, (
            f"{phase} probe failed with exit {result.returncode}: {diagnostic.splitlines()[-12:]}"
        )
        return json.loads(result.stdout.strip().splitlines()[-1])

    try:
        compose(source, "up", "-d", "--wait", "--no-build", "hecate")
        compose(source, "stop", "hecate")
        compose(source, "run", "--rm", "--no-deps", "-T", "maintenance", "python", "deploy/reference/seed.py")
        seeded = probe(source, "source")
        result = subprocess.run(  # noqa: S603
            [
                sys.executable,
                str(root / "scripts/m3_t5a_recovery.py"),
                "--work-dir",
                str(exchange),
                "--source-project",
                source,
                "--source-env",
                str(source_env),
                "--target-project",
                target,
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
        assert report["restore"]["reference_counts"] == {"artifact_objects": 2, "offload_pairs": 1, "skill_packages": 1}
        assert report["backup"]["database_counts"] == report["restore"]["database_counts"]
        assert report["guard_before_restore"] == report["guard_after_restart"] == "process_exit_without_asgi_startup"
        assert report["released_startup"] == "healthy"
        assert "s02-private-original" not in result.stdout
        for env in (source_env, target_env):
            assert all(value not in result.stdout and value not in result.stderr for value in credentials(env))
        compose(target, "stop", "hecate")
        observed = compose(
            target, "run", "--rm", "--no-deps", "-T", "maintenance", "python", "deploy/reference/dispatch_probe.py"
        )
        dispatch = json.loads(observed.stdout.strip().splitlines()[-1])
        assert dispatch["fresh_dispatch"] == 1 and dispatch["duplicate_dispatches"] == 0
        assert dispatch["pending_reconciliation"] and dispatch["freeze_preserved"]
        assert not dispatch["approval_reconsumed"]
        restored = probe(target, "target")
        assert restored["binding"] == seeded["binding"]
        assert restored["tenant_reads_refused"] == 2
        assert restored["write_http_calls"] == 1
        assert restored["revoked_http_calls"] == 0
        assert restored["offload_refusals"] == 6
    finally:
        try:
            if target_env.is_file():
                compose(target, "--profile", "*", "down", "--volumes", "--remove-orphans")
        finally:
            compose(source, "--profile", "*", "down", "--volumes", "--remove-orphans")


async def _source(harness, storage, patch):
    from sqlalchemy import select

    from hecate.core.storage import LOGICAL_PRIMARY_DATA
    from hecate.execution.entry_service import read_artifact_projection
    from hecate.models.evidence import EvidenceModel
    from hecate.models.organization import OrganizationModel
    from hecate.models.user import UserModel
    from hecate.models.workspace import WorkspaceModel
    from hecate.models.workspace_member import WorkspaceMemberModel, WorkspaceRole
    from tests.test_execution import test_m2_t5_r1_artifact_transport as s02
    from tests.test_execution.test_agent_child_run import _add_agent
    from tests.test_execution.test_unified_entry_cross_surface import ORG, OWNER, WS, report_entry_context

    async with harness["session_factory"]() as db:
        db.add(UserModel(id=OWNER, email="s02-owner@example.invalid", hashed_password=uuid.uuid4().hex))
        await db.flush()
        db.add(OrganizationModel(id=ORG, owner_id=OWNER, name="S02 synthetic", slug=ORG.hex))
        await db.flush()
        db.add(WorkspaceModel(id=WS, org_id=ORG, name="S02 synthetic", slug=WS.hex))
        await db.flush()
        db.add(WorkspaceMemberModel(workspace_id=WS, user_id=OWNER, role=WorkspaceRole.EDITOR))
        await db.commit()
    harness["agent_id"] = await _add_agent(harness, "S02 source producer")
    async with report_entry_context(harness, patch) as entry:
        reference, _ = await s02.artifact_sample.__wrapped__(harness, entry, patch)
        await s02._chat_produce(harness, entry, reference)
        reader_id = await s02._reader(harness, "S02 recovered reader")
        initial_reads = s02.model_requests.__wrapped__(harness, patch)
        response = await entry.client.post(
            f"/v1/agents/{reader_id}/chat/completions",
            json={"messages": s02._messages(s02.READ), "input_artifact_refs": [reference]},
        )
        assert response.status_code == 200 and s02.SELECTED in response.text
        s02._assert_projection(initial_reads, reference)
        revoked_id = await s02._reader(harness, "S02 revoked before backup")
        await s02._revoke_read_scope(harness, revoked_id)
    object_key = f"{WS}/artifacts/{reference['id']}"
    object_body = json.dumps({"quantity": s02.SELECTED}).encode()
    await storage.upload(object_key, object_body, "application/json")
    from hashlib import sha256

    async with harness["session_factory"]() as db:
        evidence = (await db.scalars(select(EvidenceModel).where(EvidenceModel.id == uuid.UUID(reference["id"])))).one()
        evidence.provenance = {
            **evidence.provenance,
            "artifact_object": {
                "storage": LOGICAL_PRIMARY_DATA,
                "object_key": object_key,
                "sha256": sha256(object_body).hexdigest(),
            },
        }
        await db.commit()
        projection = await read_artifact_projection(db, WS, [reference], ["stock:read"])
    state = {
        "reference": reference,
        "reader_id": str(reader_id),
        "revoked_id": str(revoked_id),
        "binding": projection.binding,
    }
    await storage.upload(FIXTURE_KEY, json.dumps(state).encode(), "application/json")
    return {"binding": projection.binding}


async def _check_offload(db, storage, workspace_id):
    from hecate_deepagents.offload import OffloadAccessDeniedError, OffloadIntegrityError, OffloadUnavailableError
    from sqlalchemy import select

    from hecate.core.composition.deepagents import build_run_offload_read_tool
    from hecate.core.storage.base import ObjectNotFoundError
    from hecate.models.evidence import EvidenceModel

    demo = (await db.scalars(select(EvidenceModel).where(EvidenceModel.tool_name == "synthetic"))).one()
    key = demo.normalized_content["result"]["object_ref"]
    _, owner, task, run, _ = key.split("/")
    assert owner == str(demo.workspace_id) and owner != str(workspace_id)

    async def scopes():
        return ["synthetic:read"]

    async def revoked():
        return []

    def reader(workspace, grant, *, run_id=run):
        return build_run_offload_read_tool(
            storage, workspace_id=workspace, task_id=task, run_id=run_id, resolve_scopes=grant
        )

    args = {"reference": {"object_ref": key}}
    tool = reader(owner, scopes)
    result = await tool.execute("read_offloaded_result", args)
    assert json.loads(result["content"]) == {"message": "synthetic offload"}
    with pytest.raises(OffloadAccessDeniedError):
        await reader(str(workspace_id), scopes).execute("read_offloaded_result", args)
    with pytest.raises(OffloadAccessDeniedError):
        await reader(owner, scopes, run_id=str(uuid.uuid4())).execute("read_offloaded_result", args)
    with pytest.raises(OffloadAccessDeniedError):
        await reader(owner, revoked).execute("read_offloaded_result", args)
    clean = await storage.download(key)
    try:
        await storage.upload(key, clean + b"invalid")
        with pytest.raises(OffloadIntegrityError):
            await tool.execute("read_offloaded_result", args)
    finally:
        await storage.upload(key, clean, "application/json")
    for object_key, error in ((key, OffloadUnavailableError), (key + ".meta.json", ObjectNotFoundError)):
        body = await storage.download(object_key)
        try:
            await storage.delete(object_key)
            with pytest.raises(error):
                await tool.execute("read_offloaded_result", args)
        finally:
            await storage.upload(object_key, body, "application/json")
    return demo.workspace_id


async def _target(harness, storage, patch):
    from sqlalchemy import select

    from hecate.contracts.execution.durable import TaskLifecycleState
    from hecate.execution.entry_service import ArtifactInputError, read_artifact_projection
    from hecate.execution.task_control import TaskControlNotFoundError, task_ref_of
    from hecate.models.agent_version import AgentVersionModel
    from hecate.ops.backup.reference import verify_dispatch_start
    from tests.scenarios.test_controller_rest_write_account import (
        ACCOUNT_A,
        TOOL,
        _declaration,
        _receivers,
        _register_crm,
    )
    from tests.test_execution import test_m2_t5_r1_artifact_transport as s02
    from tests.test_execution.test_agent_child_run import _service_of, _worker_of
    from tests.test_execution.test_unified_entry_cross_surface import WS, StubReportProvider, report_entry_context

    await verify_dispatch_start()
    state = json.loads(await storage.download(FIXTURE_KEY))
    reference = state["reference"]
    revoked_id = uuid.UUID(state["revoked_id"])
    reader_id = uuid.UUID(state["reader_id"])
    async with harness["session_factory"]() as db:
        projection = await read_artifact_projection(
            db, WS, [reference], ["stock:read"], expected_binding=state["binding"]
        )
        foreign = await _check_offload(db, storage, WS)
        with pytest.raises(ArtifactInputError):
            await read_artifact_projection(db, foreign, [reference], ["stock:read"])
    async with report_entry_context(harness, patch, seed_producer=False) as entry:
        patch.setattr(s02.settings, "DEEPAGENTS_HARNESS_ENABLED", False)
        model_calls = []

        def respond(messages, tools):
            s02._assert_projection(messages, reference)
            assert s02.RAW not in json.dumps(messages)
            model_calls.append(messages)
            if (
                tools
                and any(tool["function"]["name"] == TOOL for tool in tools)
                and not any(message.get("role") == "tool" for message in messages)
            ):
                values = next(
                    json.loads(message["content"])["artifact_fields"]
                    for message in messages
                    if str(message.get("content")).startswith('{"artifact_fields"')
                )
                return None, TOOL, {"account_id": ACCOUNT_A, "note": values[0]["quantity"]}
            return "authorized quantity", None, None

        patch.setattr(StubReportProvider, "_response", staticmethod(respond))
        parameters = {"messages": s02._messages(s02.READ), "input_artifact_refs": [reference]}
        chat = await entry.client.post(f"/v1/agents/{reader_id}/chat/completions", json=parameters)
        assert chat.status_code == 200 and model_calls
        calls_after_chat = len(model_calls)
        denied = await entry.client.post(f"/v1/agents/{revoked_id}/chat/completions", json=parameters)
        assert denied.status_code == 409 and "artifact_binding_unverified" in denied.text
        denied_rest = await entry.client.post(
            "/api/tasks", json={"agent_id": str(revoked_id), "goal": "Denied recovery read", "input": parameters}
        )
        assert denied_rest.status_code == 422
        assert len(model_calls) == calls_after_chat
        async with _receivers("accept") as (receiver,):
            async with harness["session_factory"]() as db:
                crm = await _register_crm(db, receiver, workspace_id=WS)
                version = (
                    await db.scalars(select(AgentVersionModel).where(AgentVersionModel.agent_id == reader_id))
                ).one()
                version.config_snapshot = {
                    **version.config_snapshot,
                    "tools": [TOOL],
                    "rest_write": _declaration(receiver, crm),
                }
                await db.commit()
            body = {
                "agent_id": str(reader_id),
                "goal": "Recovered authorized write",
                "input": {**parameters, "controller_loop": True},
            }
            write = await entry.client.post("/api/tasks", json=body)
            assert write.status_code == 201
            task = task_ref_of(write.json()["task_id"])
            assert await _worker_of(harness).dispatch_once(task)
            assert harness["store"].get_task_state(task).lifecycle_state is TaskLifecycleState.SUCCEEDED
            assert len(receiver.requests) == 1 and json.loads(receiver.requests[0]["body"]) == {"note": s02.SELECTED}
            run_id = uuid.UUID(harness["store"].run_for_task(task).id)
            async with harness["session_factory"]() as db:
                service = _service_of(harness, db)
                visible = await service.list_run_actions(WS, run_id)
                assert len(visible["actions"]) == 1 and s02.RAW not in json.dumps(visible)
                with pytest.raises(TaskControlNotFoundError):
                    await service.list_run_actions(foreign, run_id)
            pending = await entry.client.post("/api/tasks", json=body)
            assert pending.status_code == 201
            await s02._revoke_read_scope(harness, reader_id)
            calls_after_write = len(model_calls)
            task = task_ref_of(pending.json()["task_id"])
            assert await _worker_of(harness).dispatch_once(task)
            assert harness["store"].get_task_state(task).lifecycle_state is TaskLifecycleState.FAILED
            assert len(receiver.requests) == 1 and len(model_calls) == calls_after_write
    return {
        "binding": projection.binding,
        "tenant_reads_refused": 2,
        "write_http_calls": 1,
        "revoked_http_calls": 0,
        "offload_refusals": 6,
    }


async def _probe(phase):
    from hecate.core.composition.durable_platform import get_durable_suite
    from hecate.core.database import async_session_factory
    from hecate.core.storage import LOGICAL_PRIMARY_DATA, create_object_storage

    suite = get_durable_suite()
    harness = {"session_factory": async_session_factory, "store": suite.store}
    storage = create_object_storage(LOGICAL_PRIMARY_DATA)
    action = {"source": _source, "target": _target}[phase]
    with pytest.MonkeyPatch.context() as patch:
        result = await action(harness, storage, patch)
    print(json.dumps(result))


if __name__ == "__main__":
    asyncio.run(_probe(sys.argv[1]))
