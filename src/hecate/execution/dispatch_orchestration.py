"""Durable dispatch orchestration operations for the shared dispatcher."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from hecate_runtime.errors import ApprovalWaitSignal
from hecate_runtime.tool_call_executor import ToolCallExecutor
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.contracts.execution.durable import ControlCommandKind, TaskLifecycleState, TaskStateRecord
from hecate.contracts.execution.references import BackendRef, RefKind
from hecate.execution.dispatch_lifecycle import PLATFORM_ISSUER, _definition_digest, run_row_ref
from hecate.execution.dispatch_waits import AgentChildWaitSignalError, TaskWaitingSignalError, TimerWaitSignalError
from hecate.execution.entry_events import RunEventMapper
from hecate.execution.governance_events import PlatformEventService
from hecate.execution.task_run_registry import TaskRunRegistry, TaskRunRegistryError
from hecate.execution.workflow_child import WorkflowChildTaskAdapter
from hecate.models.agent import AgentModel
from hecate.models.run import RunModel

if TYPE_CHECKING:
    from hecate.execution.task_dispatcher import PlatformTaskDispatcher, _DispatchContext

logger = logging.getLogger(__name__)


async def _execute_workflow(
    self: PlatformTaskDispatcher,
    db: AsyncSession,
    context: _DispatchContext,
    *,
    task_ref: BackendRef,
    lease: Any,
) -> dict[str, Any]:
    """Drive one declarative workflow step (step6e named adapter).

    Progress derives exclusively from persisted facts: the wake payload
    (``provided``) carries the last completed step index and the child's
    verified outcome, so a restarted dispatcher re-derives the next step
    and never re-submits one. Each step is a REAL child task submitted
    through ``TaskControlService.submit``; the parent parks on the
    child's ``await_task_ref`` until the verified auto-callback wakes it.
    """

    plan = context.workflow_plan
    if plan is None:  # unreachable: the caller branches on the plan
        return {"status": "failed", "content": "", "error": "workflow plan missing"}
    if plan.has_controller_steps and await asyncio.to_thread(self._requested_cancel, task_ref, context.workspace_id):
        return {"status": "cancelled", "content": "", "error": "workflow cancel requested"}
    provided = context.provided or {}
    done_index = provided.get("step_index")
    if done_index is not None:
        if type(done_index) is not int or not 0 <= done_index < len(plan.steps):
            return {"status": "failed", "content": "", "error": "invalid workflow callback step_index"}
        child_outcome = provided.get("child_outcome") or {}
        child_state = child_outcome.get("child_state")
        if child_state != "succeeded":
            # step5e: an approval rejection converges here through the
            # verified callback too — its category is distinguishable
            # from a plain execution failure on the committed facts.
            child_category = child_outcome.get("error_category")
            suffix = f" ({child_category})" if child_category else ""
            detail = f"workflow step {done_index} failed (source=execution): child ended {child_state}{suffix}"
            if plan.on_failure == "await":
                return {"status": "awaiting_reconciliation", "content": detail, "failure_source": "execution"}
            return {"status": "failed", "content": "", "error": detail, "failure_source": "execution"}
        # step5e: artifact/output validation gates the parent's advance.
        # The parent never advances on the child's self-reported success
        # alone — the declared contract must hold on the delivered facts.
        validation_error = self._validate_step_artifacts(
            db, task_ref, plan.steps[int(done_index)], provided.get("child_outcome") or {}
        )
        if validation_error is not None:
            detail = f"workflow step {done_index} failed (source=validation): {validation_error}"
            if plan.on_failure == "await":
                return {"status": "awaiting_reconciliation", "content": detail, "failure_source": "validation"}
            return {"status": "failed", "content": "", "error": detail, "failure_source": "validation"}
    next_index = 0 if done_index is None else int(done_index) + 1
    if next_index >= len(plan.steps):
        return {"status": "succeeded", "content": f"workflow completed {len(plan.steps)} step(s)"}
    if plan.deadline is not None:
        deadline = WorkflowChildTaskAdapter._parse_deadline(plan.deadline)
        now = datetime.now(UTC)
        if deadline is None or now >= deadline:
            # The declared workflow deadline gates every advance: a
            # deadline reached after a step converged never dispatches
            # the next one.
            detail = f"workflow deadline reached before step {next_index}"
            if plan.on_failure == "await":
                return {"status": "awaiting_reconciliation", "content": detail, "failure_source": "deadline"}
            return {"status": "failed", "content": "", "error": detail, "failure_source": "deadline"}
    service = self._task_control(db)
    step = plan.steps[next_index]
    step_budget = step.get("budget_units")
    lookup = getattr(self._store, "submission_for_key", None) if step.get("mode") == "controller" else None
    submission_key = WorkflowChildTaskAdapter.submission_key(task_ref, next_index)
    existing = await asyncio.to_thread(lookup, submission_key) if lookup else None
    if existing is None and isinstance(step_budget, int) and not isinstance(step_budget, bool) and step_budget > 0:
        # The step's workspace hold is taken BEFORE the child exists, so
        # a refusal leaves neither. The reserve is idempotent per step
        # identity: a dispatcher crash between reserve and submit
        # replays the same hold instead of minting a second one. The
        # dispatch lease pre-flights the creation fence: an executor
        # that lost the parent's lease, or a step the reclaim sweep
        # already closed, never re-occupies quota.
        from hecate_governance.usage import ReservationStatus

        try:
            reserved = await service.reserve_workflow_step_budget(
                workspace_id=context.workspace_id,
                parent_task_id=uuid.UUID(task_ref.id),
                step_index=next_index,
                units=step_budget,
                dispatch_lease=lease,
            )
        except ValueError as exc:
            detail = f"workflow step {next_index} refused: {exc}"
            if plan.on_failure == "await":
                return {"status": "awaiting_reconciliation", "content": detail, "failure_source": "closed"}
            return {"status": "failed", "content": "", "error": detail, "failure_source": "closed"}
        if reserved.status is not ReservationStatus.RESERVED:
            detail = f"workflow step {next_index} refused: the workspace budget has no headroom for its declared slice"
            if plan.on_failure == "await":
                return {"status": "awaiting_reconciliation", "content": detail, "failure_source": "budget"}
            return {"status": "failed", "content": "", "error": detail, "failure_source": "budget"}
    try:
        child_ref = await WorkflowChildTaskAdapter.submit_step(
            service,
            context.workspace_id,
            context.agent_id,
            task_ref,
            step,
            next_index,
            initiator_user_id=str(context.user_id) if context.user_id else None,
            workflow_deadline=plan.deadline,
            dispatch_lease=lease,
        )
    except Exception:
        if isinstance(step_budget, int) and not isinstance(step_budget, bool) and step_budget > 0:
            try:
                # Serialize with the next owner's reservation and check
                # ownership before releasing a possibly reused hold.
                await service.release_workflow_step_budget(
                    workspace_id=context.workspace_id,
                    parent_task_id=uuid.UUID(task_ref.id),
                    step_index=next_index,
                    dispatch_lease=lease,
                )
            except Exception:  # noqa: BLE001 - retain the original submission error
                logger.warning("workflow step %s hold cleanup failed", next_index, exc_info=True)
        raise
    raise TaskWaitingSignalError(
        ControlCommandKind.PROVIDE_INPUT,
        {"await_task_ref": child_ref.to_dict(), "step_index": next_index},
    )


async def _execute_fixed_process(
    self: PlatformTaskDispatcher,
    db: AsyncSession,
    context: _DispatchContext,
    *,
    task_ref: BackendRef,
    run_ref: BackendRef,
    engine_session: uuid.UUID,
    lease: Any = None,
    run: RunModel | None = None,
    latest: RunModel | None = None,
    resume_interrupted: bool = False,
) -> dict[str, Any]:
    """Run one pinned versioned-handler fixed process (M1-T2 review P1).

    The handler binding is frozen into the run's persisted snapshot
    BEFORE the first dispatch, and every dispatch re-resolves by the
    RECORDED name/version/digest: publishing a new handler version
    never re-binds a committed run, and a conflicting or unresolvable
    binding fails closed with an auditable reason. External writes flow
    through the same governed tool pipeline as agent runs (policies,
    approvals and the fenced Action Ledger) under execution identities
    derived from the attempt and the handler's stable business call
    ids, so a replayed dispatch resolves prior receipts instead of
    writing twice.
    """

    from hecate_llm.service import llm_service
    from hecate_runtime.accepted_decision import DecisionOwnership, RunRef
    from hecate_runtime.errors import ExecutionStoppedError

    from hecate.core.composition.entry_assembly import build_tool_registry, get_shared_event_store
    from hecate.core.composition.guardrail_platform import assemble_guardrails
    from hecate.core.composition.runtime_port_adapter import create_runtime_port
    from hecate.execution.controller_entry import InProcessActionLedger
    from hecate.execution.fixed_process import (
        FixedProcessContext,
        FixedProcessError,
        HandlerRedefinitionError,
        default_fixed_process_registry,
        execute_fixed_process,
        pinned_binding_facts,
    )

    declaration = context.fixed_handler or {}
    binding_facts = pinned_binding_facts(
        str(declaration.get("handler")),
        int(declaration.get("handler_version")),
        str(declaration.get("handler_digest") or ""),
    )
    run_row = run if run is not None else await TaskRunRegistry(db).get_run(uuid.UUID(run_ref.id), context.workspace_id)
    if run_row is None:
        raise ValueError(f"task {task_ref.id} fixed-process run record no longer resolves")
    snapshot = run_row.execution_snapshot or {}
    recorded = snapshot.get("handler_binding")
    if recorded is None and latest is not None and latest.id != run_row.id:
        # A fresh attempt inherits the pin committed on the task's prior
        # attempt: the RECORDED facts stay authoritative across attempts.
        recorded = (latest.execution_snapshot or {}).get("handler_binding")
    if recorded is not None and dict(recorded) != binding_facts:
        # The recorded pin wins: a mutated task input can never re-bind a
        # run that already committed under different binding facts.
        return {
            "status": "failed",
            "content": "",
            "error": ("recorded handler binding conflicts with the task declaration (reason: graph_workflow_retired)"),
            "error_category": "handler_binding_conflict",
        }
    if snapshot.get("handler_binding") is None:
        # First dispatch freezes the binding BEFORE the handler runs —
        # the same commit-now rule as ``definition_digest``: a crash
        # mid-run must leave the pin recorded, or recovery could
        # re-resolve against a different registry state.
        run_row.execution_snapshot = {**snapshot, "handler_binding": binding_facts}
        await db.commit()
    pinned = dict(recorded) if recorded is not None else binding_facts

    agent = await db.get(AgentModel, context.agent_id)
    if agent is None:
        raise ValueError(f"agent {context.agent_id} no longer resolves for task {task_ref.id}")
    config = snapshot.get("config_snapshot") or {}
    if config.get("field_provenance") is not None:
        return {
            "status": "failed",
            "content": "",
            "error": "field provenance profiles are enforced only for controller_loop tasks",
            "error_category": "field_provenance_unsupported",
        }
    if config.get("rest_write") is not None:
        return {
            "status": "failed",
            "content": "",
            "error": "rest write profiles are enforced only for controller_loop tasks",
            "error_category": "rest_write_unsupported",
        }
    event_store = get_shared_event_store()
    tool_registry = build_tool_registry(db, workspace_id=context.workspace_id)
    bundle = await assemble_guardrails(
        db,
        workspace_id=context.workspace_id,
        agent_id=agent.id,
        guardrail_config=config.get("guardrail_config"),
        event_store=event_store,
        session_id=engine_session,
        user_id=context.user_id,
        dlp_scanner=None,
    )
    await self._wire_approval_backend(db, context, bundle, resume_interrupted=resume_interrupted)
    allowed_scopes = self._allowed_source_scopes(context)
    port = create_runtime_port(
        db,
        llm_service,
        tool_registry=tool_registry,
        workspace_id=context.workspace_id,
        agent_id=agent.id,
        governance=self._governance_with_task_ceiling(None, db, context, snapshot, agent.id),
        identity={
            "task_ref": str(context.task_id),
            "run_deployment_id": getattr(run_row, "deployment_id", None),
            "run_ref": str(run_ref.id),
            "actor": str(context.user_id) if context.user_id else f"agent:{agent.id}",
            "agent_principal": str(agent.id),
            "task_scope": str(context.task_id),
            # M1-T5a S07: live retrieval grant for evidence reads.
            "resolve_source_scopes": allowed_scopes,
        },
    )
    # Fixed processes are durable callers of the tool seam: lease-backed
    # ownership with the fenced SQL ledger where the platform store is
    # durable, in-process fencing otherwise (the entry default).
    action_hook: Any = InProcessActionLedger()
    if lease is not None and hasattr(self._store, "claim_ex"):
        from hecate_durable.runtime_hook import SqlActionLedgerHook

        action_hook = SqlActionLedgerHook(
            self._store,
            task_ref=task_ref,
            run_ref=run_ref,
            holder=lease.holder,
            lease=lease,
        )
    if lease is not None:
        ownership = DecisionOwnership(lease_key=lease.lease_key, fence_token=lease.fencing_token, holder=lease.holder)
    else:
        ownership = DecisionOwnership(lease_key=f"fixed:{task_ref.id}", fence_token=1, holder=f"fixed:{task_ref.id}")
    executor = ToolCallExecutor(
        port=port,
        access_policy=await self._authorized_access_policy(db, context, snapshot, bundle.access_policy),
        approval_callback=bundle.approval_callback,
        pre_approval_check=self._pre_approval_check_for(port),
        event_store=event_store,
        tool_rules=bundle.rules,
        middleware_chains=bundle.middleware_chains,
        denial_tracker=bundle.denial_tracker,
        action_hook=action_hook,
    )
    call_run_ref = RunRef(issuer_domain=run_ref.issuer_domain, run_id=run_ref.id)
    # The governed-write recovery identity derives from the ATTEMPT and
    # the handler's stable business call id: a replayed dispatch of the
    # same attempt resolves prior receipts (exactly-once external
    # writes), while a fresh attempt executes under fresh identities.
    write_session = str(engine_session)
    # M1-T5a S07: evidence captured on this attempt persists with the
    # frozen source scopes (production cited-evidence write path).
    evidence_tracker = self._evidence_tracker(context, snapshot, write_session)

    async def execute_tool(name: str, arguments: dict[str, Any], call_id: str) -> Any:
        if not isinstance(call_id, str) or not call_id.strip():
            raise FixedProcessError("fixed-process tool calls need a stable business call id")
        tool_call = {"id": call_id, "function": {"name": name, "arguments": dict(arguments)}}
        outcome = await executor.execute_accepted_call(
            tool_call,
            {},
            {
                "session_id": write_session,
                "workspace_id": str(context.workspace_id),
                "agent_id": str(context.agent_id),
                # M1-T5a S07: live retrieval grant for memory tools.
                "resolve_source_scopes": allowed_scopes,
                # M1-T5a S07: persisting evidence capture.
                "evidence_tracker": evidence_tracker,
            },
            run_ref=call_run_ref,
            ownership=ownership,
        )
        return outcome.result

    async def should_cancel() -> bool:
        return bool(await asyncio.to_thread(self._requested_cancel, task_ref, context.workspace_id))

    async def attended_edge(**kwargs: Any) -> dict[str, Any]:
        from hecate.execution.attended_edge import await_edge_result

        if await should_cancel():
            raise ExecutionStoppedError("cancelled", "fixed process cancelled before edge wait")
        return await await_edge_result(self._store, task_ref, run_ref, **kwargs)

    handler_context = FixedProcessContext(
        inputs=dict(declaration.get("inputs") or {}),
        task_ref=task_ref,
        run_ref=call_run_ref,
        workspace_id=context.workspace_id,
        execute_tool=execute_tool,
        should_cancel=should_cancel,
        attended_edge=attended_edge,
    )
    try:
        return await execute_fixed_process(
            default_fixed_process_registry,
            pinned,
            dict(declaration.get("inputs") or {}),
            handler_context,
        )
    except ExecutionStoppedError as exc:
        if exc.reason_category == "cancelled":
            return {"status": "cancelled", "content": "", "error": exc.detail, "error_category": "cancelled"}
        if exc.reason_category == "attended_edge_wait_expired":
            return {"status": "failed", "content": "", "error": exc.detail, "error_category": exc.reason_category}
        # Governance and unknown action stops still follow the dispatcher's
        # established reconciliation and approval paths.
        raise
    except (HandlerRedefinitionError, FixedProcessError) as exc:
        # The recorded binding no longer resolves (redefined, withdrawn
        # or incomplete): fail closed instead of reinterpreting.
        return {
            "status": "failed",
            "content": "",
            "error": str(exc),
            "error_category": "handler_binding_unresolved",
        }


async def _execute(
    self: PlatformTaskDispatcher,
    db: AsyncSession,
    context: _DispatchContext,
    *,
    engine_session: uuid.UUID,
    task_ref: BackendRef,
    run_ref: BackendRef,
    lease: Any = None,
    resume_interrupted: bool = False,
    run: RunModel | None = None,
) -> dict[str, Any]:
    """Run one execution through the platform entry service (shared assembly)."""

    from hecate_llm.service import llm_service

    from hecate.core.composition.entry_assembly import (
        build_tool_registry,
        get_shared_event_store,
        load_agent_tools,
    )
    from hecate.core.composition.guardrail_platform import assemble_guardrails
    from hecate.core.composition.runtime_port_adapter import create_runtime_port
    from hecate.execution.child_tools import (
        ChildToolRegistry,
        child_input_capabilities,
        child_tool_definitions,
        remove_policy_denied_tools,
        restrict_child_access_policy,
    )
    from hecate.execution.entry_service import CorrelationInput, EntryExecutionService
    from hecate.models.agent_version import AgentVersionModel

    agent = await db.get(AgentModel, context.agent_id)
    if agent is None:
        raise ValueError(f"agent {context.agent_id} no longer resolves for task {task_ref.id}")
    run = await TaskRunRegistry(db).get_run(uuid.UUID(run_ref.id), context.workspace_id)
    snapshot = run.execution_snapshot or {}
    version = await db.get(AgentVersionModel, uuid.UUID(snapshot["agent_version_id"]))
    if version is None or version.deleted:
        raise ValueError("the frozen agent version no longer resolves")
    config = snapshot.get("config_snapshot") or {}
    if config.get("field_provenance") is not None:
        # Only the platform-local Controller dispatch enforces a field
        # provenance profile; refuse instead of running its protected
        # writes through a path that would silently skip it.
        return {
            "status": "failed",
            "content": "",
            "error": "field provenance profiles are enforced only for controller_loop tasks",
            "error_category": "field_provenance_unsupported",
        }
    if config.get("rest_write") is not None:
        # Same boundary for the REST write account profile: no other
        # entry wires a REST executor, so a declared profile must not
        # run where its account constraint would be skipped.
        return {
            "status": "failed",
            "content": "",
            "error": "rest write profiles are enforced only for controller_loop tasks",
            "error_category": "rest_write_unsupported",
        }
    child_grant = self._child_tool_grant(context, snapshot, run.deployment_id)
    tool_refs = (config.get("tools") or []) if child_grant is None else sorted(child_grant)
    event_store = None
    tool_registry = None
    effective_tools: list[dict[str, Any]] = []
    bundle = None
    if tool_refs:
        event_store = get_shared_event_store()
        tool_registry = build_tool_registry(db, workspace_id=context.workspace_id)
        effective_tools = await load_agent_tools(db, tool_refs, workspace_id=context.workspace_id)
        if effective_tools:
            bundle = await assemble_guardrails(
                db,
                workspace_id=context.workspace_id,
                agent_id=agent.id,
                guardrail_config=config.get("guardrail_config"),
                event_store=event_store,
                session_id=engine_session,
                user_id=context.user_id,
                dlp_scanner=None,
            )
    if child_grant is not None:
        from hecate.execution.skill_catalog import validate_skill_dispatch
        from hecate.tools.skill.governance import tool_names

        if bundle is not None and context.agent_child_parent is not None:
            parent_rules = await assemble_guardrails(
                db,
                workspace_id=context.workspace_id,
                agent_id=uuid.UUID(context.agent_child_parent["parent_agent_id"]),
                guardrail_config=None,
            )
            bundle.rules = list(bundle.rules or []) + list(parent_rules.rules or [])
            child_grant = remove_policy_denied_tools(child_grant, bundle.rules)
        effective_tools = child_tool_definitions(effective_tools, child_grant)
        child_grant = tool_names(effective_tools)
        if tool_registry is not None:
            tool_registry = ChildToolRegistry(tool_registry, child_grant)
        error = await validate_skill_dispatch(
            db,
            context.workspace_id,
            config,
            snapshot,
            effective_tools,
            None,
            extra_capabilities=child_input_capabilities(context.agent_child_parent),
        )
        if error is not None:
            return {"status": "failed", "content": "", "error": error, "error_category": "skill_governance_blocked"}
    await self._wire_approval_backend(db, context, bundle, resume_interrupted=resume_interrupted)

    allowed_scopes = self._allowed_source_scopes(context)
    port = create_runtime_port(
        db,
        llm_service,
        tool_registry=tool_registry,
        workspace_id=context.workspace_id,
        agent_id=agent.id,
        governance=self._governance_with_task_ceiling(None, db, context, snapshot, agent.id),
        identity={
            "task_ref": str(context.task_id),
            "run_deployment_id": getattr(run, "deployment_id", None),
            "run_ref": str(run_ref.id),
            "actor": str(context.user_id) if context.user_id else f"agent:{agent.id}",
            "agent_principal": str(agent.id),
            "task_scope": str(context.task_id) if context.approval_wait else None,
            # M1-T5a S07: live retrieval grant for evidence reads.
            "resolve_source_scopes": allowed_scopes,
        },
    )
    action_hook = None
    if hasattr(self._store, "claim_ex"):
        from hecate_durable.runtime_hook import SqlActionLedgerHook

        action_hook = SqlActionLedgerHook(
            self._store,
            task_ref=task_ref,
            run_ref=run_ref,
            holder=lease.holder if lease is not None else "platform-inline",
            lease=lease,
        )
    entry = EntryExecutionService(
        port=port,
        entry_name="task-control",
        db=db,
        event_store=event_store,
        access_policy=await self._authorized_access_policy(
            db, context, snapshot, restrict_child_access_policy(bundle.access_policy if bundle else None, child_grant)
        ),
        approval_callback=bundle.approval_callback if bundle else None,
        tool_policy_rules=bundle.rules if bundle else None,
        middleware_chains=bundle.middleware_chains if bundle else None,
        denial_tracker=bundle.denial_tracker if bundle else None,
        action_hook=action_hook,
        # Durable dispatch carries the fenced SQL action hook: the
        # accepted-decision chain must land in the SAME durable store,
        # or an approval wake/crash recovery finds no committed turn
        # to replay (re-running the model) and the resume gate sees
        # protected actions without a decision chain.
        durable_store=self._store if action_hook is not None else None,
    )
    correlation = CorrelationInput(
        workspace_id=context.workspace_id,
        agent_id=agent.id,
        user_id=context.user_id,
        session_id=engine_session,
        goal=context.goal[:200],
        existing_task_id=uuid.UUID(task_ref.id),
    )
    model_name = context.model or (config.get("model_config") or {}).get("model", "gpt-4o")
    digest = _definition_digest(snapshot, effective_tools, model_name)
    if run is not None and (run.execution_snapshot or {}).get("definition_digest") is None:
        # First dispatch of this attempt freezes the resolved definition
        # (step6d); the resume gate recomputes and compares it. The
        # commit is immediate ON PURPOSE: a crash mid-execution must
        # still leave the digest recorded, or the interrupted attempt
        # could never qualify for native continuation.
        run.execution_snapshot = {**snapshot, "definition_digest": digest}
        await db.commit()
    from hecate_runtime.accepted_decision import DecisionOwnership

    # The approval wake's authority reference is control data the
    # approval consumer resolves (see task_control's wake merge): it
    # must never surface as model-visible input. Keeping the resumed
    # turn's base input IDENTICAL is what lets its committed decision
    # replay (``base_input`` is pinned in the decision's input_refs)
    # instead of conflicting with a re-run under different input.
    provided_visible: Any = context.provided
    if isinstance(provided_visible, dict):
        provided_visible = {k: v for k, v in provided_visible.items() if k != "approval_ref"}
    # M1-T5a S07: the live per-principal retrieval grant and the
    # persisting evidence capture ride the engine execution context —
    # the cited-evidence production write path and the prefetch/tool
    # read entries resolve authorization on every use.
    entry_evidence_tracker = self._evidence_tracker(context, snapshot, str(engine_session))
    outcome = await entry.execute(
        worker_run_ref=run_ref,
        input_artifact_refs=list(context.input_artifact_refs),
        artifact_binding=context.artifact_binding,
        artifact_scopes=allowed_scopes if context.input_artifact_refs else None,
        resume_interrupted=resume_interrupted,
        execution_context={
            "session_id": str(engine_session),
            "agent_id": str(agent.id),
            "workspace_id": str(context.workspace_id),
            "resolve_source_scopes": allowed_scopes,
            "evidence_tracker": entry_evidence_tracker,
        },
        # M1-T2: the task's run is the controller chain identity, so a
        # resume or approval wake replays this run's committed decisions
        # (and their ledger receipts) instead of restoring a checkpoint.
        run_ref={"issuer_domain": run_ref.issuer_domain, "run_id": run_ref.id},
        agent_mode="chat",
        messages=[
            *(
                [
                    {
                        "role": "system",
                        "content": "Return final output as JSON satisfying this schema: "
                        + json.dumps(context.workflow_step["output_schema"]),
                    }
                ]
                if context.workflow_step and context.workflow_step.get("output_schema") is not None
                else []
            ),
            *context.messages,
            *(
                [{"role": "user", "content": json.dumps({"provided_input": provided_visible}, ensure_ascii=False)}]
                if context.provided is not None and provided_visible != {}
                else []
            ),
        ],
        model=model_name,
        tools=effective_tools or None,
        stream=context.stream,
        session_id=engine_session,
        agent_id=agent.id,
        agent_version=version.version,
        skill_ref_manifest=snapshot.get("ref_manifest") or [],
        workspace_id=context.workspace_id,
        user_id=context.user_id,
        correlation=correlation,
        # Durable dispatch (task control) hands the engine its lease-backed
        # ownership, matching the fenced SQL action hook above; without it
        # the entry's in-process fence would disagree with the ledger and
        # every accepted write would fail closed as stale_ownership.
        ownership=(
            DecisionOwnership(lease_key=lease.lease_key, fence_token=lease.fencing_token, holder=lease.holder)
            if lease is not None
            else None
        ),
    )
    if action_hook is not None and action_hook.has_failed_outcomes:
        raise RuntimeError("action outcome persistence failed; reconciliation required")
    if context.stream:
        result_gen = outcome.result
        if isinstance(result_gen, dict):
            return {"status": "succeeded", "content": str(result_gen.get("content", "") or "")}
        mapper = RunEventMapper(task_ref, run_ref)
        events = PlatformEventService(db)
        content_parts: list[str] = []
        async for raw in result_gen:
            envelope = await mapper.map_stream_event(raw if isinstance(raw, dict) else {"type": "raw"})
            await events.append_resequenced(envelope, workspace_id=context.workspace_id)
            if envelope.payload.get("type") == "message" and envelope.payload.get("content"):
                content_parts.append(str(envelope.payload["content"]))
        return {
            "status": "succeeded",
            "content": "".join(content_parts),
            **({"artifact_refs": outcome.artifact_refs} if outcome.artifact_refs else {}),
        }
    result = outcome.result
    if not isinstance(result, dict):
        raise ValueError(f"unexpected entry result type {type(result)}")
    if context.agent_child_parent is not None:
        from hecate_runtime.accepted_decision import RunRef

        delivery = self._evaluate_delivery(
            str(result.get("content") or ""),
            context,
            task_ref=task_ref,
            run_ref=RunRef(issuer_domain=run_ref.issuer_domain, run_id=run_ref.id),
        )
    else:
        delivery = self._child_result(result, context)
    if delivery.get("status") == "succeeded" and outcome.artifact_refs:
        delivery["artifact_refs"] = outcome.artifact_refs
    return delivery


async def _issue_child_callback(
    self: PlatformTaskDispatcher,
    db: AsyncSession,
    context: _DispatchContext,
    outcome: dict[str, Any],
    *,
    retry_errors: bool = False,
) -> None:
    """Auto-callback: a workflow child's terminal fact wakes its parent.

    The child's input payload carries the parent reference (stamped at
    submit); the callback is issued through the REAL verified path
    (``submit_workflow_callback``) with the parent's live wait token —
    the platform trusts its own records, so no external caller is
    involved. The immediate path logs failures after the terminal commit;
    the outbox path propagates them to its durable retry cursor. Neither
    path undoes the child's committed terminal fact.
    """

    parent = context.workflow_parent or {}
    raw_ref = parent.get("task_ref") or {}
    declared = outcome.get("status")
    if not isinstance(raw_ref, dict) or declared not in ("succeeded", "failed", "cancelled"):
        return
    try:
        parent_ref = BackendRef(RefKind.TASK, str(raw_ref.get("issuer_domain")), str(raw_ref.get("id")))
        service = self._task_control(db)
        state = await asyncio.to_thread(self._store.get_task_state, parent_ref)
        wait = (state.extra or {}).get("wait") or {} if state else {}
        token = str(wait.get("wait_token") or "")
        if (
            not token
            or state.lifecycle_state is not TaskLifecycleState.WAITING_INPUT
            or wait.get("consumed")
            or (wait.get("contract_ref") or {}).get("await_task_ref")
            != BackendRef(RefKind.TASK, PLATFORM_ISSUER, str(context.task_id)).to_dict()
        ):
            if context.workflow_controller_step:
                # Settlement is independent of whether the parent can wake.
                await service.settle_workflow_step_budget(
                    workspace_id=context.workspace_id, child_task_id=context.task_id
                )
            return
        receipt = await service.submit_workflow_callback(
            workspace_id=context.workspace_id,
            task_id=uuid.UUID(parent_ref.id),
            command_id=f"wf-callback-{context.task_id}-{token}",
            wait_token=token,
            child_task_id=context.task_id,
            declared_state=str(declared),
            payload={"step_index": parent.get("step_index")},
        )
        if retry_errors and receipt.record.state.value != "applied":
            current = await asyncio.to_thread(self._store.get_task_state, parent_ref)
            current_wait = (current.extra or {}).get("wait") or {} if current else {}
            if (
                current is not None
                and current.lifecycle_state is TaskLifecycleState.WAITING_INPUT
                and current_wait.get("wait_token") == token
                and not current_wait.get("consumed")
            ):
                raise RuntimeError(f"workflow callback was not applied: {receipt.detail}")
    except Exception:  # noqa: BLE001 — the outbox retries without undoing the terminal
        if retry_errors:
            raise
        logger.warning("task %s workflow auto-callback deferred to outbox", context.task_id, exc_info=True)


async def _issue_agent_child_callback(
    self: PlatformTaskDispatcher,
    db: AsyncSession,
    context: _DispatchContext,
    outcome: dict[str, Any],
    *,
    retry_errors: bool = False,
) -> None:
    """Auto-callback: an Agent child's terminal fact wakes its parent.

    The child's input payload carries the parent stamp (written at
    acceptance); the callback is issued through the REAL verified path
    (``submit_agent_child_callback``) with the parent's live wait
    token — the platform trusts its own records, so no external caller
    is involved and a forged caller cannot manufacture a child
    result. The immediate path logs failures after the terminal
    commit; the outbox path propagates them to its durable retry
    cursor. Neither path undoes the child's committed terminal fact.
    """

    parent = context.agent_child_parent or {}
    raw_ref = parent.get("task_ref") or {}
    declared = outcome.get("status")
    if not isinstance(raw_ref, dict) or declared not in ("succeeded", "failed", "cancelled"):
        return
    try:
        service = self._task_control(db)
        await service.settle_agent_child_budget(workspace_id=context.workspace_id, child_task_id=context.task_id)
        parent_ref = BackendRef(RefKind.TASK, str(raw_ref.get("issuer_domain")), str(raw_ref.get("id")))
        state = await asyncio.to_thread(self._store.get_task_state, parent_ref)
        wait = (state.extra or {}).get("wait") or {} if state else {}
        token = str(wait.get("wait_token") or "")
        contract = wait.get("contract_ref") or {}
        if (
            not token
            or state is None
            or state.lifecycle_state is not TaskLifecycleState.WAITING_INPUT
            or wait.get("consumed")
            or wait.get("wake_kind") != "agent_child"
            or (contract.get("child_task_ref") or {}).get("id") != str(context.task_id)
            or contract.get("call_id") != parent.get("call_id")
        ):
            return
        service = self._task_control(db)
        receipt = await service.submit_agent_child_callback(
            workspace_id=context.workspace_id,
            task_id=uuid.UUID(parent_ref.id),
            command_id=f"agent-child-callback-{parent.get('call_id')}-{token}",
            wait_token=token,
            child_task_id=context.task_id,
            declared_state=str(declared),
        )
        if retry_errors and receipt.record.state.value != "applied":
            current = await asyncio.to_thread(self._store.get_task_state, parent_ref)
            current_wait = (current.extra or {}).get("wait") or {} if current else {}
            if (
                current is not None
                and current.lifecycle_state is TaskLifecycleState.WAITING_INPUT
                and current_wait.get("wait_token") == token
                and not current_wait.get("consumed")
            ):
                raise RuntimeError(f"agent child callback was not applied: {receipt.detail}")
    except Exception:  # noqa: BLE001 — the outbox retries without undoing the terminal
        if retry_errors:
            raise
        logger.warning("task %s agent child auto-callback deferred to outbox", context.task_id, exc_info=True)


def _child_result(result: dict[str, Any], context: _DispatchContext) -> dict[str, Any]:
    content = str(result.get("content", "") or "")
    artifacts = dict(result.get("artifacts") or {})
    key = (context.workflow_step or {}).get("artifact")
    if key is not None:
        try:
            document = json.loads(content)
        except json.JSONDecodeError:
            document = None
        if isinstance(document, dict) and key in document:
            artifacts[key] = document[key]
    return {"status": "succeeded", "content": content, "artifacts": artifacts}


async def _attach_slice_budget(outcome: dict[str, Any], slice_ledger: Any, allocated: int) -> dict[str, Any]:
    """Attach the durable slice snapshot to the delivery facts.

    The numbers come from the child's persisted slice state, never from
    an in-process accumulator: the verified callback re-derives its
    settlement from the same durable record.
    """

    if slice_ledger is None or allocated <= 0:
        return outcome
    snapshot = await slice_ledger.snapshot()
    return {**outcome, "budget": snapshot}


async def _run(
    self: PlatformTaskDispatcher,
    task_ref: BackendRef,
    db: AsyncSession,
    record: TaskStateRecord,
    context: _DispatchContext,
    *,
    lease: Any,
) -> None:
    registry = TaskRunRegistry(db)
    payload = await asyncio.to_thread(self._store.get_task_input, task_ref) or {}
    if payload.get("harness_entry_owned") is True:
        await self._dispatch_harness_entry_owned(db, task_ref, record, payload, context, lease)
        return
    if "identity_chain" in payload:
        from hecate.execution.task_registration import ensure_submission_registration

        try:
            await ensure_submission_registration(db, task_ref, payload, sql_store=hasattr(self._store, "engine"))
        except (TaskRunRegistryError, ValueError) as exc:
            # M1-T5a: registration verifies the admitted authorization
            # basis against the durable submission; a diverging basis is
            # a tampered admission, not a transient dispatch error —
            # converge conservatively instead of retrying forever.
            await db.rollback()
            await asyncio.to_thread(
                self._store.apply_task_state,
                task_ref,
                TaskLifecycleState.RECONCILIATION_REQUIRED,
                expected_revision=record.revision + 1,
                extra_update={"reconciliation_reason": f"registered submission diverges: {exc}"},
                **({"lease": lease} if lease is not None else {}),
            )
            return
    task = await registry.get_task(context.task_id, context.workspace_id)
    runs = await registry.list_runs_for_task(context.task_id, context.workspace_id)
    latest = runs[-1] if runs else None
    if not await self._authorize_continuation(
        db, task_ref, record, context, lease, run_id=latest.id if latest is not None else None, verify_linkage=True
    ):
        return

    if context.workflow_controller_step and latest is not None:
        parent_stamp = context.workflow_parent or {}
        parent_ref = BackendRef.from_dict(parent_stamp["task_ref"])
        parent_state = await asyncio.to_thread(self._store.get_task_state, parent_ref)
        parent_wait = (parent_state.extra.get("wait") or {}) if parent_state else {}
        contract = parent_wait.get("contract_ref") or {}
        bound = (
            parent_state is not None
            and parent_state.lifecycle_state is TaskLifecycleState.WAITING_INPUT
            and not parent_wait.get("consumed")
            and contract.get("await_task_ref") == task_ref.to_dict()
            and contract.get("step_index") == parent_stamp.get("step_index")
        )
        if not bound:
            if parent_state is not None and parent_state.lifecycle_state in {
                TaskLifecycleState.RUNNING,
                TaskLifecycleState.QUEUED,
            }:
                # A different worker may see the child before the
                # parent's wait commits. Don't start model work yet.
                await db.commit()
                await asyncio.to_thread(
                    self._store.apply_task_state,
                    task_ref,
                    TaskLifecycleState.QUEUED,
                    expected_revision=record.revision + 1,
                    lease=lease,
                )
            else:
                await self._finish(
                    db,
                    task_ref,
                    run_row_ref(latest),
                    context,
                    {"status": "cancelled", "content": "", "error": "workflow parent no longer holds this step"},
                    run=latest,
                    expected_revision=record.revision + 1,
                    lease=lease,
                )
            return

    if context.agent_child_parent is not None and latest is not None:
        from hecate.execution.agent_child import agent_child_policy
        from hecate.execution.child_tools import task_scope_tool_names
        from hecate.tools.skill.governance import UNTRUSTED, check_agent_surface, tool_names

        child_stamp = context.agent_child_parent
        # Recheck the parent before spending model usage. Cancellation
        # propagation can fail after the parent's terminal commit.
        parent_ref_raw = context.agent_child_parent.get("task_ref") or {}
        parent_ref = BackendRef(RefKind.TASK, str(parent_ref_raw.get("issuer_domain")), str(parent_ref_raw.get("id")))
        parent_state = await asyncio.to_thread(self._store.get_task_state, parent_ref)
        parent_error = None
        if parent_state is None or parent_state.lifecycle_state in {
            TaskLifecycleState.SUCCEEDED,
            TaskLifecycleState.FAILED,
            TaskLifecycleState.RECONCILIATION_REQUIRED,
        }:
            parent_error = "parent_inactive"
        elif parent_state.lifecycle_state is TaskLifecycleState.CANCELLED:
            parent_error = "parent_cancelled"
        parent_input = await asyncio.to_thread(self._store.get_task_input, parent_ref) or {}
        parent_controller = parent_input.get("controller") or {}
        if parent_error is None:
            try:
                policy = agent_child_policy(parent_controller.get("agent_children"))
                target = (policy or {}).get("targets", {}).get(child_stamp["alias"], {})
                if (
                    parent_input.get("workspace_id") != str(context.workspace_id)
                    or parent_input.get("agent_id") != child_stamp["parent_agent_id"]
                    or target.get("agent_id") != str(context.agent_id)
                    or child_stamp["agent_id"] != str(context.agent_id)
                    or target.get("allowed_tools") != child_stamp.get("allowed_tools")
                ):
                    raise ValueError("agent child grant no longer matches the parent declaration")
                if "parent_capabilities" not in child_stamp:
                    parent_run = await registry.get_run(
                        uuid.UUID(parent_input["platform_run_id"]), context.workspace_id
                    )
                    parent_snapshot = parent_run.execution_snapshot or {}
                    config = parent_snapshot["config_snapshot"]
                    names = tool_names(config.get("tools"))
                    if config.get("offload_read") is True and parent_snapshot.get("harness_binding"):
                        names.add("read_offloaded_result")
                    capabilities = await check_agent_surface(
                        db,
                        workspace_id=context.workspace_id,
                        config={**config, "tools": sorted(task_scope_tool_names(names, parent_snapshot))},
                        manifest=parent_snapshot.get("ref_manifest") or [],
                        extra=UNTRUSTED,
                    )
                    child_stamp["parent_capabilities"] = int(capabilities)
            except (KeyError, TypeError, ValueError, TaskRunRegistryError):
                parent_error = "parent_authorization_unverifiable"
        parent_deadline = parent_controller.get("deadline")
        if parent_deadline is not None and parent_error is None:
            try:
                parsed = datetime.fromisoformat(parent_deadline)
                if datetime.now(UTC) >= (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)):
                    parent_error = "parent_deadline"
            except (TypeError, ValueError):
                parent_error = "parent_deadline_unverifiable"
        if parent_error is not None:
            await db.commit()
            # The finish CAS expects the live row revision: the caller's
            # record may predate the dispatch claim's own bump.
            fresh = await asyncio.to_thread(self._store.get_task_state, task_ref)
            await self._finish(
                db,
                task_ref,
                run_row_ref(latest),
                context,
                {
                    "status": "failed",
                    "content": "",
                    "error": "parent task no longer permits child execution",
                    "error_category": parent_error,
                },
                run=latest,
                expected_revision=fresh.revision if fresh is not None else record.revision + 1,
                lease=lease,
            )
            return

    resume_interrupted = False
    # step5e: a consumed resume-wait contract IS the authorization fact
    # that this dispatch continues an approved approval park. The task
    # path records no run-projection stop category (the entry service's
    # shared-task correlation carries no run_ref), so the wait contract —
    # not the projection — routes the wake.
    wait_state = (record.extra or {}).get("wait") or {}
    approval_wake = (
        context.approval_wait
        and wait_state.get("consumed") is True
        and wait_state.get("wake_kind") == "resume"
        and bool((wait_state.get("contract_ref") or {}).get("approval_ref"))
        and latest is not None
        and (wait_state.get("contract_ref") or {}).get("run_id") == str(latest.id)
        and (not self._run_is_terminal(latest) or (latest.projection or {}).get("error_category") == "waiting_approval")
    )
    if latest is not None and self._run_is_terminal(latest) and not approval_wake:
        projection = latest.projection or {}
        if projection.get("error_category") == "waiting_approval":
            # Defensive: a terminal waiting_approval projection without a
            # consumed wait would mean the park lost its contract — fail
            # closed instead of continuing.
            outcome: dict[str, str | None] = {
                "status": "failed",
                "content": "",
                "error": "approval park lost its wait contract; fail closed",
            }
            await self._finish(
                db,
                task_ref,
                run_row_ref(latest),
                context,
                outcome,
                run=latest,
                expected_revision=record.revision + 1,
                lease=lease,
            )
            return
        # Crash window: the run finished but the task-terminal write
        # never landed. Backfill from the run projection; never
        # re-execute a finished attempt.
        raw_error = projection.get("error")
        outcome = {
            "status": projection.get("state", "failed"),
            "content": str(projection.get("result_preview") or ""),
            "error": str(raw_error) if raw_error is not None else None,
            **({"artifact_refs": projection["artifacts"]} if projection.get("artifacts") else {}),
        }
        await self._finish(
            db,
            task_ref,
            run_row_ref(latest),
            context,
            outcome,
            run=latest,
            expected_revision=record.revision + 1,
            lease=lease,
        )
        return

    if latest is not None:
        try:
            await registry.validate_run_execution(latest)
            stored = (latest.execution_snapshot or {}).get("authorization_snapshot")
            stored_surface = (latest.execution_snapshot or {}).get("authorization_surface")
            # M1-T5a: the admitted authorization basis is the (snapshot,
            # surface) pair frozen with the durable submission — resume
            # verifies the attempt still carries exactly that pair, so a
            # persisted mutation (even a structurally valid one) closes
            # the dispatch.
            if "identity_chain" in payload and (
                stored != payload.get("authorization_snapshot")
                or stored_surface != payload.get("authorization_surface")
            ):
                raise ValueError("attempt authorization basis differs from the admitted submission")
            if stored is not None and await self._task_authorization_grant(db, context) is None:
                raise ValueError("task authorization policy no longer resolves for the admitted snapshot")
        except (TaskRunRegistryError, ValueError) as exc:
            await db.commit()
            await asyncio.to_thread(
                self._store.apply_task_state,
                task_ref,
                TaskLifecycleState.RECONCILIATION_REQUIRED,
                expected_revision=record.revision + 1,
                extra_update={"reconciliation_reason": f"execution admission no longer valid: {exc}"},
                **({"lease": lease} if lease is not None else {}),
            )
            return

    if (
        (record.revision == 0 or record.extra.get("authority_hold_reason") and not record.extra.get("dispatch_starts"))
        and latest is not None
        and not (latest.projection or {})
    ):
        run = latest  # the attempt minted at submit; never executed
    elif (
        context.fixed_handler is not None
        and latest is not None
        and (
            approval_wake
            or not (latest.projection or {})
            or (
                hasattr(self._store, "list_run_actions")
                and any(
                    (action.get("intent") or {}).get("side_effect_class") != "readonly"
                    for action in await asyncio.to_thread(self._store.list_run_actions, run_row_ref(latest))
                )
            )
        )
    ):
        # M1-T2 fixed process: the continuation position is the attempt's
        # PINNED handler binding plus its Action Ledger receipts — never a
        # decision chain (a fixed process commits none) and never a fresh
        # attempt (its receipts are bound to this Run and cannot be
        # arbitrated elsewhere). Crash recovery, retry and the authorized
        # approval wake all continue the SAME attempt and replay the
        # deterministic handler: completed writes backfill from their
        # receipts, the parked approval resolves from its recorded
        # decision. The gate refuses drifted or unresolvable bindings
        # with auditable reasons.
        if not await self._resume_fixed_process(db, latest, context, approval_wake=approval_wake):
            reason = self._last_resume_refusal or "fixed process cannot continue on its pinned binding"
            await asyncio.to_thread(
                self._store.apply_task_state,
                task_ref,
                TaskLifecycleState.RECONCILIATION_REQUIRED,
                expected_revision=record.revision + 1,
                extra_update={"reconciliation_reason": reason},
                **({"lease": lease} if lease is not None else {}),
            )
            return
        run = latest
        engine_session = self._engine_session_of(latest)
        resume_interrupted = True
    elif latest is not None and self._run_harness_binding(latest) is not None:
        # M2-T1c: the run is frozen to the Deep Agents harness — its
        # continuation is the backend's durable run record (idempotent
        # re-submission under the same key), never the accepted-decision
        # chain and never a fresh attempt run.
        run = latest
        engine_session = self._engine_session_of(latest)
        resume_interrupted = True
    elif latest is not None and (
        context.controller_loop
        or (context.workflow_plan is not None and context.workflow_plan.has_controller_steps)
        or approval_wake
        or (
            hasattr(self._store, "list_run_actions")
            and any(
                (action.get("intent") or {}).get("side_effect_class") != "readonly"
                for action in await asyncio.to_thread(self._store.list_run_actions, run_row_ref(latest))
            )
        )
    ):
        # M1-T2: the continuation position is the durable
        # accepted-decision chain keyed by the task's stable run — never
        # a Pregel engine session. Re-dispatches (crash recovery, retry,
        # approval/input wake) continue the SAME run and replay the
        # chain from storage: completed actions backfill from their
        # ledger receipts and are never re-executed, undecided ones
        # stop claim-free. The resumption gate refuses graph-era
        # attempts and drifted definitions with auditable reasons.
        if not await self._resume_run_chain(db, latest, context, approval_wake=approval_wake):
            reason = self._last_resume_refusal or "attempt cannot continue its decision chain"
            await asyncio.to_thread(
                self._store.apply_task_state,
                task_ref,
                TaskLifecycleState.RECONCILIATION_REQUIRED,
                expected_revision=record.revision + 1,
                extra_update={"reconciliation_reason": reason},
                **({"lease": lease} if lease is not None else {}),
            )
            return
        run = latest
        engine_session = self._engine_session_of(latest)
        resume_interrupted = True
    else:
        if lease is not None and hasattr(self._store, "engine"):
            await db.run_sync(lambda session: self._store.leases.assert_valid(session, lease))
        if not resume_interrupted:
            # A gate-approved resume continues on ``latest``; minting a
            # fresh attempt here would re-home the interrupted session
            # onto a clean run and re-execute its protected actions.
            if not await self._authorize_continuation(
                db, task_ref, record, context, lease, run_id=latest.id if latest is not None else None
            ):
                return
            run = await self._new_attempt(db, task, latest, context)
    if not await self._authorize_continuation(db, task_ref, record, context, lease, run_id=run.id):
        return
    r_ref = run_row_ref(run)
    engine_session = self._engine_session_of(run)
    # The live lifecycle revision: starts at the post-claim value and is
    # advanced by dispatch-internal writes (continuation triggers) so
    # the park/finish CAS never races our own committed facts.
    live_revision = {"value": record.revision + 1}
    try:
        if context.workflow_plan is not None:
            outcome = await self._execute_workflow(db, context, task_ref=task_ref, lease=lease)
        elif context.fixed_handler is not None:
            outcome = await self._execute_fixed_process(
                db,
                context,
                task_ref=task_ref,
                run=run if isinstance(run, RunModel) else None,
                run_ref=r_ref,
                engine_session=engine_session,
                lease=lease,
                latest=latest,
                resume_interrupted=resume_interrupted,
            )
        elif context.controller_loop:
            if await self._select_harness_dispatch(
                db, context, run=run, resume_interrupted=resume_interrupted, lease=lease
            ):
                outcome = await self._execute_harness(
                    db,
                    context,
                    engine_session=engine_session,
                    task_ref=task_ref,
                    run_ref=r_ref,
                    lease=lease,
                    resume_interrupted=resume_interrupted,
                    run=run,
                    live_revision=live_revision,
                )
            else:
                outcome = await self._execute_controller(
                    db,
                    context,
                    engine_session=engine_session,
                    task_ref=task_ref,
                    run_ref=r_ref,
                    lease=lease,
                    resume_interrupted=resume_interrupted,
                    run=run,
                    live_revision=live_revision,
                )
        else:
            outcome = await self._execute(
                db,
                context,
                engine_session=engine_session,
                task_ref=task_ref,
                run_ref=r_ref,
                lease=lease,
                resume_interrupted=resume_interrupted,
                run=run if isinstance(run, RunModel) else None,
            )
    except TaskWaitingSignalError as wait:
        await db.commit()
        await self._park(
            db, task_ref, wait, context, run_ref=r_ref, expected_revision=live_revision["value"], lease=lease
        )
        return
    except TimerWaitSignalError as signal:
        await db.commit()
        await self._park_timer(
            db, task_ref, signal, context, run_ref=r_ref, expected_revision=live_revision["value"], lease=lease
        )
        return
    except AgentChildWaitSignalError as signal:
        await db.commit()
        await self._park_agent_child(
            db, task_ref, signal, context, run_ref=r_ref, expected_revision=live_revision["value"], lease=lease
        )
        return
    except ApprovalWaitSignal as signal:
        # step5e: the durable-wait callback has no synchronous answerer.
        # The run attempt is already finalized (waiting_approval stop
        # category) by the entry service; park the task under a PENDING
        # authority binding. Any persistence failure fails the task —
        # a protected action must never run without its wait contract.
        await db.commit()
        try:
            wait_error = await self._park_approval(db, context, task_ref, signal)
            if wait_error is None:
                raise RuntimeError("approval authority unavailable")
            wait_error.contract_ref["run_id"] = str(run.id)
            wait_error.contract_ref["engine_session_id"] = str(engine_session)
            await self._park(
                db,
                task_ref,
                wait_error,
                context,
                run_ref=r_ref,
                expected_revision=live_revision["value"],
                lease=lease,
            )
        except Exception:
            logger.warning("task %s could not persist approval wait", task_ref.id, exc_info=True)
            await db.rollback()
            run = await registry.get_run(uuid.UUID(r_ref.id), context.workspace_id)
            await self._finish(
                db,
                task_ref,
                r_ref,
                context,
                {
                    "status": "failed",
                    "content": "",
                    "error": "approval wait could not be persisted; fail closed",
                    "error_category": "approval_wait_persistence_failed",
                },
                run=run,
                expected_revision=live_revision["value"],
                lease=lease,
            )
        return
    except Exception as exc:
        from hecate_runtime.errors import ExecutionStoppedError

        if isinstance(exc, ExecutionStoppedError) and exc.reason_category == "needs_review":
            if context.workflow_parent is not None or not hasattr(self._store, "list_run_actions"):
                raise
            actions = await asyncio.to_thread(self._store.list_run_actions, r_ref)
            if not any(action.get("pending_reconciliation") or action.get("active_claim") for action in actions):
                raise
            exc = ExecutionStoppedError("reconciliation_required", str(exc), exc.action_ref)
        if isinstance(exc, ExecutionStoppedError) and exc.reason_category == "artifact_binding_unverified":
            actions = (
                await asyncio.to_thread(self._store.list_run_actions, r_ref)
                if hasattr(self._store, "list_run_actions")
                else []
            )
            if any(action.get("pending_reconciliation") or action.get("active_claim") for action in actions):
                exc = ExecutionStoppedError("reconciliation_required", "action outcome is not established")
            else:
                await self._finish(
                    db,
                    task_ref,
                    r_ref,
                    context,
                    {
                        "status": "failed",
                        "content": "",
                        "error": exc.detail,
                        "error_category": exc.reason_category,
                    },
                    run=run,
                    expected_revision=live_revision["value"],
                    lease=lease,
                )
                return
        if isinstance(exc, ExecutionStoppedError) and exc.reason_category.startswith("approval_"):
            await self._finish(
                db,
                task_ref,
                r_ref,
                context,
                {
                    "status": "failed",
                    "content": "",
                    "error": exc.reason_category,
                    "error_category": exc.reason_category,
                },
                run=run,
                expected_revision=live_revision["value"],
                lease=lease,
            )
            return
        if (
            isinstance(exc, ExecutionStoppedError)
            and exc.reason_category == "reconciliation_required"
            and context.workflow_parent is None
        ):
            # A conservative stop settles immediately: the missing or
            # unestablished receipt can never be created by a
            # re-dispatch, so the task parks in reconciliation instead
            # of burning the retry budget on a deterministic stop.
            # Workflow children keep the deterministic failed
            # convergence below (the parent's on_failure is their
            # orchestration handling).
            await db.commit()
            await asyncio.to_thread(
                self._store.apply_task_state,
                task_ref,
                TaskLifecycleState.RECONCILIATION_REQUIRED,
                expected_revision=live_revision["value"],
                extra_update={"reconciliation_reason": str(exc)[:512]},
                **({"lease": lease} if lease is not None else {}),
            )
            return
        if context.workflow_parent is None:
            raise
        # A workflow child converges deterministically: an execution
        # failure becomes a failed terminal (which auto-calls the
        # parent) instead of the worker's retry budget — orchestration
        # handling is the parent's declared on_failure.
        await db.commit()
        await self._finish(
            db,
            task_ref,
            r_ref,
            context,
            {"status": "failed", "content": "", "error": str(exc)},
            run=run,
            expected_revision=live_revision["value"],
            lease=lease,
        )
        return
    if hasattr(self._store, "list_run_actions"):
        actions = await asyncio.to_thread(self._store.list_run_actions, r_ref)
        if any(action.get("pending_reconciliation") or action.get("active_claim") for action in actions):
            await db.commit()
            await asyncio.to_thread(
                self._store.apply_task_state,
                task_ref,
                TaskLifecycleState.RECONCILIATION_REQUIRED,
                expected_revision=live_revision["value"],
                extra_update={"reconciliation_reason": "action outcome is not established"},
                **({"lease": lease} if lease is not None else {}),
            )
            return
    await self._finish(
        db,
        task_ref,
        r_ref,
        context,
        outcome,
        run=run,
        expected_revision=live_revision["value"],
        lease=lease,
    )
