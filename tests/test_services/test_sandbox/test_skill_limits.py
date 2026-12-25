"""Executable Skill archive resource limits and Sandbox enforcement."""

from __future__ import annotations

import hashlib
import io
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from hecate_sandbox.sandbox.skill import ApprovedSkillBundle, execute_skill_bundle
from hecate_sandbox.sandbox.skill_limits import (
    MAX_EXECUTABLE_ARCHIVE_BYTES,
    MAX_EXECUTABLE_MEMBERS,
    MAX_EXECUTABLE_UNPACKED_BYTES,
    validate_executable_skill_limits,
)

_LIMITS = [
    ("archive_bytes", MAX_EXECUTABLE_ARCHIVE_BYTES, "raw archive size"),
    ("unpacked_bytes", MAX_EXECUTABLE_UNPACKED_BYTES, "unpacked archive size"),
    ("member_count", MAX_EXECUTABLE_MEMBERS, "archive member count"),
]


@pytest.mark.parametrize(("dimension", "maximum", "error"), _LIMITS)
def test_executable_limits_are_inclusive(dimension, maximum, error):
    sizes = dict(archive_bytes=0, unpacked_bytes=0, member_count=0)
    for value in (maximum - 1, maximum):
        validate_executable_skill_limits(**(sizes | {dimension: value}))
    with pytest.raises(ValueError, match=error):
        validate_executable_skill_limits(**(sizes | {dimension: maximum + 1}))


@pytest.mark.parametrize(("dimension", "_maximum", "error"), _LIMITS)
@pytest.mark.parametrize("value", [-1, True, False, 1.0, "1", None])
def test_executable_limits_reject_invalid_sizes(dimension, _maximum, error, value):
    sizes = dict(archive_bytes=0, unpacked_bytes=0, member_count=0)
    with pytest.raises(ValueError, match=error):
        validate_executable_skill_limits(**(sizes | {dimension: value}))


def _archive(*, script: bytes, directory_count: int = 0, compress: bool = False) -> bytes:
    output = io.BytesIO()
    with ZipFile(output, "w") as archive:
        if compress:
            archive.writestr("main.py", script, compress_type=ZIP_DEFLATED)
        else:
            archive.writestr("main.py", script)
        for index in range(directory_count):
            archive.writestr(f"assets/{index}/", "")
    return output.getvalue()


@pytest.mark.parametrize(
    ("script_size", "directory_count", "compress", "error"),
    [
        (600 * 1024, 0, False, "raw archive size"),
        (MAX_EXECUTABLE_UNPACKED_BYTES + 1, 0, True, "unpacked archive size"),
        (0, MAX_EXECUTABLE_MEMBERS, False, "archive member count"),
    ],
)
async def test_executor_rejects_oversized_archives(script_size, directory_count, compress, error):
    content = _archive(script=b" " * script_size, directory_count=directory_count, compress=compress)
    bundle = ApprovedSkillBundle("workspace", "published", content, "main.py")
    with pytest.raises(ValueError, match=error):
        await execute_skill_bundle(bundle, package_sha256=hashlib.sha256(content).hexdigest(), argv=[])
