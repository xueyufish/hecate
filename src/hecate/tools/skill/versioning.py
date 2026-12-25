"""Skill versioning service (5.9d).

Implements the skill-version lifecycle on top of immutable
``skill_versions`` snapshots, mirroring the agent-version machinery
(1.3.20) minus the publish pointer:

- **commit** — freeze the live skill row's content fields into a new
  version (name, instructions, allowed tools, scripts, references,
  description, max_tokens), optionally binding an immutable package
  body reference (logical storage name + object key + SHA-256) for
  controlled package resolution (M1-T3 / B).
- **rollback** — restore a target version's content as a *new* version
  *and* write it back to the live row (skills have no publish pointer:
  the live row is what runtime serves, so a rollback that only created
  a snapshot would be a no-op). A bound target carries its package
  reference over to the new version.
- **diff / list / get / status / delete** — version management with
  deletion constraints (versions pinned by an agent snapshot are
  undeletable).

Deliberately out of scope: plugin-sourced skills (``provider`` unset) —
their lifecycle belongs to the owning plugin package.

The immutability promise is content-level (bytes), not behavioral:
``content_hash`` covers only the 5-field set shared with agent-version
reference manifests so hashes stay comparable across the two.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.core.canonical_hash import canonical_hash
from hecate.core.storage import LOGICAL_SKILL_PACKAGES, ObjectNotFoundError, ObjectStorage, create_object_storage
from hecate.models.skill import ControllerSkillCatalogModel, SkillModel
from hecate.models.skill_version import SkillVersionModel

logger = logging.getLogger(__name__)

#: Bump when the snapshot shape changes; resolvers ignore unknown fields.
SKILL_SNAPSHOT_SCHEMA_VERSION = 1

#: Content fields captured in every snapshot (superset of the hashed set:
#: description and max_tokens shape runtime injection but are excluded
#: from the manifest-comparable hash).
SKILL_SNAPSHOT_FIELDS: tuple[str, ...] = (
    "name",
    "instructions",
    "allowed_tools",
    "scripts",
    "references",
    "description",
    "max_tokens",
)

#: The hashed subset — identical to the agent ref-manifest skill field set.
_HASHED_FIELDS: tuple[str, ...] = ("name", "instructions", "allowed_tools", "scripts", "references")

#: Shared-workspace UUID for bundled skills (workspace-scoped reads
#: accept it alongside the caller's own workspace).
_ZERO_WORKSPACE = uuid.UUID(int=0)


def sha256_hex(data: bytes) -> str:
    """Hex SHA-256 over the exact bytes — the package digest format."""
    return hashlib.sha256(data).hexdigest()


def _validate_package_workspace(object_key: str, workspace_id: uuid.UUID) -> None:
    """Require a key under the version's workspace UUID."""
    if not object_key.startswith(f"{workspace_id}/"):
        raise SkillPackageBindingError("package object key must be scoped to the version's workspace")


@dataclass(frozen=True)
class SkillPackageReference:
    """Controlled object reference for a skill version's package body.

    ``storage`` is a logical storage name (``hecate.core.storage.factory``),
    ``object_key`` addresses the immutable body inside it, and ``sha256``
    is the hex digest of the exact stored bytes. Callers own the object
    write and choose the path after the workspace UUID prefix. The version row
    only records the reference so consumers can re-locate and verify the
    body (M2-T5 package resolution builds on this).
    """

    storage: str
    object_key: str
    sha256: str

    def __post_init__(self) -> None:
        if self.storage != LOGICAL_SKILL_PACKAGES:
            raise ValueError("package reference must use the skill-packages logical storage")
        if (
            len(self.object_key) > 512
            or "\\" in self.object_key
            or "\x00" in self.object_key
            or any(part in ("", ".", "..") for part in self.object_key.split("/"))
        ):
            raise ValueError("package object key must be a relative path of at most 512 characters")
        if len(self.sha256) != 64 or any(c not in "0123456789abcdef" for c in self.sha256):
            raise ValueError("package sha256 must be a 64-character lowercase hex digest")


class SkillNotVersionableError(Exception):
    """Plugin-sourced skills carry no platform-managed version history.

    Their lifecycle belongs to the owning plugin package; the API layer
    surfaces this as 409.
    """


class SkillVersionNotFoundError(Exception):
    """Skill or version does not exist (API layer: 404)."""


class SkillVersionPinnedError(Exception):
    """A version is pinned by an agent snapshot and cannot be deleted (409)."""


class SkillRollbackConflictError(Exception):
    """The live row changed since the caller read it (optimistic lock, 409)."""


class SkillPackageBindingError(Exception):
    """The version already carries a package binding, or the binding is invalid.

    A bound version resolves through its original reference forever;
    re-binding would break the immutability promise (409).
    """


class SkillPackageNotBoundError(Exception):
    """The version has no package body reference (snapshot-only version)."""


class SkillPackageUnavailableError(Exception):
    """The referenced package object is missing from its storage."""


class SkillPackageDigestError(Exception):
    """The stored package body does not match the bound digest."""


def snapshot_skill(skill: SkillModel) -> dict[str, Any]:
    """Extract the skill's frozen content fields as a snapshot dict."""
    return {
        "name": skill.name,
        "instructions": skill.instructions,
        "allowed_tools": list(skill.allowed_tools or []),
        "scripts": list(skill.scripts or []),
        "references": list(skill.references or []),
        "description": skill.description,
        "max_tokens": skill.max_tokens,
    }


def skill_content_hash(skill: SkillModel) -> str:
    """Hash the 5-field content set shared with agent ref manifests."""
    return canonical_hash(
        {
            "name": skill.name,
            "instructions": skill.instructions,
            "allowed_tools": skill.allowed_tools,
            "scripts": skill.scripts,
            "references": skill.references,
        }
    )


class SkillVersionService:
    """Version lifecycle for skills (5.9d)."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    # --- lifecycle ---------------------------------------------------------

    async def commit(
        self,
        skill_id: uuid.UUID,
        *,
        name: str = "",
        change_summary: str = "",
        actor_user_id: uuid.UUID | None = None,
        learned_run_id: uuid.UUID | None = None,
        package: SkillPackageReference | None = None,
        package_manifest: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Freeze the live skill row's content into a new immutable version.

        Args:
            package: Optional controlled object reference for the
                version's immutable package body. The caller owns the
                object write; the reference is stored as-is and verified
                against the stored bytes on every read.

        Raises:
            SkillVersionNotFoundError: If the skill does not exist.
            SkillNotVersionableError: If the skill is plugin-sourced.
            SkillPackageBindingError: If the object key belongs to another workspace.
        """
        skill = await self._get_skill(skill_id, lock=True)
        if skill.provider is None:
            raise SkillNotVersionableError(
                f"Skill '{skill.name}' is plugin-sourced; its lifecycle is managed by the owning plugin package"
            )

        snapshot = snapshot_skill(skill)
        if package is None:
            latest_active = await self.latest_version_content(skill.id, skill.workspace_id)
            if latest_active is not None and "package_members" in latest_active.config_snapshot:
                raise SkillPackageBindingError("Import a ZIP to create a new version of a packaged Skill")
        if package_manifest is not None:
            if package is None:
                raise SkillPackageBindingError("A package manifest requires an immutable object reference")
            snapshot["package_members"] = dict(package_manifest)
            snapshot["requires"] = list(skill.requires or [])
        latest = await self.db.execute(
            select(func.max(SkillVersionModel.version)).where(
                SkillVersionModel.skill_id == skill.id,
            )
        )
        next_version = (latest.scalar_one() or 0) + 1

        version = SkillVersionModel(
            skill_id=skill.id,
            version=next_version,
            name=name,
            change_summary=change_summary,
            config_snapshot=snapshot,
            schema_version=SKILL_SNAPSHOT_SCHEMA_VERSION,
            content_hash=skill_content_hash(skill),
            learned_run_id=learned_run_id,
            created_by=actor_user_id,
            workspace_id=skill.workspace_id,
        )
        if package is not None:
            _validate_package_workspace(package.object_key, skill.workspace_id)
            version.package_storage = package.storage
            version.package_object_key = package.object_key
            version.package_sha256 = package.sha256
        self.db.add(version)
        await self.db.flush()
        await self.db.refresh(version)
        logger.info("Committed version %s for skill %s", next_version, skill_id)
        return self._version_detail(version)

    async def bind_package(
        self, skill_id: uuid.UUID, version: int, package: SkillPackageReference, *, workspace_id: uuid.UUID
    ) -> dict[str, Any]:
        """Bind an existing version to its immutable package body.

        The caller uploads the package bytes to controlled storage first
        and passes the resulting reference. Binding is one-way: a bound
        version resolves through its original reference and digest
        forever, so re-binding raises :class:`SkillPackageBindingError`.

        Raises:
            SkillVersionNotFoundError: If the version does not exist in the caller's workspace.
            SkillPackageBindingError: If the version is already bound or
                the reference is malformed.
        """
        record = await self._get_version(skill_id, version)
        if record is None or record.workspace_id != workspace_id:
            raise SkillVersionNotFoundError(f"Version {version} not found for skill {skill_id}")
        _validate_package_workspace(package.object_key, workspace_id)
        # Check the binding in the update so a racing writer cannot overwrite it.
        result = await self.db.execute(
            update(SkillVersionModel)
            .where(
                SkillVersionModel.id == record.id,
                SkillVersionModel.workspace_id == workspace_id,
                ~SkillVersionModel.deleted,
                SkillVersionModel.package_storage.is_(None),
                SkillVersionModel.package_object_key.is_(None),
                SkillVersionModel.package_sha256.is_(None),
            )
            .values(
                package_storage=package.storage,
                package_object_key=package.object_key,
                package_sha256=package.sha256,
            )
            .returning(SkillVersionModel.id)
        )
        if result.scalar_one_or_none() is None:
            raise SkillPackageBindingError(f"Version {version} cannot be bound; check for an existing binding")
        await self.db.refresh(record)
        logger.info(
            "Bound package %s/%s to skill %s version %s", package.storage, package.object_key, skill_id, version
        )
        return self._version_detail(record)

    async def resolve_package(
        self,
        skill_id: uuid.UUID,
        version: int,
        *,
        workspace_id: uuid.UUID,
        storage: ObjectStorage | None = None,
    ) -> bytes:
        """Return the version's package body, verifying its bound digest.

        Tenant and ownership checks run before any storage access: the
        caller's workspace must own the version (bundled skills live in
        the shared zero workspace and resolve for every caller). The
        bytes are then downloaded from the bound logical storage and
        their SHA-256 verified against the immutable binding — a missing
        object or a tampered body raises instead of serving content.

        Args:
            workspace_id: The caller's workspace (tenancy boundary).
            storage: Optional adapter override; defaults to the bound
                logical storage name resolved through the shared factory.

        Raises:
            SkillVersionNotFoundError: If the version row is missing/deleted.
            SkillPackageNotBoundError: If the version carries no package.
            LookupError: If the version belongs to another workspace.
            SkillPackageUnavailableError: If the object is missing.
            SkillPackageDigestError: If the body's digest differs from the binding.
        """
        record = await self.get_version_content(skill_id, version)
        if record is None:
            raise SkillVersionNotFoundError(f"Version {version} not found for skill {skill_id}")
        if workspace_id != record.workspace_id and (
            record.workspace_id != _ZERO_WORKSPACE or "package_members" in record.config_snapshot
        ):
            raise LookupError("skill version package belongs to a different workspace")
        if record.package_storage is None or record.package_object_key is None or record.package_sha256 is None:
            raise SkillPackageNotBoundError(
                f"Version {version} of skill {skill_id} has no package body; resolve content from the snapshot"
            )
        package = SkillPackageReference(record.package_storage, record.package_object_key, record.package_sha256)
        _validate_package_workspace(package.object_key, record.workspace_id)

        adapter = storage if storage is not None else create_object_storage(package.storage)
        try:
            data = await adapter.download(package.object_key)
        except ObjectNotFoundError as exc:
            raise SkillPackageUnavailableError(
                f"Package object {record.package_storage}/{record.package_object_key} for skill "
                f"{skill_id} version {version} is missing from storage"
            ) from exc
        if sha256_hex(data) != package.sha256:
            raise SkillPackageDigestError(
                f"Package body for skill {skill_id} version {version} does not match the bound digest"
            )
        return data

    async def verify_package_record(
        self,
        record: SkillVersionModel,
        *,
        workspace_id: uuid.UUID,
        expected_digest: str | None = None,
        storage: ObjectStorage | None = None,
        enforce_executable_limits: bool = False,
    ) -> bytes | None:
        """Verify a bound body and its optional frozen managed resource manifest."""
        if expected_digest is not None and expected_digest != record.package_sha256:
            raise SkillPackageDigestError("Skill package binding differs from the frozen digest")
        members = record.config_snapshot.get("package_members")
        if record.package_storage is None and record.package_object_key is None and record.package_sha256 is None:
            if members is not None:
                raise SkillPackageNotBoundError("Managed Skill version lost its package binding")
            return None
        body = await self.resolve_package(record.skill_id, record.version, workspace_id=workspace_id, storage=storage)
        if members is not None:
            from hecate.tools.skill.package import parse_skill_package

            package = parse_skill_package(body)
            if (
                members != package.members
                or record.config_snapshot.get("name") != package.metadata["name"]
                or record.config_snapshot.get("instructions") != package.metadata["instructions"]
                or record.config_snapshot.get("scripts") != list(package.scripts)
            ):
                raise SkillPackageDigestError("Skill package disagrees with the frozen content snapshot")
            if enforce_executable_limits:
                package.validate_executable_limits()
        return body

    async def latest_version_content(self, skill_id: uuid.UUID, workspace_id: uuid.UUID) -> SkillVersionModel | None:
        """Find the newest active version owned by the Skill's workspace."""
        return await self.db.scalar(
            select(SkillVersionModel)
            .where(
                SkillVersionModel.skill_id == skill_id,
                SkillVersionModel.workspace_id == workspace_id,
                ~SkillVersionModel.deleted,
            )
            .order_by(SkillVersionModel.version.desc())
            .limit(1)
        )

    async def list_versions(self, skill_id: uuid.UUID) -> list[dict[str, Any]]:
        """List a skill's versions, newest first."""
        await self._get_skill(skill_id)
        result = await self.db.execute(
            select(SkillVersionModel)
            .where(
                SkillVersionModel.skill_id == skill_id,
                ~SkillVersionModel.deleted,
            )
            .order_by(SkillVersionModel.version.desc())
        )
        return [self._version_read(v) for v in result.scalars().all()]

    async def get_version(
        self,
        skill_id: uuid.UUID,
        version: int,
        *,
        include_snapshot: bool = False,
    ) -> dict[str, Any]:
        """Fetch one version; optionally include the full snapshot."""
        record = await self._get_version(skill_id, version)
        if record is None:
            raise SkillVersionNotFoundError(f"Version {version} not found for skill {skill_id}")
        if include_snapshot:
            return self._version_detail(record)
        return self._version_read(record)

    async def update_version(
        self,
        skill_id: uuid.UUID,
        version: int,
        *,
        name: str | None = None,
        change_summary: str | None = None,
    ) -> dict[str, Any]:
        """Rename a version / edit its notes (metadata only).

        The snapshot content columns are never touched.
        """
        record = await self._get_version(skill_id, version)
        if record is None:
            raise SkillVersionNotFoundError(f"Version {version} not found for skill {skill_id}")
        if name is not None:
            record.name = name
        if change_summary is not None:
            record.change_summary = change_summary
        await self.db.flush()
        await self.db.refresh(record)
        return self._version_detail(record)

    async def rollback_to_version(
        self,
        skill_id: uuid.UUID,
        target_version: int,
        *,
        actor_user_id: uuid.UUID | None = None,
        expected_content_hash: str | None = None,
    ) -> dict[str, Any]:
        """Create a new version carrying the target's content and write it back.

        Skills have no publish pointer — the live row is what runtime
        serves — so rollback both snapshots the restored content *and*
        writes it back to the live row (edit semantics, effective
        immediately). Agent snapshots pinning older versions are
        unaffected: pins resolve from self-contained version rows.

        Args:
            expected_content_hash: Optimistic-lock guard — the live row's
                ``content_hash`` as the caller last read it. A mismatch
                means someone else edited the skill in between; the API
                surfaces this as 409. ``None`` skips the check (internal
                callers such as the evolution publish path).

        Raises:
            SkillVersionNotFoundError: If the skill or target version does
                not exist.
            SkillRollbackConflictError: On an optimistic-lock mismatch.
        """
        skill = await self._get_skill(skill_id, lock=True)
        target = await self._get_version(skill_id, target_version)
        if target is None:
            raise SkillVersionNotFoundError(f"Version {target_version} not found for skill {skill_id}")

        if "package_members" in target.config_snapshot:
            await self.verify_package_record(target, workspace_id=skill.workspace_id, enforce_executable_limits=True)

        live_hash = skill_content_hash(skill)
        if expected_content_hash is not None and expected_content_hash != live_hash:
            raise SkillRollbackConflictError(f"Skill '{skill.name}' changed since it was read; reload and retry")

        latest = await self.db.execute(
            select(func.max(SkillVersionModel.version)).where(
                SkillVersionModel.skill_id == skill.id,
            )
        )
        new_version_num = (latest.scalar_one() or 0) + 1

        version = SkillVersionModel(
            skill_id=skill.id,
            version=new_version_num,
            name=target.name,
            change_summary=f"Rollback to version {target_version}",
            config_snapshot=dict(target.config_snapshot),
            schema_version=target.schema_version,
            content_hash=target.content_hash,
            created_by=actor_user_id,
            workspace_id=skill.workspace_id,
        )
        if target.package_storage is not None:
            # Rollback carries the target's package body over: same
            # immutable object reference and digest — the content is
            # identical, so no re-upload, and digest verification on
            # read keeps the binding honest.
            version.package_storage = target.package_storage
            version.package_object_key = target.package_object_key
            version.package_sha256 = target.package_sha256
        self.db.add(version)

        # Write-back: the restored content takes effect immediately (edit
        # semantics). Same field set as the snapshot.
        skill.name = target.config_snapshot["name"]
        skill.instructions = target.config_snapshot["instructions"]
        skill.allowed_tools = list(target.config_snapshot.get("allowed_tools") or [])
        skill.scripts = list(target.config_snapshot.get("scripts") or [])
        skill.references = list(target.config_snapshot.get("references") or [])
        skill.description = target.config_snapshot["description"]
        skill.max_tokens = target.config_snapshot["max_tokens"]
        if "requires" in target.config_snapshot:
            skill.requires = list(target.config_snapshot["requires"])
        skill.content_hash = skill_content_hash(skill)

        await self.db.flush()
        await self.db.refresh(version)
        logger.info(
            "Rolled back skill %s to version %s (new version %s)",
            skill_id,
            target_version,
            new_version_num,
        )
        return self._version_detail(version)

    async def diff_versions(self, skill_id: uuid.UUID, v1: int, v2: int) -> dict[str, Any]:
        """Compare two versions' snapshots over the frozen field set."""
        ver1 = await self._get_version(skill_id, v1)
        if ver1 is None:
            raise SkillVersionNotFoundError(f"Version {v1} not found for skill {skill_id}")
        ver2 = await self._get_version(skill_id, v2)
        if ver2 is None:
            raise SkillVersionNotFoundError(f"Version {v2} not found for skill {skill_id}")

        identical = ver1.content_hash == ver2.content_hash
        details: dict[str, Any] = {}
        summary: dict[str, Any]
        try:
            from deepdiff import DeepDiff

            diff = DeepDiff(ver1.config_snapshot, ver2.config_snapshot, ignore_order=True)
            identical = identical and not bool(diff)
            details["config_changes"] = json.loads(diff.to_json())
            summary = {
                "values_changed": len(diff.get("values_changed", {})),
                "dictionary_item_added": len(diff.get("dictionary_item_added", {})),
                "dictionary_item_removed": len(diff.get("dictionary_item_removed", {})),
                "type_changes": len(diff.get("type_changes", {})),
            }
        except ImportError:
            identical = identical and ver1.config_snapshot == ver2.config_snapshot
            details["config_changes"] = {}
            summary = {"error": "deepdiff not installed"}

        return {"v1": v1, "v2": v2, "identical": identical, "summary": summary, "details": details}

    async def delete_version(self, skill_id: uuid.UUID, version: int) -> None:
        """Soft-delete a version, unless an agent snapshot pins it.

        Pinned versions must stay resolvable (their content is frozen
        into agent snapshots), so deletion is refused while any
        non-deleted agent version's reference manifest carries this
        ``(skill_id, version)`` pin.
        """
        record = await self._get_version(skill_id, version)
        if record is None:
            raise SkillVersionNotFoundError(f"Version {version} not found for skill {skill_id}")

        # Load only manifest-bearing columns: snapshots can be large and are
        # irrelevant here. JSON containment predicates are portable neither
        # across SQLite (tests) nor Postgres for list-of-objects, so the
        # manifest scan happens in Python over the slimmed rows.
        from datetime import UTC, datetime

        from hecate.models.agent_version import AgentVersionModel

        result = await self.db.execute(
            select(
                AgentVersionModel.agent_id,
                AgentVersionModel.version,
                AgentVersionModel.ref_manifest,
            ).where(~AgentVersionModel.deleted)
        )
        skill_key = str(skill_id)
        for agent_id, agent_version, manifest in result.all():
            for entry in manifest or []:
                if (
                    entry.get("resource_type") == "skill"
                    and str(entry.get("skill_id")) == skill_key
                    and entry.get("version") == version
                ):
                    raise SkillVersionPinnedError(
                        f"Version {version} is pinned by agent {agent_id} version {agent_version} and cannot be deleted"
                    )

        name = record.config_snapshot.get("name")
        if isinstance(name, str):
            pinned_by_task = await self.db.scalar(
                select(ControllerSkillCatalogModel.id)
                .where(
                    ~ControllerSkillCatalogModel.deleted,
                    ControllerSkillCatalogModel.pins[name]["skill_id"].as_string() == str(skill_id),
                    ControllerSkillCatalogModel.pins[name]["version"].as_integer() == version,
                )
                .limit(1)
            )
            if pinned_by_task is not None:
                raise SkillVersionPinnedError(f"Skill {skill_id} version {version} is pinned by a Task")

        record.deleted = True
        record.deleted_at = datetime.now(UTC)
        await self.db.flush()

    # --- status / resolution -------------------------------------------------

    async def get_status(self, skill_id: uuid.UUID) -> dict[str, Any]:
        """Badge state: latest version and the uncommitted-changes flag.

        No snapshot means "never committed", which counts as uncommitted
        whenever the skill exists. Only the hashed field set participates
        in the comparison — governance fields never dirty the badge.
        """
        skill = await self._get_skill(skill_id)
        latest = await self.db.execute(
            select(func.max(SkillVersionModel.version)).where(
                SkillVersionModel.skill_id == skill.id,
                ~SkillVersionModel.deleted,
            )
        )
        latest_version = latest.scalar_one()
        has_changes = True
        if latest_version is not None:
            record = await self._get_version(skill.id, latest_version)
            has_changes = record is None or record.content_hash != skill_content_hash(skill)
        return {
            "skill_id": skill.id,
            "latest_version": latest_version,
            "has_uncommitted_changes": has_changes,
        }

    async def get_version_content(self, skill_id: uuid.UUID, version: int) -> SkillVersionModel | None:
        """Load a version record for pinned content resolution.

        Does not join the live skill row: pinned versions must stay
        resolvable after their source skill is soft-deleted. Returns
        ``None`` when the version row itself is missing or deleted.
        """
        result = await self.db.execute(
            select(SkillVersionModel).where(
                SkillVersionModel.skill_id == skill_id,
                SkillVersionModel.version == version,
                ~SkillVersionModel.deleted,
            )
        )
        return result.scalar_one_or_none()

    # --- internals -----------------------------------------------------------

    async def _get_skill(self, skill_id: uuid.UUID, *, lock: bool = False) -> SkillModel:
        query = select(SkillModel).where(SkillModel.id == skill_id, ~SkillModel.deleted)
        if lock:
            query = query.with_for_update()
        result = await self.db.execute(query)
        skill = result.scalar_one_or_none()
        if skill is None:
            raise SkillVersionNotFoundError(f"Skill {skill_id} not found")
        return skill

    async def _get_version(self, skill_id: uuid.UUID, version: int) -> SkillVersionModel | None:
        result = await self.db.execute(
            select(SkillVersionModel).where(
                SkillVersionModel.skill_id == skill_id,
                SkillVersionModel.version == version,
                ~SkillVersionModel.deleted,
            )
        )
        return result.scalar_one_or_none()

    def _version_read(self, record: SkillVersionModel) -> dict[str, Any]:
        return {
            "id": record.id,
            "skill_id": record.skill_id,
            "version": record.version,
            "name": record.name,
            "change_summary": record.change_summary,
            "content_hash": record.content_hash,
            "package_storage": record.package_storage,
            "package_object_key": record.package_object_key,
            "package_sha256": record.package_sha256,
            "learned_run_id": record.learned_run_id,
            "created_by": record.created_by,
            "workspace_id": record.workspace_id,
            "created_at": record.created_at,
        }

    def _version_detail(self, record: SkillVersionModel) -> dict[str, Any]:
        payload = self._version_read(record)
        payload.update(
            {
                "schema_version": record.schema_version,
                "config_snapshot": record.config_snapshot,
            }
        )
        return payload
