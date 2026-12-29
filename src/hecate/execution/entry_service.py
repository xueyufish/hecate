"""Platform entry-point execution service (step5d).

Single consumption point for migrated entry chains (HTTP chat, MCP,
IM injection, evaluation workflow runs). Entry modules keep protocol
adaptation only; execution assembly (``ControllerEntryEngine`` over
the shared runtime assembly) and platform correlation
(``TaskRunRegistry``) happen here, so every migrated entry gets the
same guardrail wiring, event store, and checkpoint store.

Correlation is fail-open by contract: the registry records the Task/Run
responsibility rows, but a registry failure must never take chat down.
When correlation cannot complete, the outcome carries an explicit
``missing`` marker (and the reason) instead of silently skipping — the
platform must not report a correlated execution that it did not record.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Collection
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from anyio import CancelScope
from hecate_runtime.accepted_decision import DecisionOwnership
from hecate_runtime.errors import ApprovalWaitSignal, ExecutionStoppedError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.contracts.execution.identity import IdentityChain, WorkloadIdentity
from hecate.contracts.execution.references import BackendRef, RefKind, deployment_ref, run_ref

if TYPE_CHECKING:
    from hecate.execution.task_control import SubmitResult, TaskControlService

logger = logging.getLogger(__name__)

CORRELATION_REGISTERED = "registered"
CORRELATION_MISSING = "missing"


@dataclass(frozen=True)
class CorrelationInput:
    """Per-execution correlation facts gathered by the entry adapter.

    ``existing_task_id`` switches to the shared-task mode (evaluation):
    runs/associations attach to a task the caller created for the whole
    batch, instead of minting one task per execution.
    """

    workspace_id: uuid.UUID | None = None
    agent_id: uuid.UUID | None = None
    user_id: uuid.UUID | None = None
    session_id: uuid.UUID | None = None
    goal: str | None = None
    existing_task_id: uuid.UUID | None = None
    artifact_refs: tuple[dict[str, str], ...] = ()


@dataclass(frozen=True)
class CorrelationResult:
    """What the platform recorded for one entry execution."""

    status: str
    reason: str | None = None
    task_ref: BackendRef | None = None
    run_ref: BackendRef | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"status": self.status}
        if self.reason is not None:
            out["reason"] = self.reason
        if self.task_ref is not None:
            out["task_ref"] = self.task_ref.to_dict()
        if self.run_ref is not None:
            out["run_ref"] = self.run_ref.to_dict()
        return out


_MISSING = CorrelationResult(status=CORRELATION_MISSING, reason="no correlation input")


@dataclass
class ExecutionOutcome:
    """The engine result plus what the platform recorded about it.

    ``result`` is exactly what ``ControllerEntryEngine.execute``
    returns (dict for non-streaming, async generator for streaming), so
    protocol adapters keep their existing rendering paths.
    """

    result: Any
    correlation: CorrelationResult = field(default_factory=lambda: _MISSING)
    artifact_refs: list[dict[str, Any]] = field(default_factory=list)

    @property
    def correlated(self) -> bool:
        return self.correlation.status == CORRELATION_REGISTERED


class ArtifactInputError(ValueError):
    """A protected input cannot be released under the bound authority."""


def _trusted_string_list(value: Any, *, allow_empty: bool) -> set[str]:
    if (
        not isinstance(value, list)
        or (not allow_empty and not value)
        or any(not isinstance(item, str) or not item or item.strip() != item for item in value)
    ):
        raise ArtifactInputError("Artifact authority is unavailable")
    return set(value)


@dataclass(frozen=True, slots=True)
class ArtifactProjection:
    """Permitted values and the server-owned release authority bound at admission."""

    fields: list[dict[str, Any]]
    binding: str


async def read_artifact_projection(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    refs: Collection[dict[str, str]],
    allowed_scopes: Collection[str],
    *,
    expected_binding: str | None = None,
) -> ArtifactProjection:
    """Resolve only accepted IDs and disclose only fields authorized by evidence provenance."""
    from hecate_runtime.action_ledger import tool_arguments_digest
    from sqlalchemy import cast, func
    from sqlalchemy.dialects.postgresql import JSONB

    from hecate.models.evidence import EvidenceModel
    from hecate.models.run import RunModel, RunOrigin

    dialect = db.get_bind().dialect.name
    projected = []
    bindings = []
    for ref in refs:
        evidence = await db.scalar(
            select(EvidenceModel)
            .where(
                EvidenceModel.id == uuid.UUID(ref["id"]),
                EvidenceModel.workspace_id == workspace_id,
                ~EvidenceModel.deleted,
                ~EvidenceModel.is_error,
            )
            .execution_options(populate_existing=True)
        )
        if evidence is None or not isinstance(evidence.provenance, dict):
            raise ArtifactInputError("Artifact authority is unavailable")
        if dialect == "postgresql":
            matches = cast(RunModel.projection["artifacts"], JSONB).contains([ref])
        elif dialect == "sqlite":
            entries = func.json_each(RunModel.projection, "$.artifacts").table_valued("value")
            matches = (
                select(1)
                .select_from(entries)
                .where(*(func.json_extract(entries.c.value, f"$.{key}") == value for key, value in ref.items()))
                .correlate(RunModel)
                .exists()
            )
        else:
            raise ArtifactInputError("Artifact authority is unavailable")
        production = (
            await db.execute(
                select(RunModel.id, RunModel.projection["artifacts"])
                .where(
                    RunModel.workspace_id == workspace_id,
                    RunModel.issuer_domain == ref["issuer_domain"],
                    RunModel.origin == RunOrigin.PLATFORM,
                    RunModel.control_owner == "platform",
                    ~RunModel.deleted,
                    RunModel.projection["state"].as_string() == "succeeded",
                    matches,
                )
                .order_by(RunModel.created_at, RunModel.id)
                .limit(1)
            )
        ).one_or_none()
        if production is None:
            raise ArtifactInputError("Artifact authority is unavailable")
        producer_id, artifacts = production
        accepted = next(
            (
                item
                for item in artifacts or []
                if isinstance(item, dict) and all(item.get(key) == value for key, value in ref.items())
            ),
            None,
        )
        if accepted is None:
            raise ArtifactInputError("Artifact authority is unavailable")
        required = _trusted_string_list(evidence.provenance.get("source_scopes"), allow_empty=True)
        required |= _trusted_string_list(accepted.get("source_scopes", []), allow_empty=True)
        if not required.issubset(allowed_scopes):
            raise ArtifactInputError("Artifact authority is unavailable")

        fields = _trusted_string_list(evidence.provenance.get("artifact_release_fields"), allow_empty=False)
        content = evidence.normalized_content
        if not isinstance(content, dict) or not fields <= content.keys():
            raise ArtifactInputError("Artifact projection is unavailable")
        projection = {name: content[name] for name in sorted(fields)}
        if any(
            value is not None
            and (type(value) not in (str, int, float, bool) or (isinstance(value, float) and not math.isfinite(value)))
            for value in projection.values()
        ):
            raise ArtifactInputError("Artifact projection is unavailable")
        projected.append(projection)
        bindings.append(
            {**ref, "producer_run_id": str(producer_id), "required_scopes": sorted(required), "fields": sorted(fields)}
        )
    binding = tool_arguments_digest(bindings)
    if expected_binding is not None and binding != expected_binding:
        raise ArtifactInputError("Artifact authority is unavailable")
    return ArtifactProjection(projected, binding)


async def guard_artifact_surface(
    db: AsyncSession, workspace_id: uuid.UUID, tools: list[Any], *, controlled_rest_tool: str | None = None
) -> None:
    """Count the explicit Evidence channel as untrusted and confidential input."""
    from hecate.tools.skill.governance import (
        CONFIDENTIAL,
        UNTRUSTED,
        SkillGovernanceError,
        check_rule_of_two,
        tool_capabilities,
        tool_names,
    )

    names = tool_names(tools)
    capabilities = await tool_capabilities(db, workspace_id, names, controlled_rest_tool=controlled_rest_tool)
    try:
        check_rule_of_two(capabilities | UNTRUSTED | CONFIDENTIAL)
        if controlled_rest_tool is not None and controlled_rest_tool in names:
            other_capabilities = await tool_capabilities(db, workspace_id, names - {controlled_rest_tool})
            if other_capabilities & CONFIDENTIAL:
                raise SkillGovernanceError("A projected write cannot reacquire confidential input through other tools")
    except SkillGovernanceError as exc:
        raise ExecutionStoppedError("skill_governance_blocked", str(exc)) from exc


class ArtifactProjectionPort:
    """Supply a newly authorized projection only at the model boundary."""

    def __init__(
        self,
        inner: Any,
        projection: Callable[[], Awaitable[list[dict[str, Any]]]],
        tool_guard: Callable[[str], Awaitable[None]],
    ) -> None:
        self._inner = inner
        self._projection = projection
        self._tool_guard = tool_guard

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def verify(self) -> list[dict[str, Any]]:
        """Fail before disclosing a projection if current authority cannot release it."""
        try:
            return await self._projection()
        except ArtifactInputError as exc:
            raise ExecutionStoppedError("artifact_binding_unverified", str(exc)) from exc

    async def _messages(self, messages: list[dict]) -> list[dict]:
        fields = await self.verify()
        return [*messages, {"role": "user", "content": json.dumps({"artifact_fields": fields})}]

    async def llm_invoke(self, messages: list[dict], config: dict) -> AsyncIterator[str]:
        """Scope text-model input to the explicitly requested fields."""
        async for chunk in self._inner.llm_invoke(await self._messages(messages), config):
            yield chunk

    async def llm_invoke_structured(self, messages: list[dict], config: dict) -> AsyncIterator[dict[str, Any]]:
        """Scope structured model input without persisting artifact content in history."""
        async for chunk in self._inner.llm_invoke_structured(await self._messages(messages), config):
            yield chunk

    async def tool_execute(self, name: str, args: dict, context: dict | None = None) -> Any:
        """Recheck the artifact and current tool before dispatch."""
        await self.verify()
        await self._tool_guard(name)
        return await self._inner.tool_execute(name, args, context)

    async def tool_execute_sandbox(self, name: str, args: dict, context: dict | None = None) -> Any:
        """Recheck the artifact and current tool before a sandbox dispatch."""
        await self.verify()
        await self._tool_guard(name)
        return await self._inner.tool_execute_sandbox(name, args, context)


class EntryExecutionService:
    """One entry chain's execution service over the shared assembly.

    Constructs the graph-free entry engine (``ControllerEntryEngine``) with
    the entry's resolved wiring so entry modules stop assembling
    execution themselves. Streaming and non-streaming are two views of
    the same delegated execution; no separate lifecycle is introduced.
    """

    def __init__(
        self,
        *,
        port: Any,
        entry_name: str,
        db: AsyncSession | None = None,
        event_store: Any | None = None,
        checkpoint_store: Any | None = None,
        access_policy: Any | None = None,
        approval_callback: Any | None = None,
        tool_policy_rules: list | None = None,
        middleware_chains: dict | None = None,
        denial_tracker: Any | None = None,
        suggestion_service: Any | None = None,
        action_hook: Any | None = None,
        durable_store: Any | None = None,
        registry_session_factory: Any | None = None,
        harness_enabled: bool | None = None,
    ) -> None:
        # Lazy sibling-domain import: the execution domain must not import
        # studio at module level (tests/test_layering_domain.py).
        from hecate.core.composition.entry_assembly import (
            get_shared_event_store,
            get_shared_registry_session_factory,
            get_shared_session_state_store,
        )
        from hecate.execution.controller_entry import ControllerEntryEngine, InProcessActionLedger

        self._db = db
        self._entry_name = entry_name
        self._port = port
        self._checkpoint_store = checkpoint_store if checkpoint_store is not None else get_shared_session_state_store()
        self._engine_kwargs = {
            "access_policy": access_policy,
            "approval_callback": approval_callback,
            "tool_policy_rules": tool_policy_rules,
            "middleware_chains": middleware_chains,
            "denial_tracker": denial_tracker,
        }
        self._harness: Any | None = None
        self._harness_enabled = harness_enabled
        self._event_store = event_store if event_store is not None else get_shared_event_store()
        if registry_session_factory is None:
            registry_session_factory = get_shared_registry_session_factory()
        # With a factory, registry writes (Task/Run registration, terminal
        # projections) commit on their own connection and survive a caller
        # rollback; without one the legacy savepoint path keeps the caller's
        # transaction semantics and durability is not guaranteed.
        self._registry_session_factory = registry_session_factory
        self._controller_kwargs = {
            **self._engine_kwargs,
            "db": db,
            "event_store": self._event_store,
            "checkpoint_store": self._checkpoint_store,
            "suggestion_service": suggestion_service,
            "action_hook": action_hook if action_hook is not None else InProcessActionLedger(),
            "durable_store": durable_store,
        }
        self._service = ControllerEntryEngine(port=port, **self._controller_kwargs)

    @staticmethod
    async def submit_task(
        task_control: TaskControlService,
        *,
        workspace_id: uuid.UUID,
        user_id: uuid.UUID | None,
        goal: str,
        agent_id: uuid.UUID,
        input: dict[str, Any],
        idempotency_key: str | None = None,
        wait: bool = False,
        stream: bool = False,
        result_delivery: str | None = None,
        verified_schedule_trigger: bool = False,
    ) -> SubmitResult:
        """Submit one durable execution through the shared task control service."""
        return await task_control.submit(
            workspace_id=workspace_id,
            user_id=user_id,
            goal=goal,
            agent_id=agent_id,
            input=input,
            idempotency_key=idempotency_key,
            wait=wait,
            stream=stream,
            result_delivery=result_delivery,
            _verified_schedule_trigger=verified_schedule_trigger,
        )

    @staticmethod
    async def submit_event(
        task_control: TaskControlService,
        *,
        workspace_id: uuid.UUID,
        user_id: uuid.UUID,
        source: str,
        event_id: str,
        goal: str,
        agent_id: uuid.UUID,
        input: dict[str, Any],
    ) -> SubmitResult:
        """Accept an authenticated event once per workspace, subject and source."""
        from hecate_durable.contracts.durable import canonical_request_digest

        from hecate.execution.task_control import TaskControlValidationError

        if user_id is None or not source.strip() or not event_id.strip():
            raise TaskControlValidationError("event requires an authenticated subject, source and identity")
        if "event_trigger" in input:
            raise TaskControlValidationError("event_trigger is reserved for the event entry")
        trigger = {"source": source, "event_id": event_id, "subject": str(user_id)}
        return await task_control.submit(
            workspace_id=workspace_id,
            user_id=user_id,
            goal=goal,
            agent_id=agent_id,
            input={**input, "event_trigger": trigger},
            idempotency_key=f"event:{canonical_request_digest(trigger)}",
            _verified_event_trigger=True,
        )

    async def _use_harness_engine(self, execute_kwargs: dict[str, Any], workspace_id: uuid.UUID | None) -> bool:
        """Whether THIS entry execution runs on the Deep Agents harness.

        Server-controlled migration (M2-T1c-2): only tool-driven chat
        executions migrate — plain conversations, model passthrough and
        retired-feature refusals keep the controller engine, and the gate
        (global setting + workspace flag) decides who migrates first.
        """
        from hecate.core.composition.harness import resolve_harness_enabled

        tools = execute_kwargs.get("tools")
        if not tools:
            return False
        if execute_kwargs.get("agent_mode", "chat") != "chat":
            return False
        enabled = self._harness_enabled
        if enabled is None:
            enabled = await resolve_harness_enabled(self._db, workspace_id)
        if not enabled:
            return False
        if self._harness is None:
            from hecate.execution.harness_entry import HarnessEntryEngine

            self._harness = HarnessEntryEngine(
                self._port,
                db=self._db,
                checkpoint_store=self._checkpoint_store,
                event_store=self._event_store,
                registry_session_factory=self._registry_session_factory,
                **self._engine_kwargs,
            )
        return True

    async def _kill_switch_admission(
        self, correlation: CorrelationInput, *, registration: AsyncSession | None = None, deployment: Any = None
    ) -> ExecutionStoppedError | None:
        """The typed stop for an execution whose scope is frozen, or ``None``.

        The checked scopes are the entry's server-resolved workspace, agent
        and default deployment. An unreadable freeze state refuses as
        ``kill_switch_unverified`` (fail closed). Entries without a
        workspace carry nothing this admission can judge.
        """

        if self._db is None or correlation.workspace_id is None:
            return None
        from hecate.execution.governance_revocation import read_freeze_verdict
        from hecate.models.workspace import WorkspaceModel

        try:
            if registration is None:
                deployment = await self._default_deployment(correlation)
            else:
                # Order registration and activation on the same workspace row.
                # The registry transaction owns this lock through Task/Run creation.
                await registration.execute(
                    select(WorkspaceModel.id)
                    .where(WorkspaceModel.id == correlation.workspace_id)
                    .with_for_update(read=True)
                )
            verdict = await read_freeze_verdict(
                registration if registration is not None else self._db,
                workspace_id=correlation.workspace_id,
                agent_id=correlation.agent_id,
                deployment_id=deployment.id if deployment is not None else None,
            )
        except Exception:  # noqa: BLE001 — a failed lock or lookup must not enter fail-open correlation
            logger.warning("Entry %s execution refused: kill switch state unreadable", self._entry_name)
            return ExecutionStoppedError(
                "kill_switch_unverified", "execution refused: the kill switch state could not be verified"
            )
        if not verdict.frozen:
            return None
        return ExecutionStoppedError(
            "kill_switch_frozen",
            f"execution refused: {verdict.reason} is active "
            f"(active scopes: {', '.join(verdict.scopes)}); new tasks are blocked until the freeze is released",
        )

    async def execute(
        self,
        *,
        correlation: CorrelationInput | None = None,
        process_result: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] | None = None,
        output_schema: dict[str, Any] | None = None,
        legacy_session_registry: Any | None = None,
        worker_run_ref: BackendRef | None = None,
        input_artifact_refs: list[dict[str, str]] | None = None,
        artifact_binding: str | None = None,
        artifact_scopes: Callable[[], Awaitable[list[str] | None]] | None = None,
        **execute_kwargs: Any,
    ) -> ExecutionOutcome:
        """Delegate to the platform adapter and correlate the execution.

        Keyword arguments are forwarded to ``ControllerEntryEngine.execute``
        unchanged. ``session_id`` is minted when absent so the correlation's
        backend run reference points at the engine session that actually
        executed. Correlation runs BEFORE execution (step5d contract
        closure): a failed execution leaves a registered Task/Run whose
        projection this service then finalizes, instead of vanishing.
        ``process_result`` validates or repairs the final synchronous
        controller response before the Run can be projected as successful.
        For a harness run, output_schema is accepted inside its durable terminal boundary.
        """
        correlation = correlation or CorrelationInput()
        from hecate.execution.entry_events import normalize_artifact_refs

        refs = normalize_artifact_refs(input_artifact_refs if input_artifact_refs is not None else [])
        correlation = replace(correlation, artifact_refs=tuple(refs))
        session_id = execute_kwargs.get("session_id")
        has_supplied_session_id = session_id is not None or correlation.session_id is not None
        if session_id is None:
            # Reuse the caller's session when given; mint only when neither
            # side carries one, so the correlation's backend run reference
            # points at the engine session that actually executed.
            session_id = correlation.session_id or uuid.uuid4()
            execute_kwargs["session_id"] = session_id
        elif isinstance(session_id, str):
            session_id = uuid.UUID(session_id)
        if correlation.session_id is not None and correlation.session_id != session_id:
            raise ValueError("execution and correlation session identifiers must match")
        execute_kwargs["session_id"] = session_id
        correlation = replace(correlation, session_id=session_id)

        workspace_id = correlation.workspace_id
        # M2-T4 admission: a frozen workspace, agent or deployment refuses the
        # execution BEFORE any Task/Run is registered, so a frozen scope
        # creates no new tasks from this entry (chat sync/SSE, A2A, IM, MCP,
        # schedule). The refusal is the entry's typed stop, rendered by each
        # protocol adapter like every other execution stop.
        kill_switch = await self._kill_switch_admission(correlation)
        if kill_switch is not None:
            raise kill_switch
        admission_error: Exception | None = None
        if self._db is not None and has_supplied_session_id and execute_kwargs.get("agent_mode", "chat") == "chat":
            from hecate.execution.entry_routing import SessionPathAccessError, require_verified_chat_history

            try:
                await require_verified_chat_history(
                    self._db,
                    session_id,
                    workspace_id=workspace_id,
                    agent_id=correlation.agent_id,
                    registry_session_factory=self._registry_session_factory,
                )
            except SessionPathAccessError:
                admission_error = ExecutionStoppedError("needs_review", "session cannot be used by this execution")
            except Exception as exc:
                admission_error = exc

        # Record and project a refused admission through the same lifecycle,
        # after the independent review transaction has committed.
        correlation_result = await self._correlate(correlation, session_id=session_id)
        # One mapper per execution keeps the run's envelope sequence monotonic
        # across stream events and the terminal envelope.
        mapper = self._mapper(correlation_result)
        artifact_correlation = correlation_result
        if worker_run_ref is not None:
            if correlation_result.task_ref is None or correlation.existing_task_id is None:
                raise ExecutionStoppedError("artifact_binding_unverified", "Worker Run requires a registered Task")
            artifact_correlation = replace(correlation_result, run_ref=worker_run_ref)
        if correlation_result.run_ref is not None:
            # The correlated run is the controller chain's identity: a resume
            # or approval wake replays this run's committed decisions instead
            # of restoring a graph checkpoint.
            execute_kwargs.setdefault(
                "run_ref",
                {
                    "issuer_domain": correlation_result.run_ref.issuer_domain,
                    "run_id": correlation_result.run_ref.id,
                },
            )
        if execute_kwargs.get("ownership") is None:
            # Interactive entries run without durable leases. Fence the
            # accepted tool actions in-process under the run identity (the
            # builtin backend's contract) so the kernel's fail-closed
            # dispatch rule holds without fabricating a durable lease.
            # Durable callers (task dispatch) pass their lease-backed
            # ownership together with the fenced SQL ledger and are
            # unaffected.
            identity = execute_kwargs.get("run_ref")
            owner_id = identity.get("run_id") if isinstance(identity, dict) else None
            owner_id = owner_id or str(session_id)
            execute_kwargs["ownership"] = DecisionOwnership(
                lease_key=f"entry:{owner_id}", fence_token=1, holder=f"entry:{owner_id}"
            )
        artifact_port = None
        try:
            if refs:
                if self._db is None or workspace_id is None or artifact_correlation.run_ref is None:
                    raise ExecutionStoppedError("artifact_binding_unverified", "Artifact Run authority is unavailable")
                if worker_run_ref is None and has_supplied_session_id:
                    raise ExecutionStoppedError(
                        "artifact_binding_unverified", "Artifact input requires a fresh session"
                    )
                await guard_artifact_surface(self._db, workspace_id, execute_kwargs.get("tools") or [])

                async def guard_tool(name: str) -> None:
                    async with self._finalize_txn() as registry:
                        await guard_artifact_surface(registry.session, workspace_id, [name])

                artifact_port = ArtifactProjectionPort(
                    self._port,
                    self._artifact_projection_loader(
                        correlation, artifact_correlation.run_ref, artifact_scopes, artifact_binding
                    ),
                    guard_tool,
                )
                await artifact_port.verify()
                context = execute_kwargs.get("execution_context") or {}
                execute_kwargs["execution_context"] = {**context, "resolve_source_scopes": None}
            if admission_error is not None:
                raise admission_error
            if legacy_session_registry is not None:
                # A receipt registry is not a complete historical call inventory.
                raise ExecutionStoppedError(
                    "needs_review", "historical direct session has no verified complete server-side tool history"
                )
            if await self._use_harness_engine(execute_kwargs, workspace_id):
                # Use the registry's identities for the harness binding.
                execute_kwargs["workspace_id"] = workspace_id
                execute_kwargs["platform_task_id"] = (
                    correlation_result.task_ref.id if correlation_result.task_ref is not None else None
                )
                execute_kwargs["platform_run_id"] = (
                    correlation_result.run_ref.id if correlation_result.run_ref is not None else None
                )
                if correlation_result.reason is not None:
                    execute_kwargs["correlation_reason"] = correlation_result.reason
                # The durable attribution rides the correlation's own
                # identities: the task payload must carry the agent and the
                # initiating user even when the caller omits them, or the
                # approval decision surface cannot resolve responsibility.
                execute_kwargs.setdefault("agent_id", correlation.agent_id)
                execute_kwargs.setdefault("user_id", correlation.user_id)
                harness = self._harness
                if artifact_port is not None:
                    from hecate.execution.harness_entry import HarnessEntryEngine

                    harness = HarnessEntryEngine(
                        artifact_port,
                        db=self._db,
                        checkpoint_store=self._checkpoint_store,
                        event_store=self._event_store,
                        registry_session_factory=self._registry_session_factory,
                        **self._engine_kwargs,
                    )
                result = await harness.execute(output_schema=output_schema, **execute_kwargs)
                if output_schema is not None:
                    process_result = None  # The harness has already accepted its final output.
            else:
                await self._guard_evidence_prefetch(execute_kwargs, workspace_id)
                service = self._service
                if artifact_port is not None:
                    from hecate.execution.controller_entry import ControllerEntryEngine

                    service = ControllerEntryEngine(port=artifact_port, **self._controller_kwargs)
                result = await service.execute(**execute_kwargs)
            if not hasattr(result, "__aiter__"):
                if artifact_port is not None:
                    await artifact_port.verify()
                await self._record_engine_events(correlation_result, result, mapper=mapper)
                if process_result is not None:
                    if not isinstance(result, dict):
                        raise TypeError("result processing requires a non-streaming dict")
                    result = await process_result(result)
        except (Exception, ApprovalWaitSignal, asyncio.CancelledError, GeneratorExit) as exc:
            with CancelScope(shield=True):
                await self._finalize_failure(correlation_result, workspace_id, exc, mapper=mapper)
            raise
        if hasattr(result, "__aiter__"):
            artifact_refs: list[dict[str, Any]] = []
            return ExecutionOutcome(
                result=self._finalizing_stream(
                    result, correlation_result, workspace_id, artifact_correlation, artifact_refs, artifact_port
                ),
                correlation=correlation_result,
                artifact_refs=artifact_refs,
            )
        accepted, rejected = await self._extract_artifacts(result, artifact_correlation, workspace_id)
        if mapper is not None:
            with contextlib.suppress(Exception):
                await mapper.write_terminal_envelope(
                    state="succeeded",
                    artifacts=accepted,
                    extra={"rejected_artifacts": rejected} if rejected else None,
                )
        await self._finalize_success(
            correlation_result, workspace_id, result, artifacts=accepted or None, mapper=mapper
        )
        return ExecutionOutcome(result=result, correlation=correlation_result, artifact_refs=accepted)

    def _artifact_projection_loader(
        self,
        correlation: CorrelationInput,
        bound_run: BackendRef,
        artifact_scopes: Callable[[], Awaitable[list[str] | None]] | None,
        artifact_binding: str | None,
    ) -> Callable[[], Awaitable[list[dict[str, Any]]]]:
        async def read() -> list[dict[str, Any]]:
            from hecate.contracts.execution.request import TaskAuthorizationSnapshot
            from hecate.execution.governance_revocation import read_freeze_verdict
            from hecate.execution.task_authorization import PrincipalTaskAuthorizationPolicy
            from hecate.execution.wake_authorization import read_task_authority
            from hecate.models.run import RunModel

            async with self._finalize_txn() as registry:
                db = registry.session
                workspace = correlation.workspace_id
                agent = correlation.agent_id
                if workspace is None or agent is None or correlation.user_id is None:
                    raise ArtifactInputError("Artifact authority is unavailable")
                run = await db.get(RunModel, uuid.UUID(bound_run.id))
                if run is None or run.deleted or run.workspace_id != workspace:
                    raise ArtifactInputError("Artifact authority is unavailable")
                frozen = await read_freeze_verdict(
                    db, workspace_id=workspace, agent_id=agent, deployment_id=run.deployment_id
                )
                authority = await read_task_authority(db, workspace_id=workspace, task_id=run.task_id, run_id=run.id)
                if frozen.frozen or authority.reason is not None:
                    raise ArtifactInputError("Artifact authority is unavailable")
                if artifact_scopes is None:
                    snapshot = run.execution_snapshot or {}
                    if snapshot.get("input_artifact_refs") != list(correlation.artifact_refs):
                        raise ArtifactInputError("Artifact authority is unavailable")
                    binding = snapshot.get("artifact_binding")
                    stored = snapshot.get("authorization_snapshot")
                    grant = await PrincipalTaskAuthorizationPolicy().derive(
                        db, workspace_id=workspace, agent_id=agent, user_id=correlation.user_id
                    )
                    if stored is None or grant is None:
                        raise ArtifactInputError("Artifact authority is unavailable")
                    scopes = set(TaskAuthorizationSnapshot.from_dict(stored).source_scopes)
                    scopes &= set(grant.snapshot.source_scopes)
                else:
                    binding = artifact_binding
                    live = await artifact_scopes()
                    if live is None:
                        raise ArtifactInputError("Artifact authority is unavailable")
                    scopes = set(live)
                if not isinstance(binding, str):
                    raise ArtifactInputError("Artifact authority is unavailable")
                projection = await read_artifact_projection(
                    db, workspace, correlation.artifact_refs, scopes, expected_binding=binding
                )
                return projection.fields

        return read

    async def _guard_evidence_prefetch(self, execution: dict[str, Any], workspace_id: uuid.UUID | None) -> None:
        """Count the Controller's automatic cited evidence as a reachable input."""
        context = execution.get("execution_context") or {}
        tracker = context.get("evidence_tracker")
        tools = execution.get("tools")
        if not tools or not getattr(tracker, "source_scopes", ()) or not callable(context.get("resolve_source_scopes")):
            return

        from hecate.tools.skill.governance import (
            CONFIDENTIAL,
            UNTRUSTED,
            SkillGovernanceError,
            check_rule_of_two,
            tool_capabilities,
            tool_names,
        )

        if self._db is None or workspace_id is None:
            raise ExecutionStoppedError("skill_governance_blocked", "Evidence prefetch tool authority is unavailable")
        capabilities = await tool_capabilities(self._db, workspace_id, tool_names(tools))
        try:
            check_rule_of_two(capabilities | UNTRUSTED | CONFIDENTIAL)
        except SkillGovernanceError as exc:
            raise ExecutionStoppedError("skill_governance_blocked", str(exc)) from exc

    async def _extract_artifacts(
        self, result: Any, correlation_result: CorrelationResult, workspace_id: uuid.UUID | None
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Read the engine-declared artifact references off a final result.

        The key is popped so artifact declarations never reach protocol
        output. Issuer identity alone does not establish tenant ownership:
        platform references resolve to existing, live evidence records in
        the verified workspace. Unknown storage namespaces are refused.
        """
        if not isinstance(result, dict):
            return [], []
        declared = result.pop("declared_artifacts", None)
        if declared is None or correlation_result.task_ref is None:
            return [], []
        from hecate.execution.entry_events import extract_declared_artifacts
        from hecate.models.evidence import EvidenceModel

        ids: set[uuid.UUID] = set()
        if isinstance(declared, list):
            for item in declared:
                if isinstance(item, dict) and isinstance(item.get("id"), str):
                    with contextlib.suppress(ValueError):
                        ids.add(uuid.UUID(item["id"]))
        verified: set[str] = set()
        if ids and workspace_id is not None:
            statement = select(EvidenceModel.id).where(
                EvidenceModel.id.in_(ids), EvidenceModel.workspace_id == workspace_id, ~EvidenceModel.deleted
            )
            try:
                if self._registry_session_factory is not None:
                    async with self._registry_session_factory() as session:
                        verified = {str(value) for value in (await session.scalars(statement)).all()}
                elif self._db is not None:
                    with self._db.no_autoflush:
                        verified = {str(value) for value in (await self._db.scalars(statement)).all()}
            except Exception:
                logger.warning("Entry %s artifact ownership could not be verified", self._entry_name, exc_info=True)
        accepted, rejected = extract_declared_artifacts(
            declared, issuer_domain=correlation_result.task_ref.issuer_domain, verified_artifact_ids=verified
        )
        # M1-T5a S07: derived artifacts inherit the task's frozen source
        # scopes. The lineage is PERSISTED at production write time onto the
        # backing evidence rows' provenance (every later reader sees it, not
        # only the terminal envelope), and rides the accepted refs into the
        # terminal envelope as well.
        if not accepted:
            return accepted, rejected
        try:
            artifact_scopes = await self._artifact_source_scopes(correlation_result, workspace_id)
            await self._persist_artifact_provenance(accepted, workspace_id, artifact_scopes)
        except Exception:
            logger.warning("Entry %s artifact provenance could not be verified", self._entry_name, exc_info=True)
            rejected.extend({"ref": ref, "reason": "artifact provenance could not be verified"} for ref in accepted)
            return [], rejected
        return accepted, rejected

    async def _persist_artifact_provenance(
        self, accepted: list[dict[str, Any]], workspace_id: uuid.UUID | None, artifact_scopes: list[str]
    ) -> None:
        """Write the frozen source scopes onto the backing evidence rows (M1-T5a S07)."""
        from hecate.models.evidence import EvidenceModel

        artifact_refs = {uuid.UUID(ref["id"]): ref for ref in accepted}
        if workspace_id is None:
            raise ValueError("artifact workspace is required")

        def _stamp(row: EvidenceModel) -> None:
            if row.provenance is not None and not isinstance(row.provenance, dict):
                raise ValueError("artifact provenance is malformed")
            provenance = dict(row.provenance or {})
            existing = provenance.get("source_scopes", [])
            if not isinstance(existing, list) or any(
                not isinstance(scope, str) or not scope.strip() for scope in existing
            ):
                raise ValueError("artifact source scopes are malformed")
            merged = sorted(set(existing).union(artifact_scopes))
            if set(merged) != set(existing):
                provenance["source_scopes"] = merged
                row.provenance = provenance
            if merged:
                artifact_refs[row.id]["source_scopes"] = merged

        statement = (
            select(EvidenceModel)
            .where(
                EvidenceModel.id.in_(artifact_refs), EvidenceModel.workspace_id == workspace_id, ~EvidenceModel.deleted
            )
            .order_by(EvidenceModel.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

        async def stamp_all(session: AsyncSession) -> None:
            rows = (await session.scalars(statement)).all()
            if {row.id for row in rows} != artifact_refs.keys():
                raise ValueError("artifact owners changed before provenance write")
            for row in rows:
                _stamp(row)

        if self._registry_session_factory is not None:
            async with self._registry_session_factory() as session, session.begin():
                await stamp_all(session)
        elif self._db is not None:
            async with self._db.begin_nested():
                await stamp_all(self._db)
        else:
            raise ValueError("artifact provenance storage is unavailable")

    async def _artifact_source_scopes(
        self, correlation_result: CorrelationResult, workspace_id: uuid.UUID | None
    ) -> list[str]:
        """The task's frozen source scopes for derived artifacts (M1-T5a S07).

        Artifacts the task declares derive from its inputs, so they inherit
        the admitted authorization snapshot's ``source_scopes``; downstream
        readers filter the artifact's backing material by them.
        """
        if correlation_result.run_ref is None:
            return []
        from hecate.models.run import RunModel

        statement = select(RunModel.execution_snapshot).where(
            RunModel.id == uuid.UUID(correlation_result.run_ref.id),
            RunModel.workspace_id == workspace_id,
            RunModel.issuer_domain == correlation_result.task_ref.issuer_domain,
            ~RunModel.deleted,
        )
        task_id = getattr(correlation_result.task_ref, "id", None)
        if task_id is not None:
            statement = statement.where(RunModel.task_id == uuid.UUID(task_id))
        if self._registry_session_factory is not None:
            async with self._registry_session_factory() as session:
                snapshot = (await session.execute(statement)).scalar_one()
        elif self._db is not None:
            with self._db.no_autoflush:
                snapshot = (await self._db.execute(statement)).scalar_one()
        else:
            raise ValueError("artifact source scope storage is unavailable")
        stored = (snapshot or {}).get("authorization_snapshot")
        if stored is None:
            return []
        from hecate.contracts.execution.request import TaskAuthorizationSnapshot

        return list(TaskAuthorizationSnapshot.from_dict(stored).source_scopes)

    def _mapper(self, correlation_result: CorrelationResult) -> Any | None:
        if correlation_result.task_ref is None or correlation_result.run_ref is None:
            return None
        from hecate.execution.entry_events import RunEventMapper

        return RunEventMapper(
            correlation_result.task_ref,
            correlation_result.run_ref,
            event_store=self._event_store,
        )

    @staticmethod
    def _stop_category(exc: BaseException) -> str | None:
        """Map an execution exception to the entry stop category, if typed."""
        from hecate_runtime.errors import ExecutionStoppedError, MaxSuperstepsError

        if isinstance(exc, (asyncio.CancelledError, GeneratorExit)):
            return "cancelled"
        if isinstance(exc, ApprovalWaitSignal):
            return "waiting_approval"
        if isinstance(exc, ExecutionStoppedError):
            return getattr(exc, "reason_category", None) or "execution_failed"
        if isinstance(exc, MaxSuperstepsError):
            return "iteration_limit"
        try:
            from hecate.core.composition.governance import BudgetRefusedError
        except ImportError:  # pragma: no cover - composition always present in prod
            return None
        if isinstance(exc, BudgetRefusedError):
            return "budget_exhausted"
        return None

    @contextlib.asynccontextmanager
    async def _finalize_txn(self) -> AsyncIterator[Any]:
        """One transaction for the terminal projection write.

        With a registry session factory the projection commits on its own
        connection (surviving a caller rollback); the legacy path keeps a
        savepoint inside the caller's transaction. Neither path ever
        commits the caller's business transaction.
        """
        if self._registry_session_factory is not None:
            from hecate.execution.task_run_registry import TaskRunRegistry

            async with self._registry_session_factory() as session, session.begin():
                yield TaskRunRegistry(session)
        else:
            from hecate.execution.task_run_registry import TaskRunRegistry

            async with self._db.begin_nested():
                yield TaskRunRegistry(self._db)

    async def _finalize_failure(
        self,
        correlation_result: CorrelationResult,
        workspace_id: uuid.UUID | None,
        exc: BaseException,
        *,
        mapper: Any | None = None,
    ) -> None:
        """Write the failed terminal view: evidence first, then projection.

        Engine events drained before the failure ride the exception as
        ``engine_events`` and are mapped here so a failed synchronous run
        keeps the same envelope view a streaming failure produces. The
        registered correlation also rides the exception as
        ``platform_correlation`` so protocol adapters can render the
        Task/Run references in terminal payloads.
        """
        with contextlib.suppress(Exception):
            # The annotation must never mask the original error.
            exc.platform_correlation = correlation_result.to_dict()
        if correlation_result.run_ref is None or workspace_id is None:
            return
        category = self._stop_category(exc)
        state = "cancelled" if category == "cancelled" else "failed"
        reconciliation = category in {"harness_governed_stop", "harness_entry_unresolved"}
        if reconciliation:
            # A late owner must not publish a second terminal envelope or
            # replace the settled Run projection with its unwinding stop.
            try:
                async with self._finalize_txn() as registry:
                    if not await registry.mark_entry_reconciliation(
                        uuid.UUID(correlation_result.run_ref.id), workspace_id, error_category=category
                    ):
                        return
            except Exception as exc_inner:  # noqa: BLE001 — still record the stop when registry writes fail
                logger.warning("Entry %s reconciliation projection skipped: %s", self._entry_name, exc_inner)
        if mapper is not None:
            partial = getattr(exc, "engine_events", None)
            if isinstance(partial, list):
                for event in partial:
                    if isinstance(event, dict):
                        with contextlib.suppress(Exception):
                            await mapper.map_stream_event(event)
            with contextlib.suppress(Exception):
                await mapper.write_terminal_envelope(
                    state=state,
                    stop_category=category or "execution_failed",
                    error_type=type(exc).__name__,
                )
        if reconciliation:
            return
        try:
            async with self._finalize_txn() as registry:
                await registry.finalize_run(
                    uuid.UUID(correlation_result.run_ref.id),
                    workspace_id,
                    state=state,
                    error_category=category or "execution_failed",
                )
        except Exception as exc_inner:  # noqa: BLE001 — finalization must not mask the error
            logger.warning("Entry %s failure finalization skipped: %s", self._entry_name, exc_inner)

    async def _finalize_success(
        self,
        correlation_result: CorrelationResult,
        workspace_id: uuid.UUID | None,
        result: Any,
        *,
        artifacts: list[dict[str, Any]] | None = None,
        mapper: Any | None = None,
    ) -> None:
        if correlation_result.run_ref is None or workspace_id is None:
            return
        try:
            async with self._finalize_txn() as registry:
                await registry.finalize_run(
                    uuid.UUID(correlation_result.run_ref.id),
                    workspace_id,
                    state="succeeded",
                    summary=self._result_summary(result),
                    artifacts=artifacts,
                )
        except Exception as exc:  # noqa: BLE001 — finalization must not break the response
            logger.warning("Entry %s success finalization skipped: %s", self._entry_name, exc)

    @staticmethod
    def _result_summary(result: Any) -> str | None:
        """Contract-level digest of a successful result (truncated, safe)."""
        content = None
        if isinstance(result, dict):
            choices = result.get("choices")
            if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                message = choices[0].get("message") or {}
                content = message.get("content") if isinstance(message, dict) else None
            elif "content" in result:
                content = result.get("content")
        if content is None:
            return None
        text = str(content).strip()
        return text[:500] if text else None

    def _finalizing_stream(
        self,
        gen: Any,
        correlation_result: CorrelationResult,
        workspace_id: uuid.UUID | None,
        artifact_correlation: CorrelationResult,
        artifact_refs: list[dict[str, Any]],
        artifact_port: ArtifactProjectionPort | None,
    ):
        """Wrap a streaming result so its terminal projection is written."""

        async def wrapped():
            from hecate.execution.entry_events import RunEventMapper

            mapper = (
                RunEventMapper(correlation_result.task_ref, correlation_result.run_ref, event_store=self._event_store)
                if correlation_result.task_ref is not None and correlation_result.run_ref is not None
                else None
            )
            summary = ""
            declared_artifacts: list[dict[str, Any]] | None = None
            try:
                async for chunk in gen:
                    if (
                        artifact_port is not None
                        and isinstance(chunk, dict)
                        and chunk.get("type") in {"message", "values"}
                    ):
                        await artifact_port.verify()
                    if isinstance(chunk, dict):
                        if mapper is not None:
                            await mapper.map_stream_event(chunk)
                        if chunk.get("type") == "message" and isinstance(chunk.get("content"), str):
                            summary = (summary + chunk["content"])[:500]
                        elif chunk.get("type") == "values":
                            state = chunk.get("state") or {}
                            messages = state.get("messages")
                            if isinstance(messages, list) and messages:
                                last = messages[-1]
                                if isinstance(last, dict) and last.get("role") == "assistant":
                                    summary = self._result_summary({"content": last.get("content")}) or summary
                            if state.get("declared_artifacts") is not None:
                                declared_artifacts = state.get("declared_artifacts")
                    yield chunk
            except (Exception, ApprovalWaitSignal, asyncio.CancelledError, GeneratorExit) as exc:
                # Cancellation exceptions bypass Exception, and an ASGI cancel
                # scope must not cancel the final evidence/projection writes.
                with CancelScope(shield=True):
                    await self._finalize_failure(correlation_result, workspace_id, exc, mapper=mapper)
                    if hasattr(gen, "aclose"):
                        with contextlib.suppress(Exception, asyncio.CancelledError):
                            await gen.aclose()
                raise
            accepted, rejected = await self._extract_artifacts(
                {"declared_artifacts": declared_artifacts}, artifact_correlation, workspace_id
            )
            artifact_refs.extend(accepted)
            if mapper is not None:
                with contextlib.suppress(Exception):
                    await mapper.write_terminal_envelope(
                        state="succeeded",
                        artifacts=accepted,
                        extra={"rejected_artifacts": rejected} if rejected else None,
                    )
            await self._finalize_success(
                correlation_result, workspace_id, {"content": summary}, artifacts=accepted or None
            )

        return wrapped()

    async def _record_engine_events(
        self, correlation_result: CorrelationResult, result: Any, *, mapper: Any | None = None
    ) -> None:
        """Map a non-streaming run's drained engine events to envelopes.

        The platform adapter attaches the drained engine stream under
        ``_engine_events``; mapping them here gives synchronous and
        streaming executions the same envelope view over one Task/Run.
        The key is popped, so engine events never reach protocol output.
        """
        if not isinstance(result, dict):
            return
        events = result.pop("_engine_events", None)
        if mapper is None or correlation_result.task_ref is None or correlation_result.run_ref is None:
            return
        if not isinstance(events, list) or not events:
            return
        for event in events:
            if isinstance(event, dict):
                await mapper.map_stream_event(event)

    async def _correlate(self, correlation: CorrelationInput, *, session_id: uuid.UUID) -> CorrelationResult:
        """Task/Run/conversation registration (fail-open).

        With a registry session factory the registration commits on its own
        connection before execution starts, so the record of an execution
        that happened survives a caller rollback. The legacy savepoint path
        keeps the registration inside the caller's transaction.
        """
        if self._db is None:
            return CorrelationResult(status=CORRELATION_MISSING, reason="entry service has no db session")
        if correlation.workspace_id is None:
            return CorrelationResult(status=CORRELATION_MISSING, reason="no workspace context")
        from hecate.execution.task_run_registry import TaskRunRegistry, TaskRunRegistryError

        try:
            if self._registry_session_factory is not None:
                async with self._registry_session_factory() as registry_session, registry_session.begin():
                    registry = TaskRunRegistry(registry_session)
                    if correlation.existing_task_id is not None:
                        return await self._correlate_shared_task(registry, correlation)
                    return await self._correlate_per_request(registry, correlation, session_id=session_id)
            registry = TaskRunRegistry(self._db)
            # Registry flush failures must not poison the caller's transaction
            # or leave a partial Task reported as a completed registration.
            async with self._db.begin_nested():
                if correlation.existing_task_id is not None:
                    return await self._correlate_shared_task(registry, correlation)
                return await self._correlate_per_request(registry, correlation, session_id=session_id)
        except ExecutionStoppedError:
            # Admission is mandatory even when correlation is best effort.
            raise
        except TaskRunRegistryError as exc:
            logger.warning(
                "Entry %s correlation failed: %s",
                self._entry_name,
                exc,
            )
            return CorrelationResult(status=CORRELATION_MISSING, reason="correlation registry rejected registration")
        except Exception as exc:  # noqa: BLE001 — correlation must never break execution
            logger.warning("Entry %s correlation failed unexpectedly: %s", self._entry_name, exc)
            return CorrelationResult(status=CORRELATION_MISSING, reason="correlation registration failed")

    async def _correlate_shared_task(self, registry: Any, correlation: CorrelationInput) -> CorrelationResult:
        from hecate.execution.task_run_registry import TaskNotFoundError

        try:
            task = await registry.get_task(correlation.existing_task_id, correlation.workspace_id)
        except TaskNotFoundError as exc:
            raise TaskNotFoundError(f"shared task does not resolve in workspace: {exc}") from exc
        return CorrelationResult(
            status=CORRELATION_REGISTERED,
            task_ref=BackendRef(RefKind.TASK, task.issuer_domain, str(task.id)),
        )

    async def _correlate_per_request(
        self, registry: Any, correlation: CorrelationInput, *, session_id: uuid.UUID
    ) -> CorrelationResult:
        goal = correlation.goal or f"{self._entry_name} execution"
        deployment = await self._default_deployment(correlation)
        stopped = await self._kill_switch_admission(correlation, registration=registry.session, deployment=deployment)
        if stopped is not None:
            raise stopped
        chain = await self._identity_chain(correlation, deployment)
        task = await registry.create_task(
            goal=goal,
            initiator_ref=chain.to_dict(),
            workspace_id=correlation.workspace_id,
        )
        run_ref_result: BackendRef | None = None
        reason: str | None = None
        if deployment is None:
            reason = "agent has no default deployment; run not opened"
        else:
            grant = None
            if correlation.artifact_refs:
                from hecate.execution.task_authorization import PrincipalTaskAuthorizationPolicy

                grant = await PrincipalTaskAuthorizationPolicy().derive(
                    registry.session,
                    workspace_id=correlation.workspace_id,
                    agent_id=correlation.agent_id,
                    user_id=correlation.user_id,
                )
            run = await registry.create_run(
                task_id=task.id,
                workspace_id=correlation.workspace_id,
                deployment_id=deployment.id,
                identity_chain=chain,
                backend_run_ref=run_ref(deployment.issuer_domain, str(session_id)),
                authorization_snapshot=grant.snapshot if grant is not None else None,
                authorization_surface=grant.surface.to_dict() if grant is not None else None,
            )
            if correlation.artifact_refs:
                binding = None
                if grant is not None:
                    try:
                        projected = await read_artifact_projection(
                            registry.session,
                            correlation.workspace_id,
                            correlation.artifact_refs,
                            grant.snapshot.source_scopes,
                        )
                    except ArtifactInputError:
                        pass  # The entry will record a typed refusal when it verifies this Run.
                    else:
                        binding = projected.binding
                run.execution_snapshot = {
                    **(run.execution_snapshot or {}),
                    "input_artifact_refs": list(correlation.artifact_refs),
                    "artifact_binding": binding,
                }
            run_ref_result = BackendRef(RefKind.RUN, run.issuer_domain, str(run.id))
            await registry.update_projection(
                run.id, correlation.workspace_id, projection={"entry_name": self._entry_name}
            )
        await self._link_conversation(registry, correlation, task.id)
        return CorrelationResult(
            status=CORRELATION_REGISTERED if run_ref_result is not None else CORRELATION_MISSING,
            reason=reason,
            task_ref=BackendRef(RefKind.TASK, task.issuer_domain, str(task.id)),
            run_ref=run_ref_result,
        )

    async def _identity_chain(self, correlation: CorrelationInput, deployment: Any | None) -> IdentityChain:
        """Build the four-slot chain for one entry execution.

        The workload slot must carry the resolved deployment reference so
        ``create_run``'s identity validation matches; without a deployment
        the chain still round-trips (task creation validates the shape
        only) and no run is opened.
        """
        from hecate.execution.task_run_registry import TaskRunValidationError
        from hecate.models.agent_principal import AgentPrincipalModel

        principal_id = "platform-system"
        if correlation.agent_id is not None:
            row = await self._db.execute(
                select(AgentPrincipalModel).where(
                    AgentPrincipalModel.agent_id == correlation.agent_id,
                    AgentPrincipalModel.workspace_id == correlation.workspace_id,
                    ~AgentPrincipalModel.deleted,
                )
            )
            principal = row.scalar_one_or_none()
            if principal is None and deployment is not None:
                raise TaskRunValidationError("agent has no registered principal")
            principal_id = str(principal.id) if principal is not None else str(correlation.agent_id)
        if deployment is not None:
            workload = WorkloadIdentity(
                deployment=deployment_ref(deployment.issuer_domain, str(deployment.id)),
                workload_id=f"hecate:{self._entry_name}",
            )
        else:
            workload = WorkloadIdentity(
                deployment=deployment_ref("hecate", str(correlation.agent_id or correlation.workspace_id)),
                workload_id=f"hecate:{self._entry_name}",
            )
        return IdentityChain(
            initiator=str(correlation.user_id) if correlation.user_id is not None else None,
            principal_id=principal_id,
            workload=workload,
            audience=f"hecate:{self._entry_name}",
        )

    async def _default_deployment(self, correlation: CorrelationInput) -> Any | None:
        from hecate.models.agent_deployment import AgentDeploymentModel

        row = await self._db.execute(
            select(AgentDeploymentModel).where(
                AgentDeploymentModel.agent_id == correlation.agent_id,
                AgentDeploymentModel.workspace_id == correlation.workspace_id,
                AgentDeploymentModel.is_default.is_(True),
                ~AgentDeploymentModel.deleted,
            )
        )
        return row.scalar_one_or_none()

    async def _link_conversation(self, registry: Any, correlation: CorrelationInput, task_id: uuid.UUID) -> None:
        """Attach the engine session's conversation to the task (best-effort).

        The link runs on the registry's own session (a savepoint inside
        whichever transaction the registration used) so it never touches
        the caller's transaction on the independent-session path.
        """
        if correlation.session_id is None:
            return
        try:
            async with registry.session.begin_nested():
                await registry.link_session(
                    session_id=correlation.session_id,
                    task_id=task_id,
                    workspace_id=correlation.workspace_id,
                )
        except Exception as exc:  # noqa: BLE001 — linking is additive provenance
            logger.info("Entry %s conversation link skipped: %s", self._entry_name, exc)
