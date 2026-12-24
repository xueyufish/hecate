"""One-shot Docker execution for governed Python workloads."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import Any
from uuid import uuid4

from hecate_sandbox.sandbox.executor import SandboxResult

_IMAGE = "python:3.12-slim-bookworm"
_TIMEOUT = 30
_OUTPUT_LIMIT = 256 * 1024
_FRAME_LIMIT = 16 * 1024
_FRAME_PREFIX = b"\x1ehecate "
_REQUEST_LIMIT = 16
_BOOTSTRAP = 'import json, sys; exec(compile(json.loads(sys.stdin.buffer.readline()), "<controlled>", "exec"))'

GatewayCall = Callable[[str, dict[str, Any]], Awaitable[Any]]


class ControlledSandboxUnavailableError(RuntimeError):
    """The Docker sandbox could not be provisioned before executing any code."""


async def _serve_gateway_frame(frame: bytes, gateway: GatewayCall, writer: asyncio.StreamWriter) -> None:
    try:
        request = json.loads(frame)
        if (
            not isinstance(request, dict)
            or set(request) != {"name", "arguments"}
            or not isinstance(request["name"], str)
            or not isinstance(request["arguments"], dict)
        ):
            raise ValueError("invalid gateway request")
        result = await gateway(request["name"], request["arguments"])
        reply = json.dumps({"result": result}, allow_nan=False).encode()
        if len(reply) > _FRAME_LIMIT:
            raise ValueError("gateway response exceeds limit")
    except Exception:
        reply = b'{"error":"Gateway denied or could not complete the operation"}'
    writer.write(reply + b"\n")
    await writer.drain()


# Installed only for workloads that have a host-bound gateway callback.
GATEWAY_CLIENT_SOURCE = """
import json as _gateway_json
import sys as _gateway_sys
import types as _gateway_types

def _gateway_call(name, arguments):
    frame = _gateway_json.dumps({"name": name, "arguments": arguments}, allow_nan=False).encode()
    if len(frame) > 16 * 1024:
        raise ValueError("Gateway request exceeds limit")
    _gateway_sys.stdout.buffer.write(b"\\x1ehecate " + frame + b"\\n")
    _gateway_sys.stdout.buffer.flush()
    response = _gateway_json.loads(_gateway_sys.stdin.buffer.readline(16 * 1024 + 2))
    if "error" in response:
        raise PermissionError(response["error"])
    return response["result"]

_gateway_module = _gateway_types.ModuleType("hecate_gateway")
_gateway_module.call = _gateway_call
_gateway_sys.modules["hecate_gateway"] = _gateway_module
"""


async def _docker(
    *arguments: str, payload: bytes | None = None, gateway: GatewayCall | None = None
) -> tuple[int, bytes, bytes]:
    process = await asyncio.create_subprocess_exec(
        "docker",
        *arguments,
        stdin=asyncio.subprocess.PIPE if payload is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        limit=_OUTPUT_LIMIT,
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

    async def read_mediated_stdout(stream: asyncio.StreamReader, call: GatewayCall) -> bytes:
        if process.stdin is None:
            raise RuntimeError("controlled sandbox input pipe is unavailable")
        output = bytearray()
        requests = 0
        async for line in stream:
            log, separator, frame = line.partition(_FRAME_PREFIX)
            output.extend(log)
            if len(output) > _OUTPUT_LIMIT:
                raise RuntimeError("controlled sandbox output limit exceeded")
            if separator:
                requests += 1
                if requests > _REQUEST_LIMIT or len(frame) > _FRAME_LIMIT + 1:
                    raise RuntimeError("controlled sandbox gateway quota exceeded")
                await _serve_gateway_frame(frame, call, process.stdin)
        return bytes(output)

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
                if gateway is None:
                    process.stdin.close()

    stdout_task = asyncio.create_task(
        read_mediated_stdout(process.stdout, gateway) if gateway is not None else read_output(process.stdout)
    )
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


async def execute_controlled_python(source: str, *, gateway: GatewayCall | None = None) -> SandboxResult:
    """Run Python without inherited host inputs, network attachments or mounts."""
    name = f"hecate-controlled-{uuid4().hex}"
    payload = (
        (json.dumps(GATEWAY_CLIENT_SOURCE + source) + "\n").encode() if gateway is not None else source.encode("utf-8")
    )
    command = ["-u", "-c", _BOOTSTRAP] if gateway is not None else ["-"]
    if len(payload) > 1024 * 1024:
        raise ValueError("controlled Python source exceeds the input limit")
    created = False
    docker_missing = False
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
                *command,
            )
            if code:
                raise ControlledSandboxUnavailableError("controlled sandbox could not be created")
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
            start_args = ("start", "--attach", "--interactive", name)
            if gateway is None:
                _, stdout, stderr = await _docker(*start_args, payload=payload)
            else:
                _, stdout, stderr = await _docker(*start_args, payload=payload, gateway=gateway)
            code, raw, _ = await _docker("inspect", "--type", "container", "--format", "{{json .State}}", name)
            state = json.loads(raw) if code == 0 else {}
            if state.get("Status") != "exited" or type(state.get("ExitCode")) is not int or state.get("Error"):
                raise RuntimeError("controlled sandbox process outcome is unknown")
            return SandboxResult(state["ExitCode"], stdout.decode(errors="replace"), stderr.decode(errors="replace"))
    except FileNotFoundError as exc:
        if created:
            raise
        docker_missing = True
        raise ControlledSandboxUnavailableError("Docker executable is unavailable") from exc
    except TimeoutError:
        return SandboxResult(-1, "", "Execution timed out", timed_out=True)
    finally:
        if not docker_missing:
            async with asyncio.timeout(10):
                code, _, _ = await _docker("rm", "-f", name)
                if created and code:
                    raise RuntimeError("controlled sandbox cleanup failed")
