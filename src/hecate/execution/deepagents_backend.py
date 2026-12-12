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
    ) -> None:
        self._issuer_domain = issuer_domain
        self._supported_major = supported_contract_major
        self._records: dict[str, _RunRecord] = {}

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
        return BackendCapabilities(
            contract_version="0.1",
            backend_type="hecate-deepagents",
            ownership=OwnershipAxes(
                harness=HarnessOwner.VENDOR,
                environment=EnvironmentOwner.HECATE,
                tool_execution=ToolExecutionPoint.HECATE_GATEWAY,
            ),
            capabilities=CapabilitySet(
                provide_input=CapabilityLevel.UNSUPPORTED,
                resolve_approval=CapabilityLevel.UNSUPPORTED,
                pause=CapabilityLevel.UNSUPPORTED,
                resume=CapabilityLevel.UNSUPPORTED,
                export_context=CapabilityLevel.UNSUPPORTED,
                controls={
                    "cancel": CapabilityLevel.COOPERATIVE,
                    "events_resume": CapabilityLevel.COOPERATIVE,
                    "tool_proxy": CapabilityLevel.COOPERATIVE,
                },
            ),
            verification=verification,
            extra={
                "harness": "deepagents (managed model calls; no provider credentials in the harness)",
                "durability": "in-process non-durable (step6 adds durable run facts)",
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

        run_ref = BackendRef(kind=RefKind.RUN, issuer_domain=self._issuer_domain, id=str(uuid.uuid4()))
        receipt = SubmitReceipt(
            run_ref=run_ref,
            received_at=_now_iso(),
            detail_ns={"idempotency_key": request.idempotency_key},
        )
        record = _RunRecord(request=request, digest=digest, run_ref=run_ref, receipt=receipt)
        self._records[request.idempotency_key] = record

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            del self._records[request.idempotency_key]
            raise backend_error(
                BackendErrorCode.UNREACHABLE,
                request.run_ref,
                "no running event loop: the Deep Agents backend schedules on the caller's loop",
            ) from None
        loop.create_task(self._execute_run(record, cfg))
        return receipt

    def get_run(self, run_ref: BackendRef) -> RunStatus:
        """Return the backend-observed state; scheduling losses read unknown."""
        record = self._find(run_ref)
        detail = deepcopy(record.detail)
        if record.cancel_state is not None:
            detail["cancel_state"] = record.cancel_state.value
        if record.handle is not None and record.state in (RunState.PENDING, RunState.RUNNING):
            detail.setdefault("model_calls", record.handle.model_calls)
            detail.setdefault("usage", record.handle.usage)
        return RunStatus(run_ref=record.run_ref, state=record.state, detail_ns=detail)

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
        """Compare request content including its resolved execution definition."""
        data = request.to_dict()
        return json.dumps(data, sort_keys=True, default=repr)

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
            )
            handle = adapter.start(list(request.input.get("messages") or []), run_id=run_ref.id)
            record.handle = handle
            async with aclosing(handle.listen()) as events:
                async for event in events:
                    record.events.append(self._envelope(request, run_ref, event["sequence"] - 1, event))
            result = await handle.wait()
            record.detail = {"usage": result.usage, "model_calls": result.model_calls}
            if result.status == "succeeded":
                record.state = RunState.SUCCEEDED
                record.detail["final_text"] = result.final_text
            elif result.status == "cancelled":
                record.state = RunState.CANCELLED
                record.cancel_state = CancelRequestState.APPLIED
                record.detail["reason"] = result.error or "cancelled"
            else:
                record.state = RunState.FAILED
                record.detail["reason"] = result.error or "unknown failure"
        except Exception as exc:  # noqa: BLE001 — harness failure is a run fact, not a crash
            logger.warning("deepagents run %s failed: %s", run_ref.id, exc, exc_info=True)
            record.state = RunState.FAILED
            record.detail = {"reason": str(exc)}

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
