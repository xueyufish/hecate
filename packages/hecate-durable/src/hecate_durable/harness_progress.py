"""Durable observation policy for autonomous harness hosts."""

from __future__ import annotations

import json
from contextlib import suppress
from typing import Any

from hecate_runtime.accepted_action_step import execution_id_for_action
from hecate_runtime.accepted_decision import DecisionStoreUnavailableError, RunRef, canonical_json
from hecate_runtime.action_ledger import tool_arguments_digest
from hecate_runtime.agent_controller import NoProgressPolicy
from hecate_runtime.no_progress import NoProgressLimitError, advance_observation, observation_signature

from hecate_durable.contracts.references import BackendRef, RefKind
from hecate_durable.runtime_hook import SqlAcceptedDecisionStore


class DurableHarnessProgress:
    """Rebuild the observation window from committed decisions and ledger receipts.

    The task metadata binds the policy and the ordered Run identities, allowing
    a successor to reconstruct earlier settled actions without counting a
    replayed original action twice. No model or checkpoint message can supply
    an observation fact.
    """

    def __init__(
        self,
        *,
        store: Any,
        task_ref: BackendRef,
        run_ref: RunRef,
        lease: Any,
        policy: NoProgressPolicy,
        readonly_tools: tuple[str, ...] = (),
    ) -> None:
        policy.validate_observations(readonly_tools)
        self.store = store
        self.task_ref = task_ref
        self.run_ref = run_ref
        self.lease = lease
        self.policy = policy
        self.readonly_tools = readonly_tools

    def check(self, *, record_run: bool = True) -> None:
        """Refuse another model call once the verified window reaches its bound."""
        task = self.store.get_task_state(self.task_ref)
        if task is None:
            raise DecisionStoreUnavailableError("no-progress task state is missing")
        extra = task.extra or {}
        block = extra.get("harness_no_progress")
        identity = self.run_ref.to_dict()
        if block is None:
            block = {"policy_sha256": self.policy.sha256, "readonly_tools": sorted(self.readonly_tools), "runs": []}
        if (
            not isinstance(block, dict)
            or block.get("policy_sha256") != self.policy.sha256
            or block.get("readonly_tools") != sorted(self.readonly_tools)
            or not isinstance(block.get("runs"), list)
        ):
            raise DecisionStoreUnavailableError("no-progress policy binding is unverifiable")
        runs = block["runs"]
        # The durable Run reference has id/kind fields whereas runtime RunRef
        # names its identifier run_id. Convert before checking association.
        prior_runs = {
            canonical_json(RunRef(run.issuer_domain, run.id).to_dict())
            for run in self.store.bound_event_runs_for_task(self.task_ref)
        }
        encoded = [canonical_json(run) for run in runs]
        if len(set(encoded)) != len(encoded) or any(
            item not in prior_runs and item != canonical_json(identity) for item in encoded
        ):
            raise DecisionStoreUnavailableError("no-progress run history is not bound to this task")
        if identity not in runs:
            if not record_run:
                raise DecisionStoreUnavailableError("no-progress run history is missing")
            runs = [*runs, identity]
            self.store.update_task_extra(
                self.task_ref,
                {"harness_no_progress": {**block, "runs": runs}},
                lease=self.lease,
            )
        elif runs[-1] != identity:
            raise DecisionStoreUnavailableError("no-progress run history would move backwards")
        previous: str | None = None
        streak = 0
        turn = 0
        for run_data in runs:
            run = RunRef(issuer_domain=run_data["issuer_domain"], run_id=run_data["run_id"])
            durable_run = BackendRef(RefKind.RUN, run.issuer_domain, run.run_id)
            records = list(reversed(SqlAcceptedDecisionStore(self.store).list_run_sync(run)))
            revisions = self.store.list_input_revisions(self.task_ref, durable_run)
            revision_turns = {revision["effective_turn"] for revision in revisions}
            for position, decision in enumerate(records, start=1):
                if position in revision_turns:
                    previous, streak = None, 0
                if not decision.actions:
                    continue
                if decision.input_refs.get("no_progress_digest") != self.policy.sha256:
                    raise DecisionStoreUnavailableError("accepted decision uses a different no-progress policy")
                turn += 1
                identities: list[dict[str, Any]] = []
                saw_unobserved = False
                for action in decision.actions:
                    execution_id = execution_id_for_action(run, decision.decision_step_id, action.action_key)
                    receipt = self.store.get_run_action(durable_run, execution_id)
                    if receipt is None:  # withheld before a claim
                        continue
                    intent = receipt.get("intent") or {}
                    if (
                        receipt.get("task_issuer") != self.task_ref.issuer_domain
                        or receipt.get("task_id") != self.task_ref.id
                        or intent.get("action_name") != action.tool
                        or intent.get("arguments_digest") != tool_arguments_digest(action.arguments)
                        or intent.get("side_effect_class") != action.side_effect_class
                        or receipt.get("execution_id") != execution_id
                    ):
                        raise DecisionStoreUnavailableError("observation ledger identity does not match its decision")
                    if receipt.get("pending_reconciliation"):
                        raise DecisionStoreUnavailableError("observation has an unresolved action outcome")
                    last = receipt.get("last_outcome") or {}
                    if last.get("outcome") != "succeeded":
                        continue
                    payload = receipt.get("result_payload")
                    if isinstance(payload, str):
                        with suppress(ValueError):
                            payload = json.loads(payload)
                    if isinstance(payload, dict) and (
                        payload.get("status") == "input_required" or payload.get("agent_child_acceptance") is not None
                    ):
                        saw_unobserved = True
                        continue
                    if action.tool in self.policy.observations and action.side_effect_class != "readonly":
                        raise DecisionStoreUnavailableError("observation ledger does not attest a read-only action")
                    if action.tool not in self.policy.observations:
                        saw_unobserved = True
                        continue
                    digest = last.get("result_digest")
                    if digest != tool_arguments_digest(receipt.get("result_payload")):
                        raise DecisionStoreUnavailableError("observation ledger result is unverifiable")
                    identities.append({"tool": action.tool, "arguments": action.arguments, "result_digest": digest})
                signature = observation_signature(identities)
                previous, streak = advance_observation(previous, streak, signature, saw_unobserved)
                if streak >= self.policy.limit:
                    raise NoProgressLimitError(
                        {
                            "policy_version": self.policy.version,
                            "policy_sha256": self.policy.sha256,
                            "limit": self.policy.limit,
                            "consecutive_turns": streak,
                            "through_turn": turn,
                            "last_decision_step_id": decision.decision_step_id,
                            "observation_sha256": signature,
                        }
                    )
