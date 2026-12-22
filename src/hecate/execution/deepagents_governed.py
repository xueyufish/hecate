"""Durable governed action gateway for the Deep Agents harness (M2-T1b).

This is the explicit platform-side assembly of plan §6.3/§6.4: the host
capability that turns same-turn harness tool proposals into committed,
platform-identified actions BEFORE any external side effect, dispatches them
under the existing accepted-decision and action-ledger governance, and turns
approval needs into durable waits.

Composed from existing platform facts — nothing here invents a parallel
governance mechanism:

- commit: ``SqlAcceptedDecisionStore`` (whole batch, one decision row,
  fenced by the task dispatch lease);
- dispatch: ``AcceptedActionStep`` over a host-built ``ToolCallExecutor``
  (ledger resolve → claim → business dispatch → outcome), so completed
  actions replay their receipts and unknown outcomes stop the pass;
- identity: ``execution_id_for_action`` — stable across processes and
  successor runs, anchored to the ORIGINAL run's decision step and action
  key (plan §6.6 original-action references);
- waits: the injected ``ApprovalGate`` decides approved/denied/pending per
  action; ``pending`` becomes :class:`HarnessPauseRequested` AFTER the
  decision batch is committed, so a fresh worker can resume the same
  reasoning session and re-validate everything before the first dispatch;
- revocation/lease: the ledger hook validates the run/task binding and the
  live fence on every accepted dispatch — an expired lease cannot dispatch.

Production entry migration (Chat/REST entrypoints) stays M2-T1c; this module
is the integration seam T1c/T1d consume.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from hecate_deepagents.tools import (
    ActionExecutionRef,
    ControlledActionResult,
    ExecutionLeaseLostError,
    HarnessPauseRequested,
    OutcomeUnknownBlockError,
    ToolProposal,
)
from hecate_durable.contracts.references import BackendRef, RefKind
from hecate_durable.runtime_hook import SqlAcceptedDecisionStore, SqlActionLedgerHook, SqlAdoptedActionLedgerHook
from hecate_durable.storage.lease import LeaseHandle
from hecate_durable.storage.store import SqlDurableStore
from hecate_runtime.accepted_action_step import (
    AcceptedActionOutcome,
    AcceptedActionStep,
    execution_id_for_action,
)
from hecate_runtime.accepted_decision import (
    AcceptedAction,
    AcceptedDecisionRecord,
    DecisionOwnership,
    DecisionStoreUnavailableError,
    RunRef,
    canonical_json,
)
from hecate_runtime.tool_call_executor import ToolCallExecutor

logger = logging.getLogger(__name__)

PolicyDecision = str  # "allow" | "deny" | "ask"
GateDecision = str  # "approved" | "denied" | "pending"

PolicyCallback = Callable[[str, dict[str, Any], str], Awaitable[PolicyDecision]]
"""Async ``(tool, arguments, action_key) -> allow/deny/ask`` (host audit trail)."""

ApprovalGate = Callable[[dict[str, Any]], Awaitable[GateDecision]]
"""Async ``(action_view) -> approved/denied/pending`` consulted on every dispatch."""

WaitRecorder = Callable[[dict[str, Any]], Awaitable[None]]
"""Async host hook persisting the durable wait record before the pause."""

ResultRenderer = Callable[[Any], str]
"""Host desensitizer turning a business result into model-visible text."""


def _default_render(result: Any) -> str:
    if isinstance(result, str):
        return result
    try:
        return json.dumps(result, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(result)


class DurableGovernedActionGateway:
    """Govern one run's tool proposals through durable platform facts.

    A successor worker sets ``adopt_original_run`` to the ORIGINAL run
    identity: pending original-action references persisted on the durable
    task record are then matched by proposal content (tool + arguments
    digest), fully re-validated (task ownership, tenant, original
    execution id, arguments, approval binding, current lease) and executed
    under the ORIGINAL stable identity — so the action ledger keeps one
    identity per logical action and an unknown write can never be
    re-dispatched under a fresh derived id.
    """

    def __init__(
        self,
        *,
        store: SqlDurableStore,
        task_ref: BackendRef,
        run_ref: RunRef,
        holder: str,
        lease: LeaseHandle,
        executor: ToolCallExecutor | None = None,
        decision_store: SqlAcceptedDecisionStore | None = None,
        policy: PolicyCallback | None = None,
        approval_gate: ApprovalGate | None = None,
        record_wait: WaitRecorder | None = None,
        tool_side_effects: dict[str, str] | None = None,
        tool_schemas: dict[str, dict[str, Any]] | None = None,
        tool_policy_rules: list[Any] | None = None,
        input_refs: dict[str, Any] | None = None,
        render_result: ResultRenderer | None = None,
        business_port: Any | None = None,
        workspace_id: str | None = None,
        adopt_original_run: RunRef | None = None,
    ) -> None:
        """Bind the gateway to one run's durable facts and lease.

        Args:
            store: Durable store backing decisions, ledger and events.
            task_ref: Platform task reference (durable Task association).
            run_ref: Runtime run identity — the ANCHOR of every action's
                stable execution id. Successor runs reuse the original run's
                identity through :meth:`adopt_original_run`.
            holder: Lease holder name (dispatch worker identity).
            lease: Live task dispatch lease (fencing).
            executor: Host-built governed tool executor; when omitted, one
                is built over ``business_port`` and the internally created
                run-bound ledger hook.
            decision_store: Optional override (defaults to the store's).
            policy: Authorization callback; ``None`` allows (host-owned
                authorization already happened upstream).
            approval_gate: Approval verdict callback, required when policy asks.
            record_wait: Durable wait recorder, required when approval is pending.
            tool_side_effects: Per-tool side-effect classification.
            tool_schemas: Per-tool JSON schemas for pre-commit validation.
            tool_policy_rules: Host runtime rules bound to each action evaluation and dispatch.
            input_refs: Frozen input references recorded with each decision.
            render_result: Business-result desensitizer for model text.
            business_port: The host business dispatch (RuntimePort-shaped
                ``tool_execute``); used to build the executor(s) when
                ``executor`` is omitted and for adopted dispatches.
            workspace_id: Tenant scope of this worker; an original-action
                reference recorded under a different workspace is refused.
            adopt_original_run: When set, this gateway is a SUCCESSOR over
                the named original run: pending original-action references
                are matched, validated and executed under the original
                stable identity (P0 rework).
        """
        self._store = store
        self._task_ref = task_ref
        self._run_ref = run_ref
        self._holder = holder
        self._lease = lease
        self._decisions = decision_store or SqlAcceptedDecisionStore(store)
        self._policy = policy
        self._approval_gate = approval_gate
        self._record_wait = record_wait
        self._tool_side_effects = dict(tool_side_effects or {})
        self._tool_schemas = dict(tool_schemas or {})
        self._tool_policy_rules = list(tool_policy_rules or [])
        self._input_refs = dict(input_refs or {})
        self._render = render_result or _default_render
        self._business_port = business_port
        self._workspace_id = workspace_id
        self._adopt_original_run = adopt_original_run
        self._ownership = DecisionOwnership(lease_key=lease.lease_key, fence_token=lease.fencing_token, holder=holder)
        self._hook = SqlActionLedgerHook(
            store,
            task_ref=task_ref,
            run_ref=BackendRef(RefKind.RUN, run_ref.issuer_domain, run_ref.run_id),
            holder=holder,
            lease=lease,
        )
        if executor is not None:
            self._executor = executor
        elif business_port is not None:
            self._executor = ToolCallExecutor(
                port=business_port, action_hook=self._hook, tool_rules=self._tool_policy_rules
            )
        else:
            raise ValueError("gateway requires a host executor or a business_port to dispatch against")
        self._step = AcceptedActionStep(self._decisions, self._executor)
        # Successor-run adoption: a dedicated identity pair bound to the
        # ORIGINAL run so adopted actions dispatch under their original
        # stable execution ids while the ledger's run-ownership validation
        # stays intact.
        self._adopted_step: AcceptedActionStep | None = None
        self._adopted_run_ref: RunRef | None = None
        if adopt_original_run is not None:
            if business_port is None:
                raise ValueError("original-action adoption requires a host business port")
            self._adopted_run_ref = adopt_original_run
            adopted_hook = SqlAdoptedActionLedgerHook(
                store,
                task_ref=task_ref,
                run_ref=BackendRef(RefKind.RUN, adopt_original_run.issuer_domain, adopt_original_run.run_id),
                successor_run=run_ref,
                workspace_id=workspace_id,
                holder=holder,
                lease=lease,
            )
            adopted_executor = ToolCallExecutor(
                port=business_port, action_hook=adopted_hook, tool_rules=self._tool_policy_rules
            )
            self._adopted_step = AcceptedActionStep(self._decisions, adopted_executor)
        self._refs: dict[str, ActionExecutionRef] = {}
        self._denied: dict[str, str] = {}
        self._invalid: dict[str, str] = {}
        self._batch_locks: dict[str, asyncio.Lock] = {}
        self._batch_results: dict[str, dict[str, str]] = {}
        self._batch_statuses: dict[str, dict[str, str]] = {}
        self._batch_actions: dict[str, tuple[AcceptedAction, ...]] = {}
        self._batch_identity: dict[str, RunRef] = {}
        self._wait_emitted: set[str] = set()
        self._adopted_original_actions: dict[str, dict[str, Any]] = {}
        self._consumed_original: set[str] = set()
        self._deferred_receipts: dict[str, Any] = {}
        self._loaded_pending_references: bool = False

    @property
    def store(self) -> SqlDurableStore:
        """The durable store backing this gateway's governance facts."""
        return self._store

    @property
    def lease(self) -> LeaseHandle:
        """This worker's live dispatch lease handle."""
        return self._lease

    # --- proposal governance -----------------------------------------------------------

    async def register_batch(self, proposals: list[ToolProposal]) -> str:
        """Validate, authorize and commit the whole proposal batch.

        Invalid arguments never commit and never dispatch. Denied proposals
        never commit. Everything else commits as one accepted decision —
        idempotent per turn — and becomes the only dispatch authority for
        this turn's calls. An approval-needed action commits the batch and
        pauses BEFORE any dispatch, releasing the worker (plan §6.4).
        """
        step_id = self._decision_step_id(proposals)
        valid: list[ToolProposal] = []
        adoption_mode = self._adopt_original_run is not None
        for proposal in proposals:
            # P0: a successor worker first tries to adopt the proposal into a
            # validated pending ORIGINAL action reference — matched by durable
            # content (tool + arguments digest), never by harness call ids.
            adopted = await self._match_pending_original(proposal)
            if adopted is not None:
                self._refs[proposal.call_id] = adopted
                continue
            if adoption_mode:
                # A recovery successor only replays pending original actions.
                # Ambiguous extras and changed arguments must not silently
                # register new actions (§6.6: 拒绝冲突参数和歧义).
                self._denied[proposal.call_id] = (
                    "proposal does not correspond to a pending original action; registration withheld during recovery"
                )
                continue
            problem = self._validate_arguments(proposal)
            if problem is not None:
                await self._audit_proposal_refusal(step_id, proposal, schema=True)
                self._invalid[proposal.call_id] = problem
                continue
            verdict = (
                "allow" if self._policy is None else await self._policy(proposal.name, proposal.arguments, step_id)
            )
            if verdict not in ("allow", "ask"):
                await self._audit_proposal_refusal(step_id, proposal, schema=False)
                self._denied[proposal.call_id] = f"tool {proposal.name!r} denied by platform policy; execution withheld"
                continue
            valid.append(proposal)
        if not valid:
            return step_id
        actions = tuple(self._accepted_action(step_id, proposal) for proposal in valid)
        record = AcceptedDecisionRecord(
            run_ref=self._run_ref,
            decision_step_id=step_id,
            input_refs=await self._decision_input_refs(step_id),
            accepted_output={
                "surface": "deepagents",
                "turn_proposals": [self._action_view(action) for action in actions],
            },
            actions=actions,
        )
        try:
            stored = await self._decisions.commit(record, self._ownership)
        except DecisionStoreUnavailableError as exc:
            # Commit failed: no action of this batch may dispatch — fail
            # closed instead of executing ungoverned proposals.
            cause = exc.__cause__
            logger.warning(
                "harness decision commit failed: cause=%s",
                type(cause).__name__ if cause is not None else "none",
            )
            raise OutcomeUnknownBlockError(f"decision commit failed: {exc}") from exc
        # Publish dispatchable references only after their identity is durable.
        await self._sync_pending_references(self._run_ref, step_id, stored.actions)
        self._batch_actions[step_id] = stored.actions
        self._batch_locks.setdefault(step_id, asyncio.Lock())
        for proposal in valid:
            action_key = self._action_key(step_id, proposal)
            self._refs[proposal.call_id] = ActionExecutionRef(
                decision_step_id=step_id,
                action_key=action_key,
                execution_id=execution_id_for_action(self._run_ref, step_id, action_key),
            )
        return step_id

    async def _decision_input_refs(self, step_id: str) -> dict[str, Any]:
        return dict(self._input_refs)

    async def recover_pending_batch(self) -> dict[str, ActionExecutionRef]:
        """Restore the latest committed batch and persist its original action identities.

        A worker may have stopped just after committing the decision. The
        resulting handles become dispatchable after their original actions
        can be found by a successor even if it loses the checkpoint.
        """

        decisions = await asyncio.to_thread(self._decisions.list_run_sync, self._run_ref)
        for record in decisions:
            recovered: dict[str, ActionExecutionRef] = {}
            for action in record.actions:
                execution_id = execution_id_for_action(self._run_ref, record.decision_step_id, action.action_key)
                if action.origin_call_id:
                    ref = ActionExecutionRef(
                        decision_step_id=record.decision_step_id,
                        action_key=action.action_key,
                        execution_id=execution_id,
                    )
                    recovered.setdefault(action.origin_call_id, ref)
            if not recovered:
                continue
            await self._sync_pending_references(self._run_ref, record.decision_step_id, record.actions)
            self._refs.update(recovered)
            self._batch_actions[record.decision_step_id] = record.actions
            self._batch_locks.setdefault(record.decision_step_id, asyncio.Lock())
            return recovered
        return {}

    async def verified_withheld(self, ref: ActionExecutionRef) -> bool:
        """Verify a committed action completed as an explicit withholding before any ledger claim."""
        from hecate_durable.contracts.durable import ActionLedgerState
        from hecate_runtime.action_ledger import tool_arguments_digest

        recovery = await asyncio.to_thread(self._store.recovery, ref.execution_id)
        if recovery.state is not ActionLedgerState.NEVER_STARTED or recovery.pending_reconciliation:
            return False
        task = await asyncio.to_thread(self._store.get_task_state, self._task_ref)
        entry = ((task.extra or {}).get("harness_pending_actions") or {}).get(ref.execution_id) if task else None
        if not isinstance(entry, dict) or entry.get("status") != "withheld":
            return False
        stored = await asyncio.to_thread(self._decisions.lookup_sync, self._run_ref, ref.decision_step_id)
        if stored is None:
            return False
        action = next((action for action in stored.actions if action.action_key == ref.action_key), None)
        return action is not None and all(
            (
                entry.get("task_ref") == {"issuer": self._task_ref.issuer_domain, "id": self._task_ref.id},
                entry.get("run_ref") == self._run_ref.to_dict(),
                entry.get("workspace_id") == self._workspace_id,
                entry.get("decision_step_id") == ref.decision_step_id,
                entry.get("action_key") == ref.action_key,
                entry.get("execution_id") == ref.execution_id,
                execution_id_for_action(self._run_ref, ref.decision_step_id, ref.action_key) == ref.execution_id,
                entry.get("tool") == action.tool,
                entry.get("side_effect_class") == action.side_effect_class,
                entry.get("arguments_digest") == tool_arguments_digest(action.arguments),
            )
        )

    async def resolve(self, call_id: str) -> ActionExecutionRef | None:
        """Map a framework tool-call id to its committed action reference."""
        return self._refs.get(call_id)

    # --- original-action adoption (P0 rework) ------------------------------------------

    async def _validated_pending_references(self) -> dict[str, dict[str, Any]]:
        """Load and fully re-validate the task's durable pending references.

        Each reference must name THIS task, this tenant, a recomputable
        original execution id, an existing committed decision carrying the
        recorded arguments digest, and the run must be dispatchable under
        the current worker's live lease. Invalid references stop the
        recovery before any proposal can dispatch.
        """
        if self._loaded_pending_references:
            return self._adopted_original_actions
        if self._adopt_original_run is None or self._adopted_step is None:
            return {}
        record = await asyncio.to_thread(self._store.get_task_state, self._task_ref)
        extra = getattr(record, "extra", None) or {}
        pending = extra.get("harness_pending_actions")
        if not isinstance(pending, dict) or not pending:
            raise OutcomeUnknownBlockError("original-action recovery requires durable references")
        validated_actions = {}
        for execution_id, entry in pending.items():
            try:
                validated = await self._validate_reference(execution_id, entry)
            except Exception as exc:
                raise OutcomeUnknownBlockError(
                    "original-action recovery reference could not be validated", action_ref=execution_id
                ) from exc
            validated_actions[execution_id] = validated
        decisions = await asyncio.to_thread(self._decisions.list_run_sync, self._adopt_original_run)
        ordered_ids = (
            execution_id_for_action(self._adopt_original_run, decision.decision_step_id, action.action_key)
            for decision in reversed(decisions)
            for action in decision.actions
        )
        self._adopted_original_actions = {
            execution_id: validated_actions[execution_id]
            for execution_id in ordered_ids
            if execution_id in validated_actions
        }
        if self._adopted_original_actions.keys() != validated_actions.keys():
            raise OutcomeUnknownBlockError("original action commit order could not be verified")
        self._loaded_pending_references = True
        return self._adopted_original_actions

    async def _validate_reference(self, execution_id: str, entry: Any) -> dict[str, Any]:
        """Validate one original-action reference against durable authority."""

        if not isinstance(entry, dict):
            raise ValueError("pending reference is not an object")
        origin = entry.get("run_ref") or {}
        original_run = RunRef(issuer_domain=origin.get("issuer_domain", ""), run_id=origin.get("run_id", ""))
        if original_run != self._adopt_original_run:
            raise ValueError("reference names another original run")
        recorded_task = entry.get("task_ref") or {}
        if recorded_task.get("issuer") != self._task_ref.issuer_domain or recorded_task.get("id") != self._task_ref.id:
            raise ValueError("reference belongs to another task")
        if self._workspace_id is None or entry.get("workspace_id") != self._workspace_id:
            raise ValueError("reference belongs to another workspace")
        step_id = entry.get("decision_step_id")
        action_key = entry.get("action_key")
        if not isinstance(step_id, str) or not isinstance(action_key, str) or not step_id or not action_key:
            raise ValueError("reference is missing its decision step or action key")
        recomputed = execution_id_for_action(original_run, step_id, action_key)
        if recomputed != execution_id or entry.get("execution_id") != execution_id:
            raise ValueError("reference execution id does not recompute from the original identity")
        # Tenant/lease authority: the CURRENT worker must hold the task
        # dispatch lease under the CURRENT durable linkage, and the task row
        # must exist and belong to this tenant. Receipt reuse stays
        # read-only; only same-linkage dispatch goes through the fenced
        # accepted-action path.
        await asyncio.to_thread(self._decisions.validate_ownership, self._run_ref, self._ownership)
        stored = await asyncio.to_thread(self._decisions.lookup_sync, original_run, step_id)
        if stored is None:
            raise ValueError("original committed decision is missing")
        action = next((item for item in stored.actions if item.action_key == action_key), None)
        if action is None:
            raise ValueError("original action is absent from the committed decision")
        if action.tool != entry.get("tool") or action.side_effect_class != entry.get("side_effect_class"):
            raise ValueError("reference tool or side-effect class differs from the committed action")
        from hecate_runtime.action_ledger import tool_arguments_digest

        if tool_arguments_digest(action.arguments) != entry.get("arguments_digest"):
            raise ValueError("reference arguments digest differs from the committed action")
        return {
            "run_ref": original_run,
            "decision_step_id": step_id,
            "action_key": action_key,
            "execution_id": execution_id,
            "action": action,
            "record": stored,
            "entry": entry,
        }

    async def _match_pending_original(self, proposal: ToolProposal) -> ActionExecutionRef | None:
        """Match each proposal occurrence to a durable original action.

        Previously adopted actions keep their occurrence order even after
        an outcome changes. New matches prefer unresolved actions in the
        accepted decisions' original order. SDK call ids are audit hints.
        """
        from hecate_runtime.action_ledger import tool_arguments_digest

        pending = await self._validated_pending_references()
        arguments_digest = tool_arguments_digest(proposal.arguments)
        candidates = []
        for committed_order, (execution_id, validated) in enumerate(pending.items()):
            if execution_id in self._consumed_original:
                continue  # one-to-one: already bound to an earlier proposal in THIS generation
            action: AcceptedAction = validated["action"]
            if action.tool != proposal.name:
                continue
            if tool_arguments_digest(action.arguments) != arguments_digest:
                continue
            recovery = await asyncio.to_thread(self._store.recovery, execution_id)
            settled = recovery.last_outcome is not None and not recovery.pending_reconciliation
            occurrence = validated["entry"].get("adoption_order")
            if occurrence is not None and (type(occurrence) is not int or occurrence < 1):
                raise OutcomeUnknownBlockError("original action adoption order is invalid", action_ref=execution_id)
            preference = (1, int(settled), committed_order) if occurrence is None else (0, occurrence, committed_order)
            candidates.append((preference, execution_id, validated, recovery))
        if not candidates:
            return None
        _preference, execution_id, validated, recovery = min(candidates, key=lambda item: item[0])
        ref = ActionExecutionRef(
            decision_step_id=validated["decision_step_id"],
            action_key=validated["action_key"],
            execution_id=execution_id,
        )
        step_id = validated["decision_step_id"]
        await self._persist_adoption_binding(execution_id, proposal.call_id)
        self._consumed_original.add(execution_id)
        self._batch_actions[step_id] = validated["record"].actions
        self._batch_identity[step_id] = validated["run_ref"]
        self._batch_locks.setdefault(step_id, asyncio.Lock())
        if recovery.last_outcome is not None and recovery.last_outcome.outcome.value == "succeeded":
            self._deferred_receipts[execution_id] = recovery
        return ref

    async def _persist_adoption_binding(self, execution_id: str, call_id: str) -> None:
        """Persist a binding or refuse to make the proposal dispatchable."""
        record = await asyncio.to_thread(self._store.get_task_state, self._task_ref)
        pending = dict(((record.extra if record else None) or {}).get("harness_pending_actions") or {})
        entry = pending.get(execution_id)
        if record is None or not isinstance(entry, dict):
            raise OutcomeUnknownBlockError("original action reference is missing", action_ref=execution_id)
        previous = entry.get("bound_call_id")
        if previous is not None and previous != call_id:
            # A rebuilt SDK session proposes NEW call ids: the binding
            # transfers to the current generation. Only the task's live
            # dispatch lease can persist here (validated below), so a
            # superseded generation can neither steal the binding nor
            # dispatch — the transfer is the takeover, not a conflict.
            logger.info(
                "adoption binding for %s transfers from call %s to %s under the live lease",
                execution_id,
                previous,
                call_id,
            )
        occurrence = entry.get("adoption_order")
        if occurrence is None:
            occurrence = 1 + max(
                (
                    item["adoption_order"]
                    for item in pending.values()
                    if isinstance(item, dict) and type(item.get("adoption_order")) is int
                ),
                default=0,
            )
        pending[execution_id] = {**entry, "bound_call_id": call_id, "adoption_order": occurrence}
        try:
            await asyncio.to_thread(
                self._store.update_task_extra,
                self._task_ref,
                {"harness_pending_actions": pending},
                expected_revision=record.revision,
                lease=self._lease,
            )
        except Exception as exc:
            raise OutcomeUnknownBlockError(
                "original action could not be durably bound", action_ref=execution_id
            ) from exc

    # --- governed dispatch -------------------------------------------------------------

    async def execute(self, ref: ActionExecutionRef) -> ControlledActionResult:
        """Dispatch one committed action under the platform's order and lease.

        The first caller of a batch executes the whole remaining batch
        serially in the COMMITTED record order (the platform-determined
        order — plan §6.3 multi-tool requirements); concurrent callers of
        the same batch await that pass and read their action's recorded
        outcome, so no harness scheduling can reorder external effects.
        """
        lock = self._batch_locks.setdefault(ref.decision_step_id, asyncio.Lock())
        async with lock:
            if ref.decision_step_id not in self._batch_results:
                await self._run_batch(ref.decision_step_id)
        statuses = self._batch_statuses[ref.decision_step_id]
        contents = self._batch_results[ref.decision_step_id]
        status = statuses[ref.action_key]
        content = contents[ref.action_key]
        if status == "paused":
            raise HarnessPauseRequested(self._wait_payload(ref, content))
        if status == "stopped":
            raise OutcomeUnknownBlockError(content, action_ref=ref.execution_id)
        if status == "invalid":
            raise OutcomeUnknownBlockError(content, action_ref=ref.execution_id)
        identity = self._batch_identity.get(ref.decision_step_id, self._run_ref)
        if status == "succeeded" and identity != self._run_ref:
            action = next(
                action for action in self._batch_actions[ref.decision_step_id] if action.action_key == ref.action_key
            )
            # Defer receipt reads until execute() checks the current
            # authorization, including for cached replays: a current hard
            # denial (revocation, freeze, ban, ceiling) withholds the receipt.
            if (
                self._policy is None
                or await self._policy(action.tool, action.arguments, ref.decision_step_id) != "allow"
                or not await self._receipt_allowed(ref, action)
            ):
                return ControlledActionResult(
                    status="failed",
                    content="original receipt withheld by current platform policy",
                    ref=ref,
                )
            receipt_payload = await asyncio.to_thread(self._store.action_result, ref.execution_id, self._task_ref)
            content = self._render(receipt_payload if receipt_payload is not None else {"ok": True})
        return ControlledActionResult(
            status="failed" if status in ("failed", "withheld") else status,
            content=content,
            ref=ref,
        )

    async def _run_batch(self, step_id: str) -> None:
        """One serialized pass over the committed actions (ledger semantics)."""
        actions = self._batch_actions.get(step_id)
        if actions is None:
            record = await asyncio.to_thread(self._decisions.lookup_sync, self._run_ref, step_id)
            if record is None:
                raise OutcomeUnknownBlockError(f"committed decision {step_id!r} is missing")
            actions = record.actions
            self._batch_actions[step_id] = actions
        # Adopted (original-run) batches dispatch under the ORIGINAL stable
        # identity through the run-bound adopted executor; own batches use
        # this run's identity.
        identity = self._batch_identity.get(step_id, self._run_ref)
        step = self._adopted_step if step_id in self._batch_identity and self._adopted_step is not None else self._step
        # Adopted batches dispatch under the platform's CURRENT linkage.
        # A linkage naming this gateway's OWN run is the true-successor
        # takeover: the platform moved the task to this run and this
        # worker holds its live fence, so unresolved originals dispatch
        # through the adopted fence below. A linkage naming a THIRD run
        # keeps the B26 semantics — settled receipts reuse read-only
        # (B25); unresolved ones stay pending reconciliation and block —
        # never re-dispatched by a superseded run.
        linkage = await asyncio.to_thread(self._store.run_for_task, self._task_ref)
        cross_linkage = (
            identity != self._run_ref
            and linkage is not None
            and (linkage.issuer_domain != identity.issuer_domain or linkage.id != identity.run_id)
            and (linkage.issuer_domain != self._run_ref.issuer_domain or linkage.id != self._run_ref.run_id)
        )
        statuses: dict[str, str] = {}
        contents: dict[str, str] = {}
        for action in actions:
            call_id = action.origin_call_id
            if call_id in self._invalid:
                statuses[action.action_key] = "invalid"
                contents[action.action_key] = self._invalid[call_id]
                continue
            if call_id in self._denied:
                statuses[action.action_key] = "withheld"
                contents[action.action_key] = self._denied[call_id]
                continue
            execution_id = execution_id_for_action(identity, step_id, action.action_key)
            if cross_linkage:
                recovery = await asyncio.to_thread(self._store.recovery, execution_id)
                if recovery.last_outcome is not None and recovery.last_outcome.outcome.value == "succeeded":
                    # Defer receipt reads until execute() checks the
                    # current authorization, including for cached replays.
                    statuses[action.action_key] = "succeeded"
                    contents[action.action_key] = ""
                    continue
                statuses[action.action_key] = "stopped"
                contents[action.action_key] = (
                    "[pending reconciliation] original action belongs to a superseded durable run; "
                    f"execution_id={execution_id}"
                )
                break
            # The ledger arbitrates first: an action with a recorded outcome
            # (succeeded receipt, unknown outcome, failed) never re-consults
            # approval or policy — its dispatch decision was made when the
            # claim was taken, and recovery replays that decision.
            recovery = await asyncio.to_thread(self._store.recovery, execution_id)
            dispatch_context = {"session_id": self._log_session()}
            if recovery.last_outcome is None:
                # A recovered batch can reach dispatch without registering its proposals again.
                policy = "allow" if self._policy is None else await self._policy(action.tool, action.arguments, step_id)
                if policy not in ("allow", "ask"):
                    statuses[action.action_key] = "withheld"
                    contents[action.action_key] = f"tool {action.tool!r} denied by current policy; execution withheld"
                    continue
                # M2-T3 fixed order: the host's authoritative pre-approval
                # evaluation (hard deny, ceiling, parameters and provenance,
                # sandbox feasibility) runs before a human is asked and before
                # any durable approval is consumed. A refusal withholds the
                # action (zero asks, zero consumption, zero dispatch); a
                # governed outcome skips the approval entirely and the
                # dispatch below reaches the authoritative boundary, which
                # records that outcome with no approval.
                pre_approval, refusal = await self._pre_approval(
                    ActionExecutionRef(step_id, action.action_key, execution_id), action
                )
                if pre_approval == "withheld":
                    statuses[action.action_key] = "withheld"
                    contents[action.action_key] = (
                        refusal or f"tool {action.tool!r} refused before approval; execution withheld"
                    )
                    continue
                if pre_approval != "governed":
                    if pre_approval == "ask":
                        policy = "ask"
                    if policy == "ask" and self._approval_gate is None:
                        statuses[action.action_key] = "stopped"
                        contents[action.action_key] = f"tool {action.tool!r} requires a host approval gate"
                        break
                    verdict = await self._ledger_verdict(action, execution_id, identity)
                    has_approval = verdict is not None
                    if verdict is None:
                        if self._approval_gate is None:
                            verdict = "approved"
                        else:
                            verdict = await self._approval_gate(
                                {
                                    **self._action_view(action),
                                    "arguments": dict(action.arguments),
                                    "policy": policy,
                                    "decision_step_id": step_id,
                                    "execution_id": execution_id,
                                }
                            )
                            if verdict in ("approved", "denied"):
                                await self._persist_approval_verdict(action, execution_id, verdict, identity)
                                verdict = await self._ledger_verdict(action, execution_id, identity)
                                has_approval = True
                    if verdict == "pending":
                        wait = self._wait_payload(
                            ActionExecutionRef(step_id, action.action_key, execution_id), "waiting for approval"
                        )
                        if self._record_wait is None:
                            statuses[action.action_key] = "stopped"
                            contents[action.action_key] = "host approval wait recorder is unavailable"
                            break
                        if action.action_key not in self._wait_emitted:
                            await self._record_wait(wait)
                            self._wait_emitted.add(action.action_key)
                        statuses[action.action_key] = "paused"
                        contents[action.action_key] = wait["reason"]
                        break
                    if verdict == "denied":
                        statuses[action.action_key] = "withheld"
                        contents[action.action_key] = f"tool {action.tool!r} approval denied; execution withheld"
                        continue
                    if verdict != "approved":
                        statuses[action.action_key] = "stopped"
                        contents[action.action_key] = "host approval gate returned an invalid verdict"
                        break
                    # Consumption boundary: bind the ledger judgment to THIS
                    # invocation (stable per original execution id) so a retry of
                    # the same action reuses the original consumed decision while
                    # no other action can borrow it.
                    if has_approval:
                        await self._consume_approval_verdict(action, execution_id, identity)
                        if policy == "ask":
                            ref = await self._dispatch_approval_ref(execution_id)
                            if ref:
                                dispatch_context["approval_ref"] = ref
            try:
                outcome = await step.dispatch(
                    run_ref=identity,
                    decision_step_id=step_id,
                    action_key=action.action_key,
                    ownership=self._ownership,
                    execution_context=dispatch_context,
                )
            except DecisionStoreUnavailableError as exc:
                statuses[action.action_key] = "stopped"
                contents[action.action_key] = f"recovery basis unavailable: {exc}"
                break
            status, content = self._render_outcome(action, outcome)
            statuses[action.action_key] = status
            contents[action.action_key] = content
            if status in ("stopped", "paused", "failed"):
                break
        # Actions the pass never reached stay explicitly undelivered: their
        # callers must also stop/pause instead of observing a fake success.
        for action in actions:
            statuses.setdefault(action.action_key, "stopped")
            contents.setdefault(
                action.action_key,
                "action not dispatched: an earlier action in the committed order did not complete",
            )
        self._batch_statuses[step_id] = statuses
        self._batch_results[step_id] = contents
        await self._sync_pending_references(identity, step_id, actions, statuses)

    async def _sync_pending_references(
        self,
        identity: RunRef,
        step_id: str,
        actions: tuple[AcceptedAction, ...],
        statuses: dict[str, str] | None = None,
    ) -> None:
        """Mirror action identities into the task's durable reference set.

        P0: written BEFORE the first possible side effect (at registration,
        every action is ``committed``) and re-written after the dispatch
        pass with each action's outcome. Settled actions KEEP their
        references — a successor run reuses confirmed receipts and keeps
        unresolved ones pending reconciliation; nothing is ever removed.
        """
        from hecate_runtime.action_ledger import tool_arguments_digest

        record = await asyncio.to_thread(self._store.get_task_state, self._task_ref)
        extra = dict(getattr(record, "extra", None) or {})
        pending = dict(extra.get("harness_pending_actions") or {})
        for action in actions:
            execution_id = execution_id_for_action(identity, step_id, action.action_key)
            if statuses is None and execution_id in pending:
                continue
            status = (statuses or {}).get(action.action_key, "committed")
            existing = pending.get(execution_id)
            existing = existing if isinstance(existing, dict) else {}
            pending[execution_id] = {
                # Durable annotations owned by other paths (the adoption
                # binding marker) survive every status sync — only the
                # reference's own fields are re-written here.
                **existing,
                "run_ref": identity.to_dict(),
                "task_ref": {"issuer": self._task_ref.issuer_domain, "id": self._task_ref.id},
                "workspace_id": self._workspace_id,
                "decision_step_id": step_id,
                "action_key": action.action_key,
                "execution_id": execution_id,
                "tool": action.tool,
                "arguments_digest": tool_arguments_digest(action.arguments),
                "side_effect_class": action.side_effect_class,
                "status": status,
            }
        if pending == extra.get("harness_pending_actions"):
            return
        try:
            await asyncio.to_thread(
                self._store.update_task_extra,
                self._task_ref,
                {"harness_pending_actions": pending},
                expected_revision=record.revision if record else None,
                lease=self._lease,
            )
        except Exception as exc:  # noqa: BLE001 — a failed reference sync must not fake success
            logger.warning("pending original-action reference sync failed for task %s: %s", self._task_ref.id, exc)
            raise OutcomeUnknownBlockError(f"pending action reference could not be persisted: {exc}") from exc

    # --- helpers -----------------------------------------------------------------------

    async def _audit_proposal_refusal(self, step_id: str, proposal: ToolProposal, *, schema: bool) -> None:
        """Record an action refused before it can enter the committed batch."""

    async def _pre_approval(self, ref: ActionExecutionRef, action: AcceptedAction) -> tuple[str, str | None]:
        """The host's pre-approval verdict for one not-yet-dispatched action.

        ``("pass", None)`` preserves the gate policy, ``("ask", None)`` requires
        the approval gate, and ``("governed", None)``
        skips approval and dispatches so the authoritative boundary settles
        a governed outcome; ``("withheld", reason)`` stops the action with
        zero asks, zero consumption and zero dispatch. The base gateway has
        no host evaluation; the platform gateway overrides this with the
        boundary's authoritative preflight.
        """
        return "pass", None

    async def _receipt_allowed(self, ref: ActionExecutionRef, action: AcceptedAction) -> bool:
        """Whether a settled receipt of this action may still be released on recovery.

        Settled receipts replay read-only; only a current hard denial
        (revocation, freeze, enterprise ban or ceiling) withholds them.
        """
        return True

    async def _dispatch_approval_ref(self, execution_id: str) -> str | None:
        """Return a host authority reference for this locally approved execution."""
        return None

    def _approval_ref(self, execution_id: str, identity: RunRef | None = None) -> str:
        """The approval-ledger key for one governed action.

        Adopted (original-run) actions key their approvals by the action's
        OWN run — the operator judges the original action, so a successor
        run must read and consume that same entry, never mint a new one
        under its own run id.
        """
        run = identity or self._run_ref
        return f"harness:{run.issuer_domain}:{run.run_id}:{execution_id}"

    async def _ledger_verdict(
        self, action: AcceptedAction, execution_id: str, identity: RunRef | None = None
    ) -> str | None:
        """Read a durable decision only for the action bound by its original wait."""
        from hecate_runtime.action_ledger import tool_arguments_digest

        try:
            record = await asyncio.to_thread(
                self._store.read_local_approval, self._approval_ref(execution_id, identity)
            )
        except Exception as exc:
            raise OutcomeUnknownBlockError("approval ledger is unavailable", action_ref=execution_id) from exc
        if record is None:
            return None
        if (
            record.get("tool_name") != action.tool
            or record.get("arguments_digest") != tool_arguments_digest(action.arguments)
            or record.get("task_ref") != f"{self._task_ref.issuer_domain}:{self._task_ref.id}"
        ):
            raise OutcomeUnknownBlockError("approval does not match the committed action", action_ref=execution_id)
        if record.get("revoked"):
            return "denied"
        expires_at = record.get("expires_at")
        if expires_at is not None:
            try:
                expires = datetime.fromisoformat(expires_at)
                if expires.tzinfo is None or expires <= datetime.now(UTC):
                    return "denied"
            except (TypeError, ValueError):
                return "denied"
        judgment = str(record.get("judgment") or "")
        return judgment if judgment in ("approved", "denied") else "denied"

    async def _persist_approval_verdict(
        self, action: AcceptedAction, execution_id: str, verdict: str, identity: RunRef | None = None
    ) -> None:
        """Persist an explicit terminal decision before dispatch may proceed."""
        from hecate_runtime.action_ledger import tool_arguments_digest

        try:
            await asyncio.to_thread(
                self._store.record_local_approval,
                self._approval_ref(execution_id, identity),
                tool_name=action.tool,
                arguments_digest=tool_arguments_digest(action.arguments),
                judgment=verdict,
                decided_by=self._holder,
                task_ref=f"{self._task_ref.issuer_domain}:{self._task_ref.id}",
            )
        except Exception as exc:
            raise OutcomeUnknownBlockError("approval could not be recorded", action_ref=execution_id) from exc

    async def _consume_approval_verdict(
        self, action: AcceptedAction, execution_id: str, identity: RunRef | None = None
    ) -> None:
        """Require a live approval consumed by this original execution."""
        from hecate_runtime.action_ledger import tool_arguments_digest

        try:
            consumed = await asyncio.to_thread(
                self._store.consume_local_approval,
                self._approval_ref(execution_id, identity),
                task_ref=self._task_ref,
                tool_name=action.tool,
                arguments_digest=tool_arguments_digest(action.arguments),
                consumed_by=execution_id,
                lease=self._lease,
            )
        except Exception as exc:
            raise OutcomeUnknownBlockError("approval could not be consumed", action_ref=execution_id) from exc
        if not consumed:
            raise OutcomeUnknownBlockError("approval is unavailable for this invocation", action_ref=execution_id)

    def _render_outcome(self, action: AcceptedAction, outcome: AcceptedActionOutcome) -> tuple[str, str]:
        """Map one ledger-backed outcome to (gateway status, model text)."""
        if outcome.status == "succeeded":
            return "succeeded", self._render(outcome.result if outcome.result is not None else {"ok": True})
        if outcome.status == "failed":
            return "failed", self._render(outcome.result if outcome.result is not None else {"ok": False})
        if outcome.status == "stopped":
            reason = outcome.stop_reason or "stopped"
            if reason in ("lease_expired", "stale_ownership", "lease_lost"):
                raise ExecutionLeaseLostError(f"{reason}: {outcome.stop_detail or ''}".strip())
            return "stopped", f"[needs review] {reason}: {outcome.stop_detail or ''}"
        # Withheld: policy/approval denials return to the model as controlled
        # errors; the ledger's recovery vocabulary (needs review / conflict /
        # reconciliation required) is a STOP — the chain must not continue.
        text = self._render(outcome.result if outcome.result is not None else {"status": "withheld"})
        if any(
            marker in text for marker in ("[needs review]", "[conflict]", "[reconciliation required]", "[withheld]")
        ):
            return "stopped", text
        return "withheld", text

    def _validate_arguments(self, proposal: ToolProposal) -> str | None:
        """Schema-check a proposal; invalid arguments never commit and never dispatch."""
        schema = self._tool_schemas.get(proposal.name)
        if schema is None:
            return None
        import jsonschema
        from referencing import Registry

        bounded = dict(schema)
        bounded.setdefault("additionalProperties", False)
        try:
            jsonschema.validate(instance=proposal.arguments, schema=bounded, registry=Registry())
        except jsonschema.ValidationError as error:
            return f"invalid arguments for tool {proposal.name!r}: {error.message}"
        return None

    def _accepted_action(self, step_id: str, proposal: ToolProposal) -> AcceptedAction:
        return AcceptedAction(
            action_key=self._action_key(step_id, proposal),
            tool=proposal.name,
            arguments=dict(proposal.arguments),
            side_effect_class=self._tool_side_effects.get(proposal.name, "unknown"),
            origin_call_id=proposal.call_id,
        )

    def _action_key(self, step_id: str, proposal: ToolProposal) -> str:
        identity = {
            "run": self._run_ref.to_dict(),
            "step": step_id,
            "call_id": proposal.call_id,
            "tool": proposal.name,
            "arguments": proposal.arguments,
        }
        return "act-" + uuid.uuid5(uuid.NAMESPACE_URL, canonical_json(identity)).hex[:24]

    def _decision_step_id(self, proposals: list[ToolProposal]) -> str:
        identity = {
            "run": self._run_ref.to_dict(),
            "proposals": [{"call_id": p.call_id, "name": p.name, "arguments": p.arguments} for p in proposals],
        }
        return "turn-" + uuid.uuid5(uuid.NAMESPACE_URL, canonical_json(identity)).hex[:16]

    def _action_view(self, action: AcceptedAction) -> dict[str, Any]:
        from hecate_runtime.action_ledger import tool_arguments_digest

        return {
            "action_key": action.action_key,
            "tool": action.tool,
            "arguments_digest": tool_arguments_digest(action.arguments),
            "side_effect_class": action.side_effect_class,
        }

    def _wait_payload(self, ref: ActionExecutionRef, reason: str) -> dict[str, Any]:
        from hecate_runtime.action_ledger import tool_arguments_digest

        return {
            "wait_kind": "approval",
            "decision_step_id": ref.decision_step_id,
            "action_key": ref.action_key,
            "execution_id": ref.execution_id,
            "thread_ref": self._run_ref.run_id,
            "run_ref": self._run_ref.to_dict(),
            "task_ref": {"issuer": self._task_ref.issuer_domain, "id": self._task_ref.id},
            "workspace_id": self._workspace_id,
            "arguments_digest": tool_arguments_digest(self._wait_arguments(ref)),
            "reason": reason,
        }

    def _wait_arguments(self, ref: ActionExecutionRef) -> dict[str, Any]:
        """The committed arguments of a referenced action (durable record)."""
        actions = self._batch_actions.get(ref.decision_step_id) or ()
        for action in actions:
            if action.action_key == ref.action_key:
                return action.arguments
        return {}

    def _log_session(self) -> str:
        """The run's stable ledger session namespace (cross-process)."""
        from hecate_runtime.accepted_action_step import session_key_for_run

        return session_key_for_run(self._run_ref)
