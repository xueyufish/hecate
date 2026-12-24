"""Exercise package import, freezing and Rule of Two at their real entry points."""

from __future__ import annotations

import io
import os
import stat
import uuid
from types import SimpleNamespace
from typing import Any, cast
from zipfile import ZipFile, ZipInfo

import pytest
from hecate_runtime.ports import RuntimePort
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.core.auth_context import AuthContext
from hecate.core.storage import InMemoryObjectStorage, S3ObjectStorage
from hecate.execution.skill_catalog import validate_skill_dispatch
from hecate.models.agent import AgentModel
from hecate.models.agent_version import AgentPublicationModel, AgentVersionModel
from hecate.models.skill import SkillModel
from hecate.models.workspace import WorkspaceModel
from hecate.models.workspace_member import WorkspaceRole
from hecate.tools.skill.governance import CONFIDENTIAL, EGRESS, Capability, SkillGovernanceError
from hecate.tools.skill.loader import SkillLoader, SkillNotAdvertisedError, SkillPinResolutionError
from hecate.tools.skill.package import SkillPackageError, parse_skill_package
from hecate.tools.skill.script_execution import SkillScriptExecutor
from hecate.tools.skill.versioning import SkillPackageDigestError, SkillVersionService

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
