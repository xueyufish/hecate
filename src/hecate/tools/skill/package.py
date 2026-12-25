"""Parse and archive standard Skill packages without extracting files."""

from __future__ import annotations

import io
import re
import stat
import uuid
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from hecate.core.storage import LOGICAL_SKILL_PACKAGES, ObjectStorage, create_object_storage
from hecate.tools.skill.parser import parse_skill_md
from hecate.tools.skill.versioning import SkillPackageReference, sha256_hex

MAX_PACKAGE_BYTES = 16 * 1024 * 1024
MAX_MEMBER_BYTES = 4 * 1024 * 1024
MAX_SKILL_MD_BYTES = 100 * 1024
MAX_MEMBERS = 256
_PATH_PART = re.compile(r"[a-zA-Z0-9_.-]{1,100}")
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"{p}{i}" for p in ("COM", "LPT") for i in range(10))}
_ASSET_DIRECTORIES = {"scripts", "references", "assets"}


class SkillArchiveUnavailableError(RuntimeError):
    """Object storage could not archive or verify the uploaded bytes."""


class SkillPackageError(ValueError):
    """A package cannot be admitted or verified."""


class SkillExecutableLimitsError(SkillPackageError):
    """A script-bearing archive exceeds the shared Sandbox limits."""


@dataclass(frozen=True, slots=True)
class SkillPackage:
    """Validated archive and its filesystem-independent resource manifest."""

    body: bytes
    metadata: dict[str, Any]
    members: dict[str, str]
    scripts: tuple[str, ...]
    references: tuple[str, ...]
    unpacked_bytes: int
    member_count: int

    def validate_executable_limits(self) -> None:
        """Check the Sandbox size contract for script-bearing packages."""
        if not self.scripts:
            return
        from hecate_sandbox.sandbox.skill_limits import validate_executable_skill_limits

        try:
            validate_executable_skill_limits(
                archive_bytes=len(self.body), unpacked_bytes=self.unpacked_bytes, member_count=self.member_count
            )
        except ValueError as exc:
            raise SkillExecutableLimitsError(f"Skill package exceeds Sandbox execution limits: {exc}") from exc

    @property
    def sha256(self) -> str:
        """Hash the exact archive bytes, including every resource."""
        return sha256_hex(self.body)


def _read_members(body: bytes) -> tuple[str, dict[str, bytes], int, int]:
    files: dict[str, bytes] = {}
    seen: dict[str, tuple[str, bool]] = {}
    explicit: set[str] = set()
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        entries = archive.infolist()
        unpacked_bytes = sum(entry.file_size for entry in entries)
        member_count = len(entries)
        if member_count > MAX_MEMBERS or unpacked_bytes > MAX_PACKAGE_BYTES:
            raise SkillPackageError("Skill archive exceeds member count or uncompressed size limits")
        root = None
        for entry in entries:
            path = entry.orig_filename
            directory = entry.is_dir()
            parts = path.removesuffix("/").split("/")
            mode = stat.S_IFMT(entry.external_attr >> 16)
            if (
                path != entry.filename
                or len(path) > 240
                or any(
                    not _PATH_PART.fullmatch(part) or part.endswith(".") or part.split(".")[0].upper() in _RESERVED
                    for part in parts
                )
                or mode not in (0, stat.S_IFDIR if directory else stat.S_IFREG)
                or entry.external_attr & 0x400
                or entry.flag_bits & 1
                or entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                or entry.file_size > MAX_MEMBER_BYTES
                or (directory and entry.file_size != 0)
            ):
                raise SkillPackageError("Skill archive contains an unsafe or unsupported member")
            if root is None:
                root = parts[0]
            if parts[0] != root or (len(parts) == 1 and not directory):
                raise SkillPackageError("Skill archive requires one named root directory")
            for depth in range(1, len(parts) + 1):
                prefix = "/".join(parts[:depth])
                identity = prefix.casefold()
                is_directory = directory or depth < len(parts)
                if seen.setdefault(identity, (prefix, is_directory)) != (prefix, is_directory):
                    raise SkillPackageError("Skill archive contains colliding paths")
            normalized = "/".join(parts)
            if normalized in explicit:
                raise SkillPackageError("Skill archive contains duplicate paths")
            explicit.add(normalized)
            if len(parts) == 1:
                continue
            relative = "/".join(parts[1:])
            if relative != "SKILL.md" and (parts[1] not in _ASSET_DIRECTORIES or (len(parts) == 2 and not directory)):
                raise SkillPackageError("Skill resources must be under scripts/, references/ or assets/")
            if not directory:
                limit = MAX_SKILL_MD_BYTES if relative == "SKILL.md" else MAX_MEMBER_BYTES
                if entry.file_size > limit:
                    raise SkillPackageError("Skill archive member exceeds size limit")
                with archive.open(entry) as member:
                    content = member.read(limit + 1)
                if len(content) != entry.file_size:
                    raise SkillPackageError("Skill archive member size mismatch")
                files[relative] = content
    if root is None or "SKILL.md" not in files:
        raise SkillPackageError("Skill archive is missing SKILL.md")
    return root, files, unpacked_bytes, member_count


def parse_skill_package(body: bytes) -> SkillPackage:
    """Validate a bounded ZIP and parse the standard SKILL.md asset."""
    if len(body) > MAX_PACKAGE_BYTES:
        raise SkillPackageError("Skill archive exceeds upload size limit")
    try:
        root, files, unpacked_bytes, member_count = _read_members(body)
        metadata = parse_skill_md(files["SKILL.md"].decode("utf-8-sig"), strict=True)
    except SkillPackageError:
        raise
    except (ValueError, zipfile.BadZipFile, RuntimeError, OSError, EOFError, zlib.error) as exc:
        raise SkillPackageError("Invalid Skill archive or SKILL.md") from exc
    if not metadata["instructions"]:
        raise SkillPackageError("Packaged SKILL.md requires Markdown instructions")
    if metadata["name"] != root:
        raise SkillPackageError("Skill archive root must match the SKILL.md name")
    members = {path: sha256_hex(content) for path, content in sorted(files.items())}
    scripts = tuple(path for path in members if path.startswith("scripts/"))
    references = tuple(path for path in members if path.startswith("references/"))
    return SkillPackage(body, metadata, members, scripts, references, unpacked_bytes, member_count)


async def archive_skill_package(
    package: SkillPackage,
    *,
    workspace_id: uuid.UUID,
    skill_id: uuid.UUID,
    storage: ObjectStorage | None = None,
) -> SkillPackageReference:
    """Archive verified bytes before the transaction publishes the binding."""
    package.validate_executable_limits()
    digest = package.sha256
    reference = SkillPackageReference(LOGICAL_SKILL_PACKAGES, f"{workspace_id}/{skill_id}/{digest}.zip", digest)
    adapter = storage if storage is not None else create_object_storage(reference.storage)
    try:
        await adapter.upload(reference.object_key, package.body, "application/zip")
        archived_bytes = await adapter.download(reference.object_key)
    except Exception as exc:  # The storage port surfaces backend-specific failures.
        raise SkillArchiveUnavailableError("Skill package storage is unavailable") from exc
    if sha256_hex(archived_bytes) != digest:
        raise SkillArchiveUnavailableError("Archived Skill package failed read-back verification")
    return reference


def python_script(package: SkillPackage, path: str) -> str:
    """Resolve a declared script to its validated ZIP path for the Sandbox."""
    if path not in package.scripts or PurePosixPath(path).suffix != ".py":
        raise SkillPackageError("Script must be a packaged Python file under scripts/")
    if package.metadata["environment_dependencies"]:
        raise SkillPackageError("Script environment dependencies require an approved Sandbox environment")
    return f"{package.metadata['name']}/{path}"
