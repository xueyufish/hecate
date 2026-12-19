"""Durable execution wiring for the standalone host (step6 local half).

The host consumes ``hecate-durable`` directly: submissions become persistent
tasks under idempotency keys bound to the server-verified identity, every
tool dispatch flows through the persistent action ledger (intent → atomic
claim → real outcome), cancel lands as an independent command receipt, and
the governance event log serves cursor reads that survive restarts.

Recovery is replay-based: after a restart, non-terminal tasks are re-driven
through the fixed graph while the ledger gates every action — a succeeded
action backfills its recorded real result (no duplicate business write), a
claimed write safely stops and the task converges to
``reconciliation_required``. That is the SC03 persistence/restart half; the
approval-binding half stays with step7.

``RunnerLedgerHook`` implements the kernel's ``ActionLedgerHook`` so the
runner path and the platform path share one decision table
(``recovery_decision``). The sync SQL store is offloaded via
``asyncio.to_thread`` so the host loop never blocks on the database.
"""

from __future__ import annotations

import copy
import hashlib
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import Any

from hecate_durable.contracts.durable import (
    CommandState,
    ControlCommandKind,
    ControlCommandRecord,
    IdempotencyKey,
    SubmissionAssociation,
    TaskLifecycleState,
    TaskStateRecord,
    canonical_request_digest,
)
from hecate_durable.contracts.events import EventEnvelope, EventSource
from hecate_durable.contracts.references import BackendRef, RefKind
from hecate_durable.contracts.tools import ToolSideEffectClass
from hecate_durable.runtime_hook import SqlActionLedgerHook as RunnerLedgerHook
from hecate_durable.storage import SqlDurableStore
from hecate_durable.storage.eventlog import EventPage, SqlEventLog, build_envelope
from hecate_durable.storage.lease import LeaseHandle
from hecate_runtime.action_ledger import (
    ToolExecutionResolution,
    ToolExecutionState,
    recovery_decision,
    tool_arguments_digest,
)
from hecate_runtime.tool_side_effects import SideEffectClass

logger = logging.getLogger(__name__)

ISSUER = "standalone-host"

# Lifecycle states that still carry work after a restart.
_NON_TERMINAL = (
    TaskLifecycleState.QUEUED,
    TaskLifecycleState.RUNNING,
    TaskLifecycleState.WAITING_INPUT,
    TaskLifecycleState.WAITING_APPROVAL,
    TaskLifecycleState.RECONCILIATION_REQUIRED,
)


def action_key_for(run_id: str, tool_name: str) -> str:
    """Stable action key across restarts (run identity + tool identity)."""

    return f"{run_id}:{tool_name}"


@dataclass(frozen=True)
class DurableSubmission:
    """What ``DurableRuntime.submit`` hands back to the engine/server."""

    association: SubmissionAssociation
    replayed: bool  # same idempotency key already registered before


def _stringify(payload: Any) -> str:
    import json

    if isinstance(payload, str):
        return payload
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


class DurableRuntime:
    """The host's durable execution facade over :class:`SqlDurableStore`."""

    def __init__(self, store: SqlDurableStore, *, workspace: str) -> None:
        self.store = store
        self.workspace = workspace
        self.execution_definition: str | None = None
        # step6d: persistent execution checkpoints share the host's own
        # database (a discardable cache over the same durable session).
        from hecate_durable.storage import AsyncSqlCheckpointStore, SqlCheckpointStore

        self.checkpoints = SqlCheckpointStore(store.session_factory)
        self.async_checkpoints = AsyncSqlCheckpointStore(store.session_factory)
        self.execution_events = SqlEventLog(
            store.session_factory,
            source=EventSource.EXECUTION_BACKEND.value,
            actor_id="hecate-runner",
            clock=lambda: datetime.now(tz=UTC).isoformat(),
        )

    @staticmethod
    def _task_session(task_ref: BackendRef):
        return uuid.uuid5(uuid.NAMESPACE_URL, f"runner-task:{task_ref.id}")

    # -- submission / lifecycle ------------------------------------------------

    def submit(
        self,
        *,
        principal: str,
        run_input: dict,
        idempotency_key: str | None,
        domains: tuple[str, ...] | None = None,
    ) -> DurableSubmission:
        """Register a submission; same key + body returns the original task."""

        task_id = f"task-{uuid.uuid4()}"
        run_id = f"run-{uuid.uuid4()}"
        key = IdempotencyKey(
            key=idempotency_key or f"auto-{uuid.uuid4()}",
            subject=principal,
            workspace=self.workspace,
            request_digest=canonical_request_digest(run_input),
        )
        association = self.store.submit_task(
            key=key,
            task_ref=BackendRef(kind=RefKind.TASK, issuer_domain=ISSUER, id=task_id),
            run_ref=BackendRef(kind=RefKind.RUN, issuer_domain=ISSUER, id=run_id),
            input_payload={
                **run_input,
                "_host_identity": {"principal": principal, "domains": list(domains) if domains is not None else None},
                "_host_definition": self.execution_definition,
            },
        )
        replayed = association.run_ref.id != run_id
        return DurableSubmission(association=association, replayed=replayed)

    def begin_run(self, task_ref: BackendRef, *, lease: LeaseHandle | None = None) -> None:
        self.store.apply_task_state(task_ref, TaskLifecycleState.RUNNING, lease=lease)

    def read_result(self, task_ref: BackendRef, run_ref: BackendRef) -> dict[str, Any] | None:
        """Restore a delivery after checking its decision and standard bindings."""
        from hecate_durable.runtime_hook import SqlAcceptedDecisionStore
        from hecate_runtime.accepted_decision import RunRef, canonical_json
        from hecate_runtime.delivery_acceptance import evaluation_declaration, validate_acceptance_record

        if self.store.run_for_task(task_ref) != run_ref:
            return None
        state = self.store.get_task_state(task_ref)
        if state is None:
            return None
        result = (state.extra or {}).get("result")
        if result is None:
            return None
        if not isinstance(result, dict):
            raise ValueError("stored delivery result is malformed")
        if result.get("error_category") == "policy_denied" and "artifact_trust" in result:
            # This is a host refusal before a new call, not a delivered answer.
            # Bind it to its task/run/definition without inventing acceptance
            # history or weakening validation of successful deliveries.
            payload = self.store.get_task_input(task_ref) or {}
            refusal = result["artifact_trust"]
            if (
                state.lifecycle_state is not TaskLifecycleState.FAILED
                or result.get("status") != "failed"
                or result.keys() - {"status", "error_category", "error", "artifact_trust"}
                or not isinstance(refusal, dict)
                or type(refusal.get("version")) is not int
                or refusal["version"] != 1
                or refusal.get("task_ref") != {"issuer": task_ref.issuer_domain, "id": task_ref.id}
                or refusal.get("run_ref") != {"issuer": run_ref.issuer_domain, "id": run_ref.id}
                or not payload.get("_host_definition")
                or refusal.get("execution_definition") != payload["_host_definition"]
                or refusal.get("error_category") != "policy_denied"
                or not all(
                    isinstance(refusal.get(key), str) and refusal[key]
                    for key in ("reason", "publisher_ref", "key_id", "trust_policy", "call_site")
                )
                or not str(refusal.get("call_site", "")).startswith(("model:", "tool:"))
                or result.get("error") != f"artifact trust refused: {refusal.get('reason')}"
                or not isinstance(refusal.get("artifact_sha256"), str)
                or len(refusal["artifact_sha256"]) != 64
                or any(char not in "0123456789abcdef" for char in refusal["artifact_sha256"])
            ):
                raise ValueError("stored artifact trust refusal has invalid bindings")
            return result
        if result.get("error_category") == "no_progress_limit":
            from hecate_durable.harness_progress import DurableHarnessProgress
            from hecate_runtime.agent_controller import NoProgressPolicy
            from hecate_runtime.no_progress import NoProgressLimitError

            payload = self.store.get_task_input(task_ref) or {}
            policy = NoProgressPolicy.from_declaration((payload.get("controller") or {}).get("no_progress"))
            block = (state.extra or {}).get("harness_no_progress") or {}
            readonly = block.get("readonly_tools") if isinstance(block, dict) else None
            if (
                state.lifecycle_state is not TaskLifecycleState.FAILED
                or result.get("status") != "failed"
                or result.keys() != {"status", "error_category", "error", "no_progress"}
                or policy is None
                or not isinstance(readonly, list)
            ):
                raise ValueError("stored harness observation stop is malformed")
            progress = DurableHarnessProgress(
                store=self.store,
                task_ref=task_ref,
                run_ref=RunRef(run_ref.issuer_domain, run_ref.id),
                lease=None,
                policy=policy,
                readonly_tools=tuple(readonly),
            )
            try:
                progress.check(record_run=False)
            except NoProgressLimitError as exc:
                if result.get("error") != str(exc) or canonical_json(result["no_progress"]) != canonical_json(
                    exc.evidence
                ):
                    raise ValueError("stored harness observation stop does not match its ledger facts") from exc
                return copy.deepcopy(result)
            raise ValueError("stored harness observation stop is unsupported by its ledger facts")
        if result.get("error_category") == "controller_no_progress_limit":
            from hecate_runtime.agent_controller import NoProgressPolicy, decision_step_id_for_turn

            payload = self.store.get_task_input(task_ref) or {}
            policy = NoProgressPolicy.from_declaration((payload.get("controller") or {}).get("no_progress"))
            summary = result.get("no_progress")
            if (
                state.lifecycle_state is not TaskLifecycleState.FAILED
                or result.get("status") != "failed"
                or policy is None
                or not isinstance(summary, dict)
                or summary.get("policy_sha256") != policy.sha256
                or type(summary.get("policy_version")) is not int
                or summary.get("policy_version") != policy.version
                or type(summary.get("limit")) is not int
                or summary.get("limit") != policy.limit
                or type(summary.get("consecutive_turns")) is not int
                or summary["consecutive_turns"] != policy.limit
                or type(summary.get("through_turn")) is not int
                or summary["through_turn"] < policy.limit
                or not isinstance(summary.get("observation_sha256"), str)
                or len(summary["observation_sha256"]) != 64
                or any(char not in "0123456789abcdef" for char in summary["observation_sha256"])
            ):
                raise ValueError("stored no-progress stop is malformed")
            step = decision_step_id_for_turn("agent-turn", summary["through_turn"])
            decision = SqlAcceptedDecisionStore(self.store).lookup_sync(RunRef(run_ref.issuer_domain, run_ref.id), step)
            if (
                summary.get("last_decision_step_id") != step
                or decision is None
                or decision.input_refs.get("no_progress_digest") != policy.sha256
                or decision.input_refs.get("no_progress_version") != policy.version
                or self.store.count_accepted_decisions(run_ref) != summary["through_turn"]
            ):
                raise ValueError("stored no-progress stop does not match its decision history")
            return result
        record = result.get("acceptance")
        if not isinstance(record, dict) or "checker_version" not in record:
            raise ValueError("stored delivery has no verifiable acceptance history")
        if result.get("status") != state.lifecycle_state.value:
            raise ValueError("stored delivery status does not match the task")
        if record:
            validate_acceptance_record(record)
            final = record.get("final_decision")
            if not isinstance(final, dict) or not isinstance(final.get("decision_step_id"), str):
                raise ValueError("stored acceptance has no final decision")
            decision = SqlAcceptedDecisionStore(self.store).lookup_sync(
                RunRef(run_ref.issuer_domain, run_ref.id), final["decision_step_id"]
            )
            if (
                decision is None
                or decision.schema_version != 2
                or decision.accepted_output.get("text") != result.get("content")
            ):
                raise ValueError("stored delivery does not match its accepted final answer")
            payload = self.store.get_task_input(task_ref) or {}
            declaration = evaluation_declaration(payload.get("acceptance"), payload.get("output_schema"))
            if payload.get("acceptance") is not None and (
                declaration is None or decision.input_refs.get("acceptance_digest") != declaration.sha256
            ):
                raise ValueError("stored acceptance standard is not the accepted standard")
            expected = {
                "version": declaration.version if declaration else None,
                "declaration_sha256": declaration.sha256 if declaration else None,
                "content_sha256": hashlib.sha256(result["content"].encode("utf-8")).hexdigest(),
                "final_decision": {
                    "decision_step_id": decision.decision_step_id,
                    "content_digest": decision.content_digest,
                },
                "evaluated_by": {"host": "runner", "principal": (payload.get("_host_identity") or {}).get("principal")},
                "task_ref": {"issuer": task_ref.issuer_domain, "id": task_ref.id},
                "run_ref": {"issuer": run_ref.issuer_domain, "id": run_ref.id},
            }
            if any(record.get(key) != value for key, value in expected.items()):
                raise ValueError("stored acceptance record does not match its authoritative inputs")
        return copy.deepcopy(result)

    def finish_run(
        self,
        task_ref: BackendRef,
        outcome: str,
        *,
        needs_reconciliation: bool = False,
        error: str | None = None,
        cancel_command_id: str | None = None,
        result: dict[str, Any] | None = None,
        lease: LeaseHandle | None = None,
    ) -> TaskStateRecord:
        """Converge a task; withheld actions land in ``reconciliation_required``.

        Non-reconciliation targets commit a ``run_terminal`` governance event
        in the same transaction as the state change, carrying the honest
        outcome (status + error); that event is what the platform projection
        folds into the managed Run's terminal state. ``result`` is the
        controller delivery outcome — delivered content plus the acceptance
        record (and, when checks withheld success, the error facts); it
        commits with the same transition into the task's durable result so
        acceptance and terminal state can never disagree.
        """

        if needs_reconciliation:
            return self.store.apply_task_state(task_ref, TaskLifecycleState.RECONCILIATION_REQUIRED, lease=lease)
        target = {
            "succeeded": TaskLifecycleState.SUCCEEDED,
            "failed": TaskLifecycleState.FAILED,
            "cancelled": TaskLifecycleState.CANCELLED,
            "unknown": TaskLifecycleState.RECONCILIATION_REQUIRED,
        }[outcome]
        terminal_payload = (
            {"status": outcome, "error": error} if target is not TaskLifecycleState.RECONCILIATION_REQUIRED else None
        )
        extra_update = None
        if result is not None and target is not TaskLifecycleState.RECONCILIATION_REQUIRED:
            result_payload = {**result, "status": outcome, "error": error}
            terminal_payload = dict(result_payload)
            extra_update = {"result": result_payload}
        return self.store.apply_task_state(
            task_ref,
            target,
            terminal_payload=terminal_payload,
            extra_update=extra_update,
            lease=lease,
            applied_command_id=cancel_command_id if target is TaskLifecycleState.CANCELLED else None,
        )

    # -- persistent waiting (step6c) ----------------------------------------------

    def park_wait(
        self,
        task_ref: BackendRef,
        run_ref: BackendRef,
        *,
        wake_kind: str,
        contract_ref: dict[str, Any],
        expires_at: str | None = None,
        lease: LeaseHandle | None = None,
    ) -> str:
        """Park a running task into a persistent wait; returns the wake token.

        The wait record rides the state transition's transaction (the same
        shape the platform dispatcher parks): wake kind, contract reference,
        one-time token, deadline, and the unconsumed flag. The task's run
        linkage stays on the waiting attempt until a wake rebinds a new one.
        ``lease`` — the worker's dispatch fence, validated in the same
        transaction so a superseded worker cannot park the task.
        """

        token = uuid.uuid4().hex
        target = (
            TaskLifecycleState.WAITING_INPUT
            if wake_kind == ControlCommandKind.PROVIDE_INPUT.value
            else TaskLifecycleState.WAITING_APPROVAL
        )
        self.store.apply_task_state(
            task_ref,
            target,
            event_run_ref=run_ref,
            lease=lease,
            extra_update={
                "wait": {
                    "wake_kind": wake_kind,
                    "contract_ref": contract_ref,
                    "wait_token": token,
                    "wait_expires_at": expires_at,
                    "consumed": False,
                }
            },
        )
        return token

    def apply_wake(
        self,
        *,
        command_id: str,
        kind: str,
        issuer: str,
        task_ref: BackendRef,
        wait_token: str,
        input_payload: dict[str, Any] | None = None,
        approval_ref: str | None = None,
        expires_at: str | None = None,
        run_ref: BackendRef | None = None,
        input_validator: Callable[[dict], None] | None = None,
        keep_run_linkage: bool = False,
        controller_loop: bool = False,
    ) -> tuple[ControlCommandRecord, str | None]:
        """Record and atomically apply one wake command (provide_input/resume).

        Returns ``(receipt, rejection_reason)`` — the reason is ``None`` for
        applied and idempotent replays. Idempotent by ``command_id``: a
        terminal receipt replays as-is; a recorded-but-unapplied command
        resumes its application. Validation failures move the receipt to
        ``rejected`` with the reason on the caller — the wait record is
        untouched and nothing dispatches. A valid application consumes the
        wait token, merges the provided input into the task's stored input
        — or, for the controller loop (``controller_loop``, whose durable
        decision chain is keyed by the current run, kept with
        ``keep_run_linkage``), records an immutable input revision at the
        committed chain boundary instead of overwriting the latest
        snapshot — requeues the task on the same run, and flips the
        command to ``applied``, all in the store's single transaction.
        """

        wake_kind = (
            ControlCommandKind.PROVIDE_INPUT
            if kind == ControlCommandKind.PROVIDE_INPUT.value
            else ControlCommandKind.RESUME
        )
        current_run = run_ref or self.store.run_for_task(task_ref)
        expected_payload = {"input": input_payload} if input_payload is not None else {}
        expected_detail = {"wait_token": wait_token}
        if approval_ref:
            expected_detail["approval_ref"] = approval_ref
        existing = self.store.get(command_id)
        if existing is not None:
            if (
                (existing.kind, existing.task_ref, existing.issuer) != (wake_kind, task_ref, issuer)
                or existing.payload != expected_payload
                or existing.detail_ns != expected_detail
                or existing.run_ref != current_run
                or existing.expires_at != expires_at
            ):
                raise ValueError("command ID is already bound to another wake request")
            if existing.state is CommandState.APPLIED:
                return existing, None
            if existing.state is CommandState.REJECTED:
                return existing, "previously rejected"
        else:
            has_payload = input_payload is not None
            try:
                self.store.record(
                    ControlCommandRecord(
                        command_id=command_id,
                        kind=wake_kind,
                        issuer=issuer,
                        task_ref=task_ref,
                        issued_at=_now_iso(),
                        state=CommandState.REQUESTED,
                        run_ref=current_run,
                        expires_at=expires_at,
                        payload=expected_payload,
                        payload_schema_ref=("urn:hecate:runner:wake-input/0" if has_payload else None),
                        detail_ns=expected_detail,
                    )
                )
            except ValueError:
                if self.store.get(command_id) is None:
                    raise
                # Concurrent duplicate admission may differ only in the
                # server timestamp. Re-read and bind the original request.
                return self.apply_wake(
                    command_id=command_id,
                    kind=kind,
                    issuer=issuer,
                    task_ref=task_ref,
                    wait_token=wait_token,
                    input_payload=input_payload,
                    approval_ref=approval_ref,
                    expires_at=expires_at,
                    run_ref=current_run,
                    input_validator=input_validator,
                    keep_run_linkage=keep_run_linkage,
                    controller_loop=controller_loop,
                )

        def _reject(reason: str) -> tuple[ControlCommandRecord, str | None]:
            logger.info("wake command %s rejected: %s", command_id, reason)
            try:
                return self.store.transition(command_id, CommandState.REJECTED), reason
            except ValueError:
                settled = self.store.get(command_id)
                if settled is not None and settled.state is CommandState.APPLIED:
                    return settled, None
                raise

        record = self.store.get_task_state(task_ref)
        if record is None or record.lifecycle_state not in (
            TaskLifecycleState.WAITING_INPUT,
            TaskLifecycleState.WAITING_APPROVAL,
        ):
            return _reject("task is not in a persistent wait")
        if self.store.run_for_task(task_ref) != current_run:
            return _reject("wait belongs to another run")
        expected_state = (
            TaskLifecycleState.WAITING_INPUT
            if wake_kind is ControlCommandKind.PROVIDE_INPUT
            else TaskLifecycleState.WAITING_APPROVAL
        )
        if record.lifecycle_state is not expected_state:
            return _reject(f"task waits for {record.lifecycle_state.value}, not {wake_kind.value}")
        wait = (record.extra or {}).get("wait") or {}
        if wait.get("consumed"):
            return _reject("wait token already consumed")
        if wait.get("wait_token") != wait_token:
            return _reject("wait token mismatch")
        wait_deadline = wait.get("wait_expires_at")
        if wait_deadline is not None:
            from datetime import datetime as _dt

            deadline = _dt.fromisoformat(wait_deadline)
            if deadline.tzinfo is None:
                deadline = deadline.replace(tzinfo=__import__("datetime").UTC)
            if deadline <= _dt.now(__import__("datetime").UTC):
                return _reject("wait expired")

        persisted = self.store.get_task_input(task_ref) or {}
        wait = (record.extra or {}).get("wait") or {}
        contract_ref = wait.get("contract_ref") or {}
        merged = dict(persisted)
        raw_args = dict(persisted.get("tool_arguments") or {})
        tool = contract_ref.get("tool")
        candidate = raw_args.get(tool)
        arguments = candidate if isinstance(candidate, dict) else raw_args
        # Controller-loop parks carry the accepted action's real arguments
        # in the wait contract (they come from the committed decision, not
        # the submitted tool_arguments); the one-shot grant must match them.
        contract_arguments = contract_ref.get("arguments")
        if isinstance(contract_arguments, dict):
            arguments = contract_arguments
        controller_loop = controller_loop or persisted.get("controller_loop") is True
        input_revision: dict[str, Any] | None = None
        if input_payload is not None:
            if any(key.startswith("_") for key in input_payload):
                return _reject("internal host fields cannot be supplied")
            contract = contract_ref.get("contract") or {}
            fields = contract.get("fields", [])
            if any(field not in input_payload and field not in arguments for field in fields):
                return _reject("provided input does not satisfy the wait contract")
            arguments = {**input_payload, **arguments}
            if tool in raw_args and isinstance(raw_args[tool], dict):
                raw_args[tool] = arguments
            else:
                raw_args = arguments
            if not (controller_loop and wake_kind is ControlCommandKind.PROVIDE_INPUT):
                merged["tool_arguments"] = raw_args
            # Controller input waits record an immutable revision instead of
            # overwriting the latest provided snapshot; approval (resume)
            # wakes keep ``provided`` as the pure control transport the
            # approval-resume path reads, and never reach the model.
            if controller_loop and wake_kind is ControlCommandKind.PROVIDE_INPUT:
                revision_content = {k: v for k, v in input_payload.items() if k != "approval_ref"}
                if revision_content:
                    input_revision = {
                        "source": "provide_input",
                        "source_ref": command_id,
                        "content": revision_content,
                        "wait_token": wait_token,
                    }
            else:
                merged["provided"] = input_payload
        origins = dict(persisted.get("_action_origins") or {})
        for action in self.store.list_run_actions(current_run):
            name = (action.get("intent") or {}).get("action_name")
            if name and name != tool:
                origins.setdefault(name, current_run.id)
        origins.pop(tool, None)
        merged["_action_origins"] = origins
        # One-shot dispatch grant for the parked tool: the wake decision is
        # the recorded approval; the new attempt's dispatch boundary
        # consumes it instead of re-parking. The waiting tool receives a new
        # action key; completed predecessors retain their original keys.
        # step7 3.3: the grant carries the approval reference the wake was
        # justified with; the dispatch boundary validates it against the
        # approval authority before the protected action may proceed.
        merged["_wake_grant"] = {
            "tool": tool,
            "arguments_digest": tool_arguments_digest(arguments),
        }
        approval_ref = approval_ref or (input_payload or {}).get("approval_ref")
        if isinstance(approval_ref, str) and approval_ref:
            merged["_wake_grant"]["approval_ref"] = approval_ref
        if input_validator is not None:
            try:
                input_validator({key: value for key, value in merged.items() if not key.startswith("_")})
            except ValueError as exc:
                return _reject(str(exc))
        new_run = None if keep_run_linkage else BackendRef(RefKind.RUN, ISSUER, f"run-{uuid.uuid4()}")
        try:
            # One transaction: requeue (on the new attempt run, or — for the
            # controller loop, whose durable decision chain is keyed by the
            # current run — on the same run linkage), merge the provided
            # input (or record its immutable revision), consume the wait
            # token, and flip the command to applied (the store validates
            # the command's expiry and task binding inside the same commit).
            self.store.apply_task_state(
                task_ref,
                TaskLifecycleState.QUEUED,
                expected_revision=record.revision,
                input_payload=merged,
                event_run_ref=new_run or current_run,
                applied_command_id=command_id,
                extra_update={"wait": {**wait, "consumed": True}},
                input_revision=input_revision,
            )
        except Exception as exc:  # expired command / stale revision in the store
            return _reject(str(exc))
        # Checkpoints are attempt-scoped: a new Run cannot load the parked
        # attempt's state, even if the process dies immediately after commit.
        # The controller loop keeps the linkage by design: its continuation
        # is the accepted-decision chain on that same run.
        receipt = self.store.get(command_id)
        if receipt is None:  # pragma: no cover - recorded above in this call
            raise ValueError(f"wake command {command_id} vanished after apply")
        return receipt, None

    def wait_of(self, task_ref: BackendRef) -> dict[str, Any] | None:
        """The authorized view of a task's wait record (None when not waiting)."""

        record = self.store.get_task_state(task_ref)
        if record is None:
            return None
        wait = (record.extra or {}).get("wait")
        return dict(wait) if wait else None

    # -- control commands --------------------------------------------------------

    def record_cancel(
        self, *, command_id: str, issuer: str, task_ref: BackendRef, run_ref: BackendRef
    ) -> ControlCommandRecord:
        """Record one cancellation intent; retries preserve the original receipt."""

        existing = self.store.get(command_id)
        if existing is not None:
            if (existing.kind, existing.issuer, existing.task_ref, existing.run_ref) != (
                ControlCommandKind.CANCEL,
                issuer,
                task_ref,
                run_ref,
            ):
                raise ValueError("command ID is already bound to another cancellation")
            return existing
        return self.store.record(
            ControlCommandRecord(
                command_id=command_id,
                kind=ControlCommandKind.CANCEL,
                issuer=issuer,
                task_ref=task_ref,
                issued_at=_now_iso(),
                state=CommandState.REQUESTED,
                run_ref=run_ref,
            )
        )

    def pending_cancel_commands(self, task_ref: BackendRef) -> list[ControlCommandRecord]:
        """Requested cancel commands for ``task_ref``, oldest first."""

        return self.store.pending_cancel_commands(task_ref)

    def cancel_applied(self, command_id: str) -> None:
        self.store.transition(command_id, CommandState.APPLIED)

    def cancel_rejected(self, command_id: str) -> None:
        self.store.transition(command_id, CommandState.REJECTED)

    # -- recovery ------------------------------------------------------------------

    def pending_tasks(self) -> list[tuple[Any, dict[str, Any] | None]]:
        """Non-terminal tasks with their replay input, oldest first."""

        records = self.store.list_tasks()
        pending = [r for r in records if r.lifecycle_state in _NON_TERMINAL]
        return [(r, self.store.get_task_input(r.task_ref)) for r in pending]

    def run_actions(self, run_ref: BackendRef) -> list[dict[str, Any]]:
        return self.store.list_run_actions(run_ref)

    def read_events(self, run_ref: BackendRef, *, cursor: int = 0, limit: int = 100):
        return self.store.read_events(run_ref, cursor=cursor, limit=limit)

    def run_state(self, task_ref: BackendRef, run_ref: BackendRef) -> tuple[str, str | None, str | None]:
        """Restore an attempt's facts without borrowing a successor's Task state."""
        record = self.store.get_task_state(task_ref)
        event = self.store.events.latest(run_ref, event_types=("task_state", "run_terminal"))
        if record is not None and self.store.run_for_task(task_ref) == run_ref:
            status = record.lifecycle_state.value
            recorded_at = record.recorded_at
        else:
            payload = event.payload if event is not None else {}
            status = str(payload.get("status") or payload.get("state") or "unknown")
            recorded_at = event.occurred_at if event is not None else None
        error = event.payload.get("error") if event is not None else None
        return status, error, self.store.submission_received_at(run_ref) or recorded_at

    def emit_execution_event(
        self,
        *,
        task_ref: BackendRef,
        run_ref: BackendRef,
        source_sequence: int,
        event_type: str,
        payload: dict[str, Any],
        lease: LeaseHandle | None = None,
    ) -> EventEnvelope:
        """Append execution evidence under the worker's fence when supplied."""
        envelope = build_envelope(
            task_ref=task_ref,
            run_ref=run_ref,
            source=EventSource.EXECUTION_BACKEND,
            source_sequence=source_sequence,
            event_type=event_type,
            payload=payload,
            occurred_at=datetime.now(tz=UTC).isoformat(),
            actor_id="hecate-runner",
            event_id=f"execution-{run_ref.id}-{source_sequence}",
        )
        validate_write = partial(self.store.leases.assert_valid, handle=lease) if lease is not None else None
        self.execution_events.append(envelope, validate_write=validate_write)
        return envelope

    def read_execution_events(self, run_ref: BackendRef, *, cursor: int = 0, limit: int = 100) -> EventPage:
        return self.execution_events.read(run_ref, cursor=cursor, limit=limit)

    def task_state(self, task_id: str):
        return self.store.get_task_state(BackendRef(kind=RefKind.TASK, issuer_domain=ISSUER, id=task_id))

    def association_for_run(self, run_ref: BackendRef) -> SubmissionAssociation | None:
        return self.store.submission_for_run(run_ref)

    def hook_for(self, task_ref: BackendRef, run_ref: BackendRef) -> RunnerLedgerHook:
        return RunnerLedgerHook(self.store, task_ref=task_ref, run_ref=run_ref)


def _now_iso() -> str:
    from datetime import UTC, datetime

    return datetime.now(UTC).isoformat()


async def is_decided_action(
    hook: RunnerLedgerHook,
    *,
    run_id: str,
    tool_name: str,
    arguments: dict,
    side_effect_class: ToolSideEffectClass,
) -> bool:
    """True when the ledger already holds a decision for this action key.

    A decided action replays from the ledger (the business API is not
    called), so it is not a new protected dispatch and must not consume a
    one-shot lease grant — otherwise a successor attempt's replay would
    starve its real new dispatch of authorization.
    """

    execution_id = action_key_for(run_id, tool_name)
    digest = tool_arguments_digest(arguments)
    resolution = await hook.resolve(session_id=run_id, execution_id=execution_id)
    return (
        recovery_decision(
            resolution,
            tc_id=execution_id,
            tool_name=tool_name,
            arguments_digest=digest,
            classification=_kernel_class(side_effect_class),
            messages=[],
            recorded_content=resolution.result_content,
        )
        is not None
    )


async def gate_dispatch_async(
    hook: RunnerLedgerHook,
    *,
    run_id: str,
    tool_name: str,
    arguments: dict,
    side_effect_class: ToolSideEffectClass,
) -> tuple[dict | None, dict | None]:
    """Ledger gate for one dispatch: (pre-decision, claim verdict outcome).

    Returns ``(withheld, claimed)``:

    - ``withheld`` is a terminal outcome dict when recovery blocks dispatch
      (backfilled real result, review marker, conflict) — the business API
      is not called;
    - when ``withheld`` is ``None``, ``claimed`` is ``None`` on success or a
      withheld outcome when the atomic claim was lost or its ledger write
      failed for a side-effecting class.
    """

    execution_id = action_key_for(run_id, tool_name)
    digest = tool_arguments_digest(arguments)
    resolution = await hook.resolve(session_id=run_id, execution_id=execution_id)
    decision = recovery_decision(
        resolution,
        tc_id=execution_id,
        tool_name=tool_name,
        arguments_digest=digest,
        classification=_kernel_class(side_effect_class),
        messages=[],
        recorded_content=resolution.result_content,
    )
    if decision is not None:
        return _outcome_from_decision(decision), None
    try:
        verdict = await hook.record_claim(
            session_id=run_id,
            execution_id=execution_id,
            tool_call_id=execution_id,
            tool_name=tool_name,
            arguments=arguments,
            arguments_digest=digest,
            side_effect_class=side_effect_class.value,
        )
    except Exception:
        if side_effect_class is ToolSideEffectClass.READONLY:
            return None, None
        detail = "[withheld] action ledger unavailable; side-effecting execution withheld"
        return None, {"status": "store_unavailable", "detail": detail}
    if verdict.conflict is not None:
        return None, {"status": "conflict", "detail": verdict.conflict}
    if verdict.claimed:
        return None, None
    loser = recovery_decision(
        verdict.resolution or ToolExecutionResolution(state=ToolExecutionState.NEVER_STARTED),
        tc_id=execution_id,
        tool_name=tool_name,
        arguments_digest=digest,
        classification=_kernel_class(side_effect_class),
        messages=[],
    )
    if loser is None:
        return None, None
    return None, _outcome_from_decision(loser)


def _kernel_class(effect: ToolSideEffectClass) -> SideEffectClass:
    return SideEffectClass(effect.value)


def _outcome_from_decision(decision: dict) -> dict:
    content = decision.get("content", "")
    status = "withheld"
    if content.startswith("[conflict]"):
        status = "conflict"
    elif "[reconciliation required]" in content:
        status = "reconciliation_required"
    elif "needs review" in content or "withheld" in content:
        status = "needs_review"
    elif not decision.get("is_error", False):
        status = "ok"
        return {"status": "ok", "result": content}
    return {"status": status, "detail": content}


async def record_outcome_async(
    hook: RunnerLedgerHook,
    *,
    run_id: str,
    tool_name: str,
    arguments: dict,
    outcome: dict,
) -> None:
    """Mirror one dispatch outcome into the ledger (status → outcome class)."""

    execution_id = action_key_for(run_id, tool_name)
    digest = tool_arguments_digest(arguments)
    status = outcome.get("status")
    if status == "ok":
        try:
            await hook.record_outcome(
                session_id=run_id,
                execution_id=execution_id,
                tool_call_id=execution_id,
                tool_name=tool_name,
                arguments_digest=digest,
                status="succeeded",
                result=outcome.get("result", outcome),
            )
        except Exception:
            # The side effect already happened; the hook flagged the failed
            # write and the action stays claimed — recovery fails closed.
            logger.debug("Ledger outcome mirror failed for %s", execution_id, exc_info=True)
        return
    ledger_status = {
        "unknown": "unknown",
        "store_unavailable": "unknown",
        "conflict": "failed",
        "needs_review": "failed",
        "reconciliation_required": "unknown",
        # step7 2.5: schema-invalid dispatches never reached the business
        # API (terminal failure); off-contract results leave the outcome
        # unknown and reconcile.
        "schema_invalid": "failed",
        "output_invalid": "unknown",
    }.get(str(status), "failed")
    detail = outcome.get("detail") or outcome.get("result")
    try:
        await hook.record_outcome(
            session_id=run_id,
            execution_id=execution_id,
            tool_call_id=execution_id,
            tool_name=tool_name,
            arguments_digest=digest,
            status=ledger_status,
            result=None,
            error=_stringify(detail) if detail is not None else "outcome not ok",
        )
    except Exception:
        # record_outcome already flagged the failure; recovery stays safe.
        return
