"""Runner governed action gateway for the Deep Agents harness (M2-T1d).

This is the standalone-runner assembly of the platform's governed action
contract (plan §6.3/§6.4): it turns same-turn harness tool proposals into
committed, platform-identified actions BEFORE any external side effect,
dispatches them through the runner's single business dispatch
(``ExecutionEngine._dispatch_tool``) over the existing accepted-decision and
action-ledger governance, and turns approval needs into durable waits.

The gateway is composed ONLY from the shared workspace packages (the
runner must run without the ``hecate`` application package):

- commit: ``SqlAcceptedDecisionStore`` (whole batch, one decision row,
  fenced by the task dispatch lease);
- dispatch: ``AcceptedActionStep`` over a runner-built ``ToolCallExecutor``
  (ledger resolve → claim → runner business dispatch → outcome), so
  completed actions replay their receipts and unknown outcomes stop the
  pass;
- identity: ``execution_id_for_action`` — stable across processes and
  successor runs, anchored to the ORIGINAL run's decision step and action
  key (plan §6.6 original-action references);
- successor adoption: when the durable task linkage moved to a successor
  run (managed wake), pending original-action references are matched by
  durable content (tool + arguments digest), fully re-validated and
  executed under the ORIGINAL stable identity through the adopted ledger
  hook — an unknown write is never re-dispatched under a fresh id;
- waits: the injected approval gate decides approved/denied/pending per
  action; ``pending`` becomes :class:`HarnessPauseRequested` AFTER the
  decision batch is committed, so a fresh worker can resume the same
  reasoning session and re-validate everything before the first dispatch;
- revocation/lease: the ledger hook validates the run/task binding and the
  live fence on every accepted dispatch — an expired lease cannot dispatch.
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
from hecate_durable.storage.lease import LeaseHandle, StaleFenceError
from hecate_durable.storage.store import SqlDurableStore
from hecate_runtime.accepted_action_step import (
    AcceptedActionOutcome,
    AcceptedActionStep,
    execution_id_for_action,
)
from hecate_runtime.accepted_decision import (
    FINAL_ANSWER_SCHEMA_VERSION,
    AcceptedAction,
    AcceptedDecisionRecord,
    DecisionOwnership,
    DecisionStoreUnavailableError,
    DecisionValidationError,
    RunRef,
    StaleDecisionFenceError,
    canonical_json,
)
from hecate_runtime.action_ledger import tool_arguments_digest
from hecate_runtime.errors import ExecutionStoppedError
from hecate_runtime.tool_call_executor import ToolCallExecutor
from hecate_runtime.tool_side_effects import SideEffectClass

logger = logging.getLogger(__name__)

PolicyDecision = str  # "allow" | "deny" | "ask"
GateDecision = str  # "approved" | "denied" | "pending"

PolicyCallback = Callable[[str, dict[str, Any], str], Awaitable[PolicyDecision]]
"""Async ``(tool, arguments, execution_id) -> allow/deny/ask`` (host audit trail)."""

ApprovalGate = Callable[[dict[str, Any]], Awaitable[GateDecision]]
"""Async ``(action_view) -> approved/denied/pending`` consulted on every dispatch."""

WaitRecorder = Callable[[dict[str, Any]], Awaitable[None]]
"""Async host hook recording the durable wait request before the pause."""

ResultRenderer = Callable[[Any], str]
"""Host desensitizer turning a business result into model-visible text."""


def _default_render(result: Any) -> str:
    if isinstance(result, str):
        return result
    try:
        return json.dumps(result, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(result)


_SKILL_RECEIPT_WITHHELD = "protected Skill result is unavailable for release"


class _GatewayBusinessPort:
    """``tool_execute``-shaped adapter over the engine's governed dispatch.

    The gateway's executor routes every accepted action through the
    runner's single business tool exit (``ExecutionEngine._dispatch_tool``)
    with the accepted action's context: the invocation identity travels
    with the dispatch, the ledger hook was already bound at the executor,
    and park-worthy statuses surface as control-flow exceptions instead of
    ordinary results. The span surface is a no-op like the controller's
    model port (the runner carries no tracing backend).
    """

    def __init__(self, engine: Any, state: Any, origin: RunRef) -> None:
        self._engine = engine
        self._state = state
        self._origin = BackendRef(RefKind.RUN, origin.issuer_domain, origin.run_id)

    async def create_span(self, name: str, parent_id: Any = None, attributes: dict | None = None) -> Any:  # noqa: ARG002
        """No-op tracing surface the executor's span protocol requires."""
        return None

    async def end_span(self, span_id: Any, output_data: dict | None = None, usage: dict | None = None) -> None:  # noqa: ARG002
        return None

    async def tool_execute_sandbox(self, name: str, args: dict[str, Any], context: dict[str, Any] | None = None) -> Any:
        """Forward managed Skill actions to the platform Sandbox."""
        from .skill_dispatch import MANAGED_SKILL_TOOL

        if name == MANAGED_SKILL_TOOL:
            return await self.tool_execute(name, args, context)
        raise RuntimeError("sandboxed tool execution is not supported on the runner host")

    async def tool_execute(self, name: str, args: dict[str, Any], context: dict[str, Any] | None = None) -> Any:
        from .deepagents import OFFLOAD_READ_TOOL
        from .skill_dispatch import MANAGED_SKILL_SUCCEEDED_WITHHELD, MANAGED_SKILL_TOOL

        if name == MANAGED_SKILL_TOOL and context is not None:
            context = {**context, "_runner_skill_origin": self._origin}
        try:
            outcome = await self._engine._dispatch_tool(self._state, name, dict(args or {}), accepted_context=context)
        except (ExecutionLeaseLostError, StaleFenceError) as exc:
            self._engine._mark_dispatch_lease_lost(self._state)
            raise ExecutionStoppedError("lease_lost", "action dispatch lost its lease") from exc
        status = str(outcome.get("status") or "")
        if status == "awaiting_approval":
            # The gateway checks approvals before claiming the action. If
            # policy changes before the actual tool boundary, the claim
            # already exists and cannot be safely re-armed as a new wait.
            self._state.wait_request = None
            self._state.needs_reconciliation = True
            raise TimeoutError("approval changed after the action was claimed")
        if status == "input_required":
            # The business interaction completed with a KNOWN result (the
            # input request; no side effect per the contract). The executor
            # records it, the turn completes, and the run parks at the
            # boundary — the wake's provided input rides the next turn.
            return {"status": "input_required", "detail": outcome}
        if name == MANAGED_SKILL_TOOL and status == MANAGED_SKILL_SUCCEEDED_WITHHELD:
            # The accepted action executor settles a successful business
            # return. The gateway stops before rendering its withheld receipt.
            return outcome
        if status != "ok":
            detail = str(outcome.get("detail") or f"business tool returned {status}")
            if status in {"unknown", "needs_review", "reconciliation_required", "store_unavailable", "output_invalid"}:
                self._state.needs_reconciliation = True
                raise TimeoutError(detail)
            raise RuntimeError(detail)
        return outcome["result"] if name == OFFLOAD_READ_TOOL else outcome


class RunnerGovernedActionGateway:
    """Govern one runner run's tool proposals through durable facts.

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
        state: Any,
        engine: Any,
        decision_store: SqlAcceptedDecisionStore | None = None,
        policy: PolicyCallback | None = None,
        approval_gate: ApprovalGate | None = None,
        record_wait: WaitRecorder | None = None,
        tool_side_effects: dict[str, str] | None = None,
        tool_schemas: dict[str, dict[str, Any]] | None = None,
        input_refs: dict[str, Any] | None = None,
        render_result: ResultRenderer | None = None,
        workspace_id: str | None = None,
        adopt_original_runs: tuple[RunRef, ...] | None = None,
        dispatch_approval_refs: bool = False,
    ) -> None:
        """Bind the gateway to one run's durable facts and lease.

        Args:
            store: Durable store backing decisions, ledger and events.
            task_ref: Durable task reference (the local Task association).
            run_ref: Runtime run identity — the ANCHOR of every action's
                stable execution id. Successor runs reuse the original
                run's identity through ``adopt_original_run``.
            holder: Lease holder name (dispatch worker identity).
            lease: Live task dispatch lease (fencing).
            state: The engine's ``RunState`` for this run (dispatch
                evidence, wait requests, reconciliation flags).
            engine: The owning ``ExecutionEngine`` (business dispatch).
            decision_store: Optional override (defaults to the store's).
            policy: Authorization callback; ``None`` allows (host-owned
                authorization already happened upstream).
            approval_gate: Approval verdict callback, required when policy
                asks.
            record_wait: Durable wait recorder, required when approval is
                pending.
            tool_side_effects: Per-tool side-effect classification.
            tool_schemas: Per-tool JSON schemas for pre-commit validation.
            input_refs: Frozen input references recorded with each decision.
            render_result: Business-result desensitizer for model text.
            workspace_id: Tenant scope of this worker; an original-action
                reference recorded under a different workspace is refused.
            adopt_original_run: When set, this gateway is a SUCCESSOR over
                the named original run: pending original-action references
                are matched, validated and executed under the original
                stable identity.
            dispatch_approval_refs: When True, the consumed approval basis
                rides the dispatch context as ``approval_ref`` so the
                engine's business boundary accepts the governed verdict
                instead of re-parking.
        """
        self._store = store
        self._task_ref = task_ref
        self._run_ref = run_ref
        self._holder = holder
        self._lease = lease
        self._state = state
        self._engine = engine
        self._decisions = decision_store or SqlAcceptedDecisionStore(store)
        self._policy = policy
        self._approval_gate = approval_gate
        self._record_wait = record_wait
        self._tool_side_effects = dict(tool_side_effects or {})
        self._tool_schemas = dict(tool_schemas or {})
        self._input_refs = dict(input_refs or {})
        self._render = render_result or _default_render
        self._workspace_id = workspace_id
        self._dispatch_approval_refs = dispatch_approval_refs
        self._ownership = DecisionOwnership(lease_key=lease.lease_key, fence_token=lease.fencing_token, holder=holder)
        self._hook = SqlActionLedgerHook(
            store,
            task_ref=task_ref,
            run_ref=BackendRef(RefKind.RUN, run_ref.issuer_domain, run_ref.run_id),
            holder=holder,
            lease=lease,
        )
        self._executor = ToolCallExecutor(
            port=_GatewayBusinessPort(engine, state, run_ref),
            action_hook=self._hook,
            tool_side_effects={name: SideEffectClass(effect) for name, effect in self._tool_side_effects.items()},
        )
        self._step = AcceptedActionStep(self._decisions, self._executor)
        # Successor-run adoption: dedicated identity pairs bound to EACH
        # original run the task's pending references name — consecutive
        # managed wakes leave references across several runs, and every
        # one of them dispatches under its own original stable identity.
        self._adopted_steps: dict[RunRef, AcceptedActionStep] = {}
        self._adopt_original_runs: tuple[RunRef, ...] = tuple(adopt_original_runs or ())
        for original_run in self._adopt_original_runs:
            adopted_hook = SqlAdoptedActionLedgerHook(
                store,
                task_ref=task_ref,
                run_ref=BackendRef(RefKind.RUN, original_run.issuer_domain, original_run.run_id),
                successor_run=run_ref,
                workspace_id=workspace_id,
                holder=holder,
                lease=lease,
            )
            adopted_executor = ToolCallExecutor(
                port=_GatewayBusinessPort(engine, state, original_run),
                action_hook=adopted_hook,
                tool_side_effects={name: SideEffectClass(effect) for name, effect in self._tool_side_effects.items()},
            )
            self._adopted_steps[original_run] = AcceptedActionStep(self._decisions, adopted_executor)
        self._refs: dict[str, ActionExecutionRef] = {}
        self._denied: dict[str, str] = {}
        self._invalid: dict[str, str] = {}
        self._batch_locks: dict[str, asyncio.Lock] = {}
        self._batch_results: dict[str, dict[str, str]] = {}
        self._batch_statuses: dict[str, dict[str, str]] = {}
        self._batch_actions: dict[str, tuple[AcceptedAction, ...]] = {}
        self._batch_identity: dict[str, RunRef] = {}
        # The action keys this worker generation may dispatch per batch:
        # own registrations dispatch the whole committed batch; adopted
        # batches dispatch ONLY the actions matched to this generation's
        # proposals — unmatched siblings stay pending for their own caller.
        self._batch_dispatchable: dict[str, set[str]] = {}
        # The run's committed decision count, refreshed whenever the
        # durable batch identity is computed (durable position input).
        self._committed_decision_count: int = 0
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

    async def commit_final_answer(self, text: str, acceptance_digest: str | None) -> AcceptedDecisionRecord:
        """Persist the final answer under the same Run and fence as its actions."""
        return await self._decisions.commit(
            AcceptedDecisionRecord(
                run_ref=self._run_ref,
                decision_step_id="deepagents-final-answer",
                input_refs={**self._input_refs, "acceptance_digest": acceptance_digest},
                accepted_output={"surface": "deepagents", "text": text},
                schema_version=FINAL_ANSWER_SCHEMA_VERSION,
            ),
            self._ownership,
        )

    # --- proposal governance -----------------------------------------------------------

    async def register_batch(self, proposals: list[ToolProposal]) -> str:
        """Validate, authorize and commit the whole proposal batch.

        Invalid arguments never commit and never dispatch. Denied proposals
        never commit. Everything else commits as one accepted decision —
        idempotent per turn — and becomes the only dispatch authority for
        this turn's calls. An approval-needed action commits the batch and
        pauses BEFORE any dispatch, releasing the worker (plan §6.4).

        New model proposals use the next durable decision position.
        Checkpointed tool calls recover their committed references via
        ``recover_pending_batch``.
        """
        step_id = await self._durable_step_for(proposals)
        valid: list[ToolProposal] = []
        occurrences: dict[str, int] = {}
        counts: dict[tuple[str, str], int] = {}
        for proposal in proposals:
            # A successor worker first tries to adopt the proposal into a
            # validated pending ORIGINAL action reference — matched by durable
            # content (tool + arguments digest), never by harness call ids.
            if await self._pending_originals_remain():
                adopted = await self._match_pending_original(proposal)
                if adopted is not None:
                    self._refs[proposal.call_id] = adopted
                    continue
                # Unmatched proposals stay withheld while unresolved
                # original actions remain (§6.6: reject conflicting
                # arguments and ambiguity during recovery).
                self._denied[proposal.call_id] = (
                    "proposal does not correspond to a pending original action; registration withheld during recovery"
                )
                continue
            problem = self._validate_arguments(proposal)
            if problem is not None:
                self._invalid[proposal.call_id] = problem
                continue
            key = (proposal.name, tool_arguments_digest(proposal.arguments))
            occurrence = counts.get(key, 0)
            action_key = self._action_key(step_id, proposal, occurrence)
            execution_id = execution_id_for_action(self._run_ref, step_id, action_key)
            verdict = (
                "allow" if self._policy is None else await self._policy(proposal.name, proposal.arguments, execution_id)
            )
            if verdict not in ("allow", "ask"):
                self._denied[proposal.call_id] = f"tool {proposal.name!r} denied by runner policy; execution withheld"
                continue
            counts[key] = occurrence + 1
            occurrences[proposal.call_id] = occurrence
            valid.append(proposal)
        if not valid:
            return step_id
        actions = tuple(self._accepted_action(step_id, proposal, occurrences[proposal.call_id]) for proposal in valid)
        record = AcceptedDecisionRecord(
            run_ref=self._run_ref,
            decision_step_id=step_id,
            input_refs=dict(self._input_refs),
            accepted_output={
                "surface": "deepagents",
                "model_message_id": valid[0].message_id,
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
                "runner harness decision commit failed: cause=%s",
                type(cause).__name__ if cause is not None else "none",
            )
            raise OutcomeUnknownBlockError(f"decision commit failed: {exc}") from exc
        # Publish dispatchable references only after their identity is durable.
        await self._sync_pending_references(self._run_ref, step_id, stored.actions)
        self._batch_actions[step_id] = stored.actions
        self._batch_locks.setdefault(step_id, asyncio.Lock())
        self._batch_dispatchable.setdefault(step_id, {action.action_key for action in stored.actions})
        for proposal in valid:
            action_key = self._action_key(step_id, proposal, occurrences[proposal.call_id])
            self._refs[proposal.call_id] = ActionExecutionRef(
                decision_step_id=step_id,
                action_key=action_key,
                execution_id=execution_id_for_action(self._run_ref, step_id, action_key),
            )
        return step_id

    async def recover_pending_batch(self) -> dict[str, ActionExecutionRef]:
        """Restore the latest committed batch and persist its original action identities.

        A worker may have stopped just after committing the decision. The
        resulting handles become dispatchable after their original actions
        can be found by a successor even if it loses the checkpoint.
        """

        recovered, _ = await self.recover_checkpoint_actions()
        return recovered

    async def recover_checkpoint_actions(self) -> tuple[dict[str, ActionExecutionRef], str | None]:
        """Restore the latest tool decision and its checkpointed model-message identity."""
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
            self._batch_dispatchable.setdefault(
                record.decision_step_id, {action.action_key for action in record.actions}
            )
            message_id = record.accepted_output.get("model_message_id")
            return recovered, message_id if isinstance(message_id, str) else None
        return {}, None

    async def resolve(self, call_id: str) -> ActionExecutionRef | None:
        """Map a framework tool-call id to its committed action reference."""
        return self._refs.get(call_id)

    # --- original-action adoption (successor runs) --------------------------------------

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
        if not self._adopt_original_runs or not self._adopted_steps:
            return {}
        record = await asyncio.to_thread(self._store.get_task_state, self._task_ref)
        extra = getattr(record, "extra", None) or {}
        pending = extra.get("harness_pending_actions")
        if not isinstance(pending, dict) or not pending:
            raise OutcomeUnknownBlockError("original-action recovery requires durable references")
        validated_actions = {}
        for execution_id, entry in pending.items():
            if isinstance(entry, dict) and entry.get("run_ref") == self._run_ref.to_dict():
                continue
            try:
                validated = await self._validate_reference(execution_id, entry)
            except Exception as exc:
                raise OutcomeUnknownBlockError(
                    "original-action recovery reference could not be validated", action_ref=execution_id
                ) from exc
            validated_actions[execution_id] = validated
        # Consecutive successor linkages leave references across SEVERAL
        # original runs: order the recoverable set per original run and
        # require every validated reference to appear in its own run's
        # committed decision order.
        ordered_ids: list[str] = []
        for original_run in self._adopt_original_runs:
            decisions = await asyncio.to_thread(self._decisions.list_run_sync, original_run)
            ordered_ids.extend(
                execution_id_for_action(original_run, decision.decision_step_id, action.action_key)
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
        if original_run not in self._adopt_original_runs:
            raise ValueError("reference names an original run outside this recovery")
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
        # Per-action adoption: this generation dispatches only the matched
        # action; unmatched siblings of the original batch stay pending for
        # a proposal that actually corresponds to them.
        self._batch_dispatchable.setdefault(step_id, set()).add(ref.action_key)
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
        """Dispatch one committed action under the runner's order and lease.

        The first caller of a batch executes the whole remaining batch
        serially in the COMMITTED record order (the platform-determined
        order — plan §6.3 multi-tool requirements); concurrent callers of
        the same batch await that pass and read their action's recorded
        outcome, so no harness scheduling can reorder external effects.
        """
        from hecate_deepagents.adapter import CancelRequestedError

        if self._state.cancel_requested:
            # Host cancellation: no further governed dispatch may run.
            raise CancelRequestedError("cancelled before governed dispatch")
        lock = self._batch_locks.setdefault(ref.decision_step_id, asyncio.Lock())
        async with lock:
            # Recheck ownership after any wait for a sibling action's batch.
            self._engine._renew_dispatch_lease(self._state)
            if ref.action_key not in self._batch_results.get(ref.decision_step_id, {}):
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
        from .skill_dispatch import MANAGED_SKILL_TOOL

        if status == "succeeded" and any(
            action.action_key == ref.action_key and action.tool == MANAGED_SKILL_TOOL
            for action in self._batch_actions[ref.decision_step_id]
        ):
            # A protected receipt is issued once to the live worker. It
            # never becomes a reusable entry in the batch result cache.
            live_content = self._state.live_skill_results.pop(ref.execution_id, None)
            self._engine._renew_dispatch_lease(self._state)
            if live_content is None or self._state.cancel_requested:
                raise OutcomeUnknownBlockError(_SKILL_RECEIPT_WITHHELD, action_ref=ref.execution_id)
            return ControlledActionResult(status="succeeded", content=live_content, ref=ref)
        identity = self._batch_identity.get(ref.decision_step_id, self._run_ref)
        if status == "succeeded" and identity != self._run_ref and ref.execution_id in self._deferred_receipts:
            action = next(
                action for action in self._batch_actions[ref.decision_step_id] if action.action_key == ref.action_key
            )
            if self._policy is None or await self._policy(action.tool, action.arguments, ref.execution_id) != "allow":
                return ControlledActionResult(
                    status="failed",
                    content="original receipt withheld by current runner policy",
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
        # this run's identity. Consecutive successor linkages may span
        # several original runs — each batch uses ITS OWN identity pair.
        identity = self._batch_identity.get(step_id, self._run_ref)
        step = self._step
        if step_id in self._batch_identity:
            adopted = self._adopted_steps.get(identity)
            if adopted is not None:
                step = adopted
            else:
                raise OutcomeUnknownBlockError(
                    f"original run {identity.issuer_domain}:{identity.run_id} is outside this recovery"
                )
        # Adopted batches dispatch under the runner's CURRENT linkage.
        # A linkage naming this gateway's OWN run is the true-successor
        # takeover: the platform moved the task to this run and this
        # worker holds its live fence, so unresolved originals dispatch
        # through the adopted fence below. A linkage naming a THIRD run
        # keeps settled receipts read-only; unresolved ones stay pending
        # reconciliation and block — never re-dispatched by a superseded
        # run.
        linkage = await asyncio.to_thread(self._store.run_for_task, self._task_ref)
        cross_linkage = (
            identity != self._run_ref
            and linkage is not None
            and (linkage.issuer_domain != identity.issuer_domain or linkage.id != identity.run_id)
            and (linkage.issuer_domain != self._run_ref.issuer_domain or linkage.id != self._run_ref.run_id)
        )
        statuses = dict(self._batch_statuses.get(step_id, {}))
        contents = dict(self._batch_results.get(step_id, {}))
        # This generation dispatches only the actions it actually owns:
        # the whole committed batch for own registrations and recovered
        # batches, only the MATCHED action for adopted ones. Unmatched
        # siblings of an original batch stay pending for a proposal that
        # corresponds to them — never dispatched as a side effect of
        # their sibling's adoption.
        dispatchable = self._batch_dispatchable.get(step_id)
        for action in actions:
            if action.action_key in statuses or (dispatchable is not None and action.action_key not in dispatchable):
                continue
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
            approval_basis: str | None = None
            if recovery.last_outcome is None:
                # A recovered batch can reach dispatch without registering
                # its proposals again.
                policy = (
                    "allow" if self._policy is None else await self._policy(action.tool, action.arguments, execution_id)
                )
                if policy not in ("allow", "ask"):
                    statuses[action.action_key] = "withheld"
                    contents[action.action_key] = f"tool {action.tool!r} denied by current policy; execution withheld"
                    continue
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
                                "policy": policy,
                                "arguments": dict(action.arguments),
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
                    approval_basis = self._approval_ref(execution_id, identity)
                    await self._consume_approval_verdict(action, execution_id, identity)
            try:
                outcome = await step.dispatch(
                    run_ref=identity,
                    decision_step_id=step_id,
                    action_key=action.action_key,
                    ownership=self._ownership,
                    execution_context={
                        "session_id": self._log_session(),
                        **({"approval_ref": approval_basis} if approval_basis is not None else {}),
                    },
                )
            except StaleDecisionFenceError as exc:
                self._engine._mark_dispatch_lease_lost(self._state)
                raise ExecutionLeaseLostError("action dispatch lost its lease") from exc
            except (DecisionStoreUnavailableError, DecisionValidationError) as exc:
                statuses[action.action_key] = "stopped"
                contents[action.action_key] = f"recovery basis could not be verified: {exc}"
                break
            status, content = self._render_outcome(action, outcome)
            if status != "succeeded":
                self._state.live_skill_results.pop(execution_id, None)
            if (
                outcome.is_input_request
                and status == "succeeded"
                and not await self._input_already_delivered(execution_id)
            ):
                # A KNOWN business outcome (the input request) that must
                # park the run: the wait carries the committed action's
                # real arguments and the business contract, so the wake's
                # supplement is delivered in order exactly once (§6.2).
                # A replayed input request whose wait the wake already
                # consumed does NOT pause again — its supplement is in the
                # checkpoint and the harness continues reasoning.
                wait = self._wait_payload(
                    ActionExecutionRef(step_id, action.action_key, execution_id), "waiting for provided input"
                )
                wait["wait_kind"] = "provide_input"
                wait["contract"] = self._input_contract_of(outcome)
                if self._record_wait is None:
                    statuses[action.action_key] = "stopped"
                    contents[action.action_key] = "host input wait recorder is unavailable"
                    break
                if action.action_key not in self._wait_emitted:
                    await self._record_wait(wait)
                    self._wait_emitted.add(action.action_key)
                statuses[action.action_key] = "paused"
                contents[action.action_key] = wait["reason"]
                break
            statuses[action.action_key] = status
            contents[action.action_key] = content
            if status in ("stopped", "paused", "failed"):
                break
        # Actions this generation owns but the pass never reached stay
        # explicitly undelivered: their callers must also stop/pause
        # instead of observing a fake success. Actions NOT owned by this
        # generation (unmatched adopted siblings) stay untouched.
        for action in actions:
            if dispatchable is not None and action.action_key not in dispatchable:
                continue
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

        Written BEFORE the first possible side effect (at registration,
        every action is ``committed``) and re-written after the dispatch
        pass with each action's outcome. Settled actions KEEP their
        references — a successor run reuses confirmed receipts and keeps
        unresolved ones pending reconciliation; nothing is ever removed.
        """
        record = await asyncio.to_thread(self._store.get_task_state, self._task_ref)
        extra = dict(getattr(record, "extra", None) or {})
        pending = dict(extra.get("harness_pending_actions") or {})
        for action in actions:
            execution_id = execution_id_for_action(identity, step_id, action.action_key)
            if statuses is None:
                if execution_id in pending:
                    continue
                status = "committed"
            else:
                if action.action_key not in statuses:
                    continue
                status = statuses[action.action_key]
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
            from .skill_dispatch import MANAGED_SKILL_TOOL

            if action.tool == MANAGED_SKILL_TOOL:
                if outcome.execution_id not in self._state.live_skill_results:
                    return "stopped", _SKILL_RECEIPT_WITHHELD
                return "succeeded", ""
            return "succeeded", self._render(outcome.result if outcome.result is not None else {"ok": True})
        if outcome.status == "failed":
            return "failed", self._render(outcome.result if outcome.result is not None else {"ok": False})
        if outcome.status == "stopped":
            reason = outcome.stop_reason or "stopped"
            if reason in ("lease_expired", "stale_ownership", "lease_lost"):
                self._engine._mark_dispatch_lease_lost(self._state)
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
        """Schema-check a proposal; invalid arguments never commit and never dispatch.

        The runner's admission-time pair (builtin schema + profile-declared
        schema) is the single validation authority — the same judgment the
        dispatch boundary applies, so a committed action can never fail
        dispatch on a stricter re-validation.
        """
        return self._engine._input_schema_violation(proposal.name, proposal.arguments)

    def _accepted_action(self, step_id: str, proposal: ToolProposal, occurrence: int) -> AcceptedAction:
        return AcceptedAction(
            action_key=self._action_key(step_id, proposal, occurrence),
            tool=proposal.name,
            arguments=dict(proposal.arguments),
            side_effect_class=self._tool_side_effects.get(proposal.name, "unknown"),
            origin_call_id=proposal.call_id,
        )

    def _action_key(self, step_id: str, proposal: ToolProposal, occurrence: int) -> str:
        """The durable action identity: run, batch, content and occurrence.

        The model's call id is deliberately absent — it is harness-ephemeral,
        so the SAME business action re-proposed by a regenerated session maps
        onto the same identity instead of minting a fresh execution id.
        """
        identity = {
            "run": self._run_ref.to_dict(),
            "step": step_id,
            "tool": proposal.name,
            "arguments": proposal.arguments,
            "occurrence": occurrence,
        }
        return "act-" + uuid.uuid5(uuid.NAMESPACE_URL, canonical_json(identity)).hex[:24]

    def _decision_step_id(self, proposals: list[ToolProposal]) -> str:
        """A durable decision identity for this content batch.

        The durable position distinguishes independent calls with identical
        tool names and arguments.
        """
        identity = {
            "run": self._run_ref.to_dict(),
            "signature": self._content_signature(proposals),
            "position": self._committed_decision_count,
        }
        return "turn-" + uuid.uuid5(uuid.NAMESPACE_URL, canonical_json(identity)).hex[:16]

    async def _durable_step_for(self, proposals: list[ToolProposal]) -> str:
        self._committed_decision_count = await asyncio.to_thread(
            self._store.count_accepted_decisions,
            BackendRef(RefKind.RUN, self._run_ref.issuer_domain, self._run_ref.run_id),
        )
        return self._decision_step_id(proposals)

    def _content_signature(self, proposals: list[ToolProposal]) -> str:
        """Canonical content signature of one proposal batch (no call ids)."""
        return canonical_json({"proposals": self._content_entries(proposals)})

    @staticmethod
    def _content_entries(proposals: list[ToolProposal]) -> list[dict[str, Any]]:
        counts: dict[tuple[str, str], int] = {}
        entries: list[dict[str, Any]] = []
        for proposal in proposals:
            digest = tool_arguments_digest(proposal.arguments)
            key = (proposal.name, digest)
            occurrence = counts.get(key, 0)
            counts[key] = occurrence + 1
            entries.append({"tool": proposal.name, "arguments_digest": digest, "occurrence": occurrence})
        return entries

    async def _pending_originals_remain(self) -> bool:
        """True while the successor still has unresolved original actions.

        Adoption mode only withholds NEW proposals while unresolved
        originals remain; once every pending original is consumed (or none
        was ever recorded), the successor commits new actions under its
        own durable identity.
        """
        if not self._adopt_original_runs:
            return False
        return await self.has_unsettled_originals(ignore_bound=True)

    async def has_unsettled_originals(self, *, ignore_bound: bool = False) -> bool:
        """Consult durable outcomes before continuing or accepting a final answer."""
        for execution_id in await self._validated_pending_references():
            if ignore_bound and execution_id in self._consumed_original:
                continue
            recovery = await asyncio.to_thread(self._store.recovery, execution_id)
            if recovery.last_outcome is None or recovery.pending_reconciliation:
                return True
        return False

    def _action_view(self, action: AcceptedAction) -> dict[str, Any]:
        return {
            "action_key": action.action_key,
            "tool": action.tool,
            "arguments_digest": tool_arguments_digest(action.arguments),
            "side_effect_class": action.side_effect_class,
        }

    def _wait_payload(self, ref: ActionExecutionRef, reason: str) -> dict[str, Any]:
        return {
            "wait_kind": "approval",
            "decision_step_id": ref.decision_step_id,
            "action_key": ref.action_key,
            "execution_id": ref.execution_id,
            "thread_ref": self._run_ref.run_id,
            "run_ref": self._run_ref.to_dict(),
            "task_ref": {"issuer": self._task_ref.issuer_domain, "id": self._task_ref.id},
            "workspace_id": self._workspace_id,
            "tool": self._wait_tool(ref),
            "arguments": self._wait_arguments(ref),
            "arguments_digest": tool_arguments_digest(self._wait_arguments(ref)),
            "reason": reason,
        }

    def _wait_tool(self, ref: ActionExecutionRef) -> str:
        """The committed tool name of a referenced action (durable record)."""
        actions = self._batch_actions.get(ref.decision_step_id) or ()
        for action in actions:
            if action.action_key == ref.action_key:
                return action.tool
        return ""

    async def _input_already_delivered(self, execution_id: str) -> bool:
        """True when THIS action's input wait was already consumed by a wake.

        The durable wait record is the authority: a consumed wait bound to
        the same invocation means the supplement entered the checkpoint on
        a previous generation — the replayed tool result flows back to the
        model instead of parking again.
        """
        if self._store is None:
            return False
        record = await asyncio.to_thread(self._store.get_task_state, self._task_ref)
        wait = (getattr(record, "extra", None) or {}).get("wait") or {}
        contract = wait.get("contract_ref") or {}
        return bool(wait.get("consumed")) and contract.get("invocation_id") == execution_id

    def _input_contract_of(self, outcome: AcceptedActionOutcome) -> dict[str, Any] | None:
        """The business contract of a recorded input request (durable fact)."""
        import json as _json

        result = outcome.result or {}
        inner = result.get("content") if isinstance(result, dict) else None
        if isinstance(inner, str):
            try:
                inner = _json.loads(inner)
            except ValueError:
                inner = None
        if isinstance(inner, dict) and isinstance(inner.get("contract"), dict):
            return inner["contract"]
        if isinstance(inner, dict) and isinstance(inner.get("detail"), dict):
            contract = inner["detail"].get("contract")
            if isinstance(contract, dict):
                return contract
        return None

    def _wait_arguments(self, ref: ActionExecutionRef) -> dict[str, Any]:
        """The committed arguments of a referenced action (durable record)."""
        actions = self._batch_actions.get(ref.decision_step_id) or ()
        for action in actions:
            if action.action_key == ref.action_key:
                return action.arguments
        return {}

    def _log_session(self) -> str:
        """The run's stable ledger session namespace (cross-process)."""
        return f"runner-deepagents:{self._run_ref.issuer_domain}:{self._run_ref.run_id}"
