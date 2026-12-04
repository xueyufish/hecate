"""Skill version package binding contract tests (M1-T3 / B).

A published skill version can carry a controlled object reference —
logical storage name, object key, and the hex SHA-256 of the exact
package bytes. The tests pin the persistence and resolution contract
that M2-T5 package resolution builds on:

- commit-time binding persists and survives a reload from a fresh
  session (the reference is durable state, not a response decoration);
- snapshot-only versions (every row created before the binding columns)
  keep reading from the snapshot and refuse package resolution;
- resolution verifies tenancy (version workspace ownership, bundled
  zero-workspace shared), re-downloads the body and verifies its digest;
- missing objects and digest mismatches surface as typed errors, never
  as silently served content;
- bindings are immutable (re-binding refused) and rollback carries the
  target's reference over to the restored version.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.core.canonical_hash import canonical_hash
from hecate.core.storage import InMemoryObjectStorage
from hecate.models.skill import SkillModel
from hecate.models.skill_version import SkillVersionModel
from hecate.tools.skill.versioning import (
    SkillPackageBindingError,
    SkillPackageDigestError,
    SkillPackageNotBoundError,
    SkillPackageReference,
    SkillPackageUnavailableError,
    SkillVersionNotFoundError,
    SkillVersionService,
    sha256_hex,
)
from tests.conftest import test_session_factory as session_factory

_STORAGE = "skill-packages"
_BODY = b"package-bytes-0.1.0"
_WORKSPACE = uuid.uuid4()
_KEY = f"{_WORKSPACE}/skill/0.1.0/pkg.tar"


def _ref(*, key: str = _KEY, sha256: str | None = None) -> SkillPackageReference:
    return SkillPackageReference(storage=_STORAGE, object_key=key, sha256=sha256 or sha256_hex(_BODY))


async def _add_skill(db_session: AsyncSession, *, workspace_id: uuid.UUID, name: str = "pkg-skill") -> SkillModel:
    skill = SkillModel(
        workspace_id=workspace_id,
        name=name,
        description="desc",
        source="project",
        instructions="I1",
        allowed_tools=[],
        scripts=[],
        references=[],
        max_tokens=2000,
        auto_load=False,
        provider="project",
        trust_tier="community",
        model_invocable=True,
        user_invocable=True,
    )
    db_session.add(skill)
    await db_session.flush()
    skill.content_hash = canonical_hash(
        {
            "name": skill.name,
            "instructions": skill.instructions,
            "allowed_tools": skill.allowed_tools,
            "scripts": skill.scripts,
            "references": skill.references,
        }
    )
    await db_session.flush()
    return skill


async def test_commit_with_package_binding_persists_and_reloads(db_session: AsyncSession) -> None:
    """The bound reference is durable state: a fresh session sees it verbatim."""
    workspace = _WORKSPACE
    skill = await _add_skill(db_session, workspace_id=workspace)
    service = SkillVersionService(db_session)
    detail = await service.commit(skill.id, package=_ref())
    assert detail["package_storage"] == _STORAGE
    assert detail["package_object_key"] == _KEY
    assert detail["package_sha256"] == sha256_hex(_BODY)

    # Reload from a second session: the binding columns come back from
    # storage, and the pre-binding snapshot fields stay intact.
    async with session_factory() as fresh:
        record = await SkillVersionService(fresh).get_version_content(skill.id, 1)
        assert record is not None
        assert record.package_storage == _STORAGE
        assert record.package_object_key == _KEY
        assert record.package_sha256 == sha256_hex(_BODY)
        assert record.config_snapshot["instructions"] == "I1"
        assert record.content_hash == skill.content_hash


async def test_snapshot_only_version_reads_and_refuses_package_resolution(db_session: AsyncSession) -> None:
    """Pre-binding versions keep resolving from the snapshot alone."""
    workspace = uuid.uuid4()
    skill = await _add_skill(db_session, workspace_id=workspace)
    service = SkillVersionService(db_session)
    detail = await service.commit(skill.id)
    assert detail["package_storage"] is None
    assert detail["package_object_key"] is None
    assert detail["package_sha256"] is None

    with pytest.raises(SkillPackageNotBoundError):
        await service.resolve_package(skill.id, 1, workspace_id=workspace)
    with pytest.raises(LookupError, match="different workspace"):
        await service.resolve_package(skill.id, 1, workspace_id=uuid.uuid4())


async def test_resolve_package_downloads_and_verifies_digest(db_session: AsyncSession) -> None:
    """Resolution returns the stored bytes after digest verification."""
    storage = InMemoryObjectStorage()
    await storage.upload(_KEY, _BODY)
    workspace = _WORKSPACE
    skill = await _add_skill(db_session, workspace_id=workspace)
    service = SkillVersionService(db_session)
    await service.commit(skill.id, package=_ref())

    served = await service.resolve_package(skill.id, 1, workspace_id=workspace, storage=storage)
    assert served == _BODY

    # A body that no longer matches the bound digest is refused — the
    # binding turns the reference into a verifiable integrity claim.
    await storage.upload(_KEY, b"tampered")
    with pytest.raises(SkillPackageDigestError):
        await service.resolve_package(skill.id, 1, workspace_id=workspace, storage=storage)


async def test_resolve_package_rejects_cross_workspace_caller(db_session: AsyncSession) -> None:
    """Tenancy runs before storage: another workspace cannot resolve the body."""
    storage = InMemoryObjectStorage()
    await storage.upload(_KEY, _BODY)
    owner = _WORKSPACE
    skill = await _add_skill(db_session, workspace_id=owner)
    service = SkillVersionService(db_session)
    await service.commit(skill.id, package=_ref())

    with pytest.raises(LookupError, match="different workspace"):
        await service.resolve_package(skill.id, 1, workspace_id=uuid.uuid4(), storage=storage)


async def test_resolve_package_accepts_bundled_zero_workspace(db_session: AsyncSession) -> None:
    """Bundled skills live in the shared zero workspace and resolve for any caller."""
    storage = InMemoryObjectStorage()
    workspace = uuid.UUID(int=0)
    key = f"{workspace}/skill/pkg.tar"
    await storage.upload(key, _BODY)
    skill = await _add_skill(db_session, workspace_id=workspace, name="bundled-pkg-skill")
    service = SkillVersionService(db_session)
    await service.commit(skill.id, package=_ref(key=key))

    served = await service.resolve_package(skill.id, 1, workspace_id=uuid.uuid4(), storage=storage)
    assert served == _BODY


async def test_resolve_package_missing_object_is_typed_error(db_session: AsyncSession) -> None:
    """A bound reference whose object vanished raises, never serves content."""
    workspace = _WORKSPACE
    skill = await _add_skill(db_session, workspace_id=workspace)
    service = SkillVersionService(db_session)
    await service.commit(skill.id, package=_ref())

    with pytest.raises(SkillPackageUnavailableError):
        await service.resolve_package(skill.id, 1, workspace_id=workspace, storage=InMemoryObjectStorage())


async def test_rebinding_refused_and_malformed_reference_rejected(db_session: AsyncSession) -> None:
    """Bound references are immutable; malformed digests fail at bind time."""
    workspace = _WORKSPACE
    skill = await _add_skill(db_session, workspace_id=workspace)
    service = SkillVersionService(db_session)
    await service.commit(skill.id)

    with pytest.raises(SkillVersionNotFoundError):
        await service.bind_package(skill.id, 1, _ref(), workspace_id=uuid.uuid4())
    bound = await service.bind_package(skill.id, 1, _ref(), workspace_id=workspace)
    assert bound["package_object_key"] == _KEY

    with pytest.raises(SkillPackageBindingError):
        await service.bind_package(skill.id, 1, _ref(key=f"{workspace}/other/key"), workspace_id=workspace)
    with pytest.raises(ValueError, match="hex digest"):
        _ref(sha256="deadbeef")
    with pytest.raises(ValueError, match="logical storage"):
        SkillPackageReference("backup", _KEY, sha256_hex(_BODY))
    with pytest.raises(ValueError, match="relative path"):
        _ref(key=f"{workspace}/../pkg.tar")


async def test_binding_rejects_objects_outside_version_workspace(db_session: AsyncSession) -> None:
    """Both binding paths enforce the owning workspace's object namespace."""
    workspace = uuid.uuid4()
    skill = await _add_skill(db_session, workspace_id=workspace)
    service = SkillVersionService(db_session)
    with pytest.raises(SkillPackageBindingError, match="scoped to the version"):
        await service.commit(skill.id, package=_ref())
    await service.commit(skill.id)
    with pytest.raises(SkillPackageBindingError, match="scoped to the version"):
        await service.bind_package(skill.id, 1, _ref(), workspace_id=workspace)


async def test_stale_version_reader_cannot_replace_package_binding(db_session: AsyncSession) -> None:
    """A writer that previously read an unbound version cannot replace the winning reference."""
    skill = await _add_skill(db_session, workspace_id=_WORKSPACE)
    service = SkillVersionService(db_session)
    await service.commit(skill.id)
    stale = await service.get_version_content(skill.id, 1)
    assert stale is not None
    assert stale.package_object_key is None

    await db_session.execute(
        update(SkillVersionModel)
        .where(SkillVersionModel.id == stale.id)
        .values(package_storage=_STORAGE, package_object_key=_KEY, package_sha256=sha256_hex(_BODY))
        .execution_options(synchronize_session=False)
    )
    assert stale.package_object_key is None

    with pytest.raises(SkillPackageBindingError):
        await service.bind_package(skill.id, 1, _ref(key=f"{_WORKSPACE}/other.tar"), workspace_id=_WORKSPACE)
    await db_session.refresh(stale)
    assert stale.package_object_key == _KEY


async def test_rollback_carries_package_binding(db_session: AsyncSession) -> None:
    """The restored version references the same immutable object and digest."""
    storage = InMemoryObjectStorage()
    await storage.upload(_KEY, _BODY)
    workspace = _WORKSPACE
    skill = await _add_skill(db_session, workspace_id=workspace)
    service = SkillVersionService(db_session)
    await service.commit(skill.id, package=_ref())
    skill.instructions = "I2"
    await db_session.flush()
    skill.content_hash = canonical_hash(
        {
            "name": skill.name,
            "instructions": skill.instructions,
            "allowed_tools": skill.allowed_tools,
            "scripts": skill.scripts,
            "references": skill.references,
        }
    )
    await db_session.flush()
    await service.commit(skill.id)

    restored = await service.rollback_to_version(skill.id, 1)
    assert restored["package_storage"] == _STORAGE
    assert restored["package_sha256"] == sha256_hex(_BODY)

    served = await service.resolve_package(skill.id, restored["version"], workspace_id=workspace, storage=storage)
    assert served == _BODY
