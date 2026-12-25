"""Tests for the isolated governed execution path."""

from __future__ import annotations

import hashlib
import io
import shutil
import subprocess
import uuid
from dataclasses import replace
from zipfile import ZipFile

import pytest
from hecate_sandbox.environment.manager import EnvironmentManager
from hecate_sandbox.sandbox import controlled
from hecate_sandbox.sandbox.skill import ApprovedSkillBundle, execute_skill_bundle
from hecate_sandbox.sandbox.skill_limits import MAX_EXECUTABLE_ARCHIVE_BYTES


def _bundle(script: str = "main.py") -> ApprovedSkillBundle:
    content = io.BytesIO()
    with ZipFile(content, mode="w") as archive:
        archive.writestr(script, "import sys\nfrom helper import greeting\nprint(greeting, sys.argv[1])")
        archive.writestr("helper.py", "greeting = 'hello'")
    return ApprovedSkillBundle("workspace", "published", content.getvalue(), script)


async def test_managed_local_shell_rejects_required_isolation(monkeypatch, tmp_path):
    monkeypatch.setattr("hecate.core.config.settings.AGENT_ENV_NETWORK_POLICY", "deny_all")
    env = await EnvironmentManager(root=str(tmp_path), backend="local").get_or_create("agent")
    with pytest.raises(RuntimeError, match="cannot enforce"):
        await env.exec_shell(["echo", "unreachable"])


async def test_inspection_failure_never_starts_workload(monkeypatch):
    commands = []

    async def docker(*args, payload=None):
        commands.append(args[0])
        return (-1 if args[0] == "inspect" else 0), b"", b""

    monkeypatch.setattr(controlled, "_docker", docker)
    with pytest.raises(RuntimeError, match="inspection failed"):
        await controlled.execute_controlled_python("print(42)")
    assert commands == ["create", "inspect", "rm"]


async def test_bundle_rejects_digest_mismatch():
    with pytest.raises(ValueError, match="digest"):
        await execute_skill_bundle(_bundle(), package_sha256="0" * 64, argv=[])


async def test_bundle_rejects_path_outside_archive():
    bundle = _bundle("../main.py")
    with pytest.raises(ValueError, match="invalid member"):
        await execute_skill_bundle(bundle, package_sha256=hashlib.sha256(bundle.archive).hexdigest(), argv=[])


async def test_bundle_rejects_undeployed_dependencies():
    bundle = replace(_bundle(), required_dependencies=("requests==2.32.5",))
    with pytest.raises(ValueError, match="no approved external dependencies"):
        await execute_skill_bundle(bundle, package_sha256=hashlib.sha256(bundle.archive).hexdigest(), argv=[])


@pytest.fixture
def controlled_image():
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


async def test_real_bundle_executes_through_governed_runtime(controlled_image, db_session, tmp_path):
    from hecate.core.composition.runtime_port_adapter import create_runtime_port
    from hecate.tools.tool.builtin import BuiltInToolExecutor
    from hecate.tools.tool.registry import ToolRegistry

    workspace_id = uuid.uuid4()
    bundle = replace(_bundle(), workspace_id=str(workspace_id))
    registry = ToolRegistry(db_session, BuiltInToolExecutor(None, str(tmp_path)), workspace_id=workspace_id)
    port = create_runtime_port(db_session, None, registry, workspace_id=workspace_id, identity={"actor": "skill-test"})
    result = await port.tool_execute_sandbox(
        "execute_skill_script",
        {
            "skill_version": bundle.version,
            "package_sha256": hashlib.sha256(bundle.archive).hexdigest(),
            "script": bundle.script,
            "argv": ["world"],
        },
        {"_approved_skill_bundle": bundle},
    )
    assert result["exit_code"] == 0, result["stderr"]
    assert result["stdout"] == "hello world\n"


async def test_real_sandbox_has_only_loopback_and_clean_environment(controlled_image, monkeypatch):
    monkeypatch.setenv("HECATE_TEST_HOST_SECRET", "not-for-the-workload")
    result = await controlled.execute_controlled_python(
        "import os, socket\n"
        "assert set(name for _, name in socket.if_nameindex()) == {'lo'}\n"
        "assert 'HECATE_TEST_HOST_SECRET' not in os.environ\n"
        "assert os.getuid() != 0\n"
        "print('isolated')\n"
    )
    assert result.exit_code == 0, result.stderr
    assert result.stdout == "isolated\n"


@pytest.mark.parametrize("mediated", [False, True])
async def test_real_bundle_at_raw_archive_limit(controlled_image, mediated):
    script = "import sys\nprint(sys.argv[1])"
    output = io.BytesIO()
    with ZipFile(output, "w") as archive:
        archive.writestr("main.py", script)
        archive.writestr("padding.txt", "")
    padding = MAX_EXECUTABLE_ARCHIVE_BYTES - len(output.getvalue())
    output = io.BytesIO()
    with ZipFile(output, "w") as archive:
        archive.writestr("main.py", script)
        archive.writestr("padding.txt", b" " * padding)
    content = output.getvalue()
    assert len(content) == MAX_EXECUTABLE_ARCHIVE_BYTES

    async def gateway(name, arguments):
        pytest.fail("The Skill has no Gateway calls")

    bundle = ApprovedSkillBundle(
        "workspace",
        "published",
        content,
        "main.py",
        gateway_tools=frozenset({"test"}) if mediated else frozenset(),
    )
    result = await execute_skill_bundle(
        bundle,
        package_sha256=hashlib.sha256(content).hexdigest(),
        argv=['test "argument"'],
        gateway=gateway if mediated else None,
    )
    assert result.exit_code == 0, result.stderr
    assert result.stdout == 'test "argument"\n'
