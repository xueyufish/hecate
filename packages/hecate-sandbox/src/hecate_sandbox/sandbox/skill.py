"""Validate and execute a server-resolved Python Skill bundle."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import stat
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any
from zipfile import ZipFile

from hecate_sandbox.sandbox.controlled import GatewayCall, execute_controlled_python
from hecate_sandbox.sandbox.executor import SandboxResult
from hecate_sandbox.sandbox.skill_limits import validate_executable_skill_limits


@dataclass(frozen=True, slots=True)
class ApprovedSkillBundle:
    """Immutable bytes and the script approved by the trusted Skill resolver."""

    workspace_id: str
    version: str
    archive: bytes
    script: str
    required_dependencies: tuple[str, ...] = ()
    gateway_tools: frozenset[str] = frozenset()


async def execute_skill_bundle(
    bundle: ApprovedSkillBundle, *, package_sha256: str, argv: list[str], gateway: GatewayCall | None = None
) -> SandboxResult:
    """Run a verified archive using only the controlled image's standard library."""
    if bundle.required_dependencies:
        raise ValueError("The controlled Python image has no approved external dependencies")
    archive_bytes = len(bundle.archive)
    validate_executable_skill_limits(archive_bytes=archive_bytes, unpacked_bytes=0, member_count=0)
    if hashlib.sha256(bundle.archive).hexdigest() != package_sha256:
        raise ValueError("Skill package digest does not match the approved bundle")
    if not bundle.script.endswith(".py"):
        raise ValueError("Skill script must be Python")
    with ZipFile(io.BytesIO(bundle.archive)) as archive:
        files = archive.infolist()
        validate_executable_skill_limits(
            archive_bytes=archive_bytes,
            unpacked_bytes=sum(file.file_size for file in files),
            member_count=len(files),
        )
        names = set()
        for file in files:
            path = PurePosixPath(file.filename)
            mode = stat.S_IFMT(file.external_attr >> 16)
            if (
                path.is_absolute()
                or ".." in path.parts
                or not path.parts
                or "\\" in file.filename
                or path.as_posix() != file.filename.rstrip("/")
                or mode not in {0, stat.S_IFREG, stat.S_IFDIR}
                or path in names
            ):
                raise ValueError("Skill archive contains an invalid member")
            names.add(path)
        if not any(file.filename == bundle.script and not file.is_dir() for file in files):
            raise ValueError("Approved script is missing from the Skill bundle")

    if bundle.gateway_tools and gateway is None:
        raise PermissionError("Skill gateway capability has no governed outlet")

    async def authorized_gateway(name: str, arguments: dict[str, Any]) -> Any:
        if gateway is None or name not in bundle.gateway_tools:
            raise PermissionError("Skill package is not authorized for this Gateway operation")
        return await gateway(name, arguments)

    encoded = base64.b64encode(bundle.archive).decode("ascii")
    parameters = json.dumps([bundle.script, argv])
    return await execute_controlled_python(
        f"""import base64, io, json, os, runpy, sys, tempfile, zipfile
script, argv = json.loads({parameters!r})
with tempfile.TemporaryDirectory(dir='/scratch') as directory:
    with zipfile.ZipFile(io.BytesIO(base64.b64decode({encoded!r}))) as package:
        package.extractall(directory)
    os.chdir(directory)
    sys.argv = [script, *argv]
    sys.path.insert(0, directory)
    runpy.run_path(script, run_name='__main__')
""",
        gateway=authorized_gateway if bundle.gateway_tools else None,
    )
