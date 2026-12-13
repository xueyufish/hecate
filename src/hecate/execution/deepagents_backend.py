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
import logging
import uuid
from contextlib import aclosing
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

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
from hecate.contracts.execution.events import EventEnvelope, EventKind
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
    cancel_state: CancelRequestState | None = None
    detail: dict[str, Any] = field(default_factory=dict)
    handle: RunHandle | None = None
    binding_digest: str | None = None
    wait: dict[str, Any] | None = None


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
        # contract's idempotency semantics), a paused state re-arms.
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
                if durable.get("state") in ("paused", "resuming"):
                    return self._resume_from_durable(request, cfg, digest, durable)
                snapshot = durable.get("request_snapshot") or {}
                return SubmitReceipt(
                    run_ref=BackendRef(kind=RefKind.RUN, issuer_domain=self._issuer_domain, id=durable["run_id"]),
                    received_at=snapshot.get("received_at") or durable["created_at"],
                    detail_ns={"idempotency_key": request.idempotency_key},
                )

        run_ref = BackendRef(kind=RefKind.RUN, issuer_domain=self._issuer_domain, id=str(uuid.uuid4()))
        receipt = SubmitReceipt(
            run_ref=run_ref,
            received_at=_now_iso(),
            detail_ns={"idempotency_key": request.idempotency_key},
        )
        record = _RunRecord(request=request, digest=digest, run_ref=run_ref, receipt=receipt)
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
        """Read normalized adapter events from a sequence cursor; gaps are explicit."""
        record = self._find(run_ref)
        try:
            start = max(int(cursor) if cursor is not None else 0, 0)
        except ValueError:
            raise backend_error(
                BackendErrorCode.UNSUPPORTED,
                run_ref,
                f"cursor {cursor!r} is not a valid sequence position",
            ) from None
        page = record.events[start : start + _EVENT_PAGE_SIZE]
        next_pos = start + len(page)
        return EventPage(
            events=tuple(deepcopy(page)),
            next_cursor=str(next_pos),
            has_more=next_pos < len(record.events),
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
        record.cancel_state = CancelRequestState.REQUESTED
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
                    "received_at": record.receipt.received_at if record.receipt else None,
                    "task_ref": record.request.task_ref.to_dict(),
                },
                wait=record.wait,
                detail=record.detail,
                lease=(record.request.backend_config_ns.get("deepagents") or {}).get("lease"),
            )
        except Exception as exc:  # noqa: BLE001 — a record-write failure must not fake a state change
            if required:
                raise backend_error(
                    BackendErrorCode.UNREACHABLE,
                    record.request.run_ref,
                    "durable harness run could not be registered",
                ) from exc
            logger.warning("harness run record persistence failed for run %s", record.run_ref.id, exc_info=True)

    async def _execute_run(self, record: _RunRecord, cfg: dict[str, Any]) -> None:
        run_ref = record.run_ref
        request = record.request
        if record.cancel_state == CancelRequestState.REQUESTED:
            reason = "cancelled before execution started"
            terminal_event = {"sequence": 1, "type": "run_result", "status": "cancelled", "error": reason}
            record.events.append(self._envelope(request, run_ref, 0, terminal_event))
            record.state = RunState.CANCELLED
            record.cancel_state = CancelRequestState.APPLIED
            record.detail = {"reason": reason, "model_calls": 0, "usage": None}
            self._persist_run_record(record, record.state.value)
            return
        record.state = RunState.RUNNING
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
            )
            handle = adapter.start(list(request.input.get("messages") or []), run_id=run_ref.id)
            record.handle = handle
            async with aclosing(handle.listen()) as events:
                async for event in events:
                    record.events.append(self._envelope(request, run_ref, event["sequence"] - 1, event))
            result = await handle.wait()
            record.detail = {"usage": result.usage, "model_calls": result.model_calls}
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
            self._persist_run_record(record, record.state.value)
        except Exception as exc:  # noqa: BLE001 — harness failure is a run fact, not a crash
            logger.warning("deepagents run %s failed: %s", run_ref.id, exc, exc_info=True)
            record.state = RunState.FAILED
            record.detail = {"reason": str(exc)}
            self._persist_run_record(record, record.state.value)

    async def _resume_run(self, record: _RunRecord) -> None:
        """Continue a paused run from its persisted checkpoint (§6.4)."""
        run_ref = record.run_ref
        request = record.request
        record.state = RunState.RUNNING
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
            )
            binding = adapter.binding_for(run_ref.id)
            if record.binding_digest is not None and binding.binding_digest != record.binding_digest:
                # A config or version drift must never silently upgrade an
                # existing reasoning session (plan §6.1 rule 7).
                raise BindingConflictError(record.binding_digest, binding.binding_digest, {"binding": "drift"})
            # 补件 (finding 3): durable supplement-delivery progress written by
            # an earlier worker generation — bound turns carry their messages,
            # the delivered set names completed revision ids. A fresh worker
            # continues from bound-but-undelivered supplements. Binding only
            # ever happens AFTER pending-action resolution succeeded, so
            # bound progress proves phase 1 already completed.
            durable_detail: dict[str, Any] = {}
            if self._run_records is not None:
                durable = await asyncio.to_thread(self._run_records.load_by_run_id_sync, run_ref.id)
                durable_detail = (durable or {}).get("detail") or {}
            progress = dict(durable_detail.get("input_delivery") or {})
            bound_turns: list[dict[str, Any]] = [
                {"revision_id": entry.get("revision_id"), "messages": entry.get("messages") or []}
                for entry in progress.get("bound") or []
            ]
            last_status = (progress.get("last_delivery_result") or {}).get("status")

            result = None
            if bound_turns and last_status != "paused":
                # Phase 1 completed in a prior generation — continue the
                # supplement delivery exactly where the durable progress says.
                record.detail = {
                    "usage": progress.get("usage"),
                    "model_calls": progress.get("model_calls"),
                    "binding_digest": progress.get("binding_digest"),
                    "input_delivery": progress,
                }
                if last_status in (None, "succeeded"):
                    result = await self._deliver_supplement_turns(record, adapter, run_ref, bound_turns)
                if result is None:
                    result = _DeliveryOutcome(**(progress.get("last_delivery_result") or {"status": "succeeded"}))
            else:
                # Phase 1: complete the checkpoint's pending tool calls (and,
                # when the last delivered supplement turn itself paused on a
                # NEW approval, resume that turn before further supplements).
                handle = adapter.start(None, run_id=run_ref.id, resume=True)
                record.handle = handle
                async with aclosing(handle.listen()) as events:
                    async for event in events:
                        record.events.append(self._envelope(request, run_ref, event["sequence"] - 1, event))
                result = await handle.wait()
                record.detail = {"usage": result.usage, "model_calls": result.model_calls}
                if result.binding_digest:
                    record.detail["binding_digest"] = result.binding_digest
                if progress:
                    record.detail["input_delivery"] = progress
                if result.status == "succeeded" and not bound_turns and self._run_records is not None:
                    # 补件: the durable input revisions bind at the platform
                    # input boundary (consumed once each, durable order) —
                    # only AFTER pending-action resolution succeeded. Every
                    # bound supplement then starts a follow-up turn on the
                    # SAME thread, strictly after the original history.
                    task_ref = record.request.task_ref
                    bound = await asyncio.to_thread(
                        self._run_records.bind_pending_supplements_sync,
                        task_ref.issuer_domain,
                        task_ref.id,
                        lease=cfg.get("lease"),
                    )
                    for revision in bound:
                        pending = (revision.get("content") or {}).get("messages") or []
                        messages = [dict(m) for m in pending if isinstance(m, dict)]
                        if messages:
                            bound_turns.append({"revision_id": revision.get("revision_id"), "messages": messages})
                    if bound_turns:
                        progress = {
                            "bound": bound_turns,
                            "delivered": [],
                            "binding_digest": result.binding_digest,
                            "usage": result.usage,
                            "model_calls": result.model_calls,
                        }
                        record.detail["input_delivery"] = progress
                        # Still mid-recovery: the durable record stays
                        # ``resuming`` so a worker exit here is takeover-able
                        # instead of freezing the run as an in-flight ghost.
                        self._persist_run_record(record, "resuming", required=True)
                if result.status == "succeeded" and bound_turns:
                    delivered_result = await self._deliver_supplement_turns(record, adapter, run_ref, bound_turns)
                    result = delivered_result or result
            self._map_turn_result(record, result)
            self._persist_run_record(record, record.state.value)
        except Exception as exc:  # noqa: BLE001 — resume failure is a run fact
            logger.warning("deepagents resume %s failed: %s", run_ref.id, exc, exc_info=True)
            record.state = RunState.FAILED
            record.detail["reason"] = str(exc)

    def _map_turn_result(self, record: _RunRecord, result: Any) -> None:
        """Map one adapter turn outcome onto the run record (single mapping)."""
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
                    record.events.append(self._envelope(record.request, run_ref, event["sequence"] - 1, event))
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

    def _envelope(self, request: ExecutionRequest, run_ref: BackendRef, seq: int, event: Any) -> EventEnvelope:
        now = _now_iso()
        payload = event if isinstance(event, dict) else {"event": str(event)}
        return EventEnvelope(
            contract_version=request.contract_version,
            kind=EventKind.EVENT,
            event_id=f"{run_ref.id}:{seq}",
            task_ref=request.task_ref,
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
