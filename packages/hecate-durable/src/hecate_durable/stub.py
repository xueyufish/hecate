"""InMemory doubles for the durable-execution seams.

Second implementation required by the runtime-pluggability rule and the first
member of the parameterized contract suite. Suitable for tests and local
previews only - a process restart drops everything, so these doubles carry no
durability guarantee and must never back a production profile.
"""

from __future__ import annotations

import copy
import threading
from collections.abc import Callable
from datetime import UTC, datetime

from hecate_durable.credential_guard import redact_plaintext_credentials
from hecate_durable.seams import ActionLedger, ControlCommandRecorder, DurableTaskStore
from hecate_durable.storage.lease import LeaseHandle, StaleFenceError

from .contracts.durable import (
    ActionIntent,
    ActionLedgerState,
    ActionOutcome,
    ActionOutcomeRecord,
    ActionRecovery,
    ClaimReceipt,
    CommandState,
    ControlCommandRecord,
    IdempotencyConflictError,
    IdempotencyKey,
    SubmissionAssociation,
    TaskLifecycleState,
    TaskStateRecord,
    canonical_request_digest,
    may_auto_replay,
    validate_command_transition,
    validate_task_transition,
)
from .contracts.references import BackendRef, RefKind, require_kind


class InMemoryDurableTaskStore(DurableTaskStore):
    """Dict-backed task lifecycle records and idempotency associations."""

    def __init__(self) -> None:
        self._states: dict[str, TaskStateRecord] = {}
        self._submissions: dict[str, SubmissionAssociation] = {}
        self._input_revisions: dict[tuple[str, str, str], dict] = {}
        self._lock = threading.Lock()

    def record_submission(
        self, key: IdempotencyKey, task_ref: BackendRef, run_ref: BackendRef
    ) -> SubmissionAssociation:
        with self._lock:
            existing = self._submissions.get(key.key)
            if existing is not None:
                if existing.key != key:
                    raise IdempotencyConflictError(key.key, existing.key.request_digest)
                return existing
            association = SubmissionAssociation(key=key, task_ref=task_ref, run_ref=run_ref)
            self._submissions[key.key] = association
            return association

    def apply_task_state(
        self,
        task_ref: BackendRef,
        target: TaskLifecycleState,
        *,
        expected_revision: int | None = None,
        reconciled: bool = False,
        recorded_at: str = "",
        extra_update: dict | None = None,
        input_payload: dict | None = None,
        input_revision: dict | None = None,
    ) -> TaskStateRecord:
        with self._lock:
            current = self._states.get(task_ref.id)
            if current is not None:
                validate_task_transition(current.lifecycle_state, target, reconciled=reconciled)
                if expected_revision is not None and expected_revision != current.revision:
                    raise ValueError(f"stale revision: expected {expected_revision}, current is {current.revision}")
                revision = current.revision + 1
                extra = {**current.extra, **(extra_update or {})}
                if input_payload is not None:
                    # M1-T5a: zero-plaintext-credential guard on stored input.
                    extra["input_payload"] = redact_plaintext_credentials(input_payload)[0]
            else:
                if target is not TaskLifecycleState.QUEUED:
                    raise ValueError(f"first recorded state must be queued, got {target.value}")
                if expected_revision is not None and expected_revision != 0:
                    raise ValueError(f"stale revision: expected {expected_revision}, current is 0")
                revision = 0
                extra = dict(extra_update or {})
                if input_payload is not None:
                    extra["input_payload"] = input_payload
            if input_revision is not None:
                # Validation/CAS failures above must leave no input facts.
                self._apply_input_revision(task_ref, input_revision)
            record = TaskStateRecord(
                task_ref=task_ref,
                lifecycle_state=target,
                revision=revision,
                recorded_at=recorded_at or "1970-01-01T00:00:00Z",
                extra=extra,
            )
            self._states[task_ref.id] = record
            return record

    def get_task_state(self, task_ref: BackendRef) -> TaskStateRecord | None:
        with self._lock:
            return self._states.get(task_ref.id)

    def _apply_input_revision(self, task_ref: BackendRef, revision: dict) -> str:
        source_ref = revision.get("source_ref")
        content = revision.get("content")
        if not isinstance(source_ref, str) or not source_ref.strip():
            raise ValueError("input revision source_ref must be a nonblank string")
        if not isinstance(content, dict):
            raise ValueError("input revision content must be a JSON object")
        key = (task_ref.issuer_domain, task_ref.id, source_ref)
        existing = self._input_revisions.get(key)
        if existing is not None:
            if canonical_request_digest(existing["content"]) != canonical_request_digest(content) or (
                existing["effective_turn"],
                existing["source"],
                existing["wait_token"],
            ) != (revision.get("effective_turn", 1), revision.get("source"), revision.get("wait_token")):
                raise ValueError("input revision command is bound to different content")
            return str(existing["revision_id"])
        seq = (
            sum(
                1
                for (issuer, task_id, _) in self._input_revisions
                if issuer == task_ref.issuer_domain and task_id == task_ref.id
            )
            + 1
        )
        revision_id = revision.get("revision_id") or f"rev-{seq}"
        self._input_revisions[key] = {
            "revision_id": revision_id,
            "seq": seq,
            "source": revision.get("source"),
            "source_ref": source_ref,
            "content": copy.deepcopy(content),
            "wait_token": revision.get("wait_token"),
            "effective_turn": revision.get("effective_turn", 1),
            "created_at": "",
            "run_ref": {"issuer_domain": "", "run_id": ""},
        }
        return revision_id

    def list_input_revisions(self, task_ref: BackendRef, run_ref: BackendRef | None = None) -> list[dict]:
        with self._lock:
            rows = [
                row
                for (issuer, task_id, _), row in self._input_revisions.items()
                if issuer == task_ref.issuer_domain and task_id == task_ref.id
            ]
        return copy.deepcopy(sorted(rows, key=lambda row: (int(row.get("effective_turn", 1)), int(row.get("seq", 1)))))

    def count_accepted_decisions(self, run_ref: BackendRef) -> int:
        # The stub keeps no accepted decisions: zero committed decisions is
        # the honest boundary for the in-memory contract surface.
        return 0

    def submit_task(
        self,
        *,
        key: IdempotencyKey,
        task_ref: BackendRef,
        run_ref: BackendRef,
        input_payload: dict,
    ) -> SubmissionAssociation:
        """Idempotent submission creating the task row + input in one step.

        Mirrors ``SqlDurableStore.submit_task`` (no run linkage/event log —
        the stub has neither): same key + digest replays the association,
        different digest is a conflict, and a fresh key records the task as
        ``queued`` with the replay input.
        """

        with self._lock:
            existing = self._submissions.get(key.key)
            if existing is not None:
                if existing.key.request_digest != key.request_digest:
                    raise IdempotencyConflictError(key.key, existing.key.request_digest)
                return existing
            if task_ref.id not in self._states:
                self._states[task_ref.id] = TaskStateRecord(
                    task_ref=task_ref,
                    lifecycle_state=TaskLifecycleState.QUEUED,
                    revision=0,
                    recorded_at="1970-01-01T00:00:00Z",
                    writer_source="submit",
                    # M1-T5a: zero-plaintext-credential guard on the stored input.
                    extra={"input_payload": redact_plaintext_credentials(dict(input_payload))[0]},
                )
            association = SubmissionAssociation(key=key, task_ref=task_ref, run_ref=run_ref)
            self._submissions[key.key] = association
            return association

    def attach_workspace(self, task_ref: BackendRef, workspace_id: object) -> None:
        """Mirror of the SQL attribution hook; the stub stores it in extra."""

        with self._lock:
            current = self._states.get(task_ref.id)
            if current is None:
                return
            self._states[task_ref.id] = TaskStateRecord(
                task_ref=current.task_ref,
                lifecycle_state=current.lifecycle_state,
                revision=current.revision,
                recorded_at=current.recorded_at,
                writer_source=current.writer_source,
                extra={**current.extra, "workspace_id": str(workspace_id)},
            )

    def submission_for_key(self, key: str) -> SubmissionAssociation | None:
        """Mirror of ``SqlDurableStore.submission_for_key``: the committed association for a key."""

        with self._lock:
            existing = self._submissions.get(key)
            return (
                SubmissionAssociation(key=existing.key, task_ref=existing.task_ref, run_ref=existing.run_ref)
                if existing
                else None
            )

    def get_task_input(self, task_ref: BackendRef) -> dict | None:
        """Replay input stored via ``apply_task_state(input_payload=...)``."""

        with self._lock:
            record = self._states.get(task_ref.id)
            if record is None:
                return None
            payload = record.extra.get("input_payload")
            return dict(payload) if isinstance(payload, dict) else None

    def list_tasks(self, states: set[TaskLifecycleState] | None = None) -> list[TaskStateRecord]:
        """All task records, optionally filtered by lifecycle state."""

        with self._lock:
            records = list(self._states.values())
        if states is None:
            return records
        return [record for record in records if record.lifecycle_state in states]

    def emit_event(
        self,
        task_ref: BackendRef,
        run_ref: BackendRef,
        *,
        event_type: str,
        payload: dict,
        correlation_id: str | None = None,
        causation_id: str | None = None,
    ) -> dict:
        """No outbox on the stub: the event is dropped with a stable return.

        The stub carries no event log (dev/tests only); callers rely on the
        platform read model for event queries, which the API tests stub
        separately.
        """

        return {"event_type": event_type, "dropped": True}


class InMemoryControlCommandRecorder(ControlCommandRecorder):
    """Dict-backed command receipt records with terminal absorption."""

    def __init__(self) -> None:
        self._commands: dict[str, ControlCommandRecord] = {}
        self._lock = threading.Lock()

    def record(self, command: ControlCommandRecord) -> ControlCommandRecord:
        with self._lock:
            existing = self._commands.get(command.command_id)
            if existing is not None:
                if existing.to_dict() != command.to_dict():
                    raise ValueError(f"command {command.command_id!r} already recorded with different content")
                return existing
            self._commands[command.command_id] = command
            return command

    def transition(self, command_id: str, target: CommandState) -> ControlCommandRecord:
        with self._lock:
            current = self._commands.get(command_id)
            if current is None:
                raise KeyError(f"unknown command {command_id!r}")
            validate_command_transition(current.state, target)
            updated = ControlCommandRecord(
                command_id=current.command_id,
                kind=current.kind,
                issuer=current.issuer,
                task_ref=current.task_ref,
                issued_at=current.issued_at,
                state=target,
                run_ref=current.run_ref,
                expires_at=current.expires_at,
                expected_revision=current.expected_revision,
                payload=current.payload,
                payload_schema_ref=current.payload_schema_ref,
                detail_ns=current.detail_ns,
                extra=current.extra,
            )
            self._commands[command_id] = updated
            return updated

    def get(self, command_id: str) -> ControlCommandRecord | None:
        with self._lock:
            return self._commands.get(command_id)

    def list_pending_commands(self, workspace_id: str) -> list[ControlCommandRecord]:
        """Workspace-scoped ``requested`` receipts (lazy-expiry sweep input)."""

        with self._lock:
            return [
                record
                for record in self._commands.values()
                if record.state is CommandState.REQUESTED and record.extra.get("workspace_id") == str(workspace_id)
            ]

    def list_task_commands(
        self,
        workspace_id: str,
        task_ref: BackendRef,
        limit: int,
        offset: int,
    ) -> tuple[list[ControlCommandRecord], int]:
        """Read-only page of one task's receipts, matching the SQL store."""

        require_kind(task_ref, RefKind.TASK)
        if not 1 <= limit <= 100 or offset < 0:
            raise ValueError("Invalid command pagination")

        with self._lock:
            matching = [
                record
                for record in self._commands.values()
                if record.extra.get("workspace_id") == str(workspace_id)
                and record.task_ref.issuer_domain == task_ref.issuer_domain
                and record.task_ref.id == task_ref.id
            ]
            matching.sort(key=lambda r: (r.issued_at, r.command_id), reverse=True)
            return matching[offset : offset + limit], len(matching)


class InMemoryActionLedger(ActionLedger):
    """Dict-backed action ledger with atomic claim arbitration under a lock."""

    def __init__(self) -> None:
        self._intents: dict[str, ActionIntent] = {}
        self._outcomes: dict[str, ActionOutcomeRecord] = {}
        self._active_claims: set[str] = set()
        self._lock = threading.Lock()

    def record_intent(self, intent: ActionIntent) -> None:
        with self._lock:
            existing = self._intents.get(intent.action_key)
            if existing is not None:
                if existing.arguments_digest != intent.arguments_digest:
                    raise IdempotencyConflictError(intent.action_key, existing.arguments_digest)
                return
            self._intents[intent.action_key] = intent

    def claim(self, action_key: str) -> ClaimReceipt:
        with self._lock:
            recovery = self._recovery_locked(action_key)
            if recovery.state is ActionLedgerState.NEVER_STARTED:
                raise KeyError(f"action {action_key!r} has no recorded intent; record intent before claiming")
            claimable = self._claimable_locked(action_key, recovery)
            if not claimable or action_key in self._active_claims:
                return ClaimReceipt(action_key=action_key, claimed=False, recovery=recovery)
            self._active_claims.add(action_key)
            return ClaimReceipt(action_key=action_key, claimed=True, recovery=recovery)

    def record_outcome(self, outcome: ActionOutcomeRecord) -> None:
        with self._lock:
            if outcome.action_key not in self._intents:
                raise KeyError(f"action {outcome.action_key!r} has no recorded intent")
            self._outcomes[outcome.action_key] = outcome
            self._active_claims.discard(outcome.action_key)

    def recovery(self, action_key: str) -> ActionRecovery:
        with self._lock:
            return self._recovery_locked(action_key)

    def _claimable_locked(self, action_key: str, recovery: ActionRecovery) -> bool:
        intent = self._intents[action_key]
        outcome = self._outcomes.get(action_key)
        if outcome is None:
            return True
        if outcome.outcome in (ActionOutcome.SUCCEEDED, ActionOutcome.UNKNOWN):
            return False
        return may_auto_replay(ActionLedgerState.CLAIMED, intent.side_effect_class)

    def _recovery_locked(self, action_key: str) -> ActionRecovery:
        intent = self._intents.get(action_key)
        if intent is None:
            return ActionRecovery(action_key=action_key, state=ActionLedgerState.NEVER_STARTED)
        outcome = self._outcomes.get(action_key)
        if outcome is not None and outcome.outcome is ActionOutcome.UNKNOWN:
            return ActionRecovery(
                action_key=action_key,
                state=ActionLedgerState.OUTCOME_UNKNOWN,
                intent=intent,
                last_outcome=outcome,
                pending_reconciliation=True,
            )
        if outcome is not None:
            return ActionRecovery(
                action_key=action_key,
                state=ActionLedgerState.CLAIMED,
                intent=intent,
                last_outcome=outcome,
                pending_reconciliation=(
                    outcome.outcome is ActionOutcome.FAILED
                    and not may_auto_replay(ActionLedgerState.CLAIMED, intent.side_effect_class)
                ),
            )
        return ActionRecovery(
            action_key=action_key,
            state=ActionLedgerState.CLAIMED,
            intent=intent,
            pending_reconciliation=not may_auto_replay(ActionLedgerState.CLAIMED, intent.side_effect_class),
        )


class InMemoryLeaseManager:
    """Process-local lease semantics mirroring :class:`LeaseManager`.

    Serves the worker over the InMemory stub (dev/tests, single process);
    carries no cross-process guarantee — that is the SQL manager's job.
    """

    def __init__(self, *, clock: Callable[[], datetime] | None = None) -> None:
        self._leases: dict[str, tuple[str, int, float]] = {}  # key -> (holder, token, expires_epoch)
        self._lock = threading.Lock()
        self._clock = clock or _default_clock

    def acquire(self, lease_key: str, holder: str, ttl_seconds: float) -> LeaseHandle | None:
        now = self._clock().timestamp()
        with self._lock:
            current = self._leases.get(lease_key)
            if current is not None and current[0] != holder and current[2] > now:
                return None  # another holder's lease is still valid
            if current is None:
                token = 1
            elif current[0] == holder and current[2] > now:
                token = current[1]  # re-acquiring one's own lease does not bump
            else:
                token = current[1] + 1  # takeover of an expired lease bumps
            self._leases[lease_key] = (holder, token, now + ttl_seconds)
            return LeaseHandle(
                lease_key=lease_key,
                holder=holder,
                fencing_token=token,
                expires_at=datetime.fromtimestamp(now + ttl_seconds, tz=UTC).isoformat(),
            )

    def renew(
        self, lease_key: str, holder: str, ttl_seconds: float, *, fencing_token: int | None = None
    ) -> LeaseHandle | None:
        now = self._clock().timestamp()
        with self._lock:
            current = self._leases.get(lease_key)
            if (
                current is None
                or current[0] != holder
                or current[2] <= now
                or (fencing_token is not None and current[1] != fencing_token)
            ):
                return None
            self._leases[lease_key] = (holder, current[1], now + ttl_seconds)
            return LeaseHandle(
                lease_key=lease_key,
                holder=holder,
                fencing_token=current[1],
                expires_at=datetime.fromtimestamp(now + ttl_seconds, tz=UTC).isoformat(),
            )

    def release(self, lease_key: str, holder: str, *, fencing_token: int | None = None) -> bool:
        with self._lock:
            current = self._leases.get(lease_key)
            if current is None or current[0] != holder or (fencing_token is not None and current[1] != fencing_token):
                return False
            self._leases[lease_key] = (holder, current[1], 0.0)
            return True

    def current_token(self, lease_key: str) -> int | None:
        with self._lock:
            current = self._leases.get(lease_key)
            return None if current is None else current[1]

    def validate_fence(self, lease_key: str, presented_token: int) -> None:
        current = self.current_token(lease_key)
        if current is None or current != presented_token:
            raise StaleFenceError(lease_key, presented_token, current if current is not None else -1)


class _LeaseHeldError(Exception):
    """The lease is currently held by another holder (in-memory variant)."""

    def __init__(self, lease_key: str) -> None:
        super().__init__(f"lease {lease_key!r} is held by another holder")
        self.lease_key = lease_key


def _default_clock() -> datetime:
    return datetime.now(UTC)
