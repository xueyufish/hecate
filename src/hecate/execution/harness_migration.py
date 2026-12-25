"""Platform harness run control: submit, resume, waits and terminal mapping.

The bridge between the durable ``DeepAgentsExecutionBackend`` and the
platform's business semantics (M2-T1c-3/4): one stable idempotency key per
platform run drives first execution AND every re-dispatch — the backend's
durable run record arbitrates resume (config freeze + lease claim), the
harness pause payloads map onto the platform's park signals (approval,
input supplement, timer, agent child), and the terminal maps onto the
delivery acceptance gate. The old controller path stays untouched for
historical bindings.

Wait envelopes surface through a gateway subclass: a tool's platform wait
envelope is recognized AFTER its ledger outcome settled (the accepted
action's stable execution id and arguments digest are known there), and
pauses the harness exactly like the T1b approval pause — the durable
receipt is already committed before the worker releases, so a resume
replays settled receipts instead of re-executing the action.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from hecate.contracts.execution.references import BackendRef
from hecate.execution.backend import RunState
from hecate.execution.deepagents_governed import DurableGovernedActionGateway

logger = logging.getLogger(__name__)

HARNESS_INPUT_WAIT_KIND = "input"
HARNESS_TIMER_WAIT_KIND = "timer"
HARNESS_CHILD_WAIT_KIND = "agent_child"
HARNESS_APPROVAL_WAIT_KIND = "approval"

BINDING_SNAPSHOT_KEY = "harness_binding"


async def persist_harness_binding(
    db: AsyncSession | None,
    run_id: str,
    workspace_id: Any,
    binding: Any,
    *,
    registry_session_factory: Any | None = None,
) -> None:
    """Freeze the harness binding onto the platform run snapshot.

    Written before submission, before any side effect: the run row's
    ``execution_snapshot["harness_binding"]`` is the durable association
    between the platform Run, the backend Run and the harness Thread. A
    write failure must not fake a binding — the caller treats a run whose
    snapshot lacks the binding as controller-bound (the explicit history
    compatibility rule), so a lost write converges to the original path
    instead of a half-migrated run.
    """
    from hecate.models.run import RunModel

    async def _write(session: AsyncSession) -> None:
        row = await session.get(RunModel, uuid.UUID(run_id))
        if row is None or row.deleted or row.workspace_id != workspace_id:
            raise ValueError(f"run {run_id} does not resolve in the workspace")
        snapshot = dict(row.execution_snapshot or {})
        if snapshot.get(BINDING_SNAPSHOT_KEY) is not None:
            return  # frozen binding is never rewritten
        snapshot[BINDING_SNAPSHOT_KEY] = binding.to_dict()
        row.execution_snapshot = snapshot
        await session.flush()

    try:
        if registry_session_factory is not None:
            async with registry_session_factory() as session, session.begin():
                await _write(session)
        elif db is not None:
            async with db.begin_nested():
                await _write(db)
        else:
            raise ValueError("no session available for the binding write")
    except Exception:
        logger.warning("harness binding persistence failed for run %s", run_id, exc_info=True)
        raise


async def load_harness_binding(
    db: AsyncSession | None,
    run_id: str,
    workspace_id: Any,
    *,
    registry_session_factory: Any | None = None,
) -> dict[str, Any] | None:
    """The run's frozen harness binding, or ``None`` when controller-bound."""
    from hecate.models.run import RunModel

    async def _read(session: AsyncSession) -> dict[str, Any] | None:
        row = await session.get(RunModel, uuid.UUID(run_id))
        if row is None or row.deleted or row.workspace_id != workspace_id:
            return None
        stored = (row.execution_snapshot or {}).get(BINDING_SNAPSHOT_KEY)
        return stored if isinstance(stored, dict) else None

    if registry_session_factory is not None:
        async with registry_session_factory() as session:
            return await _read(session)
    if db is None:
        return None
    return await _read(db)


class PlatformHarnessActionGateway(DurableGovernedActionGateway):
    """The T1b governed gateway plus the platform's wait envelopes.

    All governance, adoption, ledger and approval semantics are inherited
    unchanged; the outcome rendering additionally recognizes the explicit
    human-input request, the versioned timer-wait declaration and the
    agent-child delegation acceptance. Model text and ordinary tool
    results are never mistaken for waits — only the exact envelope shapes
    park a wait.

    ``acknowledged_execution_ids`` suppresses re-parking on settled
    requests whose wait was already consumed (the platform wake records
    the execution id in ``_input_wait_acknowledgements``): a replay
    renders the settled envelope as an ordinary tool result instead of
    parking the same wait twice.
    """

    def __init__(
        self,
        *args: Any,
        acknowledged_execution_ids: frozenset[str] | None = None,
        allow_timer_wait: bool = False,
        field_guard: Any | None = None,
        pre_approval_check: Any | None = None,
        preflight: Any | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._acknowledged_execution_ids = frozenset(acknowledged_execution_ids or ())
        self._allow_timer_wait = allow_timer_wait
        self._field_guard = field_guard
        # M2-T3: the boundary's authoritative pre-approval evaluation
        # (``PlatformGovernance.pre_approval_check`` / ``preflight``). It runs
        # before the approval gate and before any durable approval is
        # consumed, so no human is asked — and no approval is spent — for an
        # action any layer of the chain is going to refuse.
        self._pre_approval_check = pre_approval_check
        self._preflight = preflight
        self._provenance_adapter: Any | None = None
        self._provenance_thread_id: str | None = None
        self.provenance_refusal: dict[str, Any] | None = None

    def _hook_context(self, ref: Any) -> dict[str, Any]:
        from hecate_runtime.accepted_action_step import tool_call_id_for_action

        return {
            "invocation_id": ref.execution_id,
            "ledger_owned": True,
            "task_id": self._task_ref.id,
            "run_id": self._run_ref.run_id,
            "tool_policy_rules": self._tool_policy_rules,
            "tool_call_id": tool_call_id_for_action(self._run_ref, ref.decision_step_id, ref.action_key),
        }

    async def _audit_proposal_refusal(self, step_id: str, proposal: Any, *, schema: bool) -> None:
        """Record a frozen-schema or proposal-policy rejection without claiming an action."""
        if self._preflight is None:
            return
        from hecate_deepagents.tools import ActionExecutionRef
        from hecate_runtime.accepted_action_step import execution_id_for_action

        key = self._action_key(step_id, proposal)
        ref = ActionExecutionRef(step_id, key, execution_id_for_action(self._run_ref, step_id, key))
        flag = "proposal_schema_refused" if schema else "proposal_policy_refused"
        await self._preflight(proposal.name, dict(proposal.arguments), {**self._hook_context(ref), flag: True})

    async def _pre_approval(self, ref: Any, action: Any) -> tuple[str, str | None]:
        """Run the boundary's authoritative pre-approval evaluation for one action."""
        from hecate_deepagents.tools import OutcomeUnknownBlockError

        from hecate.core.composition.governance import GovernanceDeniedError

        if self._pre_approval_check is None:
            return "pass", None
        try:
            context = self._hook_context(ref)
            governed = await self._pre_approval_check(action.tool, dict(action.arguments), context)
        except GovernanceDeniedError as refused:
            # Zero asks, zero consumption, zero dispatch: the refusal is the
            # action's controlled outcome, exactly like a policy denial.
            return "withheld", refused.reason
        except Exception as exc:  # noqa: BLE001 — a failing evaluation never reaches approval
            raise OutcomeUnknownBlockError(
                f"pre-approval evaluation could not verify the action: {exc}", action_ref=ref.execution_id
            ) from exc
        if governed is not None:
            return "governed", None
        return ("ask" if context.get("governance_requires_approval") else "pass"), None

    async def _dispatch_approval_ref(self, execution_id: str) -> str | None:
        """Only a consumed platform wait for the same task and action may supply a binding."""
        state = await asyncio.to_thread(self._store.get_task_state, self._task_ref)
        wait = (state.extra or {}).get("wait") or {} if state else {}
        contract = wait.get("contract_ref") or {}
        if (
            wait.get("consumed") is True
            and contract.get("task_scope") == self._task_ref.id
            and contract.get("invocation_id") == execution_id
        ):
            ref = contract.get("approval_ref")
            if isinstance(ref, str) and ref:
                return ref
        return None

    async def _receipt_allowed(self, ref: Any, action: Any) -> bool:
        """Re-check the current hard denials before releasing a settled receipt."""
        if self._preflight is None:
            return True
        verdict = await self._preflight(action.tool, dict(action.arguments), self._hook_context(ref), receipt_only=True)
        return verdict.violation is None

    def bind_provenance_checkpoint(self, adapter: Any, thread_id: str) -> None:
        """Bind the host-owned checkpoint reader for this dispatch's protected decisions."""
        self._provenance_adapter = adapter
        self._provenance_thread_id = thread_id

    async def _decision_input_refs(self, step_id: str) -> dict[str, Any]:
        refs = await super()._decision_input_refs(step_id)
        if self._field_guard is None:
            return refs
        from hecate_deepagents.tools import OutcomeUnknownBlockError

        if self._provenance_adapter is None or self._provenance_thread_id is None:
            raise OutcomeUnknownBlockError("protected decision checkpoint is unavailable")
        try:
            return await self._field_guard.harness_decision_refs(
                step_id, refs, self._provenance_adapter, self._provenance_thread_id
            )
        except Exception as exc:
            logger.warning("harness provenance pins unavailable (%s)", type(exc).__name__)
            raise OutcomeUnknownBlockError("protected decision provenance cannot be verified") from exc

    async def execute(self, ref: Any) -> Any:
        """Execute the accepted action and record its governed source exposure."""
        result = await super().execute(ref)
        check_receipt = getattr(self._business_port, "authorize_tool_receipt", None)
        if self._field_guard is None and (result.status != "succeeded" or not callable(check_receipt)):
            return result
        action = next(item for item in self._batch_actions[ref.decision_step_id] if item.action_key == ref.action_key)
        if (
            result.status == "succeeded"
            and callable(check_receipt)
            and not await check_receipt(action.tool, dict(action.arguments), self._hook_context(ref))
        ):
            from hecate_deepagents.tools import ControlledActionResult

            result = ControlledActionResult(
                status="failed",
                content="Original action is settled. Original receipt withheld by current resource authorization.",
                ref=ref,
            )
        if self._field_guard is not None:
            from hecate_runtime.accepted_action_step import tool_call_id_for_action

            call_id = tool_call_id_for_action(self._run_ref, ref.decision_step_id, ref.action_key)
            await self._field_guard.observe_harness_read(
                ref.execution_id,
                action.tool,
                call_id,
                result.content if result.status == "succeeded" else None,
            )
        return result

    async def check_checkpoint_receipts(self) -> None:
        """Refuse restored model context when past tool results cannot be released."""
        from hecate_deepagents.tools import ActionExecutionRef, OutcomeUnknownBlockError
        from hecate_durable.contracts.references import BackendRef, RefKind
        from hecate_runtime.accepted_action_step import execution_id_for_action

        check_receipt = getattr(self._business_port, "authorize_tool_receipt", None)
        if not callable(check_receipt):
            return
        run_refs = [self._run_ref]
        if self._adopt_original_run is not None and self._adopt_original_run != self._run_ref:
            run_refs.append(self._adopt_original_run)
        for run_ref in run_refs:
            run = BackendRef(RefKind.RUN, run_ref.issuer_domain, run_ref.run_id)
            for decision in await asyncio.to_thread(self._store.list_accepted_actions, run):
                step = decision["decision_step_id"]
                for action in decision["actions"]:
                    key = action["action_key"]
                    execution_id = execution_id_for_action(run_ref, step, key)
                    recovery = await asyncio.to_thread(self._store.recovery, execution_id)
                    if recovery.last_outcome is None or recovery.last_outcome.outcome.value != "succeeded":
                        continue
                    context = self._hook_context(ActionExecutionRef(step, key, execution_id))
                    if not await check_receipt(action["tool"], action["arguments"], context):
                        raise OutcomeUnknownBlockError(
                            "restored context has a receipt withheld by current resource authorization",
                            action_ref=execution_id,
                        )

    @staticmethod
    def _result_envelope(outcome: Any) -> dict[str, Any] | None:
        """Decode the settled tool result envelope emitted by the shared executor."""
        result = outcome.result
        if (
            isinstance(result, dict)
            and "content" in result
            and set(result) <= {"role", "tool_call_id", "content", "is_error"}
        ):
            result = result.get("content")
        if isinstance(result, str):
            try:
                result = json.loads(result)
            except ValueError:
                return None
        return result if isinstance(result, dict) else None

    def _platform_wait_payload(self, action: Any, outcome: Any) -> dict[str, Any] | None:
        """The harness pause payload for a settled platform wait, else ``None``."""
        if outcome.status != "succeeded":
            return None
        if outcome.execution_id in self._acknowledged_execution_ids:
            return None
        result = self._result_envelope(outcome)
        if result is None:
            return None
        from hecate_runtime.action_ledger import tool_arguments_digest

        identity = {
            "tool": action.tool,
            "execution_id": outcome.execution_id,
            "arguments_digest": tool_arguments_digest(action.arguments),
        }
        contract = result.get("contract")
        if result.get("status") == "input_required" and isinstance(contract, dict):
            from hecate.execution.task_input import human_input_contract

            parsed = human_input_contract(contract)
            if parsed is None:
                return None
            return {
                **identity,
                "wait_kind": HARNESS_INPUT_WAIT_KIND,
                "kind": "input",
                "contract": parsed,
                "reason": "waiting for user input",
            }
        from hecate.execution.timer_wait import timer_wait_declaration

        declaration = (
            timer_wait_declaration(result)
            if self._allow_timer_wait and action.side_effect_class == "readonly"
            else None
        )
        if declaration is not None:
            return {
                **identity,
                "wait_kind": HARNESS_TIMER_WAIT_KIND,
                "wake_seconds": declaration["wake_seconds"],
                "declaration": declaration["declaration"],
                "reason": "timer wait declared",
            }
        from hecate.execution.agent_child import DELEGATE_AGENT_TOOL_NAME, agent_child_acceptance

        call = agent_child_acceptance(result)
        if action.tool == DELEGATE_AGENT_TOOL_NAME and call is not None and call["call_id"] == outcome.execution_id:
            return {
                **identity,
                "wait_kind": HARNESS_CHILD_WAIT_KIND,
                "call": dict(call),
                "reason": "waiting for agent child task",
            }
        return None

    def _render_outcome(self, action: Any, outcome: Any) -> tuple[str, str]:
        if self._field_guard is not None and outcome.status == "succeeded":
            from hecate_deepagents.tools import OutcomeUnknownBlockError

            from hecate.execution.field_provenance import field_provenance_refusal

            refusal = field_provenance_refusal(
                self._result_envelope(outcome),
                execution_id=outcome.execution_id,
                tool=action.tool,
                profile=self._field_guard.profile,
            )
            if refusal is not None:
                self.provenance_refusal = refusal
                raise OutcomeUnknownBlockError(
                    "protected field provenance refused the write", action_ref=outcome.execution_id
                )
        wait = self._platform_wait_payload(action, outcome)
        if wait is not None:
            from hecate_deepagents.tools import HarnessPauseRequested

            raise HarnessPauseRequested(wait)
        return super()._render_outcome(action, outcome)

    def _wait_payload(self, ref: Any, reason: str) -> dict[str, Any]:
        """The approval pause payload plus the platform park identity.

        The dispatcher's approval park mints the platform binding from the
        paused action's real tool and arguments, and the resume bridge
        re-derives the ledger verdict from the contract — so the payload
        carries the committed identity alongside the T1b fields.
        """
        payload = super()._wait_payload(ref, reason)
        actions = self._batch_actions.get(ref.decision_step_id) or ()
        for action in actions:
            if action.action_key == ref.action_key:
                payload["tool"] = action.tool
                payload["arguments"] = dict(action.arguments)
                break
        return payload


def harness_failed_outcome(detail: dict[str, Any]) -> dict[str, Any]:
    """Project a failed harness Run, preserving governed unknown outcomes."""
    from hecate.execution.entry_usage import provider_usage

    usage = provider_usage(detail.get("usage"))
    reason = detail.get("reason") or "harness execution failed"
    if detail.get("stop_category") == "governed_stop":
        return {
            "status": "awaiting_reconciliation",
            "content": "",
            "error": reason,
            "error_category": "harness_governed_stop",
            **({"usage": usage} if usage else {}),
        }
    return {
        "status": "failed",
        "content": "",
        "error": reason,
        "error_category": detail.get("output_error_category")
        or ("no_progress_limit" if detail.get("no_progress") else "harness_execution_failed"),
        **({"usage": usage} if usage else {}),
        **({"no_progress": detail["no_progress"]} if detail.get("no_progress") else {}),
    }


class HarnessRunController:
    """Drive one platform run on the assembled harness backend.

    ``await run()`` returns the same outcome dict shape the controller
    dispatch produces (``status``/``content``/``error``/``error_category``
    plus usage), or raises the platform wait signals the dispatcher's park
    paths already understand. Cancellation is consulted between polls and
    surfaces as a cancelled outcome.
    """

    def __init__(
        self,
        *,
        backend: Any,
        request: Any,
        config: dict[str, Any],
        idempotency_key: str,
        should_cancel: Any | None = None,
        poll_interval: float = 0.05,
        timeout: float = 900.0,
        deadline: datetime | None = None,
    ) -> None:
        self._backend = backend
        self._request = request
        self._config = config
        self._idempotency_key = idempotency_key
        self._should_cancel = should_cancel
        self._poll_interval = poll_interval
        self._timeout = timeout
        self._deadline = deadline.replace(tzinfo=UTC) if deadline and deadline.tzinfo is None else deadline
        self._deadline_hit = False

    async def run(self) -> dict[str, Any]:
        """Submit (or resume) the run and await its platform outcome."""
        if self._deadline is not None and datetime.now(tz=UTC) >= self._deadline:
            return self._deadline_outcome()
        receipt = self._backend.submit(self._request)
        run_ref = receipt.run_ref
        deadline = asyncio.get_running_loop().time() + self._timeout
        while True:
            status = self._backend.get_run(run_ref)
            if status.state in (
                RunState.SUCCEEDED,
                RunState.FAILED,
                RunState.CANCELLED,
                RunState.PAUSED,
                RunState.UNKNOWN,
            ):
                return await self._map_terminal(status)
            if self._deadline is not None and not self._deadline_hit and datetime.now(tz=UTC) >= self._deadline:
                self._deadline_hit = True
                try:
                    self._backend.request_cancel(run_ref)
                except Exception:  # noqa: BLE001 — the deadline stop must surface either way
                    logger.info("harness deadline cancel signal unavailable for run %s", run_ref.id)
            if self._should_cancel is not None and await _maybe_await(self._should_cancel()):
                try:
                    self._backend.request_cancel(run_ref)
                except Exception:  # noqa: BLE001 — a lost cancel signal must not mask the stop
                    logger.info("harness cancel signal unavailable for run %s", run_ref.id)
            if asyncio.get_running_loop().time() >= deadline:
                return {
                    "status": "awaiting_reconciliation",
                    "content": "",
                    "error": "harness run did not reach a terminal state within the dispatch window",
                    "error_category": "harness_timeout",
                }
            await asyncio.sleep(self._poll_interval)

    @staticmethod
    def _deadline_outcome() -> dict[str, Any]:
        return {
            "status": "failed",
            "content": "",
            "error": "controller deadline exceeded",
            "error_category": "controller_deadline",
        }

    async def _map_terminal(self, status: Any) -> dict[str, Any]:
        from hecate.execution.entry_usage import provider_usage

        detail = status.detail_ns or {}
        usage = provider_usage(detail.get("usage"))
        usage_fields = {"usage": usage} if usage else {}
        if status.state is RunState.UNKNOWN:
            return {
                "status": "awaiting_reconciliation",
                "content": "",
                "error": "harness terminal record could not be confirmed",
                "error_category": "harness_entry_unresolved",
                **usage_fields,
            }
        if status.state is RunState.PAUSED:
            self._raise_wait(detail.get("wait") or {})
        if status.state is RunState.CANCELLED:
            if self._deadline_hit or self._deadline is not None and datetime.now(tz=UTC) >= self._deadline:
                return {**self._deadline_outcome(), **usage_fields}
            return {"status": "cancelled", "content": "", "error": "harness execution cancelled", **usage_fields}
        if status.state is RunState.FAILED:
            return harness_failed_outcome(detail)
        return {
            "status": "succeeded",
            "content": detail.get("final_text") or "",
            "usage": detail.get("usage") or {},
            "model_calls": detail.get("model_calls") or 0,
            "binding_digest": detail.get("binding_digest"),
            "thread_ref": status.run_ref.id,
            **({"final_decision": detail["final_decision"]} if detail.get("final_decision") else {}),
        }

    def _raise_wait(self, wait: dict[str, Any]) -> None:
        """Map a harness pause onto the platform park signal it means."""
        from hecate.contracts.execution.durable import ControlCommandKind
        from hecate.execution.agent_child import AGENT_CHILD_CONTRACT_KIND
        from hecate.execution.task_dispatcher import (
            AgentChildWaitSignalError,
            TaskWaitingSignalError,
            TimerWaitSignalError,
        )
        from hecate.execution.timer_wait import TIMER_WAIT_CONTRACT_KIND

        kind = wait.get("wait_kind")
        if kind == HARNESS_INPUT_WAIT_KIND:
            raise TaskWaitingSignalError(
                ControlCommandKind.PROVIDE_INPUT,
                {
                    "tool": wait.get("tool"),
                    "execution_id": wait.get("execution_id"),
                    "arguments_digest": wait.get("arguments_digest"),
                    "kind": "input",
                    "contract": wait.get("contract"),
                },
            )
        if kind == HARNESS_TIMER_WAIT_KIND:
            raise TimerWaitSignalError(
                {
                    "kind": TIMER_WAIT_CONTRACT_KIND,
                    "tool": wait.get("tool"),
                    "execution_id": wait.get("execution_id"),
                    "arguments_digest": wait.get("arguments_digest"),
                    "wake_seconds": wait.get("wake_seconds"),
                    "declaration": wait.get("declaration"),
                    "run_id": self._request.run_ref.id,
                },
            )
        if kind == HARNESS_CHILD_WAIT_KIND:
            call = dict(wait.get("call") or {})
            raise AgentChildWaitSignalError(
                {
                    "kind": AGENT_CHILD_CONTRACT_KIND,
                    "tool": wait.get("tool"),
                    "alias": call.get("alias"),
                    "call_id": call.get("call_id"),
                    "child_task_ref": call.get("child_task_ref"),
                    "target": call.get("target"),
                    "input_digest": call.get("input_digest"),
                    "arguments_digest": wait.get("arguments_digest"),
                    "run_id": self._request.run_ref.id,
                    **({"budget_units": call["budget_units"]} if isinstance(call.get("budget_units"), int) else {}),
                },
            )
        if kind == HARNESS_APPROVAL_WAIT_KIND:
            from hecate_runtime.errors import ApprovalWaitSignal

            # The governed gateway already persisted the durable wait record
            # and committed the decision before pausing; the dispatcher's
            # approval park path owns the binding and the zero-dispatch
            # guarantee from here.
            raise ApprovalWaitSignal(
                tool_name=str(wait.get("tool") or ""),
                arguments=dict(wait.get("arguments") or {}),
                context={"invocation_id": wait.get("execution_id")},
            )
        # An unmapped pause kind is still a durable wait: park it as an
        # explicit contract so the task never reports success while the
        # harness thread is suspended.
        raise TaskWaitingSignalError(
            ControlCommandKind.RESUME,
            {
                "harness_wait": dict(wait),
                "tool": str(wait.get("tool") or ""),
                "execution_id": str(wait.get("execution_id") or ""),
                "arguments_digest": str(wait.get("arguments_digest") or ""),
            },
        )


async def _maybe_await(value: Any) -> Any:
    if asyncio.iscoroutine(value):
        return await value
    return value


def harness_idempotency_key(workspace_id: Any, task_ref: BackendRef, platform_run_id: str | None) -> str:
    """The stable cross-process submission key of one platform run.

    Task-, run- and tenant-scoped: a re-dispatch of the same task reuses
    the key, so the backend's durable record — not the caller's memory —
    arbitrates resume; a different task can never collide.
    """
    return f"harness:{workspace_id}:{task_ref.issuer_domain}:{task_ref.id}:{platform_run_id or 'run'}"
