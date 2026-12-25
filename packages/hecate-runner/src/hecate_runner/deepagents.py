"""Deep Agents harness assembly for the standalone runner (M2-T1d).

Binds the shared :class:`~hecate_deepagents.DeepAgentsAdapter` to the
runner's durable facts — the trusted profile, the signed artifact, the
persistent task/run records — WITHOUT importing the ``hecate`` application
package. The runner stays independently installable: everything here comes
from the ``hecate-deepagents`` adapter, the shared workspace packages and
the runner's own modules.

The assembly owns the host-side pieces the adapter requires:

- :func:`build_managed_stream` — the ``ManagedModelStream`` callback that
  routes every model call (reasoning AND context compaction) through the
  runner's trust re-verification, budget reservation/settlement and the
  profile's declared model endpoint, emitting the full structured event
  contract (text deltas, assembled tool calls, ``finish_reason``, usage);
- :func:`build_tool_bridge` — the authorized tool definitions from the
  profile allowlist; execution always routes through the governed gateway,
  so the bridge's direct executor fails closed;
- :class:`RunnerFileOffloadStore` — a local, deployment-controlled
  ``OffloadStore`` under the profile's data root, so large governed tool
  results never leave the runner host's data boundary;
- :func:`assemble_adapter` — one adapter per run with the SQL harness
  checkpoint store, the governed action gateway, the dispatch lease and
  the frozen artifact version.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hecate_deepagents import (
    CompactionOptions,
    DeepAgentsAdapter,
    ExecutionLimits,
    LargeResultOffloader,
    OffloadContext,
    OffloadStore,
    ToolBridge,
    ToolDefinition,
)
from hecate_deepagents.adapter import ModelCallLimitError
from hecate_durable.storage.harness_checkpoints import attach_harness_checkpoint_store

if TYPE_CHECKING:
    from .profile import Profile

logger = logging.getLogger(__name__)

#: The runner-side harness type frozen into every Deep Agents run binding.
HARNESS_TYPE = "deepagents"

#: Stable thread-reference prefix; the full ref names the durable run so a
#: same-run resume reopens the original reasoning thread.
_THREAD_PREFIX = "runner-deepagents:"

_OUTPUT_SCHEMA_INSTRUCTION = "Return final output as JSON satisfying this schema: "


class TaskDeadlineExceededError(RuntimeError):
    """The task reached its declared absolute controller deadline."""


@dataclass(frozen=True)
class ResolvedDeepAgentsLimits:
    """Effective execution limits combining Runner profile caps and task declarations."""

    max_model_calls: int
    recursion_limit: int
    timeout_seconds: float | None = None
    deadline_raw: str | None = None
    deadline_at: datetime | None = None


@dataclass(frozen=True)
class ComposedRunnerHarness:
    """Composed system prompt and task input messages for one Deep Agents run."""

    system_prompt: str
    task_messages: list[dict[str, Any]]
    harness_spec: Any | None = None


def resolve_task_limits(profile_config: DeepAgentsHostConfig, run_input: dict[str, Any]) -> ResolvedDeepAgentsLimits:
    """Resolve task-level controller limits capped by the Runner profile ceiling.

    ``controller.max_turns`` narrows (never widens) the profile's
    ``max_model_calls``. ``controller.deadline`` is parsed as an absolute
    UTC instant and frozen into the run binding verbatim so resumes keep
    enforcing the original deadline without triggering binding drift.
    """
    from hecate_runtime.agent_controller import ControllerLimits

    controller = run_input.get("controller") or {}
    if not isinstance(controller, dict):
        raise ValueError("controller must be an object")
    raw_max_turns = controller.get("max_turns")
    raw_deadline = controller.get("deadline")
    parsed = ControllerLimits(
        max_turns=raw_max_turns if raw_max_turns is not None else 16,
        deadline=raw_deadline,
    )
    effective_max_calls = (
        min(parsed.max_turns, profile_config.max_model_calls)
        if raw_max_turns is not None
        else profile_config.max_model_calls
    )
    deadline_at: datetime | None = None
    if parsed.deadline is not None:
        dt = datetime.fromisoformat(parsed.deadline)
        deadline_at = dt.astimezone(UTC) if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    return ResolvedDeepAgentsLimits(
        max_model_calls=effective_max_calls,
        recursion_limit=profile_config.recursion_limit,
        timeout_seconds=profile_config.timeout_seconds,
        deadline_raw=parsed.deadline,
        deadline_at=deadline_at,
    )


def compose_runner_harness(profile_config: DeepAgentsHostConfig, run_input: dict[str, Any]) -> ComposedRunnerHarness:
    """Compose trusted host instructions, declared harness sections, and task input.

    Reuses :class:`~hecate_runtime.agent_harness.HarnessDeclaration` and
    :meth:`~hecate_runtime.agent_harness.HarnessSpec.compose_messages` so
    ``persona``, ``instructions``, ``skills``, ``memory`` and
    ``output_schema`` preserve their exact ordering and rendering. The
    Runner profile's trusted ``system_prompt`` always leads, and ordinary
    task input stays in user-role messages.
    """
    from hecate_runtime.agent_harness import HarnessSection, declared_harness

    base_messages = run_messages(run_input)
    output_schema = run_input.get("output_schema")
    declaration = declared_harness(run_input.get("harness"))
    if declaration is not None:
        host_sections: list[HarnessSection] = []
        if output_schema is not None:
            host_sections.append(HarnessSection("output_schema", output_schema))
        host_sections.append(HarnessSection("task", base_messages))
        harness_spec = declaration.compose_spec(*host_sections)
        composed = harness_spec.compose_messages()
        system_parts = [str(msg["content"]) for msg in composed if msg.get("role") == "system"]
        task_messages = [msg for msg in composed if msg.get("role") != "system"]
        effective_system_prompt = "\n\n".join([profile_config.system_prompt, *system_parts])
        return ComposedRunnerHarness(
            system_prompt=effective_system_prompt,
            task_messages=task_messages,
            harness_spec=harness_spec,
        )
    effective_system_prompt = profile_config.system_prompt
    if output_schema is not None:
        effective_system_prompt = "\n\n".join(
            [effective_system_prompt, _OUTPUT_SCHEMA_INSTRUCTION + json.dumps(output_schema, sort_keys=True)]
        )
    return ComposedRunnerHarness(
        system_prompt=effective_system_prompt,
        task_messages=base_messages,
        harness_spec=None,
    )


@dataclass(frozen=True)
class DeepAgentsHostConfig:
    """Runner-side Deep Agents harness configuration (optional block).

    Parsed from the profile's ``deepagents`` key; the defaults keep the
    adapter's own bounds. The block only takes effect when the profile
    selects the Deep Agents harness.
    """

    system_prompt: str = "You are a helpful assistant."
    max_model_calls: int = 64
    recursion_limit: int = 100
    timeout_seconds: float | None = None
    thread_files: bool = False
    compaction: CompactionOptions | None = None
    offload_threshold_bytes: int = 16_000
    offload_dir: str | None = None
    isolated_worker_image: str | None = None


def load_deepagents_config(data: dict, profile_dir: Path) -> DeepAgentsHostConfig | None:
    """Parse and validate the optional ``deepagents`` block of ``runner.json``.

    Returns ``None`` when the block is absent; any violation raises
    ``ValueError`` (the config loader collects the message into its
    ``ProfileError``).
    """
    raw = data.get("deepagents")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("deepagents must be an object")
    errors: list[str] = []
    system_prompt = raw.get("system_prompt", DeepAgentsHostConfig.system_prompt)
    if not isinstance(system_prompt, str) or not system_prompt.strip():
        errors.append("deepagents.system_prompt must be a non-empty string")
    max_model_calls = raw.get("max_model_calls", DeepAgentsHostConfig.max_model_calls)
    if not isinstance(max_model_calls, int) or isinstance(max_model_calls, bool) or max_model_calls < 1:
        errors.append("deepagents.max_model_calls must be a positive integer")
    recursion_limit = raw.get("recursion_limit", DeepAgentsHostConfig.recursion_limit)
    if not isinstance(recursion_limit, int) or isinstance(recursion_limit, bool) or recursion_limit < 1:
        errors.append("deepagents.recursion_limit must be a positive integer")
    timeout_seconds = raw.get("timeout_seconds")
    if timeout_seconds is not None and (
        not isinstance(timeout_seconds, (int, float)) or isinstance(timeout_seconds, bool) or timeout_seconds <= 0
    ):
        errors.append("deepagents.timeout_seconds must be a positive number")
    thread_files = raw.get("thread_files", False)
    if not isinstance(thread_files, bool):
        errors.append("deepagents.thread_files must be a boolean")
    compaction: CompactionOptions | None = None
    raw_compaction = raw.get("compaction")
    if raw_compaction is not None:
        if not isinstance(raw_compaction, dict):
            errors.append("deepagents.compaction must be an object")
        else:
            trigger = raw_compaction.get("trigger_messages")
            keep = raw_compaction.get("keep_messages", 2)
            if not isinstance(trigger, int) or isinstance(trigger, bool) or trigger < 2:
                errors.append("deepagents.compaction.trigger_messages must be an integer >= 2")
            if not isinstance(keep, int) or isinstance(keep, bool) or keep < 2:
                errors.append("deepagents.compaction.keep_messages must be an integer >= 2")
            if not errors:
                compaction = CompactionOptions(trigger_messages=trigger, keep_messages=keep)
    offload_threshold = raw.get("offload_threshold_bytes", DeepAgentsHostConfig.offload_threshold_bytes)
    if not isinstance(offload_threshold, int) or isinstance(offload_threshold, bool) or offload_threshold < 1:
        errors.append("deepagents.offload_threshold_bytes must be a positive integer")
    offload_dir = raw.get("offload_dir")
    if offload_dir is not None and (not isinstance(offload_dir, str) or not offload_dir):
        errors.append("deepagents.offload_dir must be a non-empty string")
    isolated_worker_image = raw.get("isolated_worker_image")
    if isolated_worker_image is not None and (
        not isinstance(isolated_worker_image, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", isolated_worker_image)
    ):
        errors.append("deepagents.isolated_worker_image must be a local Docker image ID")
    if errors:
        raise ValueError("; ".join(errors))
    resolved_dir = Path(offload_dir) if isinstance(offload_dir, str) and offload_dir else profile_dir / "offload"
    return DeepAgentsHostConfig(
        system_prompt=system_prompt,
        max_model_calls=max_model_calls,
        recursion_limit=recursion_limit,
        timeout_seconds=float(timeout_seconds) if timeout_seconds is not None else None,
        thread_files=thread_files,
        compaction=compaction,
        offload_threshold_bytes=offload_threshold,
        offload_dir=str(resolved_dir),
        isolated_worker_image=isolated_worker_image,
    )


def thread_ref_for(issuer_domain: str, run_id: str) -> str:
    """The stable reasoning-thread reference for one durable run."""
    return f"{_THREAD_PREFIX}{issuer_domain}:{run_id}"


def run_messages(run_input: dict) -> list[dict]:
    """The initial user message for a fresh run (never re-sent on resume)."""
    prompt = run_input.get("prompt") if isinstance(run_input.get("prompt"), str) else None
    if prompt:
        return [{"role": "user", "content": prompt}]
    inner = run_input.get("input")
    if isinstance(inner, dict) and isinstance(inner.get("prompt"), str) and inner["prompt"]:
        return [{"role": "user", "content": inner["prompt"]}]
    persisted = {key: value for key, value in run_input.items() if not key.startswith("_")}
    return [{"role": "user", "content": json.dumps(persisted, ensure_ascii=False, sort_keys=True)}]


def build_managed_stream(
    engine: Any,
    state: Any,
    *,
    effective_max_calls: int | None = None,
    deadline_at: datetime | None = None,
    correction_enabled: bool = False,
) -> Any:
    """The host model callback bound to one run's governance context.

    Every model request — reasoning and compaction alike — re-verifies
    artifact trust BEFORE reserving budget, enforces cumulative task-level
    model-call and absolute deadline limits, reserves through the runner's
    budget gate, streams the endpoint's structured answer (text deltas,
    assembled tool calls, ``finish_reason``, usage) and settles actual or
    estimated usage. An interrupted request settles UNKNOWN and holds the
    reserved invocation for reconciliation so unaccounted provider usage
    is never silently dropped.
    """

    from hecate_deepagents.model import CancelRequestedError, ModelAdmissionRefusedError
    from hecate_durable.harness_metrics import DurableHarnessMetrics

    from .runtime_trust import RuntimeTrustRevokedError

    async def managed_stream(messages: list[dict], config: dict) -> AsyncIterator[dict]:
        # The fence renews with every model call: a long reasoning run
        # keeps its dispatch lease, and a superseded worker is refused at
        # its next call boundary instead of issuing new model work.
        engine._renew_dispatch_lease(state)
        pending_cancels = (
            await asyncio.to_thread(engine._durable.pending_cancel_commands, state.task_ref)
            if correction_enabled
            else []
        )
        if state.cancel_requested or pending_cancels:
            state.cancel_requested = True
            if state.cancel_command_id is None and pending_cancels:
                state.cancel_command_id = pending_cancels[0].command_id
            raise CancelRequestedError("cancelled before governed model dispatch")
        revoked = engine._trust_revocation(state, "model:deepagents")
        if revoked is not None:
            raise ModelAdmissionRefusedError(str(revoked)) from revoked
        if deadline_at is not None and datetime.now(UTC) >= deadline_at:
            state.limit_stop_category = "controller_deadline"
            raise TaskDeadlineExceededError("controller deadline exceeded")
        metrics = None
        metrics_snapshot = None
        if effective_max_calls is not None and engine._durable is not None and state.task_ref is not None:
            metrics = DurableHarnessMetrics(engine._durable.store, state.task_ref)
            metrics_snapshot = await asyncio.to_thread(metrics.snapshot)
            prior_calls, _, _ = metrics_snapshot
            if (prior_calls or 0) >= effective_max_calls:
                state.limit_stop_category = "controller_max_turns"
                raise ModelCallLimitError(f"controller max_turns limit reached: {effective_max_calls} model calls")
        refusal = await engine._reserve_model_budget(state)
        if refusal is not None:
            raise ModelAdmissionRefusedError(str(refusal.error or "model budget reservation refused"))
        provider_entered = False
        metrics_started = False
        key = state.model_invocation_id
        gate = engine._budget_gate if key else None
        usage: dict | None = None
        output_size = 0

        def before_provider() -> None:
            nonlocal provider_entered
            # This runs inside the endpoint, after creating the HTTP client,
            # immediately before its first request. The last durable read is
            # synchronous, so no intervening await can admit a late cancellation.
            engine._renew_dispatch_lease(state)
            revoked = None
            try:
                engine._require_model_trust(state, "model:deepagents")
            except RuntimeTrustRevokedError as exc:
                revoked = exc
            pending = engine._durable.pending_cancel_commands(state.task_ref) if engine._durable is not None else []
            if state.cancel_requested or pending:
                state.cancel_requested = True
                if state.cancel_command_id is None and pending:
                    state.cancel_command_id = pending[0].command_id
                raise CancelRequestedError("cancelled before governed model dispatch")
            if deadline_at is not None and datetime.now(UTC) >= deadline_at:
                state.limit_stop_category = "controller_deadline"
                raise TaskDeadlineExceededError("controller deadline exceeded")
            if revoked is not None:
                raise revoked
            provider_entered = True

        async def rollback_unissued() -> None:
            try:
                if metrics_started and metrics is not None and metrics_snapshot is not None:
                    await asyncio.to_thread(metrics.rollback_unissued, metrics_snapshot, state.controller_lease)
            except Exception:
                state.needs_reconciliation = True
                raise
            finally:
                await engine._release_unissued_model_budget(state)

        try:
            # Check before writing provisional accounting. A second check is
            # still necessary after the write and all other awaits.
            pending = (
                await asyncio.to_thread(engine._durable.pending_cancel_commands, state.task_ref)
                if correction_enabled
                else []
            )
            if state.cancel_requested or pending:
                state.cancel_requested = True
                if state.cancel_command_id is None and pending:
                    state.cancel_command_id = pending[0].command_id
                raise CancelRequestedError("cancelled before governed model dispatch")
            if deadline_at is not None and datetime.now(UTC) >= deadline_at:
                state.limit_stop_category = "controller_deadline"
                raise TaskDeadlineExceededError("controller deadline exceeded")
            if correction_enabled:
                engine._require_model_trust(state, "model:deepagents")
            if metrics is not None:
                accounting = asyncio.create_task(
                    asyncio.to_thread(metrics.begin, messages, state.controller_lease, metrics_snapshot)
                )
                metrics_started = True
                try:
                    await asyncio.shield(accounting)
                except asyncio.CancelledError:
                    # A worker-thread SQL write cannot be cancelled. Let it
                    # complete before rolling back this known unissued call.
                    await accounting
                    raise
            async for chunk in _invoke_endpoint(engine, messages, config, before_provider=before_provider):
                if isinstance(chunk.get("usage"), dict):
                    usage = chunk["usage"]
                output_size += len(json.dumps(chunk, ensure_ascii=False))
                yield chunk
            if gate is not None:
                from hecate_governance.usage import SettleStatus, UsageRecord, UsageStatus

                tokens = usage.get("total_tokens") if usage is not None else None
                actual = type(tokens) is int and tokens >= 0
                units = tokens if actual else max(1, (len(json.dumps(messages)) + output_size + 3) // 4)
                settled = await gate.settle(
                    UsageRecord(key, units, UsageStatus.ACTUAL if actual else UsageStatus.ESTIMATED)
                )
                if settled.status is SettleStatus.CONFLICT:
                    raise RuntimeError("model usage settlement failed")
        except RuntimeTrustRevokedError as exc:
            if not provider_entered:
                await rollback_unissued()
                raise ModelAdmissionRefusedError(str(exc)) from exc
            raise
        except BaseException:
            if not provider_entered:
                await rollback_unissued()
            elif gate is not None:
                from hecate_governance.usage import UsageRecord, UsageStatus

                await gate.settle(UsageRecord(key, 0, UsageStatus.UNKNOWN, "deepagents model attempt interrupted"))
                await gate._ledger.hold_for_reconciliation(key)
            raise
        engine._renew_dispatch_lease(state)
        if metrics is not None:
            await asyncio.to_thread(metrics.record_usage, usage, state.controller_lease)

    return managed_stream


async def _invoke_endpoint(
    engine: Any, messages: list[dict], config: dict, *, before_provider: Callable[[], None]
) -> AsyncIterator[dict]:
    """One structured model invocation over the profile's declared backend.

    The endpoint backend posts the full conversation and tool schemas and
    streams the reply as structured events; the stub backend answers
    deterministically without tools. ``finish_reason`` travels through to
    the harness so stop states survive the managed path.
    """
    import httpx

    backend = engine._profile.config
    if backend.model_backend == "endpoint":
        headers = {}
        if backend.model_auth_env:
            headers["Authorization"] = f"Bearer {os.environ[backend.model_auth_env]}"
        async with httpx.AsyncClient(timeout=30.0) as client:
            before_provider()
            response = await client.post(
                backend.model_endpoint,
                json={"messages": messages, "tools": config.get("tools") or []},
                headers=headers,
            )
            response.raise_for_status()
            payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError("model endpoint must return an object")
        tool_calls = payload.get("tool_calls")
        if tool_calls is not None and not isinstance(tool_calls, list):
            raise ValueError("model endpoint tool_calls must be an array")
        content = payload.get("content")
        if content is not None and not isinstance(content, str):
            raise ValueError("model endpoint content must be text or null")
        usage = payload.get("usage")
        finish_reason = payload.get("finish_reason")
        if content:
            yield {"content": content, "tool_calls": None}
        yield {
            "content": None,
            "tool_calls": tool_calls if isinstance(tool_calls, list) else None,
            "finish_reason": finish_reason
            if isinstance(finish_reason, str)
            else ("tool_calls" if tool_calls else "stop"),
            **({"usage": usage} if usage is not None else {}),
        }
        return
    before_provider()
    joined = json.dumps(messages[-1], ensure_ascii=False) if messages else ""
    yield {
        "content": f"stub deepagents answer for {joined[:200]}",
        "tool_calls": None,
        "finish_reason": "stop",
    }


OFFLOAD_READ_TOOL = "read_offloaded_result"
OFFLOAD_READ_SCHEMA = {
    "type": "object",
    "required": ["object_ref", "content_digest", "source_scopes"],
    "properties": {
        "object_ref": {"type": "string", "minLength": 1},
        "content_digest": {"type": "string", "minLength": 1},
        "source_scopes": {"type": "array", "items": {"type": "string", "minLength": 1}},
    },
}


def runner_tool_parameter_schemas(engine: Any, state: Any = None) -> dict[str, dict]:
    """The plain JSON Schema parameters per allowlisted tool name.

    When the Deep Agents offload is configured, the host's
    ``read_offloaded_result`` reasoning tool joins the surface: it lets a
    resumed thread re-hydrate an oversized result through the engine's
    per-access authorized read.
    """
    from .engine import BUILTIN_TOOL_SCHEMAS
    from .skill_dispatch import MANAGED_SKILL_TOOL

    schemas: dict[str, dict] = {}
    for name in engine._profile.config.tool_allowlist:
        if name == MANAGED_SKILL_TOOL and (state is None or not engine._managed_skill_available(state)):
            continue
        schema = engine._profile.tool_schemas.get(name)
        if schema is None:
            schema = BUILTIN_TOOL_SCHEMAS.get(name) or {"type": "object", "properties": {}}
        schemas[name] = schema
    config = engine._profile.config.deepagents
    if config is not None and config.offload_threshold_bytes > 0:
        schemas[OFFLOAD_READ_TOOL] = OFFLOAD_READ_SCHEMA
    return schemas


def build_tool_bridge(engine: Any, state: Any) -> ToolBridge:
    """The authorized tool bridge from the profile's allowlist and schemas.

    The bridge exposes exactly the allowlisted definitions to the model;
    its direct executor fails closed because governed runs dispatch
    through the gateway's middleware, never through this callback. The
    host's ``read_offloaded_result`` reasoning tool joins the surface when
    the offload is configured — its dispatch also goes through the
    governed gateway, and the engine executes the per-access authorized
    read with the CURRENT run's identity.
    """
    definitions: list[ToolDefinition] = []
    for name, schema in runner_tool_parameter_schemas(engine, state).items():
        definitions.append(
            ToolDefinition(
                name=name,
                description=(
                    "Read one offloaded tool result by its controlled reference; "
                    "authorization and content digest are re-verified per access"
                    if name == OFFLOAD_READ_TOOL
                    else f"Runner-authorized business tool {name!r}"
                ),
                parameters=schema,
            )
        )

    async def fail_closed(name: str, arguments: dict) -> Any:  # noqa: ARG001 — governed dispatch only
        raise RuntimeError(
            f"tool {name!r} must dispatch through the governed action gateway; direct execution is disabled"
        )

    return ToolBridge(definitions, fail_closed)


class RunnerFileOffloadStore(OffloadStore):
    """``OffloadStore`` over the runner host's local filesystem.

    Objects live under the profile's configured offload directory inside
    the runner's own data boundary (private deployments keep data
    resident); references are opaque relative paths and every read is
    digest-verified by the offloader before use.
    """

    def __init__(self, root: Path) -> None:
        self._root = root

    @staticmethod
    def _long_path(path: Path) -> Path:
        """Windows long-path form for deep profile-relative stores.

        Private-deployment profiles nest the offload root under the
        profile directory; object keys add tenant/task/run segments and a
        digest filename, which can exceed the legacy MAX_PATH on Windows.
        The ``\\?\\`` prefix opts the open out of that limit without
        changing the stored (relative) reference.
        """
        raw = str(path)
        if os.name == "nt" and len(raw) > 200 and not raw.startswith("\\\\?\\"):
            return Path("\\\\?\\" + raw)
        return path

    async def put(self, namespace: str, payload: bytes, content_type: str) -> str:  # noqa: ARG002
        digest = hashlib.sha256(payload).hexdigest()
        key = f"{namespace}/{digest}.bin"
        path = self._long_path(self._root / key)
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.write_bytes(payload)
        return key

    async def load(self, object_ref: str) -> bytes:
        normalized = Path(object_ref)
        if normalized.is_absolute() or ".." in normalized.parts:
            raise ValueError("offload reference must be a relative store path")
        path = self._long_path(self._root / normalized)
        try:
            return path.read_bytes()
        except OSError as exc:
            raise FileNotFoundError(f"offloaded object {object_ref!r} is unavailable") from exc


def build_offload_sink(
    profile: Profile,
    config: DeepAgentsHostConfig,
    *,
    workspace: str,
    task_id: str,
    run_id: str,
    source_scopes: tuple[str, ...] = (),
) -> Any:
    """Externalize oversized governed tool results into the local store.

    Mirrors the platform's sink contract over the runner's own storage:
    the model receives a controlled reference (digest, size, source
    scopes, untrusted-data marker) instead of the oversized payload, and
    the durable action receipt stays untouched.
    """
    from hecate_deepagents.offload import offload_reference_view

    store = RunnerFileOffloadStore(Path(config.offload_dir or (profile.directory / "offload")))
    offloader = LargeResultOffloader(store, threshold_bytes=config.offload_threshold_bytes)

    async def sink(tool_name: str, arguments: dict[str, Any], content: str) -> str:
        from .skill_dispatch import MANAGED_SKILL_TOOL

        if tool_name in (OFFLOAD_READ_TOOL, MANAGED_SKILL_TOOL):
            # The host's authorized reader already produces a bounded view.
            return content
        payload = content.encode("utf-8")
        if not offloader.exceeds(payload):
            return content
        context = OffloadContext(
            workspace_id=workspace,
            task_id=task_id,
            run_id=run_id,
            tool_name=tool_name,
            source_scopes=source_scopes,
        )
        result = await offloader.offload(payload, context, "application/json")
        return offload_reference_view(result)

    return sink


def build_offload_reader(profile: Profile, config: DeepAgentsHostConfig, *, engine: Any, state: Any) -> Any:
    """The runner's authorized read path for offloaded references (§6.5).

    Every read re-checks the CURRENT authority before any bytes move: the
    task's verified admission principal and the run's verified data
    domains must cover the reference's recorded source scopes, so a
    revoked or re-scoped run cannot read after a restart. The offloader
    digest-verifies the loaded bytes against the recorded digest, and a
    missing object or a mismatch refuses instead of degrading.
    """
    from hecate_deepagents.offload import LargeResultOffloader, OffloadAccessDeniedError

    store = RunnerFileOffloadStore(Path(config.offload_dir or (profile.directory / "offload")))
    offloader = LargeResultOffloader(store, threshold_bytes=config.offload_threshold_bytes)

    async def authorize(object_ref: str, context: OffloadContext) -> None:
        if state.task_ref is None or state.run_ref is None or engine._durable is None:
            raise OffloadAccessDeniedError("offload reads require the durable task context")
        durable = engine._durable
        if durable.store.run_for_task(state.task_ref) != state.run_ref:
            raise OffloadAccessDeniedError("offload reads require the current Run linkage")
        persisted = durable.store.get_task_input(state.task_ref) or {}
        trusted = persisted.get("_host_identity") or {}
        if trusted.get("principal") != state.principal:
            raise OffloadAccessDeniedError("offload reads require the task's verified admission principal")
        admitted_domains = trusted.get("domains")
        if (
            not isinstance(admitted_domains, list)
            or not admitted_domains
            or not set(admitted_domains).issubset(state.domains)
            or not all(isinstance(scope, str) for scope in context.source_scopes)
            or set(context.source_scopes) != set(admitted_domains)
        ):
            raise OffloadAccessDeniedError("offloaded content is outside the verified data domains")

        # A model-supplied reference can only select a result produced by an
        # authoritative Run of the same task and workspace.
        path_parts = object_ref.split("/")
        if (
            len(path_parts) != 5
            or path_parts[:3] != ["hecate-offload", durable.workspace, state.task_ref.id]
            or not re.fullmatch(r"[0-9a-f]{64}\.bin", path_parts[4])
        ):
            raise OffloadAccessDeniedError("offload reference is outside the current task namespace")
        original_run_id = path_parts[3]
        if original_run_id != state.run_ref.id and not any(
            ref.id == original_run_id for ref in durable.store.event_runs_for_task(state.task_ref)
        ):
            raise OffloadAccessDeniedError("offload reference is outside the current task's Run history")

    async def read(reference: dict[str, Any], context: OffloadContext) -> bytes:
        payload = await offloader.read(reference, context, authorize)
        try:
            engine._evidence.append(
                "offload_read", state.principal, state.run_id, "ok", {"object_ref": reference["object_ref"][:120]}
            )
        except Exception:  # noqa: BLE001 — evidence failure must not mask the read
            logger.debug("offload read evidence failed", exc_info=True)
        return payload

    return read


def assemble_adapter(
    engine: Any,
    state: Any,
    *,
    lease: Any,
    holder: str,
    thread_ref: str,
    adopt_original_runs: tuple[Any, ...] | None = None,
    run_input: dict[str, Any] | None = None,
    resolved_limits: ResolvedDeepAgentsLimits | None = None,
    composed_harness: ComposedRunnerHarness | None = None,
) -> tuple[DeepAgentsAdapter, Any]:
    """Assemble one Deep Agents adapter for one run on this engine.

    Everything comes from trusted local facts: the profile's model config
    and tool allowlist, the signed artifact version, the durable SQL
    stores and the caller's dispatch lease. Returns ``(adapter,
    gateway)`` so the host can correlate governed dispatches.

    ``holder`` — the dispatch worker identity that ACQUIRED ``lease``;
    decision commits and ledger claims present it, so a mismatched name
    is refused by the lease authority.
    ``adopt_original_runs`` — every original run the task's pending
    references name (consecutive managed wakes may leave several): the
    gateway adopts each run's pending original actions under their own
    original stable identities (plan §6.6).
    """
    from hecate_deepagents.tools import OutcomeUnknownBlockError
    from hecate_durable.harness_progress import DurableHarnessProgress
    from hecate_runtime.accepted_decision import DecisionStoreUnavailableError
    from hecate_runtime.accepted_decision import RunRef as ControllerRunRef
    from hecate_runtime.agent_controller import ControllerContinuationPolicy, NoProgressPolicy
    from hecate_runtime.delivery_acceptance import declared_acceptance

    from .deepagents_gateway import RunnerGovernedActionGateway

    profile: Profile = engine._profile
    config = profile.config.deepagents or DeepAgentsHostConfig()
    task_ref = state.task_ref
    run_ref = state.run_ref
    if task_ref is None or run_ref is None:  # pragma: no cover — durable-only assembly
        raise ValueError("the Deep Agents harness requires the durable profile")
    if run_input is None:
        persisted = engine._durable.store.get_task_input(task_ref) or {}
        run_input = {key: value for key, value in persisted.items() if not key.startswith("_")}
    limits_resolved = resolved_limits or resolve_task_limits(config, run_input)
    harness_composed = composed_harness or compose_runner_harness(config, run_input)
    controller_run = ControllerRunRef(issuer_domain=run_ref.issuer_domain, run_id=run_ref.id)
    input_refs: dict[str, Any] = {
        "definition": engine._definition_digest,
        "model": profile.config.model_backend,
        "output_schema": run_input.get("output_schema"),
    }
    if profile.managed_skill is not None and engine._managed_skill_available(state):
        input_refs["runner_managed_skill"] = profile.managed_skill.to_dict()
    if harness_composed.harness_spec is not None:
        input_refs["harness_version"] = harness_composed.harness_spec.version
        input_refs["harness_digest"] = harness_composed.harness_spec.sha256
    if limits_resolved.deadline_raw is not None:
        input_refs["controller_deadline"] = limits_resolved.deadline_raw
    controller_options = run_input.get("controller") or {}
    continuation_policy = ControllerContinuationPolicy.from_declaration(controller_options.get("continuation"))
    acceptance = declared_acceptance(run_input.get("acceptance"))
    if continuation_policy is not None:
        if acceptance is None:
            raise ValueError("controller.continuation requires a declared acceptance block")
        input_refs.update({"continuation_digest": continuation_policy.sha256, "acceptance_digest": acceptance.sha256})
    progress_policy = NoProgressPolicy.from_declaration(controller_options.get("no_progress"))
    progress = None
    if progress_policy is not None:
        input_refs["no_progress_digest"] = progress_policy.sha256
        progress = DurableHarnessProgress(
            store=engine._durable.store,
            task_ref=task_ref,
            run_ref=controller_run,
            lease=lease,
            policy=progress_policy,
            readonly_tools=engine._controller_readonly_observations(),
        )
    tool_side_effects = {name: effect.value for name, effect in engine._side_effects.items()}
    tool_side_effects.update(dict.fromkeys(engine._controller_readonly_observations(), "readonly"))
    gateway = RunnerGovernedActionGateway(
        store=engine._durable.store,
        task_ref=task_ref,
        run_ref=controller_run,
        holder=holder,
        lease=lease,
        state=state,
        engine=engine,
        policy=_gateway_policy(engine, state),
        approval_gate=_gateway_approval_gate(engine, state),
        record_wait=_gateway_wait_recorder(state),
        tool_side_effects=tool_side_effects,
        tool_schemas=runner_tool_parameter_schemas(engine, state),
        input_refs=input_refs,
        render_result=_runner_render,
        workspace_id=profile.config.control_plane.workspace_id
        if state.managed and profile.config.control_plane is not None
        else engine._durable.workspace,
        adopt_original_runs=adopt_original_runs,
        dispatch_approval_refs=True,
    )
    sink = build_offload_sink(
        profile,
        config,
        workspace=engine._durable.workspace,
        task_id=task_ref.id,
        run_id=run_ref.id,
        # The run's VERIFIED data domains are the reference's source
        # scopes: the per-access read path re-checks them against the
        # reading run's current authorization (§6.5 逐次鉴权).
        source_scopes=tuple(state.domains),
    )
    model_config: dict[str, Any] = {
        "model": profile.config.model_backend,
        "runner_execution_definition": engine._definition_digest,
    }
    if harness_composed.harness_spec is not None:
        model_config["harness_version"] = harness_composed.harness_spec.version
        model_config["harness_digest"] = harness_composed.harness_spec.sha256
    if limits_resolved.deadline_raw is not None:
        model_config["controller_deadline"] = limits_resolved.deadline_raw
    managed_stream = build_managed_stream(
        engine,
        state,
        effective_max_calls=limits_resolved.max_model_calls,
        deadline_at=limits_resolved.deadline_at,
        correction_enabled=continuation_policy is not None,
    )
    if progress_policy is not None:
        model_config["no_progress_digest"] = progress_policy.sha256
    if continuation_policy is not None and acceptance is not None:
        model_config.update({"continuation_digest": continuation_policy.sha256, "acceptance_digest": acceptance.sha256})

    async def observation_check() -> None:
        if progress is not None:
            try:
                await asyncio.to_thread(progress.check)
            except DecisionStoreUnavailableError as exc:
                raise OutcomeUnknownBlockError(str(exc)) from exc

    from . import engine as engine_module
    from .isolated_harness import IsolatedDeepAgentsAdapter, IsolatedWorkerError

    image = config.isolated_worker_image
    if state.managed and image is None:
        raise IsolatedWorkerError("managed Deep Agents execution requires a pinned isolated worker image")
    if image is not None:
        model_config["runner_worker_image"] = image
    adapter_options = dict(
        managed_stream=managed_stream,
        observation_check=observation_check if progress is not None else None,
        model_config=model_config,
        tool_bridge=build_tool_bridge(engine, state),
        system_prompt=harness_composed.system_prompt,
        limits=ExecutionLimits(
            max_model_calls=limits_resolved.max_model_calls,
            recursion_limit=limits_resolved.recursion_limit,
            timeout_seconds=limits_resolved.timeout_seconds,
        ),
        thread_files=config.thread_files,
        compaction=config.compaction,
        agent_name=f"hecate-runner-{run_ref.id[:8]}",
        checkpoint_store=attach_harness_checkpoint_store(engine._durable.store),
        gateway=gateway,
        agent_version=profile.manifest.contract_version,
        lease=lease,
        offload_sink=sink,
        synchronous_checkpoints=continuation_policy is not None or progress_policy is not None,
    )
    adapter = (
        IsolatedDeepAgentsAdapter(
            image,
            renew_lease=lambda: engine._renew_dispatch_lease(state),
            lease_heartbeat=engine_module._DISPATCH_LEASE_TTL_SECONDS / 3,
            **adapter_options,
        )
        if image is not None
        else DeepAgentsAdapter(**adapter_options)
    )
    return adapter, gateway


def _gateway_policy(engine: Any, state: Any) -> Any:
    """The runner's pre-commit authorization callback.

    The local governance checks precede the durable wait for tools that
    declare approval. A denial withholds the proposal before any decision
    commits.
    """

    async def policy(tool: str, arguments: dict, execution_id: str) -> str:
        if state.task_deadline_at is not None and datetime.now(UTC) >= state.task_deadline_at:
            state.limit_stop_category = "controller_deadline"
            raise TaskDeadlineExceededError("controller deadline exceeded")
        context: dict[str, Any] = {"invocation_id": execution_id}
        try:
            await engine._pre_approval_governance(state, tool, arguments, context)
        except PermissionError:
            return "deny"
        if tool in engine._approval_tools or context.get("governance_requires_approval"):
            return "ask"
        return "allow"

    return policy


def _gateway_approval_gate(engine: Any, state: Any) -> Any:
    """The runner's approval authority over committed actions.

    Only approval-declared tools consult the durable approval basis: a
    wake grant bound to this invocation is the recorded decision
    (consumed through the engine's authority checks); anything else parks
    so the operator can decide. Other tools dispatch without approval.
    """

    async def approval_gate(action_view: dict[str, Any]) -> str:
        tool = str(action_view.get("tool") or "")
        if tool not in engine._approval_tools and action_view.get("policy") != "ask":
            return "approved"
        digest = str(action_view.get("arguments_digest") or "")
        arguments = dict(action_view.get("arguments") or {})
        invocation_id = action_view.get("execution_id")
        if await engine._consume_wake_grant(state, tool, digest, arguments, invocation_id=invocation_id):
            return "approved"
        return "pending"

    return approval_gate


def _gateway_wait_recorder(state: Any) -> Any:
    """Record the durable wait request the shared park flow commits.

    The gateway raises the pause only AFTER the decision batch is durable;
    recording here keeps the committed action's real arguments in the
    wait contract so the wake's one-shot grant matches them exactly, and
    carries the wake kind (approval resume vs input supplement).
    """

    async def record_wait(wait: dict[str, Any]) -> None:
        kind = str(wait.get("wait_kind") or "approval")
        state.wait_request = {
            "wake_kind": "provide_input" if kind == "provide_input" else "resume",
            "contract_ref": {
                "tool": str(wait.get("tool") or ""),
                "arguments_digest": wait.get("arguments_digest"),
                "arguments": dict(wait.get("arguments") or {}),
                "invocation_id": wait.get("execution_id"),
                "kind": "input" if kind == "provide_input" else "approval",
                **({"contract": wait["contract"]} if isinstance(wait.get("contract"), dict) else {}),
            },
        }

    return record_wait


def _runner_render(result: Any) -> str:
    """Model-visible rendering of a runner dispatch outcome."""
    if isinstance(result, dict) and set(result) <= {"status", "result", "detail"} and "result" in result:
        result = result["result"]
    if isinstance(result, str):
        return result
    try:
        return json.dumps(result, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(result)
