"""Exercise package import, freezing and Rule of Two at their real entry points."""

from __future__ import annotations

import asyncio
import io
import os
import shutil
import stat
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from zipfile import ZipFile, ZipInfo

import pytest
from hecate_governance.action import tool_arguments_digest
from hecate_runtime.ports import RuntimePort
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.contracts.execution.request import TaskAuthorizationSnapshot
from hecate.core.auth_context import AuthContext
from hecate.core.composition.governance import build_platform_governance
from hecate.core.composition.runtime_port_adapter import create_runtime_port
from hecate.core.config import settings
from hecate.core.storage import InMemoryObjectStorage, S3ObjectStorage
from hecate.execution.skill_catalog import (
    ControllerSkillLoader,
    freeze_controller_skill_catalog,
    validate_skill_dispatch,
)
from hecate.execution.task_authorization import TaskAuthorizationSurface
from hecate.models.agent import AgentModel
from hecate.models.agent_version import AgentPublicationModel, AgentVersionModel
from hecate.models.gateway_target import GatewayTargetCreateSchema, GatewayTargetKind
from hecate.models.skill import SkillModel
from hecate.models.task import TaskModel
from hecate.models.tool import ToolModel
from hecate.models.workspace import WorkspaceModel
from hecate.models.workspace_member import WorkspaceRole
from hecate.tools.gateway.targets import GatewayTargetService
from hecate.tools.skill.governance import CONFIDENTIAL, EGRESS, Capability, SkillGovernanceError
from hecate.tools.skill.loader import SkillLoader, SkillNotAdvertisedError, SkillPinResolutionError
from hecate.tools.skill.package import SkillPackageError, parse_skill_package
from hecate.tools.skill.script_execution import SkillScriptExecutor
from hecate.tools.skill.versioning import SkillPackageDigestError, SkillVersionService
from hecate.tools.tool.builtin import BuiltInToolExecutor
from hecate.tools.tool.registry import ToolRegistry
from tests.conftest import test_session_factory as session_factory

_MD = "---\nname: pkg-skill\ndescription: Catalog summary\n---\nPrivate instruction body"


def _zip(*members: tuple[str | ZipInfo, str], root: bool = True) -> bytes:
    stream = io.BytesIO()
    with ZipFile(stream, "w") as archive:
        if root:
            archive.writestr("pkg-skill/SKILL.md", _MD)
        for name, content in members:
            archive.writestr(name, content)
    return stream.getvalue()


@pytest.fixture
async def auth_context(db_session: AsyncSession, default_org, test_user_id: uuid.UUID) -> AuthContext:
    """Use an ordinary tenant, distinct from the shared bundled Skill namespace."""
    workspace = WorkspaceModel(org_id=default_org.id, name="Skill package tenant", slug="skill-package-tenant")
    db_session.add(workspace)
    await db_session.flush()
    return AuthContext(
        user_id=test_user_id,
        org_id=default_org.id,
        workspace_id=workspace.id,
        role=WorkspaceRole.ADMIN,
        auth_method="jwt",
        api_key_scope=None,
    )


@pytest.fixture
def storage(monkeypatch: pytest.MonkeyPatch):
    endpoint = os.getenv("HECATE_M2T5_TEST_MINIO")
    adapter = (
        S3ObjectStorage(
            endpoint=endpoint,
            access_key=os.environ["HECATE_M2T5_TEST_MINIO_USER"],
            secret_key=os.environ["HECATE_M2T5_TEST_MINIO_PASSWORD"],
            bucket="skill-packages",
            ensure_bucket=True,
        )
        if endpoint
        else InMemoryObjectStorage()
    )
    monkeypatch.setattr("hecate.tools.skill.package.create_object_storage", lambda _: adapter)
    monkeypatch.setattr("hecate.tools.skill.versioning.create_object_storage", lambda _: adapter)
    return adapter


async def _import(client: AsyncClient, body: bytes, *, skill_id: str | None = None):
    return await client.post(
        "/api/skills/import",
        params={"skill_id": skill_id} if skill_id is not None else None,
        files={"file": ("package.zip", body, "application/zip")},
    )


@pytest.mark.parametrize("path", ["pkg-skill/assets/../oops", "pkg-skill/assets/CON.txt", "/pkg-skill/assets/a"])
def test_invalid_paths(path: str) -> None:
    with pytest.raises(SkillPackageError, match="unsafe|unsupported"):
        parse_skill_package(_zip((path, "bad")))


def test_links_case_collisions_and_incomplete_packages() -> None:
    link = ZipInfo("pkg-skill/scripts/link.py")
    link.create_system = 3
    link.external_attr = (stat.S_IFLNK | 0o777) << 16
    with pytest.raises(SkillPackageError, match="unsafe"):
        parse_skill_package(_zip((link, "target")))
    with pytest.raises(SkillPackageError, match="colliding"):
        parse_skill_package(_zip(("pkg-skill/assets/A", "1"), ("pkg-skill/assets/a", "2")))
    with pytest.raises(SkillPackageError, match="missing SKILL.md"):
        parse_skill_package(_zip(("pkg-skill/assets/a", "1"), root=False))


async def test_import_replacement_rollback_and_cross_workspace(
    client: AsyncClient,
    db_session: AsyncSession,
    storage,
) -> None:
    first = _zip(("pkg-skill/scripts/main.py", "print(1)"), ("pkg-skill/references/guide.md", "first"))
    second = _zip(("pkg-skill/scripts/main.py", "print(2)"), ("pkg-skill/references/guide.md", "second"))
    assert parse_skill_package(first).sha256 != parse_skill_package(second).sha256
    response = await _import(client, first)
    assert response.status_code == 201, response.text
    skill_id = uuid.UUID(response.json()["id"])
    skill = await db_session.get(SkillModel, skill_id)
    assert skill is not None
    workspace_id = skill.workspace_id
    assert (await _import(client, second, skill_id=str(skill_id))).status_code == 201
    versions = SkillVersionService(db_session)
    v1 = await versions.get_version(skill_id, 1, include_snapshot=True)
    v2 = await versions.get_version(skill_id, 2, include_snapshot=True)
    assert v1["content_hash"] == v2["content_hash"]
    assert v1["package_sha256"] != v2["package_sha256"]
    restored = await versions.rollback_to_version(skill_id, 1)
    assert restored["package_sha256"] == v1["package_sha256"]
    assert await versions.resolve_package(skill_id, 3, workspace_id=workspace_id) == first
    assert await versions.resolve_package(skill_id, 2, workspace_id=workspace_id) == second
    with pytest.raises(LookupError):
        await versions.resolve_package(skill_id, 2, workspace_id=uuid.uuid4())
    await storage.upload(v1["package_object_key"], b"invalid")
    with pytest.raises(SkillPackageDigestError):
        await versions.resolve_package(skill_id, 3, workspace_id=workspace_id)


class StubSkillSandbox:
    """Verify the consumer call boundary without starting any interpreter."""

    def __init__(self) -> None:
        self.calls: list[Any] = []

    async def tool_execute_sandbox(self, name: str, args: dict[str, Any], context: dict[str, Any]) -> dict[str, int]:
        self.calls.append((name, args, context))
        return {"exit_code": 0}


async def test_script_executor_uses_frozen_binding_and_requires_isolation(
    client: AsyncClient,
    db_session: AsyncSession,
    storage,
) -> None:
    body = _zip(("pkg-skill/scripts/main.py", "print(1)"))
    response = await _import(client, body)
    assert response.status_code == 201, response.text
    skill_id = uuid.UUID(response.json()["id"])
    skill = await db_session.get(SkillModel, skill_id)
    assert skill is not None
    stub = StubSkillSandbox()
    port = cast(RuntimePort, stub)
    executor = SkillScriptExecutor(db_session, port, isolation_available=lambda: False, bundle_factory=SimpleNamespace)
    kwargs = {
        "workspace_id": skill.workspace_id,
        "skill_id": skill_id,
        "version": 1,
        "package_sha256": parse_skill_package(body).sha256,
        "script": "scripts/main.py",
        "argv": ["summary"],
        "task_ref": "task",
        "run_ref": "run",
        "action_ref": "action",
        "effective_capabilities": Capability.NONE,
    }
    with pytest.raises(SkillGovernanceError, match="Sandbox is unavailable"):
        await executor.execute(**kwargs)
    executor = SkillScriptExecutor(db_session, port, isolation_available=lambda: True, bundle_factory=SimpleNamespace)
    with pytest.raises(SkillGovernanceError, match="workspace"):
        await executor.execute(**{**kwargs, "workspace_id": uuid.uuid4()})
    with pytest.raises(SkillGovernanceError, match="Rule of Two"):
        await executor.execute(**{**kwargs, "effective_capabilities": CONFIDENTIAL | EGRESS})
    with pytest.raises(SkillPackageDigestError):
        await executor.execute(**{**kwargs, "package_sha256": "0" * 64})
    with pytest.raises(SkillPackageError, match="packaged Python"):
        await executor.execute(**{**kwargs, "script": "scripts/absent.py"})
    assert stub.calls == []
    assert await executor.execute(**kwargs) == {"exit_code": 0}
    [(name, args, context)] = stub.calls
    assert name == "execute_skill_script"
    assert args["script"] == "pkg-skill/scripts/main.py"
    assert args["package_sha256"] == kwargs["package_sha256"]
    assert context["_approved_skill_bundle"].archive == body
    assert context["invocation_id"] == "action"


async def test_progressive_loading_and_dynamic_rule_of_two(
    client: AsyncClient,
    db_session: AsyncSession,
    storage,
) -> None:
    response = await _import(client, _zip(("pkg-skill/scripts/main.py", "print('sandbox only')")))
    assert response.status_code == 201, response.text
    skill = await db_session.get(SkillModel, uuid.UUID(response.json()["id"]))
    assert skill is not None
    skill.auto_load = True
    agent_response = await client.post(
        "/api/agents", json={"name": "load package", "model_config": {"model": "gpt-4o"}, "skills": ["pkg-skill"]}
    )
    assert agent_response.status_code == 201, agent_response.text
    agent_id = uuid.UUID(agent_response.json()["id"])
    loader = SkillLoader(db_session, progressive=True)
    catalog = await loader.format_skills(agent_id, skill.workspace_id)
    assert "Catalog summary" in catalog
    assert "Private instruction body" not in catalog
    assert "sandbox only" not in catalog
    assert "Private instruction body" in await loader.load_skill_content("pkg-skill", agent_id, skill.workspace_id)
    agent = await db_session.get(AgentModel, agent_id)
    assert agent is not None
    agent.tools = ["write_file", "recall"]
    await db_session.flush()
    with pytest.raises(SkillNotAdvertisedError, match="Rule of Two"):
        await loader.load_skill_content("pkg-skill", agent_id, skill.workspace_id)


async def test_commit_and_force_publish_hard_block(client: AsyncClient, db_session: AsyncSession) -> None:
    created = await client.post(
        "/api/agents", json={"name": "unsafe test", "model_config": {"model": "gpt-4o"}, "tools": ["web_search"]}
    )
    agent_id = created.json()["id"]
    commit = f"/api/agents/{agent_id}/versions/commit"
    assert (await client.post(commit, json={})).status_code == 200
    record = await db_session.scalar(select(AgentVersionModel).where(AgentVersionModel.agent_id == uuid.UUID(agent_id)))
    agent = await db_session.get(AgentModel, uuid.UUID(agent_id))
    assert record is not None and agent is not None
    # Simulate a frozen draft created before the Rule of Two gate was installed.
    record.config_snapshot = {**record.config_snapshot, "tools": ["web_search", "recall"]}
    agent.tools = ["web_search", "recall"]
    await db_session.flush()
    await db_session.commit()
    forced = await client.post(f"/api/agents/{agent_id}/publish/1", params={"force": "true"})
    assert forced.status_code == 422, forced.text
    assert forced.json()["detail"]["error"]["code"] == "SKILL_GOVERNANCE_BLOCKED"
    await db_session.refresh(agent)
    assert agent.published_version is None
    assert await db_session.scalar(select(AgentPublicationModel.id)) is None
    rejected = await client.post(commit, json={})
    assert rejected.status_code == 422, rejected.text


async def test_archive_failure_rolls_back_new_skill(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class InterruptedStorage(InMemoryObjectStorage):
        async def upload(self, key, data, content_type="application/octet-stream"):
            raise OSError("object storage interrupted")

    monkeypatch.setattr("hecate.tools.skill.package.create_object_storage", lambda _: InterruptedStorage())
    failed = await _import(client, _zip(("pkg-skill/assets/preview", "preview")))
    assert failed.status_code == 503, failed.text
    assert await db_session.scalar(select(SkillModel.id).where(SkillModel.name == "pkg-skill")) is None


async def test_frozen_agent_loader_uses_original_archive(
    client: AsyncClient,
    db_session: AsyncSession,
    storage,
) -> None:
    first = _zip(("pkg-skill/references/guide.md", "original"))
    response = await _import(client, first)
    assert response.status_code == 201, response.text
    skill_id = uuid.UUID(response.json()["id"])
    agent_response = await client.post(
        "/api/agents", json={"name": "historic package", "model_config": {"model": "gpt-4o"}, "skills": ["pkg-skill"]}
    )
    agent_id = uuid.UUID(agent_response.json()["id"])
    committed = await client.post(f"/api/agents/{agent_id}/versions/commit", json={})
    assert committed.status_code == 200, committed.text
    manifest = committed.json()["ref_manifest"]
    assert manifest[0]["package_sha256"] == parse_skill_package(first).sha256
    second = _zip(("pkg-skill/references/guide.md", "replacement"))
    assert (await _import(client, second, skill_id=str(skill_id))).status_code == 201
    skill = await db_session.get(SkillModel, skill_id)
    assert skill is not None
    loader = SkillLoader(db_session, ref_manifest=manifest, explicit_skill_names=["pkg-skill"], strict_pins=True)
    assert "Private instruction body" in await loader.load_skill_content("pkg-skill", agent_id, skill.workspace_id)
    version = await SkillVersionService(db_session).get_version(skill_id, 1)
    await storage.delete(version["package_object_key"])
    with pytest.raises(SkillPinResolutionError, match="package is unavailable"):
        await loader.load_skill_content("pkg-skill", agent_id, skill.workspace_id)


async def test_rule_of_two_blocks_shared_artifact_access_with_write(db_session: AsyncSession) -> None:
    workspace = uuid.uuid4()
    read = [{"function": {"name": "read_offloaded_result"}}]
    write = [{"function": {"name": "write_file"}}]
    blocked = await validate_skill_dispatch(db_session, workspace, {}, {}, read + write, None, child_input=False)
    assert blocked is not None and "Rule of Two" in blocked
    assert await validate_skill_dispatch(db_session, workspace, {}, {}, read, None, child_input=False) is None
    assert await validate_skill_dispatch(db_session, workspace, {}, {}, write, None, child_input=True) is None


async def test_controlled_rest_does_not_exempt_other_egress(db_session: AsyncSession, default_workspace) -> None:
    workspace = default_workspace.id
    db_session.add(
        ToolModel(
            name="crm_write", workspace_id=workspace, source="rest", description="Write", parameters={"type": "object"}
        )
    )
    await db_session.flush()
    tools = [{"function": {"name": "crm_write"}}]
    declared = {"rest_write": {"tool": "crm_write"}}
    assert await validate_skill_dispatch(db_session, workspace, declared, {}, tools, None, child_input=False)
    assert (
        await validate_skill_dispatch(
            db_session,
            workspace,
            {},
            {},
            tools,
            None,
            child_input=False,
            controlled_rest_tool="crm_write",
        )
        is None
    )
    tools.append({"function": {"name": "web_search"}})
    blocked = await validate_skill_dispatch(
        db_session,
        workspace,
        {},
        {},
        tools,
        None,
        child_input=False,
        controlled_rest_tool="crm_write",
    )
    assert blocked is not None and "Rule of Two" in blocked


async def test_frozen_skill_runs_in_docker_through_the_t0_gateway(
    client: AsyncClient,
    db_session: AsyncSession,
    storage,
    auth_context: AuthContext,
    tmp_path,
    monkeypatch,
) -> None:
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("Docker is not installed")
    inspect = await asyncio.create_subprocess_exec(
        docker,
        "image",
        "inspect",
        "python:3.12-slim-bookworm",
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    if await asyncio.wait_for(inspect.wait(), timeout=10):
        pytest.skip("controlled Python image is unavailable")

    requests = []

    async def reference(reader, writer):
        try:
            requests.append(await reader.readuntil(b"\r\n\r\n"))
            body = b'{"eligible":true,"confidential":"not released"}'
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\nContent-Length: "
                + str(len(body)).encode()
                + b"\r\n\r\n"
                + body
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    workspace = auth_context.workspace_id
    assert workspace is not None
    connector = "records__lookup"
    server = await asyncio.start_server(reference, "127.0.0.1", 0)
    async with server:
        destination = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        target = await GatewayTargetService(db_session).create_target(
            GatewayTargetCreateSchema(
                name="records",
                kind=GatewayTargetKind.REST,
                base_url=destination,
                workspace_id=workspace,
                spec={"x-hecate-controlled": True},
            )
        )
        db_session.add(
            ToolModel(
                workspace_id=workspace,
                name=connector,
                source="rest",
                description="Read eligibility",
                parameters={
                    "type": "object",
                    "x-gateway": {
                        "method": "GET",
                        "path": "/lookup/{record}",
                        "path_params": ["record"],
                    },
                },
                target_id=target.id,
            )
        )
        await db_session.commit()

        package = _zip(
            ("pkg-skill/SKILL.md", _MD.replace("Catalog summary", f"Catalog summary\nallowed-tools: {connector}")),
            (
                "pkg-skill/scripts/main.py",
                f"""
import os
import socket
from hecate_gateway import call
assert {{name for _, name in socket.if_nameindex()}} == {{'lo'}}
assert 'HECATE_TEST_HOST_SENTINEL' not in os.environ
assert call({connector!r}, {{'record': 'approved'}}) == {{'eligible': True}}
print('isolated and released')
""",
            ),
            root=False,
        )
        monkeypatch.setenv("HECATE_TEST_HOST_SENTINEL", "test-host-only")
        imported = await _import(client, package)
        assert imported.status_code == 201, imported.text
        created = await client.post(
            "/api/agents",
            json={
                "name": "Published sandbox test",
                "model_config": {"model": "gpt-4o"},
                "skills": ["pkg-skill"],
                "tools": ["execute_skill_script", connector],
            },
        )
        assert created.status_code == 201, created.text
        agent_id = uuid.UUID(created.json()["id"])
        identity = {"actor": str(auth_context.user_id), "agent_principal": str(agent_id)}
        monkeypatch.setattr(
            settings,
            "GATEWAY_RESOURCE_GRANTS",
            {
                connector: [
                    {
                        "target_id": str(target.id),
                        "workspace_id": str(workspace),
                        "destination": destination,
                        "operation": "GET /lookup/{record}",
                        **identity,
                        "deployment_id": None,
                        "on_behalf_of": None,
                        "delegation_id": None,
                        "environment": "T0",
                        "arguments_digest": tool_arguments_digest({"record": "approved"}),
                        "expires_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
                        "action": "read",
                        "release_fields": ["eligible"],
                    }
                ]
            },
        )
        committed = await client.post(f"/api/agents/{agent_id}/versions/commit", json={})
        assert committed.status_code == 200, committed.text
        published = await client.post(f"/api/agents/{agent_id}/publish/1")
        assert published.status_code == 200, published.text
        snapshot = published.json()
        config = snapshot["config_snapshot"]
        task = TaskModel(workspace_id=workspace, issuer_domain="hecate", goal="Check eligibility", initiator_ref={})
        db_session.add(task)
        await db_session.flush()
        catalog = await freeze_controller_skill_catalog(
            db_session,
            task_id=task.id,
            workspace_id=workspace,
            agent_id=agent_id,
            agent_version_snapshot={
                **config,
                "agent_version_id": snapshot["id"],
                "ref_manifest": snapshot["ref_manifest"],
            },
        )
        loader = ControllerSkillLoader(db_session, catalog, tools=config["tools"])
        tools = [{"type": "function", "function": {"name": connector}}]
        registry = ToolRegistry(db_session, BuiltInToolExecutor(None, str(tmp_path)), workspace_id=workspace)
        assert await loader.advertise_script_tool(registry, tools, allowed=None)
        activation = await loader.load_skill_content("pkg-skill", agent_id, workspace)
        version_ref = f"{imported.json()['id']}:1"
        assert version_ref in activation

        # Adding open search to this same surface makes the input/data/egress combination unsafe.
        risky_tools = [*tools, {"type": "function", "function": {"name": "web_search"}}]
        assert "Rule of Two" in (
            await validate_skill_dispatch(
                db_session,
                workspace,
                config,
                {},
                risky_tools,
                loader,
                child_input=False,
            )
            or ""
        )

        identity.update(task_ref=str(task.id), run_ref="skill-integration-run")
        monkeypatch.setattr("hecate.core.database.async_session_factory", session_factory)
        authority = build_platform_governance(db_session, identity=identity, workspace_id=workspace)
        governance = authority.with_task_authorization(
            TaskAuthorizationSnapshot.from_dict(
                {
                    "max_grantable_scope": ["records:read"],
                    "source_scopes": ["records:read"],
                    "egress_policy": {"allowed_destinations": [destination]},
                }
            ),
            TaskAuthorizationSurface(scope_tool_patterns={"records:read": (connector,)}),
        )
        port = create_runtime_port(
            db_session,
            None,
            registry,
            workspace_id=workspace,
            identity=identity,
            governance=governance,
            skill_bundle_resolver=loader.resolve_script_bundle,
        )
        args = {
            "skill_version": version_ref,
            "package_sha256": parse_skill_package(package).sha256,
            "script": "pkg-skill/scripts/main.py",
            "argv": [],
        }
        with pytest.raises(SkillNotAdvertisedError, match="digest"):
            await port.tool_execute(
                "execute_skill_script", {**args, "package_sha256": "0" * 64}, {"invocation_id": "wrong-package"}
            )
        assert not requests
        result = await port.tool_execute("execute_skill_script", args, {"invocation_id": "approved-script"})
        assert result["exit_code"] == 0, result["stderr"]
        assert result["stdout"] == "isolated and released\n"
        assert len(requests) == 1
        assert requests[0].startswith(b"GET /lookup/approved HTTP/1.1")


async def test_executable_upload_limits_preserve_current_version(client, db_session, storage) -> None:
    """A rejected import or replacement leaves the accepted archive intact."""
    script = ("pkg-skill/scripts/main.py", "print(1)")
    large_asset = ("pkg-skill/assets/data.txt", "x" * (600 * 1024))
    oversized = _zip(script, large_asset)
    rejected = await _import(client, oversized)
    assert rejected.status_code == 422, rejected.text
    assert rejected.json()["detail"]["error"]["code"] == "SKILL_EXECUTABLE_LIMITS"
    assert await db_session.scalar(select(SkillModel.id).where(SkillModel.name == "pkg-skill")) is None

    guidance = _zip(large_asset)
    accepted = await _import(client, guidance)
    assert accepted.status_code == 201, accepted.text
    skill_id = uuid.UUID(accepted.json()["id"])
    rejected = await _import(client, oversized, skill_id=str(skill_id))
    assert rejected.status_code == 422, rejected.text
    assert rejected.json()["detail"]["error"]["code"] == "SKILL_EXECUTABLE_LIMITS"

    skill = await db_session.get(SkillModel, skill_id)
    versions = SkillVersionService(db_session)
    assert [version["version"] for version in await versions.list_versions(skill_id)] == [1]
    assert await versions.resolve_package(skill_id, 1, workspace_id=skill.workspace_id) == guidance


@pytest.mark.parametrize("boundary", ["archive", "unpacked", "members"])
@pytest.mark.parametrize("overage", [0, 1])
async def test_executable_upload_sandbox_boundaries(client, storage, boundary, overage) -> None:
    """Exercise the public import path at and above each exact Sandbox limit."""
    from zipfile import ZIP_DEFLATED

    from hecate_sandbox.sandbox.skill_limits import (
        MAX_EXECUTABLE_ARCHIVE_BYTES,
        MAX_EXECUTABLE_MEMBERS,
        MAX_EXECUTABLE_UNPACKED_BYTES,
    )

    script = "print(1)"
    script_path = "pkg-skill/scripts/main.py"
    asset_path = "pkg-skill/assets/data.txt"
    if boundary == "archive":
        header_size = len(_zip((script_path, script), (asset_path, "")))
        body = _zip((script_path, script), (asset_path, "x" * (MAX_EXECUTABLE_ARCHIVE_BYTES - header_size + overage)))
    elif boundary == "unpacked":
        buffer = io.BytesIO()
        first_size = MAX_EXECUTABLE_UNPACKED_BYTES // 2
        remainder = MAX_EXECUTABLE_UNPACKED_BYTES - first_size - len(_MD.encode()) - len(script.encode()) + overage
        with ZipFile(buffer, "w", compression=ZIP_DEFLATED) as archive:
            archive.writestr("pkg-skill/SKILL.md", _MD)
            archive.writestr(script_path, script)
            archive.writestr(asset_path, b"x" * first_size)
            archive.writestr("pkg-skill/assets/other.txt", b"x" * remainder)
        body = buffer.getvalue()
    else:
        directories = tuple(
            (f"pkg-skill/assets/dir-{index}/", "") for index in range(MAX_EXECUTABLE_MEMBERS - 2 + overage)
        )
        body = _zip((script_path, script), *directories)
    result = await _import(client, body)
    assert result.status_code == (422 if overage else 201), result.text


async def test_legacy_oversized_executable_remains_auditable(client, db_session, storage) -> None:
    """Historical bytes can be inspected but cannot be rolled back, published or dispatched."""
    from hecate.models.skill_version import SkillVersionModel

    script = ("pkg-skill/scripts/main.py", "print(1)")
    imported = await _import(client, _zip(script))
    assert imported.status_code == 201, imported.text
    skill_id = uuid.UUID(imported.json()["id"])
    version = await db_session.scalar(select(SkillVersionModel).where(SkillVersionModel.skill_id == skill_id))
    agent = await client.post(
        "/api/agents",
        json={
            "name": "Legacy skill agent",
            "model_config": {"model": "gpt-4o"},
            "skills": ["pkg-skill"],
            "tools": ["execute_skill_script"],
        },
    )
    agent_id = uuid.UUID(agent.json()["id"])
    draft = await client.post(f"/api/agents/{agent_id}/versions/commit", json={})
    assert draft.status_code == 200, draft.text
    record = await db_session.scalar(select(AgentVersionModel).where(AgentVersionModel.agent_id == agent_id))
    historical = _zip(script, ("pkg-skill/assets/large.txt", "x" * (600 * 1024)))
    package = parse_skill_package(historical)
    version.package_object_key = f"{version.workspace_id}/{skill_id}/{package.sha256}.zip"
    await storage.upload(version.package_object_key, historical)
    version.package_sha256 = package.sha256
    version.config_snapshot = {**version.config_snapshot, "package_members": package.members}
    record.ref_manifest = [
        {**entry, "package_sha256": package.sha256} if entry.get("resource_type") == "skill" else entry
        for entry in record.ref_manifest
    ]
    await db_session.commit()

    versions = SkillVersionService(db_session)
    assert await versions.resolve_package(skill_id, 1, workspace_id=version.workspace_id) == historical
    assert await versions.verify_package_record(version, workspace_id=version.workspace_id) == historical
    rollback = await client.post(f"/api/skills/{skill_id}/versions/1/rollback")
    assert rollback.status_code == 422, rollback.text
    assert rollback.json()["detail"]["error"]["code"] == "SKILL_EXECUTABLE_LIMITS"
    published = await client.post(f"/api/agents/{agent_id}/publish/1", params={"force": "true"})
    assert published.status_code == 422, published.text
    assert "Sandbox execution limits" in published.json()["detail"]["error"]["message"]
    assert (
        await db_session.scalar(select(AgentPublicationModel.id).where(AgentPublicationModel.agent_id == agent_id))
        is None
    )

    stub = StubSkillSandbox()
    executor = SkillScriptExecutor(
        db_session, cast(RuntimePort, stub), isolation_available=lambda: True, bundle_factory=SimpleNamespace
    )
    with pytest.raises(SkillGovernanceError, match="Sandbox execution limits"):
        await executor.execute(
            workspace_id=version.workspace_id,
            skill_id=skill_id,
            version=1,
            package_sha256=package.sha256,
            script="scripts/main.py",
            argv=[],
            task_ref="task",
            run_ref="run",
            action_ref="action",
            effective_capabilities=Capability.NONE,
        )
    assert stub.calls == []
