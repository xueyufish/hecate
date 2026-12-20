"""Durable acceptance-correction facts for autonomous harnesses."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from hecate_runtime.accepted_decision import (
    FINAL_ANSWER_SCHEMA_VERSION,
    AcceptedDecisionRecord,
    DecisionOwnership,
    RunRef,
    canonical_decision_digest,
)
from hecate_runtime.agent_controller import ControllerContinuation, ControllerContinuationPolicy
from hecate_runtime.delivery_acceptance import AcceptanceDeclaration, continuation_feedback_payload, evaluate_delivery

from hecate_durable.contracts.durable import TaskLifecycleState
from hecate_durable.contracts.references import BackendRef, RefKind
from hecate_durable.runtime_hook import SqlAcceptedDecisionStore


def read_verified_harness_continuations(
    store: Any,
    task_ref: BackendRef,
    run_ref: RunRef,
    policy: ControllerContinuationPolicy | None,
    acceptance: AcceptanceDeclaration | None,
) -> tuple[ControllerContinuation, ...]:
    """Read trigger history and verify each candidate against its original decision chain."""
    task = store.get_task_state(task_ref)
    if task is None:
        raise ValueError("continuation task state is missing")
    task_identity = {"issuer": task_ref.issuer_domain, "id": task_ref.id}
    run_identity = {"issuer": run_ref.issuer_domain, "id": run_ref.run_id}
    task_runs = store.bound_event_runs_for_task(task_ref)
    entries = ControllerContinuation.from_block(
        (task.extra or {}).get("continuation"),
        policy,
        acceptance,
        task_ref=task_identity,
        run_ref=run_identity,
        previous_run_refs=tuple({"issuer": run.issuer_domain, "id": run.id} for run in task_runs),
    )
    if not entries:
        return entries
    if policy is None or acceptance is None:
        raise ValueError("continuation policy or acceptance is missing")
    decisions = SqlAcceptedDecisionStore(store)
    bound_runs = {RunRef(run.issuer_domain, run.id) for run in task_runs}
    for entry in entries:
        receipt = entry.acceptance_record or {}
        ref = receipt["run_ref"]
        run = RunRef(ref["issuer"], ref["id"])
        if run not in bound_runs:
            raise ValueError("continuation candidate run is not bound to its task")
        chain = list(reversed(decisions.list_run_sync(run)))
        by_id = {record.decision_step_id: (position, record) for position, record in enumerate(chain, start=1)}
        found = by_id.get(entry.candidate_decision_step_id)
        if found is None:
            raise ValueError("continuation candidate decision is missing")
        position, candidate = found
        if (
            candidate.run_ref != run
            or candidate.decision_step_id != f"deepagents-candidate-{entry.attempt}"
            or candidate.schema_version != FINAL_ANSWER_SCHEMA_VERSION
            or candidate.actions
            or candidate.content_digest != entry.candidate_digest
            or canonical_decision_digest(candidate) != candidate.content_digest
            or candidate.input_refs
            != {
                "continuation_digest": policy.sha256,
                "acceptance_digest": acceptance.sha256,
                "task_ref": task_identity,
            }
            or candidate.accepted_output.get("surface") != "deepagents_candidate"
            or candidate.accepted_output.keys() != {"surface", "text"}
            or hashlib.sha256(candidate.accepted_output["text"].encode("utf-8")).hexdigest()
            != receipt.get("content_sha256")
            or entry.effective_turn != position + 1
        ):
            raise ValueError("continuation candidate history is unverifiable")
    return entries


class DurableHarnessContinuation:
    """Commit candidates and consume correction budget before projecting feedback."""

    def __init__(
        self,
        *,
        store: Any,
        task_ref: BackendRef,
        run_ref: RunRef,
        lease: Any,
        policy: ControllerContinuationPolicy,
        acceptance: AcceptanceDeclaration,
        evaluator: dict[str, Any],
        max_model_calls: int,
        deadline: datetime | None = None,
    ) -> None:
        self.store = store
        self.task_ref = task_ref
        self.run_ref = run_ref
        self.lease = lease
        self.policy = policy
        self.acceptance = acceptance
        self.evaluator = evaluator
        self.max_model_calls = max_model_calls
        self.deadline = deadline.replace(tzinfo=UTC) if deadline is not None and deadline.tzinfo is None else deadline
        self.decisions = SqlAcceptedDecisionStore(store)
        self.ownership = DecisionOwnership(
            lease_key=lease.lease_key, fence_token=lease.fencing_token, holder=lease.holder
        )

    @property
    def task_identity(self) -> dict[str, str]:
        """The task namespace used by acceptance records."""
        return {"issuer": self.task_ref.issuer_domain, "id": self.task_ref.id}

    @property
    def run_identity(self) -> dict[str, str]:
        """The run namespace used by acceptance records."""
        return {"issuer": self.run_ref.issuer_domain, "id": self.run_ref.run_id}

    def _history(self) -> tuple[ControllerContinuation, ...]:
        return read_verified_harness_continuations(
            self.store, self.task_ref, self.run_ref, self.policy, self.acceptance
        )

    @staticmethod
    def feedback_messages(entry: ControllerContinuation) -> tuple[str, list[dict[str, Any]]]:
        """A stable checkpoint marker and the exact persisted correction message."""
        return (
            f"continuation-{entry.candidate_digest}",
            [
                {
                    "role": "user",
                    "content": json.dumps(
                        {"continuation_feedback": entry.feedback}, ensure_ascii=False, sort_keys=True
                    ),
                }
            ],
        )

    async def pending_feedback(
        self, adapter: Any, thread_ref: str, *, previous_thread_ref: Any | None = None
    ) -> tuple[str, list[dict[str, Any]]] | None:
        """Recover a trigger committed before delivery, or carry it onto an explicit successor thread."""
        entries = await asyncio.to_thread(self._history)
        latest_prior = None
        for entry in entries:
            source = (entry.acceptance_record or {})["run_ref"]
            if source != self.run_identity:
                if previous_thread_ref is None:
                    raise ValueError("continuation belongs to an unexpected previous run")
                previous_id = previous_thread_ref(source["issuer"], source["id"])
                revision_id, messages = self.feedback_messages(entry)
                if not await adapter.checkpoint_has_input_revision(
                    previous_id, revision_id, expected_messages=messages
                ):
                    raise ValueError("previous run correction delivery cannot be verified")
                latest_prior = (revision_id, messages)
                continue
            revision_id, messages = self.feedback_messages(entry)
            if await adapter.checkpoint_has_input_revision(thread_ref, revision_id, expected_messages=messages):
                continue
            if entry is not entries[-1] or await adapter.checkpoint_has_input_revision(thread_ref, revision_id):
                raise ValueError("continuation feedback checkpoint is unverifiable")
            if not await adapter.checkpoint_exists(thread_ref):
                raise ValueError("continuation candidate checkpoint is missing")
            return revision_id, messages
        if latest_prior is not None:
            revision_id, messages = latest_prior
            if not await adapter.checkpoint_exists(thread_ref):
                return latest_prior
            if not await adapter.checkpoint_has_input_revision(thread_ref, revision_id, expected_messages=messages):
                raise ValueError("successor correction delivery cannot be verified")
        return None

    async def last_rejected_candidate(self) -> AcceptedDecisionRecord | None:
        """Read the exact last verified failed candidate for a refused correction."""
        entries = await asyncio.to_thread(self._history)
        if not entries:
            return None
        entry = entries[-1]
        source = (entry.acceptance_record or {})["run_ref"]
        return await self.decisions.lookup(RunRef(source["issuer"], source["id"]), entry.candidate_decision_step_id)

    async def candidate(
        self,
        text: str,
        *,
        allow_continue: bool = True,
        budget_allows: Callable[[list[dict[str, Any]]], Awaitable[bool]] | None = None,
    ) -> tuple[AcceptedDecisionRecord, dict[str, Any], ControllerContinuation | None]:
        """Commit the candidate, evaluate its delivery and record an eligible trigger."""
        entries = await asyncio.to_thread(self._history)
        decision = await self.decisions.commit(
            AcceptedDecisionRecord(
                run_ref=self.run_ref,
                decision_step_id=f"deepagents-candidate-{len(entries) + 1}",
                input_refs={
                    "continuation_digest": self.policy.sha256,
                    "acceptance_digest": self.acceptance.sha256,
                    "task_ref": self.task_identity,
                },
                accepted_output={"surface": "deepagents_candidate", "text": text},
                schema_version=FINAL_ANSWER_SCHEMA_VERSION,
            ),
            self.ownership,
        )
        receipt = evaluate_delivery(
            text,
            self.acceptance,
            final_decision={"decision_step_id": decision.decision_step_id, "content_digest": decision.content_digest},
            evaluator=self.evaluator,
            task_ref=self.task_identity,
            run_ref=self.run_identity,
        )
        checks = receipt["checks"]
        if (
            not allow_continue
            or receipt["status"] != "acceptance_failed"
            or len(entries) >= self.policy.max_continuations
            or not all(check["status"] in ("passed", "failed") for check in checks)
            or not any(check["status"] == "failed" for check in checks)
        ):
            return decision, receipt, None
        task = await asyncio.to_thread(self.store.get_task_state, self.task_ref)
        if task is None or task.lifecycle_state is not TaskLifecycleState.RUNNING:
            return decision, receipt, None
        extra = task.extra or {}
        calls = extra.get("harness_model_calls", 0)
        if type(calls) is not int or calls < 0:
            raise ValueError("continuation model call history is unverifiable")
        if calls >= self.max_model_calls or self.deadline is not None and datetime.now(UTC) >= self.deadline:
            return decision, receipt, None
        if await asyncio.to_thread(self.store.pending_cancel_commands, self.task_ref):
            return decision, receipt, None
        for execution_id, action in (extra.get("harness_pending_actions") or {}).items():
            recovery = await asyncio.to_thread(self.store.recovery, execution_id)
            if recovery.pending_reconciliation or action.get("status") not in ("succeeded", "withheld"):
                # Pending original effects cannot be corrected with another model turn.
                return decision, receipt, None
        decisions = list(reversed(await asyncio.to_thread(self.decisions.list_run_sync, self.run_ref)))
        candidate_turn = next(
            index
            for index, record in enumerate(decisions, start=1)
            if record.decision_step_id == decision.decision_step_id
        )
        attempt = {
            "attempt": len(entries) + 1,
            "candidate_decision_step_id": decision.decision_step_id,
            "candidate_digest": decision.content_digest,
            "effective_turn": candidate_turn + 1,
            "standard_version": self.acceptance.version,
            "standard_sha256": self.acceptance.sha256,
            "status": receipt["status"],
            "policy_sha256": self.policy.sha256,
            "acceptance_record": receipt,
            "feedback": continuation_feedback_payload(
                receipt, attempt=len(entries) + 1, max_continuations=self.policy.max_continuations
            ),
        }
        if budget_allows is not None:
            _, messages = self.feedback_messages(ControllerContinuation.from_record(attempt))
            if not await budget_allows(messages):
                return decision, receipt, None
        if self.deadline is not None and datetime.now(UTC) >= self.deadline:
            return decision, receipt, None
        if await asyncio.to_thread(self.store.pending_cancel_commands, self.task_ref):
            return decision, receipt, None
        persisted = await asyncio.to_thread(
            self.store.record_continuation_trigger,
            self.task_ref,
            attempt,
            policy_sha256=self.policy.sha256,
            max_continuations=self.policy.max_continuations,
            expected_revision=task.revision,
            lease=self.lease,
            event_run_ref=BackendRef(RefKind.RUN, self.run_ref.issuer_domain, self.run_ref.run_id),
        )
        return decision, receipt, ControllerContinuation.from_record(persisted.extra["continuation"]["attempts"][-1])
