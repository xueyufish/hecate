"""One-shot Docker execution for governed Python workloads."""

from __future__ import annotations

import asyncio
import json
from contextlib import suppress
from uuid import uuid4

from hecate_sandbox.sandbox.executor import SandboxResult

_IMAGE = "python:3.12-slim-bookworm"
_TIMEOUT = 30
_OUTPUT_LIMIT = 256 * 1024


async def _docker(*arguments: str, payload: bytes | None = None) -> tuple[int, bytes, bytes]:
    process = await asyncio.create_subprocess_exec(
        "docker",
        *arguments,
        stdin=asyncio.subprocess.PIPE if payload is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    if process.stdout is None or process.stderr is None:
        raise RuntimeError("controlled sandbox output pipes are unavailable")

    async def read_output(stream: asyncio.StreamReader) -> bytes:
        data = bytearray()
        while chunk := await stream.read(65536):
            data.extend(chunk)
            if len(data) > _OUTPUT_LIMIT:
                raise RuntimeError("controlled sandbox output limit exceeded")
        return bytes(data)

    async def send_input() -> None:
        if payload is not None:
            if process.stdin is None:
                raise RuntimeError("controlled sandbox input pipe is unavailable")
            try:
                process.stdin.write(payload)
                await process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                process.stdin.close()

    stdout_task = asyncio.create_task(read_output(process.stdout))
    stderr_task = asyncio.create_task(read_output(process.stderr))
    input_task = asyncio.create_task(send_input())
    tasks = (stdout_task, stderr_task, input_task)
    try:
        stdout, stderr, _ = await asyncio.gather(stdout_task, stderr_task, input_task)
        return await process.wait(), stdout, stderr
    finally:
        for task in tasks:
            task.cancel()
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
        await asyncio.gather(*tasks, return_exceptions=True)
        if process.returncode is None:
            await process.communicate()


async def execute_controlled_python(source: str) -> SandboxResult:
    """Run Python without inherited host inputs, network attachments or mounts."""
    name = f"hecate-controlled-{uuid4().hex}"
    payload = source.encode("utf-8")
    if len(payload) > 1024 * 1024:
        raise ValueError("controlled Python source exceeds the input limit")
    created = False
    try:
        async with asyncio.timeout(_TIMEOUT):
            code, _, _ = await _docker(
                "create",
                "--name",
                name,
                "--pull",
                "never",
                "--interactive",
                "--network",
                "none",
                "--read-only",
                "--tmpfs",
                "/scratch:rw,nosuid,nodev,noexec,size=16m",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                "--user",
                "65534:65534",
                "--memory",
                "128m",
                "--cpus",
                "0.5",
                "--pids-limit",
                "32",
                "--log-driver",
                "none",
                "--entrypoint",
                "/usr/bin/env",
                _IMAGE,
                "-i",
                "/usr/local/bin/python",
                "-I",
                "-B",
                "-",
            )
            if code:
                raise RuntimeError("controlled sandbox could not be created")
            created = True
            code, raw, _ = await _docker("inspect", "--type", "container", name)
            if code:
                raise RuntimeError("controlled sandbox inspection failed")
            (container,) = json.loads(raw)
            host = container["HostConfig"]
            if (
                host["NetworkMode"] != "none"
                or set(container["NetworkSettings"]["Networks"]) != {"none"}
                or container["Mounts"]
                or host["Privileged"]
                or host["PidMode"]
                or host["IpcMode"] == "host"
                or host["Devices"]
                or host["CapAdd"]
                or host["CapDrop"] != ["ALL"]
                or host["Tmpfs"] != {"/scratch": "rw,nosuid,nodev,noexec,size=16m"}
                or not host["ReadonlyRootfs"]
                or "no-new-privileges" not in host["SecurityOpt"]
                or container["Config"]["User"] != "65534:65534"
            ):
                raise RuntimeError("controlled sandbox isolation could not be verified")
            _, stdout, stderr = await _docker("start", "--attach", "--interactive", name, payload=payload)
            code, raw, _ = await _docker("inspect", "--type", "container", "--format", "{{json .State}}", name)
            state = json.loads(raw) if code == 0 else {}
            if state.get("Status") != "exited" or type(state.get("ExitCode")) is not int or state.get("Error"):
                raise RuntimeError("controlled sandbox process outcome is unknown")
            return SandboxResult(state["ExitCode"], stdout.decode(errors="replace"), stderr.decode(errors="replace"))
    except TimeoutError:
        return SandboxResult(-1, "", "Execution timed out", timed_out=True)
    finally:
        async with asyncio.timeout(10):
            code, _, _ = await _docker("rm", "-f", name)
            if created and code:
                raise RuntimeError("controlled sandbox cleanup failed")
