"""DeepAgentsExecutionBackend — the Deep Agents harness behind the six-method contract.

Second real implementation of the plan's platform-to-backend contract
(``AgentExecutionBackend``): reasoning runs on the ``hecate-deepagents``
adapter (Deep Agents SDK harness) driven entirely by host-injected
capabilities — the managed model stream callback, the authorized tool bridge,
and execution limits resolved into ``backend_config_ns["deepagents"]`` BEFORE
submission. The backend never queries platform ORM and never sees provider
credentials.

Honesty boundaries (mirroring the builtin backend):

- ``request_cancel`` reports ``requested``; the applied outcome is observed
  through ``get_run`` (state ``cancelled``) — a request is never reported as
  applied.
- Optional interaction capabilities (provide_input, resolve_approval, pause,
  resume, export_context) are declared ``unsupported``: durable interrupts
  and approvals are M2-T1b scope.
- Records, events and handles live in this instance's memory; durability
  stays step6 scope. Single-event-loop assumption: submissions schedule on
  the caller's running loop.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from contextlib import aclosing
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import wraps
from typing import TYPE_CHECKING, Any, Concatenate

from hecate_durable.storage.harness_checkpoints import HARNESS_EVENT_TAIL_SIZE

from hecate.contracts.execution.capabilities import (
    BackendCapabilities,
    CapabilityLevel,
    CapabilitySet,
    CapabilityVerification,
    EnvironmentOwner,
    HarnessOwner,
    OwnershipAxes,
    ToolExecutionPoint,
)
from hecate.contracts.execution.errors import BackendErrorCode
from hecate.contracts.execution.events import EventEnvelope, EventKind, GapRange
from hecate.contracts.execution.references import BackendRef, RefKind
from hecate.contracts.execution.request import ExecutionRequest
from hecate.execution.backend import (
    AgentExecutionBackend,
    CancelReceipt,
    CancelRequestState,
    EventPage,
    ExecutionBackendError,
    RunState,
    RunStatus,
    SubmitReceipt,
    backend_error,
)
from hecate.ops.telemetry.genai import Operation

if TYPE_CHECKING:
    from hecate_deepagents import RunHandle

logger = logging.getLogger(__name__)

_PAYLOAD_SCHEMA_REF = "hecate.deepagents.engine_event/0"
_EVENT_PAGE_SIZE = 200


def _now_iso() -> str:
    return datetime.now(tz=UTC).isoformat()


@dataclass
class _DeliveryOutcome:
    """A supplement turn outcome restored from durable delivery progress."""

    status: str
    final_text: str | None = None
    error: str | None = None
    wait: dict[str, Any] | None = None
    usage: Any = None
    model_calls: int = 0
    binding_digest: str | None = None


@dataclass
class _RunRecord:
    """In-memory execution fact for one backend-issued run."""

    request: ExecutionRequest
    digest: str
    run_ref: BackendRef
    receipt: SubmitReceipt | None = None
    state: RunState = RunState.PENDING
    events: list[EventEnvelope] = field(default_factory=list)
    first_event_sequence: int = 0
    cancel_state: CancelRequestState | None = None
    detail: dict[str, Any] = field(default_factory=dict)
    handle: RunHandle | None = None
    repair_task: asyncio.Task[Any] | None = None
    binding_digest: str | None = None
    wait: dict[str, Any] | None = None


def supplement_messages(content: Any) -> list[dict[str, Any]]:
    """The model-visible messages of one bound input revision.

    A revision that carries its own ``messages`` envelope delivers it
    verbatim; any other non-empty JSON object (the platform's raw
    ``provide_input`` fields) renders as ONE user turn carrying the
    field content, so every durable supplement is deliverable without a
    host-side shape contract.
    """
    if not isinstance(content, dict) or not content:
        return []
    pending = content.get("messages")
    if isinstance(pending, list):
        return [dict(m) for m in pending if isinstance(m, dict)]
    try:
        rendered = json.dumps(content, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return []
    return [{"role": "user", "content": rendered}]


def _persistable_facts(cfg: dict[str, Any]) -> dict[str, Any]:
    """JSON facts of one deepagents config that participate in the digest.

    Opaque runtime objects (``managed_stream`` callbacks, ``tool_bridge``
    instances, injected stores) are excluded from the digest — they are
    reassembled by the host across processes and must never contribute
    object-address identity (plan §4.3). Their *authorized tool names* are
    included so an authorization change is visible.
    """
    from hecate_deepagents.adapter import ExecutionLimits

    bridge = cfg.get("tool_bridge")
    tool_names = sorted(bridge.allowed_names) if bridge is not None else []
    limits = cfg.get("limits")
    if limits is None:
        limits_dict: dict[str, Any] = {}
    elif isinstance(limits, ExecutionLimits):
        limits_dict = {
            "max_model_calls": limits.max_model_calls,
            "recursion_limit": limits.recursion_limit,
            "timeout_seconds": limits.timeout_seconds,
        }
    else:
        limits_dict = dict(limits)
    compaction = cfg.get("compaction")
    compaction_dict = (
        {
            "trigger_messages": compaction.trigger_messages,
            "keep_messages": compaction.keep_messages,
        }
        if compaction is not None
        else {}
    )
    return {
        "model_config": cfg.get("model_config") or {},
        "system_prompt": cfg.get("system_prompt") or "",
        "limits": limits_dict,
        "thread_files": bool(cfg.get("thread_files", False)),
        "compaction": compaction_dict,
        "tool_names": tool_names,
        "checkpoint_store": cfg.get("checkpoint_store") is not None,
        "gateway": cfg.get("gateway") is not None,
        "agent_version": cfg.get("agent_version") or "unversioned",
        "offload_sink": cfg.get("offload_sink") is not None,
        "lease": cfg.get("lease") is not None,
    }


def _canonical_digest(data: dict[str, Any]) -> str:
    import hashlib

    from hecate_runtime.accepted_decision import DecisionValidationError, canonical_json

    try:
        return hashlib.sha256(canonical_json(data).encode("utf-8")).hexdigest()
    except DecisionValidationError as exc:
        raise backend_error(
            BackendErrorCode.UNSUPPORTED,
            BackendRef(kind=RefKind.RUN, issuer_domain="hecate-deepagents", id=""),
            f"request content is not canonically digestible: {exc}",
        ) from exc


def _observe_agent[**P](
    run: Callable[Concatenate[DeepAgentsExecutionBackend, _RunRecord, P], Awaitable[None]],
) -> Callable[Concatenate[DeepAgentsExecutionBackend, _RunRecord, P], Awaitable[None]]:
    """Parent the model and tool work spawned by an Agent turn."""

    @wraps(run)
    async def observed(
        backend: DeepAgentsExecutionBackend, record: _RunRecord, /, *args: P.args, **kwargs: P.kwargs
    ) -> None:
        if record.cancel_state == CancelRequestState.REQUESTED:
            await run(backend, record, *args, **kwargs)
            return
        operation = Operation("invoke_agent")
        with operation.activate():
            await run(backend, record, *args, **kwargs)
            error = None
            if record.state == RunState.CANCELLED:
                error = "cancelled"
            elif (
                record.detail.get("output_error_category") == "execution_timeout"
                or record.detail.get("reason") == "execution timed out"
            ):
                error = "timeout"
            elif record.state in (RunState.FAILED, RunState.UNKNOWN):
                error = "_OTHER"
            operation.finish(error=error)

    return observed


class DeepAgentsExecutionBackend(AgentExecutionBackend):
    """Deep Agents harness execution behind the six-method contract.

    ``submit`` expects ``backend_config_ns["deepagents"]`` with pre-resolved
    host capabilities: ``managed_stream`` (required callable), optionally
    ``model_config``, ``tool_bridge``, ``system_prompt``, ``limits``, ``thread_files`` and
    ``compaction``. Opaque in-process objects (callbacks, bridges) retain
    repr-based digest identity; durable manifest hashing remains step6 scope.
    """

    def __init__(
        self,
        *,
        issuer_domain: str = "hecate-deepagents",
        supported_contract_major: str = "0",
        durable_mode: bool = False,
        run_record_store: Any | None = None,
        workspace_id: str | None = None,
    ) -> None:
        self._issuer_domain = issuer_domain
        self._supported_major = supported_contract_major
        self._records: dict[str, _RunRecord] = {}
        self._durable_mode = durable_mode
        # Cross-process recovery entry (M2-T1b rework): durable_mode with a
        # run-record store re-arms a paused run when the SAME idempotency
        # key is re-submitted from a fresh process — binding/config digests
        # arbitrate the resume and the workspace scope refuses cross-tenant
        # adoption.
        self._run_records = run_record_store
        self._workspace_id = workspace_id

    # --- capability declaration --------------------------------------------------

    def describe_capabilities(self) -> BackendCapabilities:
        """Declare ownership axes and per-capability levels with verification.

        The reasoning loop is the Deep Agents harness (vendor framework), the
        environment is the in-process Hecate run state (no host filesystem),
        and tool calls execute through the Hecate host-injected executor.
        """
        verification = {
            name: CapabilityVerification(
                source="M2-T1a adapter tests against the real Deep Agents SDK",
                checked_at="2026-12-12",
                contract_version="0.1",
                deployment_shape="in-process",
                backend_version="0.1",
            )
            for name in ("cancel", "events_resume", "tool_proxy")
        }
        optional = {
            "provide_input": CapabilityLevel.UNSUPPORTED,
            "resolve_approval": CapabilityLevel.UNSUPPORTED,
            "pause": CapabilityLevel.UNSUPPORTED,
            "resume": CapabilityLevel.UNSUPPORTED,
            "export_context": CapabilityLevel.UNSUPPORTED,
        }
        return BackendCapabilities(
            contract_version="0.1",
            backend_type="hecate-deepagents",
            ownership=OwnershipAxes(
                harness=HarnessOwner.VENDOR,
                environment=EnvironmentOwner.HECATE,
                tool_execution=ToolExecutionPoint.HECATE_GATEWAY,
            ),
            capabilities=CapabilitySet(
                provide_input=optional["provide_input"],
                resolve_approval=optional["resolve_approval"],
                pause=optional["pause"],
                resume=optional["resume"],
                export_context=optional["export_context"],
                controls={
                    "cancel": CapabilityLevel.COOPERATIVE,
                    "events_resume": CapabilityLevel.COOPERATIVE,
                    "tool_proxy": CapabilityLevel.COOPERATIVE,
                },
            ),
            verification=verification,
            extra={
                "harness": "deepagents (managed model calls; no provider credentials in the harness)",
                "durability": (
                    "host-injected reasoning checkpoints and governed actions; backend records are in-process"
                    if self._durable_mode
                    else "in-process non-durable (step6 adds durable run facts)"
                ),
                "event_loop": "single caller loop; no internal thread handoff",
            },
        )

    # --- the six methods -----------------------------------------------------------

    def submit(self, request: ExecutionRequest) -> SubmitReceipt:
        """Submit one execution; idempotent on ``idempotency_key``."""
        major = request.contract_version.split(".")[0]
        if major != self._supported_major:
            raise backend_error(
                BackendErrorCode.VERSION_CONFLICT,
                request.run_ref,
                f"contract version {request.contract_version!r} outside supported major {self._supported_major!r}",
                detail_ns={"requested": request.contract_version, "supported": f"{self._supported_major}.x"},
            )
        digest = self._digest(request)
        existing = self._records.get(request.idempotency_key)
        if existing is not None:
            if existing.digest == digest:
                return existing.receipt  # type: ignore[return-value]
            raise backend_error(
                BackendErrorCode.VERSION_CONFLICT,
                request.run_ref,
                f"idempotency_key {request.idempotency_key!r} was already used with different content",
                detail_ns={"reason": "idempotency_key_content_mismatch"},
            )
        cfg = self._require_deepagents_config(request)
        # Freeze JSON execution inputs before the scheduled task can observe
        # later caller edits. Opaque handles (callbacks, bridges) stay local.
        cfg = dict(cfg)
        if "model_config" in cfg:
            cfg["model_config"] = deepcopy(cfg["model_config"])
        request = replace(
            request,
            input=deepcopy(request.input),
            backend_config_ns={**request.backend_config_ns, "deepagents": cfg},
        )

        # Cross-process resume entry: a durable record for this key arbitrates
        # the re-submission — drifted content is a version conflict (the
        # contract's idempotency semantics); a paused/resuming state re-arms,
        # and a RUNNING record whose recorded fence is OLDER than the
        # caller's lease is a worker-death takeover: the in-memory run of a
        # dead worker is unrecoverable, only its durable facts remain.
        if self._durable_mode and self._run_records is not None:
            durable = self._run_records.load_by_idempotency_key_sync(request.idempotency_key, self._workspace_id)
            if durable is not None:
                if durable.get("config_digest") is not None and durable["config_digest"] != digest:
                    raise backend_error(
                        BackendErrorCode.VERSION_CONFLICT,
                        request.run_ref,
                        f"idempotency_key {request.idempotency_key!r} was already used with different content",
                        detail_ns={
                            "reason": "idempotency_key_content_mismatch",
                            "recorded_digest": durable.get("config_digest"),
                            "attempted_digest": digest,
                        },
                    )
                if durable.get("state") in ("paused", "resuming", "running"):
                    return self._resume_from_durable(request, cfg, digest, durable)
                snapshot = durable.get("request_snapshot") or {}
                return SubmitReceipt(
                    run_ref=BackendRef(kind=RefKind.RUN, issuer_domain=self._issuer_domain, id=durable["run_id"]),
                    received_at=snapshot.get("received_at") or durable["created_at"],
                    detail_ns={"idempotency_key": request.idempotency_key},
                )

        if cfg.get("require_resume_checkpoint"):
            raise backend_error(
                BackendErrorCode.OUTCOME_UNKNOWN, request.run_ref, "interactive takeover has no durable run record"
            )
        run_ref = BackendRef(kind=RefKind.RUN, issuer_domain=self._issuer_domain, id=str(uuid.uuid4()))
        receipt = SubmitReceipt(
            run_ref=run_ref,
            received_at=_now_iso(),
            detail_ns={"idempotency_key": request.idempotency_key},
        )
        record = _RunRecord(request=request, digest=digest, run_ref=run_ref, receipt=receipt)
        lease = cfg.get("lease")
        if lease is not None:
            # The creation fence arbitrates worker-death takeover of a
            # RUNNING record: a fresh worker re-submits with a newer lease
            # generation only after this worker's lease is gone.
            record.detail["harness_worker_fence"] = lease.fencing_token
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            raise backend_error(
                BackendErrorCode.UNREACHABLE,
                request.run_ref,
                "no running event loop: the Deep Agents backend schedules on the caller's loop",
            ) from None
        self._persist_run_record(record, state="running", required=True)
        self._records[request.idempotency_key] = record
        loop.create_task(self._execute_run(record, cfg))
        return receipt

    def _resume_from_durable(
        self, request: ExecutionRequest, cfg: dict[str, Any], digest: str, durable: dict[str, Any]
    ) -> SubmitReceipt:
        """Re-arm a paused durable run from a fresh process (M2-T1b rework).

        Validation before re-arming: the re-assembled configuration must
        digest identically to the frozen one (配置冻结 — a config drift is a
        version conflict, never a silent upgrade) and the durable record's
        binding digest must match this assembly's binding.
        """

        recorded_digest = durable.get("config_digest")
        if recorded_digest is not None and recorded_digest != digest:
            raise backend_error(
                BackendErrorCode.VERSION_CONFLICT,
                request.run_ref,
                "resumed run's frozen configuration differs from this assembly; new versions apply only to new runs",
                detail_ns={"reason": "resume_config_digest_mismatch"},
            )
        run_ref = BackendRef(kind=RefKind.RUN, issuer_domain=self._issuer_domain, id=durable["run_id"])
        # Transactional wait claim: concurrent or replayed resume commands
        # produce exactly one winner; only the claimant re-arms the run.
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            raise backend_error(
                BackendErrorCode.UNREACHABLE,
                request.run_ref,
                "no running event loop: the Deep Agents backend schedules on the caller's loop",
            ) from None
        lease = cfg.get("lease")
        if lease is None:
            raise backend_error(
                BackendErrorCode.VERSION_CONFLICT, request.run_ref, "resume requires a live task dispatch lease"
            )
        claim = self._run_records.claim_resume_sync(durable["run_id"], lease=lease)
        if claim is None:
            raise backend_error(
                BackendErrorCode.VERSION_CONFLICT,
                request.run_ref,
                "the paused run is already being resumed by another worker",
                detail_ns={"reason": "resume_already_claimed"},
            )
        snapshot = durable.get("request_snapshot") or {}
        receipt = SubmitReceipt(
            run_ref=run_ref,
            received_at=snapshot.get("received_at") or durable["created_at"],
            detail_ns={"idempotency_key": request.idempotency_key, "resumed": True},
        )
        record = _RunRecord(
            request=request,
            digest=digest,
            run_ref=run_ref,
            receipt=receipt,
            binding_digest=durable.get("binding_digest"),
            wait=durable.get("wait"),
        )
        record.detail["resume_claim_holder"] = lease.holder
        tail, record.first_event_sequence = self._event_tail(claim)
        for event in tail:
            self._append_event(record, event)
        self._records[request.idempotency_key] = record
        loop.create_task(self._resume_run(record))
        return receipt

    def get_run(self, run_ref: BackendRef) -> RunStatus:
        """Return the backend-observed state; scheduling losses read unknown.

        Durable mode falls back to the cross-process run record for runs
        this process never saw (a paused run waiting for a fresh worker).
        """
        try:
            record = self._find(run_ref)
        except ExecutionBackendError as error:
            if error.error.code is not BackendErrorCode.OUTCOME_UNKNOWN:
                raise
            return self._durable_get_run(run_ref)
        detail = deepcopy(record.detail)
        if record.cancel_state is not None:
            detail["cancel_state"] = record.cancel_state.value
        if record.handle is not None and record.state in (RunState.PENDING, RunState.RUNNING):
            detail.setdefault("model_calls", record.handle.model_calls)
            detail.setdefault("usage", record.handle.usage)
        return RunStatus(run_ref=record.run_ref, state=record.state, detail_ns=detail)

    def _durable_get_run(self, run_ref: BackendRef) -> RunStatus:
        """Durable-record view of a run this process does not hold."""
        if not (self._durable_mode and self._run_records is not None):
            raise backend_error(
                BackendErrorCode.OUTCOME_UNKNOWN,
                run_ref,
                "unknown run reference (records are in-process and non-durable)",
            )
        durable = self._run_records.load_by_run_id_sync(run_ref.id)
        if durable is None or durable["workspace_id"] != self._workspace_id:
            raise backend_error(
                BackendErrorCode.OUTCOME_UNKNOWN,
                run_ref,
                "unknown run reference (records are in-process and non-durable)",
            )
        state = {
            "running": RunState.RUNNING,
            "resuming": RunState.RUNNING,
            "paused": RunState.PAUSED,
            "succeeded": RunState.SUCCEEDED,
            "failed": RunState.FAILED,
            "cancelled": RunState.CANCELLED,
        }.get(durable.get("state"), RunState.UNKNOWN)
        return RunStatus(run_ref=run_ref, state=state, detail_ns=deepcopy(durable.get("detail") or {}))

    def read_events(self, run_ref: BackendRef, cursor: str | None = None) -> EventPage:
        """Read live or retained events from an absolute cursor."""
        try:
            record = self._find(run_ref)
        except ExecutionBackendError as error:
            if error.error.code is not BackendErrorCode.OUTCOME_UNKNOWN:
                raise
            return self._durable_read_events(run_ref, cursor)
        return self._event_page(record.events, record.first_event_sequence, self._event_cursor(run_ref, cursor))

    def _durable_read_events(self, run_ref: BackendRef, cursor: str | None) -> EventPage:
        """Read the bounded persisted history without an in-process run."""
        durable = (
            self._run_records.load_by_run_id_sync(run_ref.id)
            if self._durable_mode and self._run_records is not None
            else None
        )
        if durable is None or durable["workspace_id"] != self._workspace_id:
            raise backend_error(
                BackendErrorCode.OUTCOME_UNKNOWN,
                run_ref,
                "unknown run reference in this workspace",
            )
        start = self._event_cursor(run_ref, cursor)
        tail, first_sequence = self._event_tail(durable)
        snapshot = durable.get("request_snapshot") or {}
        events = []
        if tail:
            task_ref = BackendRef.from_dict(snapshot["task_ref"])
            events = [
                self._envelope(run_ref, task_ref, snapshot.get("contract_version") or "0.1", sequence, event)
                for sequence, event in enumerate(tail, start=first_sequence)
            ]
        return self._event_page(events, first_sequence, start)

    @staticmethod
    def _event_tail(durable: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
        tail = (durable.get("detail") or {}).get("event_tail") or {}
        events = tail.get("events") or []
        return events, max(int(tail.get("cursor") or 0) - len(events), 0)

    @staticmethod
    def _event_cursor(run_ref: BackendRef, cursor: str | None) -> int:
        try:
            return max(int(cursor) if cursor is not None else 0, 0)
        except ValueError:
            raise backend_error(
                BackendErrorCode.UNSUPPORTED,
                run_ref,
                f"cursor {cursor!r} is not a valid sequence position",
            ) from None

    @staticmethod
    def _event_page(events: list[EventEnvelope], first_sequence: int, cursor: int) -> EventPage:
        start = max(first_sequence, cursor)
        index = start - first_sequence
        page = deepcopy(events[index : index + _EVENT_PAGE_SIZE])
        next_position = start + len(page)
        if cursor < first_sequence and page:
            first = page[0]
            page.insert(
                0,
                replace(
                    first,
                    kind=EventKind.GAP,
                    event_id=f"{first.run_ref.id}:gap:{cursor}:{first_sequence - 1}",
                    source_sequence=first_sequence - 1,
                    payload_schema_ref=None,
                    payload={},
                    gap=GapRange(from_sequence=cursor, to_sequence=first_sequence - 1),
                ),
            )
        return EventPage(
            events=tuple(page),
            next_cursor=str(next_position),
            has_more=next_position < first_sequence + len(events),
        )

    def list_artifacts(self, run_ref: BackendRef) -> tuple[BackendRef, ...]:
        """No artifact references yet — the artifact chain lands with M2-T1b/step6."""
        self._find(run_ref)
        return ()

    def request_cancel(self, run_ref: BackendRef) -> CancelReceipt:
        """Record a cancellation request; REQUESTED is never reported as APPLIED."""
        record = self._find(run_ref)
        if record.state in (RunState.SUCCEEDED, RunState.FAILED, RunState.CANCELLED):
            raise backend_error(
                BackendErrorCode.UNSUPPORTED,
                run_ref,
                f"run already reached terminal state {record.state.value}",
            )
        already_requested = record.cancel_state == CancelRequestState.REQUESTED
        record.cancel_state = CancelRequestState.REQUESTED
        if record.repair_task is not None:
            applied = not already_requested and record.repair_task.cancel()
        else:
            applied = record.handle is not None and record.handle.cancel()
        logger.info("cancel requested%s: run %s", " and signalled" if applied else " (not yet running)", run_ref.id)
        return CancelReceipt(
            run_ref=record.run_ref,
            state=CancelRequestState.REQUESTED,
            detail_ns={
                "note": "request receipt only; applied cancellation is observed via get_run",
                "signalled": bool(applied),
            },
        )

    # --- execution ----------------------------------------------------------------

    def _digest(self, request: ExecutionRequest) -> str:
        """Compare persistable request content, never runtime object identity.

        The old ``default=repr`` digest made idempotency depend on Python
        object addresses: two assemblies with identical authorized facts
        but fresh callback instances looked different, while a callback
        could silently match after mutation. The digest now covers the
        request plus the persistable configuration facts only (plan §6.1).
        """
        cfg = request.backend_config_ns.get("deepagents")
        facts = _persistable_facts(cfg) if isinstance(cfg, dict) else {}
        return _canonical_digest(
            {
                "task_ref": request.task_ref.to_dict(),
                "run_ref": request.run_ref.to_dict(),
                "deployment_ref": request.deployment_ref.to_dict(),
                "input": request.input,
                "facts": facts,
            }
        )

    def _require_deepagents_config(self, request: ExecutionRequest) -> dict[str, Any]:
        if request.budget is not None or request.deadline_at is not None:
            raise backend_error(
                BackendErrorCode.UNSUPPORTED,
                request.run_ref,
                "Deep Agents preview does not enforce contract budgets or deadlines; "
                "call-level bounds ride the 'limits' config namespace",
            )
        cfg = request.backend_config_ns.get("deepagents")
        if not isinstance(cfg, dict) or not callable(cfg.get("managed_stream")):
            raise backend_error(
                BackendErrorCode.UNSUPPORTED,
                request.run_ref,
                "deepagents backend requires backend_config_ns['deepagents'] with pre-resolved "
                "'managed_stream' (the host model callback) — resolve capabilities in the platform adapter",
            )
        messages = request.input.get("messages") if isinstance(request.input, dict) else None
        if not isinstance(messages, list):
            raise backend_error(
                BackendErrorCode.UNSUPPORTED,
                request.run_ref,
                "request.input['messages'] must be a list",
            )
        return cfg

    def _persist_run_record(self, record: _RunRecord, state: str, *, required: bool = False) -> None:
        """Mirror one run's recovery facts into the durable record store."""
        if self._run_records is None:
            return
        lease = (record.request.backend_config_ns.get("deepagents") or {}).get("lease")
        detail = dict(record.detail)
        if lease is not None and record.events:
            detail["event_tail"] = {
                "events": [event.payload for event in record.events[-HARNESS_EVENT_TAIL_SIZE:]],
                "cursor": record.first_event_sequence + len(record.events),
            }
        try:
            self._run_records.save_sync(
                run_id=record.run_ref.id,
                idempotency_key=record.request.idempotency_key,
                workspace_id=self._workspace_id,
                state=state,
                binding_digest=record.binding_digest,
                config_digest=record.digest,
                request_snapshot={
                    "thread_ref": record.run_ref.id,
                    "contract_version": record.request.contract_version,
                    "received_at": record.receipt.received_at if record.receipt else None,
                    "task_ref": record.request.task_ref.to_dict(),
                },
                wait=record.wait,
                detail=detail,
                lease=lease,
            )
        except Exception as exc:  # noqa: BLE001 — a record-write failure must not fake a state change
            if required:
                raise backend_error(
                    BackendErrorCode.UNREACHABLE,
                    record.request.run_ref,
                    "durable harness run could not be registered",
                ) from exc
            logger.warning("harness run record persistence failed for run %s", record.run_ref.id, exc_info=True)

    @staticmethod
    def _bind_provenance_checkpoint(cfg: dict[str, Any], adapter: Any, thread_id: str) -> None:
        from hecate.execution.harness_migration import PlatformHarnessActionGateway

        gateway = cfg.get("gateway")
        if isinstance(gateway, PlatformHarnessActionGateway):
            gateway.bind_provenance_checkpoint(adapter, thread_id)

    @_observe_agent
    async def _execute_run(self, record: _RunRecord, cfg: dict[str, Any]) -> None:
        run_ref = record.run_ref
        request = record.request
        if record.cancel_state == CancelRequestState.REQUESTED:
            reason = "cancelled before execution started"
            terminal_event = {"sequence": 1, "type": "run_result", "status": "cancelled", "error": reason}
            self._append_event(record, terminal_event)
            record.state = RunState.CANCELLED
            record.cancel_state = CancelRequestState.APPLIED
            record.detail = {"reason": reason, "model_calls": 0, "usage": None}
            self._persist_run_record(record, record.state.value)
            return
        record.state = RunState.RUNNING
        started_at = asyncio.get_running_loop().time()
        try:
            from hecate_deepagents import DeepAgentsAdapter, ExecutionLimits

            limits = cfg.get("limits") or ExecutionLimits()
            adapter = DeepAgentsAdapter(
                managed_stream=cfg["managed_stream"],
                model_config=cfg.get("model_config"),
                tool_bridge=cfg.get("tool_bridge"),
                system_prompt=cfg.get("system_prompt", "You are a helpful assistant."),
                limits=limits,
                thread_files=bool(cfg.get("thread_files", False)),
                compaction=cfg.get("compaction"),
                agent_name=f"hecate-{run_ref.id[:8]}",
                checkpoint_store=cfg.get("checkpoint_store"),
                gateway=cfg.get("gateway"),
                agent_version=cfg.get("agent_version", "unversioned"),
                lease=cfg.get("lease"),
                offload_sink=cfg.get("offload_sink"),
                synchronous_checkpoints=bool(cfg.get("synchronous_checkpoints", False)),
                observation_check=cfg.get("observation_check"),
            )
            self._bind_provenance_checkpoint(cfg, adapter, run_ref.id)
            handle = adapter.start(list(request.input.get("messages") or []), run_id=run_ref.id)
            record.handle = handle
            async with aclosing(handle.listen()) as events:
                async for event in events:
                    self._append_adapter_event(record, event)
            result = await handle.wait()
            result, candidate = await self._continue_candidate(record, adapter, result, cfg)
            result = await self._settle_structured_output(record, adapter, result, cfg, started_at=started_at)
            result = await self._cumulative_metrics(result, cfg)
            record.detail.update(usage=result.usage, model_calls=result.model_calls)
            if candidate is not None:
                record.detail["final_decision"] = candidate
            if result.no_progress is not None:
                record.detail["no_progress"] = result.no_progress
            record.binding_digest = result.binding_digest
            if result.binding_digest:
                record.detail["binding_digest"] = result.binding_digest
            if result.status == "succeeded":
                record.state = RunState.SUCCEEDED
                record.detail["final_text"] = result.final_text
            elif result.status == "cancelled":
                record.state = RunState.CANCELLED
                record.cancel_state = CancelRequestState.APPLIED
                record.detail["reason"] = result.error or "cancelled"
            elif result.status == "paused":
                # Durable wait (approval/input): the run is suspended, the
                # worker can be released, and the wait payload is the host's
                # recovery reference (plan §6.4).
                record.state = RunState.PAUSED
                record.wait = result.wait
                record.detail["wait"] = result.wait
                record.detail["reason"] = (result.wait or {}).get("reason", "durable wait")
            elif result.status == "stopped":
                record.state = RunState.FAILED
                record.detail["reason"] = result.error or "governed stop"
                record.detail["stop_category"] = "governed_stop"
            else:
                record.state = RunState.FAILED
                record.detail["reason"] = result.error or "unknown failure"
            self._commit_terminal_record(record)
        except Exception as exc:  # noqa: BLE001 — harness failure is a run fact, not a crash
            from hecate_deepagents.tools import OutcomeUnknownBlockError

            if isinstance(exc, OutcomeUnknownBlockError):
                self._map_turn_result(record, _DeliveryOutcome(status="stopped", error=exc.detail))
                self._commit_terminal_record(record)
                return
            logger.warning("Deep Agents execution failed")
            if record.request.input.get("output_schema") is not None:
                self._map_turn_result(record, _DeliveryOutcome(status="stopped", error=str(exc)))
                self._commit_terminal_record(record)
            else:
                record.state = RunState.FAILED
                record.detail = {"reason": str(exc)}
                self._persist_run_record(record, record.state.value)

    @_observe_agent
    async def _resume_run(self, record: _RunRecord) -> None:
        """Continue a paused or taken-over run from durable facts (§6.4).

        Undelivered platform supplements drive the resumed turn: its
        ``resume=True`` start runs the governed middleware's pending-batch
        recovery first — the committed actions of the interrupted turn
        arbitrate through the ledger (settled receipts replay without
        re-dispatch, undecided ones stop claim-free) — and the model then
        sees the tool results AND the supplement in the same turn, so it
        never re-decides without the awaited facts. Without supplements
        the plain resume (or, for a worker that died before its first
        checkpoint, a restart of the frozen input on the SAME run
        identity) resolves the pending actions alone.
        """
        from hecate_deepagents.tools import OutcomeUnknownBlockError

        run_ref = record.run_ref
        request = record.request
        record.state = RunState.RUNNING
        started_at = asyncio.get_running_loop().time()
        try:
            from hecate_deepagents import DeepAgentsAdapter, ExecutionLimits
            from hecate_deepagents.recovery import BindingConflictError

            cfg = record.request.backend_config_ns.get("deepagents") or {}
            limits = cfg.get("limits") or ExecutionLimits()
            adapter = DeepAgentsAdapter(
                managed_stream=cfg["managed_stream"],
                model_config=cfg.get("model_config"),
                tool_bridge=cfg.get("tool_bridge"),
                system_prompt=cfg.get("system_prompt", "You are a helpful assistant."),
                limits=limits,
                thread_files=bool(cfg.get("thread_files", False)),
                compaction=cfg.get("compaction"),
                agent_name=f"hecate-{run_ref.id[:8]}",
                checkpoint_store=cfg.get("checkpoint_store"),
                gateway=cfg.get("gateway"),
                agent_version=cfg.get("agent_version", "unversioned"),
                lease=cfg.get("lease"),
                offload_sink=cfg.get("offload_sink"),
                synchronous_checkpoints=bool(cfg.get("synchronous_checkpoints", False)),
                observation_check=cfg.get("observation_check"),
            )
            self._bind_provenance_checkpoint(cfg, adapter, run_ref.id)
            binding = adapter.binding_for(run_ref.id)
            if record.binding_digest is not None and binding.binding_digest != record.binding_digest:
                # A config or version drift must never silently upgrade an
                # existing reasoning session (plan §6.1 rule 7).
                raise BindingConflictError(record.binding_digest, binding.binding_digest, {"binding": "drift"})
            # 补件 (finding 3): durable supplement-delivery progress written
            # by an earlier generation — bound turns carry their messages,
            # the delivered set names completed revision ids. The platform
            # binds supplements at its own boundary; the run-record store's
            # bind flow returns the task's full revision history and the
            # delivery journal dedupes it per revision id.
            durable_detail: dict[str, Any] = {}
            if self._run_records is not None:
                durable = await asyncio.to_thread(self._run_records.load_by_run_id_sync, run_ref.id)
                durable_detail = (durable or {}).get("detail") or {}
            if request.input.get("output_schema") is not None and durable_detail.get("output_repair_started"):
                metrics = cfg.get("metrics")
                if metrics is not None:
                    calls, usage, _ = await asyncio.to_thread(metrics.snapshot)
                    record.detail.update(model_calls=calls, usage=usage)
                raise OutcomeUnknownBlockError("structured output repair was interrupted before its terminal commit")
            progress = dict(durable_detail.get("input_delivery") or {})
            delivered: list[str] = list(progress.get("delivered") or [])
            bound_turns: list[dict[str, Any]] = [
                {"revision_id": entry.get("revision_id"), "messages": entry.get("messages") or []}
                for entry in progress.get("bound") or []
            ]
            # Delivery-first is safe only when the interrupted turn's
            # committed actions are ALL settled in the ledger: their
            # receipts replay inside the resumed turn without re-dispatch.
            # An unresolved action (a pending approval, an unknown outcome)
            # must arbitrate through the plain resume FIRST — never
            # continue inference over an unsettled action, and never bind
            # new supplements before that arbitration (the T1b invariant:
            # binding happens only after pending-action resolution).
            pending_unsettled = False
            recovered = {}
            gateway = cfg.get("gateway")
            if gateway is not None:
                try:
                    recovered = await gateway.recover_pending_batch()
                    for ref in (recovered or {}).values():
                        recovery = await asyncio.to_thread(gateway.store.recovery, ref.execution_id)
                        if recovery.pending_reconciliation or (
                            recovery.last_outcome is None
                            and not (hasattr(gateway, "verified_withheld") and await gateway.verified_withheld(ref))
                        ):
                            pending_unsettled = True
                            break
                except Exception:  # noqa: BLE001 — unreadable arbitration facts stop the shortcut
                    logger.warning("Harness pending-action arbitration failed")
                    pending_unsettled = True
            has_checkpoint = await adapter.checkpoint_exists(run_ref.id)
            check_checkpoint_receipts = getattr(gateway, "check_checkpoint_receipts", None)
            if has_checkpoint and callable(check_checkpoint_receipts):
                await check_checkpoint_receipts()
            continuation = cfg.get("continuation")
            feedback = await continuation.pending_feedback(adapter, run_ref.id) if continuation is not None else None
            if feedback is not None and pending_unsettled:
                raise OutcomeUnknownBlockError("pending correction cannot be delivered over an unresolved action")
            if not has_checkpoint and (
                cfg.get("require_resume_checkpoint") or recovered or pending_unsettled or progress or record.wait
            ):
                raise OutcomeUnknownBlockError("harness checkpoint is missing for a run with durable execution history")

            if has_checkpoint and not pending_unsettled and self._run_records is not None:
                bound = await self._bind_resume_supplements(record, cfg.get("lease"))
                seen = {turn["revision_id"] for turn in bound_turns}
                for revision in bound:
                    revision_id = revision.get("revision_id")
                    if revision_id in seen or revision_id in delivered:
                        continue
                    seen.add(revision_id)
                    messages = supplement_messages(revision.get("content"))
                    if messages:
                        bound_turns.append({"revision_id": revision_id, "messages": messages})
            undelivered = [
                turn
                for turn in bound_turns
                if isinstance(turn.get("revision_id"), str) and turn["revision_id"] not in delivered
            ]

            result = None
            if feedback is not None and not pending_unsettled:
                revision_id, feedback_messages = feedback
                handle = adapter.start(feedback_messages, run_id=run_ref.id, resume=True, input_revision_id=revision_id)
                record.handle = handle
                async with aclosing(handle.listen()) as events:
                    async for event in events:
                        self._append_adapter_event(record, event)
                result = await handle.wait()
                record.detail = {"usage": result.usage, "model_calls": result.model_calls, "input_delivery": progress}
            elif has_checkpoint and undelivered and not pending_unsettled:
                # The resumed turn recovers the interrupted turn's pending
                # actions and carries the supplements in one pass (durable
                # order; a paused delivery blocks later revisions).
                record.detail = {
                    "usage": progress.get("usage"),
                    "model_calls": progress.get("model_calls"),
                    "binding_digest": progress.get("binding_digest"),
                    "input_delivery": progress,
                }
                result = await self._deliver_supplement_turns(record, adapter, run_ref, bound_turns)
            else:
                # Phase 1: complete the checkpoint's pending tool calls —
                # a fresh drive when the dead worker left no checkpoint.
                if has_checkpoint:
                    handle = adapter.start(None, run_id=run_ref.id, resume=True)
                else:
                    handle = adapter.start(list(request.input.get("messages") or []), run_id=run_ref.id)
                record.handle = handle
                async with aclosing(handle.listen()) as events:
                    async for event in events:
                        self._append_adapter_event(record, event)
                result = await handle.wait()
                record.detail = {"usage": result.usage, "model_calls": result.model_calls}
                if result.no_progress is not None:
                    record.detail["no_progress"] = result.no_progress
                if result.binding_digest:
                    record.detail["binding_digest"] = result.binding_digest
                if progress:
                    record.detail["input_delivery"] = progress
            if result is not None and result.status == "succeeded" and self._run_records is not None:
                # 补件: the durable input revisions bind at the platform
                # input boundary (consumed once each, durable order) —
                # only AFTER pending-action resolution succeeded. Every
                # bound supplement then starts a follow-up turn on the
                # SAME thread, strictly after the original history. The
                # delivery journal's delivered set is the once-only
                # record: refresh it before computing what still needs a
                # turn, and never re-append a known revision.
                delivered = list((record.detail.get("input_delivery") or {}).get("delivered") or delivered)
                bound = await self._bind_resume_supplements(record, cfg.get("lease"))
                seen = {turn["revision_id"] for turn in bound_turns}
                for revision in bound:
                    revision_id = revision.get("revision_id")
                    if revision_id in seen:
                        continue
                    seen.add(revision_id)
                    messages = supplement_messages(revision.get("content"))
                    if messages:
                        bound_turns.append({"revision_id": revision_id, "messages": messages})
                undelivered = [
                    turn
                    for turn in bound_turns
                    if isinstance(turn.get("revision_id"), str) and turn["revision_id"] not in delivered
                ]
                if undelivered:
                    progress = {
                        "bound": bound_turns,
                        "delivered": delivered,
                        "binding_digest": record.detail.get("binding_digest"),
                        "usage": record.detail.get("usage"),
                        "model_calls": record.detail.get("model_calls"),
                    }
                    record.detail["input_delivery"] = progress
                    # Still mid-recovery: the durable record stays
                    # ``resuming`` so a worker exit here is takeover-able
                    # instead of freezing the run as an in-flight ghost.
                    self._persist_run_record(record, "resuming", required=True)
                    delivered_result = await self._deliver_supplement_turns(record, adapter, run_ref, bound_turns)
                    result = delivered_result or result
            result, candidate = await self._continue_candidate(record, adapter, result, cfg)
            result = await self._settle_structured_output(record, adapter, result, cfg, started_at=started_at)
            result = await self._cumulative_metrics(result, cfg)
            if candidate is not None:
                record.detail["final_decision"] = candidate
            record.detail["usage"] = result.usage
            record.detail["model_calls"] = result.model_calls
            self._map_turn_result(record, result)
            self._commit_terminal_record(record)
        except OutcomeUnknownBlockError as blocked:
            self._map_turn_result(record, _DeliveryOutcome(status="stopped", error=blocked.detail))
            self._commit_terminal_record(record)
        except Exception as exc:  # noqa: BLE001 — resume failure is a run fact
            if cfg.get("continuation") is not None:
                self._map_turn_result(record, _DeliveryOutcome(status="stopped", error=str(exc)))
                self._persist_run_record(record, record.state.value)
                return
            logger.warning("Deep Agents recovery failed")
            if record.request.input.get("output_schema") is not None:
                self._map_turn_result(record, _DeliveryOutcome(status="stopped", error=str(exc)))
                self._commit_terminal_record(record)
            else:
                record.state = RunState.FAILED
                record.detail["reason"] = str(exc)
                self._persist_run_record(record, record.state.value)

    async def _bind_resume_supplements(self, record: _RunRecord, lease: Any) -> list[dict]:
        from hecate_deepagents.tools import OutcomeUnknownBlockError

        if self._run_records is None:
            return []
        task_ref = record.request.task_ref
        try:
            return await asyncio.to_thread(
                self._run_records.bind_pending_supplements_sync,
                task_ref.issuer_domain,
                task_ref.id,
                lease=lease,
            )
        except Exception as exc:
            logger.warning("harness supplement history unavailable for run %s", record.run_ref.id, exc_info=True)
            raise OutcomeUnknownBlockError("durable supplement history is unavailable") from exc

    @staticmethod
    async def _cumulative_metrics(result: Any, cfg: dict[str, Any]) -> Any:
        """Use the task's durable admitted calls and reported usage across worker generations."""
        metrics = cfg.get("metrics")
        if metrics is None:
            return result
        calls, usage, _ = await asyncio.to_thread(metrics.snapshot)
        return replace(
            result,
            model_calls=calls if calls is not None else result.model_calls,
            usage=usage if usage is not None else result.usage,
        )

    async def _settle_structured_output(
        self, record: _RunRecord, adapter: Any, result: Any, cfg: dict, *, started_at: float
    ) -> Any:
        """Accept the final chat answer before exposing a successful backend Run."""
        from hecate_deepagents.adapter import ExecutionLimits, ModelCallLimitError
        from hecate_deepagents.model import CancelRequestedError, ModelAdmissionRefusedError, open_managed_stream
        from hecate_runtime.errors import ExecutionStoppedError

        from hecate.core.composition.runtime_port_adapter import ModelBudgetAdmissionRefusedError
        from hecate.core.output_schema import schema_feedback, strip_markdown_fence, validate_output_schema
        from hecate.execution.entry_usage import accumulate_usage

        def cancellation_requested() -> bool:
            return record.cancel_state == CancelRequestState.REQUESTED

        schema = record.request.input.get("output_schema")
        if schema is None or result.status != "succeeded":
            return result
        if cancellation_requested():
            return replace(result, status="cancelled", final_text=None, error="cancelled before output acceptance")
        violation = validate_output_schema(result.final_text, schema)
        if violation is None:
            record.detail["output_accepted"] = True
            return replace(result, final_text=strip_markdown_fence(result.final_text))

        limits = cfg.get("limits") or ExecutionLimits()
        if result.model_calls >= limits.max_model_calls:
            record.detail["output_error_category"] = "iteration_limit"
            return replace(
                result, status="failed", final_text=None, error="model call limit reached before output repair"
            )

        if cfg.get("checkpoint_store") is not None:
            messages = await adapter.checkpoint_model_messages(record.run_ref.id)
        else:
            from hecate.execution.harness_entry import _synthesize_exchange

            _, tool_turns = _synthesize_exchange([event.payload for event in record.events], result.final_text or "")
            messages = [
                {"role": "system", "content": cfg.get("system_prompt") or ""},
                *record.request.input["messages"],
                *tool_turns,
                {"role": "assistant", "content": result.final_text},
            ]
        messages.append({"role": "user", "content": schema_feedback(violation)})
        if cancellation_requested():
            return replace(result, status="cancelled", final_text=None, error="cancelled before output repair")

        deadline = started_at + limits.timeout_seconds if limits.timeout_seconds is not None else None
        if deadline is not None and asyncio.get_running_loop().time() >= deadline:
            record.detail["output_error_category"] = "execution_timeout"
            return replace(result, status="failed", final_text=None, error="execution timed out before output repair")

        # A restart can safely recover the completed graph, but an issued
        # repair with no durable result must never dispatch a second model call.
        record.binding_digest = result.binding_digest
        record.detail.update(output_repair_started=True, usage=result.usage, model_calls=result.model_calls)
        self._persist_run_record(record, "running", required=True)
        content: list[str] = []
        usage = None
        proposed_tools = False
        record.repair_task = asyncio.current_task()
        try:
            async with asyncio.timeout_at(deadline):
                async with open_managed_stream(
                    cfg["managed_stream"], messages, {**(cfg.get("model_config") or {}), "tools": None}
                ) as stream:
                    async for chunk in stream:
                        if chunk.get("content"):
                            content.append(chunk["content"])
                        if chunk.get("usage"):
                            usage = chunk["usage"]
                        proposed_tools = proposed_tools or bool(chunk.get("tool_calls"))
        except asyncio.CancelledError:
            if not cancellation_requested():
                raise
            return replace(
                result,
                status="cancelled",
                final_text=None,
                error="output repair cancelled",
                usage=accumulate_usage(result.usage or {}, usage) or None,
                model_calls=result.model_calls + 1,
            )
        except TimeoutError:
            record.detail["output_error_category"] = "execution_timeout"
            return replace(
                result,
                status="failed",
                final_text=None,
                error="execution timed out during output repair",
                usage=accumulate_usage(result.usage or {}, usage) or None,
                model_calls=result.model_calls + 1,
            )
        except (ModelAdmissionRefusedError, ModelBudgetAdmissionRefusedError) as exc:
            record.detail["output_error_category"] = "budget_exhausted"
            return replace(result, status="failed", final_text=None, error=str(exc))
        except ModelCallLimitError as exc:
            record.detail["output_error_category"] = "iteration_limit"
            return replace(result, status="failed", final_text=None, error=str(exc))
        except CancelRequestedError:
            return replace(result, status="cancelled", final_text=None, error="output repair cancelled")
        except ExecutionStoppedError as exc:
            if exc.reason_category == "cancelled":
                return replace(result, status="cancelled", final_text=None, error=exc.detail)
            record.detail["output_error_category"] = exc.reason_category
            return replace(result, status="failed", final_text=None, error=exc.detail)
        finally:
            record.repair_task = None

        repaired = "".join(content)
        total_usage = accumulate_usage(result.usage or {}, usage)
        result = replace(result, usage=total_usage or None, model_calls=result.model_calls + 1)
        if usage:
            self._append_event(record, {"type": "usage", "usage": usage})
        if cancellation_requested():
            return replace(result, status="cancelled", final_text=None, error="output repair cancelled")
        if proposed_tools or validate_output_schema(repaired, schema) is not None:
            record.detail["output_error_category"] = "invalid_output"
            return replace(
                result,
                status="failed",
                final_text=None,
                error="final answer violates the declared output schema after retry",
            )
        record.detail["output_accepted"] = True
        return replace(result, final_text=strip_markdown_fence(repaired))

    def _append_adapter_event(self, record: _RunRecord, event: Any) -> None:
        """Leave terminal publication to the output acceptance boundary for structured runs."""
        if record.request.input.get("output_schema") is not None and event.get("type") == "run_result":
            return
        self._append_event(record, event)

    def _commit_terminal_record(self, record: _RunRecord) -> None:
        """Publish the accepted output (or rejection) as one durable terminal fact."""
        structured = record.request.input.get("output_schema") is not None
        if structured:
            self._append_event(
                record,
                {
                    "type": "run_result",
                    "status": record.state.value,
                    "final_text": record.detail.get("final_text"),
                    "error": record.detail.get("reason"),
                    "usage": record.detail.get("usage"),
                    **({"wait": record.wait} if record.wait is not None else {}),
                },
            )
        try:
            self._persist_run_record(record, record.state.value, required=structured)
        except ExecutionBackendError:
            # A failed acknowledgement cannot establish success or failure.
            # Keep the recovery journal authoritative if the write committed.
            record.events.pop()
            record.state = RunState.UNKNOWN
            record.detail.pop("final_text", None)
            logger.warning("structured terminal record could not be confirmed for run %s", record.run_ref.id)

    async def _continue_candidate(
        self, record: _RunRecord, adapter: Any, result: Any, cfg: dict[str, Any]
    ) -> tuple[Any, dict[str, Any] | None]:
        """Keep correction turns on the original checkpoint and durable execution budget."""
        from hecate_deepagents.tools import OutcomeUnknownBlockError

        continuation = cfg.get("continuation")
        if continuation is None:
            return result, None

        async def budget_allows(feedback: list[dict[str, Any]]) -> bool:
            authorized = cfg.get("correction_authorized")
            if authorized is not None and not await authorized():
                return False
            should_cancel = cfg.get("correction_should_cancel")
            if should_cancel is not None and should_cancel():
                return False
            preview = cfg.get("budget_preview")
            if preview is None:
                return True
            messages = await adapter.checkpoint_model_messages(record.run_ref.id)
            metrics = cfg.get("metrics")
            if metrics is not None:
                _, _, system_chars = await asyncio.to_thread(metrics.snapshot)
                known_system_chars = sum(
                    len(str(message.get("content") or "")) for message in messages if message.get("role") == "system"
                )
                if system_chars > known_system_chars:
                    messages.insert(0, {"role": "system", "content": " " * (system_chars - known_system_chars)})
            has_budget = await preview([*messages, *feedback], cfg.get("model_config") or {})
            return (
                has_budget
                and (authorized is None or await authorized())
                and (should_cancel is None or not should_cancel())
            )

        def cancellation_requested() -> bool:
            return record.cancel_state == CancelRequestState.REQUESTED

        candidate = None
        while result.status == "succeeded":
            if cancellation_requested():
                return replace(result, status="cancelled", error="cancelled before correction"), None
            try:
                if await continuation.pending_feedback(adapter, record.run_ref.id) is not None:
                    raise ValueError("previous correction feedback has not entered the checkpoint")
                decision, _, entry = await continuation.candidate(result.final_text or "", budget_allows=budget_allows)
            except Exception as exc:
                raise OutcomeUnknownBlockError(f"continuation history is unverifiable: {exc}") from exc
            candidate = {"decision_step_id": decision.decision_step_id, "content_digest": decision.content_digest}
            if entry is None:
                break
            should_cancel = cfg.get("correction_should_cancel")
            if cancellation_requested() or should_cancel is not None and should_cancel():
                return replace(result, status="cancelled", error="cancelled before correction"), candidate
            if continuation.deadline is not None and datetime.now(UTC) >= continuation.deadline:
                return replace(result, status="cancelled", error="controller deadline exceeded"), candidate
            authorized = cfg.get("correction_authorized")
            if authorized is not None and not await authorized():
                break
            if cancellation_requested():
                return replace(result, status="cancelled", error="cancelled before correction"), candidate
            revision_id, messages = continuation.feedback_messages(entry)
            handle = adapter.start(messages, run_id=record.run_ref.id, resume=True, input_revision_id=revision_id)
            record.handle = handle
            async with aclosing(handle.listen()) as events:
                async for event in events:
                    self._append_adapter_event(record, event)
            previous = result
            result = await handle.wait()
            usage = {
                key: (previous.usage or {}).get(key, 0) + (result.usage or {}).get(key, 0)
                for key in (previous.usage or {}).keys() | (result.usage or {}).keys()
            }
            result = replace(result, model_calls=previous.model_calls + result.model_calls, usage=usage or None)
        if getattr(result, "admission_refused", False):
            prior = await continuation.last_rejected_candidate()
            if prior is not None:
                candidate = {"decision_step_id": prior.decision_step_id, "content_digest": prior.content_digest}
                result = replace(result, status="succeeded", final_text=prior.accepted_output["text"])
        return result, candidate

    def _map_turn_result(self, record: _RunRecord, result: Any) -> None:
        """Map one adapter turn outcome onto the run record (single mapping)."""
        if getattr(result, "no_progress", None) is not None:
            record.detail["no_progress"] = result.no_progress
        if result.status == "succeeded":
            record.state = RunState.SUCCEEDED
            record.detail["final_text"] = result.final_text
        elif result.status == "cancelled":
            record.state = RunState.CANCELLED
            record.cancel_state = CancelRequestState.APPLIED
            record.detail["reason"] = result.error or "cancelled"
        elif result.status == "paused":
            record.state = RunState.PAUSED
            record.wait = result.wait
            record.detail["wait"] = result.wait
            record.detail["reason"] = (result.wait or {}).get("reason", "durable wait")
        elif result.status == "stopped":
            record.state = RunState.FAILED
            record.detail["reason"] = result.error or "governed stop"
            record.detail["stop_category"] = "governed_stop"
        else:
            record.state = RunState.FAILED
            record.detail["reason"] = result.error or "unknown failure"

    async def _deliver_supplement_turns(
        self,
        record: _RunRecord,
        adapter: Any,
        run_ref: BackendRef,
        bound_turns: list[dict[str, Any]],
    ) -> Any:
        """Deliver bound supplements in order with durable per-id progress.

        Each follow-up turn runs on the run's SAME thread; after it
        completes, the revision id joins the durable ``delivered`` set so a
        fresh worker continues from bound-but-undelivered supplements
        instead of re-delivering. A turn that does not succeed stops the
        delivery — a later supplement never starts over an unresolved
        earlier one (durable order). Returns this generation's last turn
        outcome, or ``None`` when every turn was already delivered.
        """
        progress = dict(record.detail.get("input_delivery") or {})
        delivered: list[str] = list(progress.get("delivered") or [])
        last_result = None
        for turn in bound_turns:
            revision_id = turn.get("revision_id")
            if not isinstance(revision_id, str) or not revision_id:
                raise ValueError("supplement delivery requires a durable input revision id")
            if revision_id in delivered:
                continue
            # Only the first outstanding revision can have entered the SDK
            # under the previous worker, because later turns wait for its journal.
            entered = last_result is None and await adapter.checkpoint_has_input_revision(run_ref.id, revision_id)
            if entered:
                handle = adapter.start(None, run_id=run_ref.id, resume=True)
            else:
                handle = adapter.start(turn["messages"], run_id=run_ref.id, resume=True, input_revision_id=revision_id)
            record.handle = handle
            async with aclosing(handle.listen()) as events:
                async for event in events:
                    self._append_adapter_event(record, event)
            last_result = await handle.wait()
            delivered.append(revision_id)
            progress["delivered"] = delivered
            progress["last_delivery_result"] = {
                "status": last_result.status,
                "final_text": last_result.final_text,
                "error": last_result.error,
                "wait": last_result.wait,
            }
            progress["usage"] = last_result.usage
            record.detail["input_delivery"] = progress
            self._persist_run_record(record, "resuming", required=True)
            if last_result.status != "succeeded":
                break  # durable order: an unresolved turn blocks later ones
        return last_result

    def _append_event(self, record: _RunRecord, event: Any) -> None:
        sequence = record.first_event_sequence + len(record.events)
        record.events.append(
            self._envelope(record.run_ref, record.request.task_ref, record.request.contract_version, sequence, event)
        )

    @staticmethod
    def _envelope(
        run_ref: BackendRef, task_ref: BackendRef, contract_version: str, seq: int, event: Any
    ) -> EventEnvelope:
        now = _now_iso()
        payload = event if isinstance(event, dict) else {"event": str(event)}
        return EventEnvelope(
            contract_version=contract_version,
            kind=EventKind.EVENT,
            event_id=f"{run_ref.id}:{seq}",
            task_ref=task_ref,
            run_ref=run_ref,
            source_sequence=seq,
            occurred_at=now,
            received_at=now,
            payload_schema_ref=_PAYLOAD_SCHEMA_REF,
            payload=payload,
        )

    def _find(self, run_ref: BackendRef) -> _RunRecord:
        if run_ref.kind is not RefKind.RUN or run_ref.issuer_domain != self._issuer_domain:
            raise backend_error(
                BackendErrorCode.UNSUPPORTED,
                run_ref,
                "reference must be a run issued by this backend",
            )
        for record in self._records.values():
            if record.run_ref.id == run_ref.id:
                return record
        raise backend_error(
            BackendErrorCode.OUTCOME_UNKNOWN,
            run_ref,
            "unknown run reference (records are in-process and non-durable)",
        )
