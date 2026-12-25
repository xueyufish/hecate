"""Run the Deep Agents graph in a networkless container backed by host RPC."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import suppress
from dataclasses import asdict
from typing import Any

from hecate_deepagents import CompactionOptions, DeepAgentsAdapter, ExecutionLimits, ToolBridge, ToolDefinition
from hecate_deepagents.adapter import ModelCallLimitError, RunHandle, RunResult
from hecate_deepagents.checkpoint import CheckpointCorruptError, CheckpointStoreUnavailableError
from hecate_deepagents.model import CancelRequestedError, ModelAdmissionRefusedError
from hecate_deepagents.tools import (
    ActionExecutionRef,
    ControlledActionResult,
    ExecutionLeaseLostError,
    HarnessPauseRequested,
    OutcomeUnknownBlockError,
    ToolProposal,
)
from hecate_runtime.harness_checkpoint import HarnessCheckpointRecord, HarnessCheckpointStore, LeaseFence
from hecate_runtime.no_progress import NoProgressLimitError

_PROTOCOL = "hecate-runner-harness/1"
_MAX_FRAME = 16 * 1024 * 1024
_USER = "65534:65534"


class IsolatedWorkerError(RuntimeError):
    """The required isolated Runner worker could not be used."""


class _WorkerExecutionTimeoutError(TimeoutError):
    """The worker reached its configured execution timeout after startup."""


def _message(value: bytes) -> dict[str, Any]:
    if not value or not value.endswith(b"\n") or len(value) > _MAX_FRAME:
        raise IsolatedWorkerError("isolated worker returned an invalid frame")
    frame = json.loads(value)
    if not isinstance(frame, dict):
        raise IsolatedWorkerError("isolated worker frame must be an object")
    return frame


def _frame(value: dict[str, Any]) -> bytes:
    encoded = (json.dumps(value, allow_nan=False, separators=(",", ":")) + "\n").encode()
    if len(encoded) > _MAX_FRAME:
        raise IsolatedWorkerError("isolated worker frame exceeds its size bound")
    return encoded


async def _docker(*args: str) -> bytes:
    async with asyncio.timeout(20):
        process = await asyncio.create_subprocess_exec(
            "docker", *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
        try:
            output, _ = await process.communicate()
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
    if process.returncode:
        raise IsolatedWorkerError(f"Docker {args[0]} failed for the isolated Runner worker")
    return output


def _verify_container(raw: bytes, image: str) -> None:
    (container,) = json.loads(raw)
    config, host = container["Config"], container["HostConfig"]
    if (
        container["Image"] != image
        or config["User"] != _USER
        or host["NetworkMode"] != "none"
        or set(container["NetworkSettings"]["Networks"]) != {"none"}
        or not host["ReadonlyRootfs"]
        or host["Privileged"]
        or host["CapAdd"]
        or host["CapDrop"] != ["ALL"]
        or "no-new-privileges" not in host["SecurityOpt"]
        or container["Mounts"]
        or host["Devices"]
        or host["LogConfig"]["Type"] != "none"
        or host["PidMode"]
        or host["IpcMode"] == "host"
    ):
        raise IsolatedWorkerError("Docker did not establish the required Runner isolation")


def _fault(error: Exception) -> dict[str, Any]:
    details: dict[str, Any] = {}
    if isinstance(error, HarnessPauseRequested):
        details = {"wait": error.wait}
    elif isinstance(error, NoProgressLimitError):
        details = {"evidence": error.evidence}
    elif isinstance(error, OutcomeUnknownBlockError):
        details = {"action_ref": error.action_ref}
    return {"error": type(error).__name__, "message": str(error), "details": details}


def _raise_fault(frame: dict[str, Any]) -> None:
    name = frame["error"]
    message = frame.get("message", "isolated worker request failed")
    details = frame.get("details") or {}
    specific = {
        "CancelRequestedError": CancelRequestedError,
        "ModelAdmissionRefusedError": ModelAdmissionRefusedError,
        "ModelCallLimitError": ModelCallLimitError,
        "ExecutionLeaseLostError": ExecutionLeaseLostError,
        "OutcomeUnknownBlockError": OutcomeUnknownBlockError,
        "CheckpointStoreUnavailableError": CheckpointStoreUnavailableError,
        "CheckpointCorruptError": CheckpointCorruptError,
        "ValueError": ValueError,
    }
    if name == "HarnessPauseRequested":
        raise HarnessPauseRequested(details["wait"])
    if name == "NoProgressLimitError":
        raise NoProgressLimitError(details["evidence"])
    raise specific.get(name, IsolatedWorkerError)(message, **details)


class IsolatedDeepAgentsAdapter(DeepAgentsAdapter):
    """Keep the Runner's live authorities on the host and run the graph in Docker."""

    def __init__(self, image: str, *, renew_lease: Callable[[], None], lease_heartbeat: float, **options: Any) -> None:
        super().__init__(**options)
        self._image = image
        self._renew_lease = renew_lease
        self._lease_heartbeat = lease_heartbeat

    async def _execute(
        self,
        handle: RunHandle,
        messages: list[dict[str, Any]] | None,
        *,
        resume: bool = False,
        input_revision_ids: dict[int, str] | None = None,
    ) -> RunResult:
        handle._started = True
        try:
            if handle._cancel_flag.is_set():
                raise asyncio.CancelledError
            value = await self._remote(
                handle.run_id, "run", [messages, resume, sorted((input_revision_ids or {}).items())]
            )
            result = RunResult(**{**value, "events": tuple(value["events"])})
            for event in result.events:
                handle._collector.emit(event)
            return result
        except asyncio.CancelledError:
            return RunResult(handle.run_id, "cancelled", error="cancelled by host request")
        except _WorkerExecutionTimeoutError:
            return RunResult(handle.run_id, "failed", error="execution timed out")
        except Exception as error:  # noqa: BLE001 - a failed transport never falls back to a host graph
            return RunResult(handle.run_id, "stopped", error=f"isolated Runner worker: {error}")
        finally:
            handle._collector.close()

    async def checkpoint_has_input_revision(
        self, run_id: str, revision_id: str, *, expected_messages: list[dict[str, Any]] | None = None
    ) -> bool:
        """Check a persisted revision inside the isolated worker."""
        return bool(await self._remote(run_id, "revision", [revision_id, expected_messages]))

    async def checkpoint_has_tool_calls(
        self, run_id: str, call_ids: set[str], *, message_id: str | None = None
    ) -> bool:
        """Verify a prior proposal inside the isolated worker."""
        return bool(await self._remote(run_id, "tool_calls", [sorted(call_ids), message_id]))

    async def checkpoint_model_messages(self, run_id: str) -> list[dict[str, Any]]:
        """Decode recovery inputs inside the isolated worker."""
        messages: list[dict[str, Any]] = await self._remote(run_id, "messages", [])
        return messages

    async def _remote(self, run_id: str, operation: str, args: list[Any]) -> Any:
        async def maintain_lease() -> None:
            while True:
                self._renew_lease()
                await asyncio.sleep(self._lease_heartbeat)

        heartbeat = asyncio.create_task(maintain_lease())
        worker = asyncio.create_task(self._call_container(run_id, operation, args))
        try:
            finished, _ = await asyncio.wait((heartbeat, worker), return_when=asyncio.FIRST_COMPLETED)
            if heartbeat in finished:
                await heartbeat
            return await worker
        finally:
            heartbeat.cancel()
            worker.cancel()
            await asyncio.gather(heartbeat, worker, return_exceptions=True)

    async def _call_container(self, run_id: str, operation: str, args: list[Any]) -> Any:
        container = "hecate-runner-" + uuid.uuid4().hex
        process: asyncio.subprocess.Process | None = None
        created = False
        creating = asyncio.create_task(
            _docker(
                "create",
                "--name",
                container,
                "--label",
                f"com.hecate.runner.thread={run_id}",
                "--pull",
                "never",
                "-i",
                "--network",
                "none",
                "--log-driver",
                "none",
                "--read-only",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                "--user",
                _USER,
                "--pids-limit",
                "128",
                "--memory",
                "768m",
                "--tmpfs",
                "/scratch:rw,nosuid,nodev,noexec,size=64m",
                "--entrypoint",
                "/usr/bin/env",
                self._image,
                "-i",
                "HOME=/scratch",
                "TMPDIR=/scratch",
                "/usr/local/bin/python",
                "-IB",
                "-m",
                "hecate_runner.isolated_harness",
            )
        )
        try:
            try:
                await asyncio.shield(creating)
            except asyncio.CancelledError:
                await asyncio.gather(creating, return_exceptions=True)
                created = not creating.cancelled() and creating.exception() is None
                raise
            created = True
            _verify_container(await _docker("inspect", container), self._image)
            process = await asyncio.create_subprocess_exec(
                "docker",
                "start",
                "-ai",
                container,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=_MAX_FRAME,
            )
            if process.stdout is None or process.stdin is None:
                raise IsolatedWorkerError("Docker did not attach the worker protocol streams")
            async with asyncio.timeout(30):
                hello = _message(await process.stdout.readline())
                if hello != {"hello": _PROTOCOL}:
                    raise IsolatedWorkerError("incompatible isolated worker handshake")
            binding = self.binding_for(run_id).binding_digest
            bridge = self._tool_bridge
            lease = self._lease
            process.stdin.write(
                _frame(
                    {
                        "operation": operation,
                        "args": args,
                        "run": run_id,
                        "binding": binding,
                        "configuration": {
                            "system_prompt": self._system_prompt,
                            "model_config": self._model_config,
                            "limits": asdict(self._limits),
                            "thread_files": self._thread_files,
                            "compaction": asdict(self._compaction) if self._compaction is not None else None,
                            "agent_name": self._agent_name,
                            "agent_version": self._agent_version,
                            "synchronous_checkpoints": self._synchronous_checkpoints,
                            "tools": [asdict(tool) for tool in bridge.definitions.values()] if bridge else [],
                            "observation": self._observation_check is not None,
                            "offload": self._offload_sink is not None,
                            "epoch": lease.fencing_token,
                        },
                    }
                )
            )
            await process.stdin.drain()
            try:
                async with asyncio.timeout(self._limits.timeout_seconds):
                    while True:
                        incoming = _message(await process.stdout.readline())
                        if "return" in incoming:
                            return incoming["return"]
                        if "error" in incoming:
                            _raise_fault(incoming)
                        if operation != "run" and incoming.get("call") not in {"load", "latest", "epoch", "list"}:
                            raise IsolatedWorkerError(
                                "checkpoint inspection attempted to request a writable capability"
                            )
                        await self._serve(incoming, process.stdin, run_id, binding)
            except TimeoutError as error:
                raise _WorkerExecutionTimeoutError("isolated execution timed out") from error
        finally:
            try:
                if created:
                    await _docker("rm", "-f", container)
            finally:
                if process is not None and process.returncode is None:
                    with suppress(ProcessLookupError):
                        process.kill()
                    await process.wait()

    async def _serve(self, request: dict[str, Any], writer: asyncio.StreamWriter, run_id: str, binding: str) -> None:
        method, args = request["call"], request["args"]
        try:
            if method == "model":
                async for chunk in self._managed_stream(*args):
                    writer.write(_frame({"chunk": chunk}))
                    await writer.drain()
                response = {"value": None}
            else:
                response = {"value": await self._invoke(method, args, run_id, binding)}
        except Exception as error:  # noqa: BLE001 - preserve typed decisions over the wire
            response = _fault(error)
        writer.write(_frame(response))
        await writer.drain()

    async def _invoke(self, method: str, args: list[Any], run_id: str, binding: str) -> Any:
        gateway = self._gateway
        store = self._checkpoint_store
        if store is None:
            raise IsolatedWorkerError("worker has no checkpoint authority")
        if method == "register":
            return await gateway.register_batch([ToolProposal(**item) for item in args[0]])
        if method == "recover":
            return {key: asdict(ref) for key, ref in (await gateway.recover_pending_batch()).items()}
        if method == "resolve":
            ref = await gateway.resolve(args[0])
            return asdict(ref) if ref else None
        if method == "execute":
            return asdict(await gateway.execute(ActionExecutionRef(**args[0])))
        if method == "observe" and self._observation_check is not None:
            await self._observation_check()
            return None
        if method == "offload" and self._offload_sink is not None:
            return await self._offload_sink(*args)
        if method == "save":
            record = HarnessCheckpointRecord(**args[0])
            if record.thread_id != run_id or record.binding_digest != binding:
                raise IsolatedWorkerError("worker checkpoint is outside the assigned binding")
            epoch = await store.current_epoch(run_id, record.checkpoint_ns)
            lease_floor = self._lease.fencing_token
            if not lease_floor <= record.write_epoch <= max(epoch + 1, lease_floor):
                raise ExecutionLeaseLostError("worker submitted an invalid checkpoint epoch")
            await store.save(record, expected_lease=self._lease)
            return None
        if method in {"load", "latest", "epoch", "list"}:
            namespace = args[0]
            if not isinstance(namespace, str) or len(namespace) > 512:
                raise IsolatedWorkerError("worker checkpoint namespace is invalid")
            if method == "epoch":
                return await store.current_epoch(run_id, namespace)
            if method == "list":
                return [
                    asdict(row) for row in await store.list(run_id, namespace, limit=max(0, min(int(args[1]), 100)))
                ]
            record_value = await (
                store.load(run_id, namespace, args[1]) if method == "load" else store.load_latest(run_id, namespace)
            )
            return asdict(record_value) if record_value is not None else None
        raise IsolatedWorkerError("worker requested an unsupported capability")


class _Wire:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()

    @staticmethod
    def write(frame: dict[str, Any]) -> None:
        sys.stdout.buffer.write(_frame(frame))
        sys.stdout.buffer.flush()

    @staticmethod
    def read() -> dict[str, Any]:
        return _message(sys.stdin.buffer.readline(_MAX_FRAME + 1))

    async def call(self, method: str, *args: Any) -> Any:
        async with self._lock:
            await asyncio.to_thread(self.write, {"call": method, "args": args})
            response = await asyncio.to_thread(self.read)
            if "error" in response:
                _raise_fault(response)
            return response["value"]

    async def model(self, messages: list[dict[str, Any]], config: dict[str, Any]) -> AsyncIterator[dict]:
        async with self._lock:
            await asyncio.to_thread(self.write, {"call": "model", "args": [messages, config]})
            while True:
                response = await asyncio.to_thread(self.read)
                if "error" in response:
                    _raise_fault(response)
                if "chunk" not in response:
                    return
                yield response["chunk"]


class _WorkerCheckpoints(HarnessCheckpointStore):
    def __init__(self, wire: _Wire, run_id: str) -> None:
        self._wire, self._run_id = wire, run_id

    async def _request(self, operation: str, thread_id: str, *args: Any) -> Any:
        if thread_id != self._run_id:
            raise CheckpointStoreUnavailableError("checkpoint thread is outside the worker assignment")
        return await self._wire.call(operation, *args)

    async def load(self, thread_id: str, checkpoint_ns: str, checkpoint_id: str) -> HarnessCheckpointRecord | None:
        value = await self._request("load", thread_id, checkpoint_ns, checkpoint_id)
        return HarnessCheckpointRecord(**value) if value is not None else None

    async def load_latest(self, thread_id: str, checkpoint_ns: str) -> HarnessCheckpointRecord | None:
        value = await self._request("latest", thread_id, checkpoint_ns)
        return HarnessCheckpointRecord(**value) if value is not None else None

    async def current_epoch(self, thread_id: str, checkpoint_ns: str) -> int:
        return int(await self._request("epoch", thread_id, checkpoint_ns))

    async def save(self, record: HarnessCheckpointRecord, *, expected_lease: LeaseFence | None = None) -> None:
        await self._request("save", record.thread_id, asdict(record))

    async def list(self, thread_id: str, checkpoint_ns: str, *, limit: int = 10) -> list[HarnessCheckpointRecord]:
        return [
            HarnessCheckpointRecord(**value) for value in await self._request("list", thread_id, checkpoint_ns, limit)
        ]

    async def delete_thread(self, thread_id: str) -> int:
        raise CheckpointStoreUnavailableError("isolated workers cannot delete checkpoints")


class _WorkerGateway:
    def __init__(self, wire: _Wire) -> None:
        self._wire = wire

    async def register_batch(self, proposals: list[ToolProposal]) -> str:
        return str(await self._wire.call("register", [asdict(proposal) for proposal in proposals]))

    async def recover_pending_batch(self) -> dict[str, ActionExecutionRef]:
        return {key: ActionExecutionRef(**value) for key, value in (await self._wire.call("recover")).items()}

    async def resolve(self, call_id: str) -> ActionExecutionRef | None:
        ref = await self._wire.call("resolve", call_id)
        return ActionExecutionRef(**ref) if ref is not None else None

    async def execute(self, ref: ActionExecutionRef) -> ControlledActionResult:
        value = await self._wire.call("execute", asdict(ref))
        if value.get("ref") is not None:
            value["ref"] = ActionExecutionRef(**value["ref"])
        return ControlledActionResult(**value)


async def _worker() -> None:
    if os.geteuid() != 65534 or {name for _, name in socket.if_nameindex()} != {"lo"}:
        raise IsolatedWorkerError("worker requires an unprivileged loopback-only process")
    wire = _Wire()
    wire.write({"hello": _PROTOCOL})
    command = wire.read()
    run_id, config = command["run"], command["configuration"]

    async def denied(*_args: Any) -> Any:
        raise IsolatedWorkerError("worker has no direct tool outlet")

    async def observation() -> None:
        await wire.call("observe")

    async def offload(name: str, args: dict, content: str) -> str:
        return str(await wire.call("offload", name, args, content))

    lease = LeaseFence()
    lease.fencing_token = config["epoch"]
    tool_definitions = [ToolDefinition(**tool) for tool in config.pop("tools")]
    use_offload, use_observation = config.pop("offload"), config.pop("observation")
    config.pop("epoch")
    config["compaction"] = CompactionOptions(**config["compaction"]) if config["compaction"] is not None else None
    config["limits"] = ExecutionLimits(**config["limits"])
    adapter = DeepAgentsAdapter(
        **config,
        managed_stream=wire.model,
        tool_bridge=ToolBridge(tool_definitions, denied) if tool_definitions else None,
        checkpoint_store=_WorkerCheckpoints(wire, run_id),
        gateway=_WorkerGateway(wire),
        lease=lease,
        offload_sink=offload if use_offload else None,
        observation_check=observation if use_observation else None,
    )
    if adapter.binding_for(run_id).binding_digest != command["binding"]:
        raise IsolatedWorkerError("worker harness binding does not match the Runner")
    operation, args = command["operation"], command["args"]
    result: Any
    if operation == "run":
        messages, resume, revisions = args
        result = asdict(
            await adapter.start(
                messages, run_id=run_id, resume=resume, input_revision_ids=dict(revisions) or None
            ).wait()
        )
    elif operation == "revision":
        result = await adapter.checkpoint_has_input_revision(run_id, args[0], expected_messages=args[1])
    elif operation == "tool_calls":
        result = await adapter.checkpoint_has_tool_calls(run_id, set(args[0]), message_id=args[1])
    elif operation == "messages":
        result = await adapter.checkpoint_model_messages(run_id)
    else:
        raise IsolatedWorkerError("unsupported isolated worker operation")
    wire.write({"return": result})


if __name__ == "__main__":
    try:
        asyncio.run(_worker())
    except Exception as failure:  # noqa: BLE001 - only framed output is accepted by the host
        _Wire.write(_fault(failure))
