"""M2-T3 real-wiring acceptance: one authoritative pre-approval evaluation.

The production Controller executor and the production Deep Agents gateway —
real ``PlatformTaskDispatcher``, real ``ToolRegistry``, real
``_ProductionRuntimePort`` and ``PlatformGovernance`` — consult the SAME
chain that judges at dispatch (hard deny, ceiling, parameters and provenance
on the registry's trusted metadata, sandbox feasibility) BEFORE any approval
is asked or consumed. Each refusal leaves zero asks, zero consumption and
zero dispatch and an authoritative evidence row; only an admissible action
reaches the approval wait. Only the model and the business boundary are
doubles; the registry, the governance facade and the gateway are real.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from hecate_durable.contracts.durable import TaskLifecycleState
from hecate_durable.contracts.references import BackendRef, RefKind
from hecate_runtime.errors import ApprovalWaitSignal
from hecate_runtime.tool_access import RuleAction, ToolRule
from sqlalchemy import func, select

from hecate.execution.approval_decision import ApprovalDecisionService
from hecate.execution.kill_switch import KillSwitchService
from hecate.execution.task_control import TaskControlService, task_ref_of
from hecate.models.agent_deployment import AgentDeploymentModel
from hecate.models.agent_principal import AgentPrincipalModel, PrincipalLifecycle
from hecate.models.agent_version import AgentVersionModel
from hecate.models.approval import ApprovalAuthorityModel
from hecate.models.run import RunModel
from hecate.models.tool import ToolModel
from hecate.models.tool_decision import ToolDecisionModel
from hecate.models.user import UserModel
from hecate.models.workspace_member import WorkspaceMemberModel, WorkspaceRole
from tests.test_execution.conftest import HARNESS_OWNER as OWNER
from tests.test_execution.conftest import HARNESS_WS as WS
from tests.test_execution.test_harness_platform_migration import OWNER as HOWNER
from tests.test_execution.test_harness_platform_migration import WS as HWS
from tests.test_execution.test_harness_platform_migration import _wait_terminal, harness_env  # noqa: F401 - fixture

T3_TOOL = "t3_ship_order"
VALID_ARGS = {"order_id": "SO-1"}
INVALID_ARGS = {"order_id": "model-chosen"}
# The registry's trusted schema is stricter than the model-visible one, so a
# proposal the harness gateway accepts still fails the authoritative check.
STRICT_SCHEMA = {
    "type": "object",
    "properties": {"order_id": {"type": "string", "pattern": "^SO-\\d+$"}},
    "required": ["order_id"],
    "additionalProperties": False,
}
LOOSE_SCHEMA = {"type": "object", "properties": {"order_id": {"type": "string"}}, "required": ["order_id"]}
PREFLIGHT = "platform-preflight"
ASK_BUNDLE_RULES = [ToolRule(action=RuleAction.ASK, pattern=T3_TOOL)]


class ScriptedLLM:
    """Proposes ONE ``t3_ship_order`` call with the chosen arguments, then answers."""

    def __init__(self) -> None:
        self.arguments = INVALID_ARGS
        self.calls: list[list[dict]] = []
        self.before_proposal = None

    async def _before_proposal(self) -> None:
        if self.before_proposal is not None:
            callback, self.before_proposal = self.before_proposal, None
            await callback()

    def _tool_call(self) -> dict[str, Any]:
        return {
            "id": "t3-call-1",
            "type": "function",
            "function": {"name": T3_TOOL, "arguments": json.dumps(self.arguments)},
        }

    @staticmethod
    def _receipts(messages: list[dict]) -> int:
        return sum(1 for m in messages if isinstance(m, dict) and m.get("role") == "tool")

    async def chat(self, *, messages, model=None, tools=None, **_kwargs):
        self.calls.append([dict(m) for m in messages])
        if self._receipts(messages) >= 1:
            return SimpleNamespace(
                content="done",
                model=model or "stub-model",
                tool_calls=None,
                finish_reason="stop",
                usage={"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
            )
        await self._before_proposal()
        return SimpleNamespace(
            content="",
            model=model or "stub-model",
            tool_calls=[self._tool_call()],
            finish_reason="tool_calls",
            usage={"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
        )

    async def chat_stream(self, *, messages, model=None, tools=None, **_kwargs):
        self.calls.append(list(messages))
        if self._receipts(messages) >= 1:
            yield {"content": "done", "tool_calls": None}
            yield {"content": "", "finish_reason": "stop", "tool_calls": None}
            return
        await self._before_proposal()
        call = self._tool_call()
        yield {
            "content": "",
            "tool_calls": [
                SimpleNamespace(
                    index=0,
                    id=call["id"],
                    type="function",
                    function=SimpleNamespace(name=T3_TOOL, arguments=call["function"]["arguments"]),
                )
            ],
        }
        yield {"content": None, "tool_calls": None}


class RecordingExecutor:
    """The business boundary behind the real ToolRegistry — an independent counter."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def execute(self, name, args, context=None):
        self.calls.append((name, dict(args or {})))
        return {"status": "ok"}


@pytest.fixture
def llm_stub(monkeypatch: pytest.MonkeyPatch) -> ScriptedLLM:
    stub = ScriptedLLM()
    import hecate_llm.service as llm_module

    monkeypatch.setattr(llm_module, "llm_service", stub)
    return stub


@pytest.fixture
def business(monkeypatch: pytest.MonkeyPatch) -> RecordingExecutor:
    """The REAL ToolRegistry over an independent recording executor."""
    import hecate.core.composition.entry_assembly as entry_assembly
    from hecate.tools.tool.registry import ToolRegistry

    executor = RecordingExecutor()

    def _build(db, skill_ref_manifest=None, *, workspace_id=None, **kwargs):
        return ToolRegistry(db=db, builtin_executor=executor, workspace_id=workspace_id)

    monkeypatch.setattr(entry_assembly, "build_tool_registry", _build)
    monkeypatch.setattr(entry_assembly, "get_shared_event_store", lambda: None)
    return executor


@pytest.fixture
def asks(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Every approval the Controller path asks for, recorded at the callback."""
    import hecate.core.composition.guardrail_platform as guardrail_platform

    asked: list[dict[str, Any]] = []

    class AskRecorder:
        async def request_approval(self, tool_name, arguments, risk_level, context):
            asked.append({"tool": tool_name, "arguments": dict(arguments)})
            raise ApprovalWaitSignal(
                tool_name, dict(arguments), risk_level, {"tool_call_id": context.get("tool_call_id")}
            )

    async def _guardrails(*args: Any, **kwargs: Any) -> Any:
        return SimpleNamespace(
            rules=list(ASK_BUNDLE_RULES),
            access_policy=None,
            approval_callback=AskRecorder(),
            middleware_chains=None,
            denial_tracker=None,
        )

    monkeypatch.setattr(guardrail_platform, "assemble_guardrails", _guardrails)
    return asked


def _freeze(monkeypatch: pytest.MonkeyPatch, verdict: str) -> list[Any]:
    """Stub the T4 freeze service at the shared ``check_action`` contract."""
    from hecate.execution.governance_revocation import PrincipalLifecycleRevocation

    seen: list[Any] = []

    async def check_action(self, context):  # noqa: ANN001 - contract stub
        seen.append(context)
        return verdict

    monkeypatch.setattr(PrincipalLifecycleRevocation, "check_action", check_action)
    return seen


async def _assert_verified_scope(env, task_id, workspace_id, seen) -> None:
    async with env["session_factory"]() as db:
        run = (await db.execute(select(RunModel).where(RunModel.task_id == task_id))).scalars().one()
        expected = (str(workspace_id), str(env["agent_id"]), str(run.deployment_id), str(task_id))
    assert seen
    for context in seen:
        assert (
            context.workspace_id,
            context.principal.agent_principal,
            context.deployment_id,
            context.task_ref,
        ) == expected


async def _declare(session_factory, agent_id, workspace_id, *, version_no: int) -> None:
    """The approval-declared write tool row and an agent version bound to it."""
    async with session_factory() as db:
        db.add(
            ToolModel(
                name=T3_TOOL,
                description="Ship an order (approval-declared business write)",
                parameters=STRICT_SCHEMA,
                returns={"type": "object"},
                source="builtin",
                workspace_id=workspace_id,
                risk_level="HIGH",
                approval_required=True,
            )
        )
        version = AgentVersionModel(
            agent_id=agent_id,
            version=version_no,
            config_snapshot={"model": "stub", "tools": [T3_TOOL]},
            content_hash="e" * 64,
        )
        db.add(version)
        await db.flush()
        deployment = (
            (await db.execute(select(AgentDeploymentModel).where(AgentDeploymentModel.agent_id == agent_id)))
            .scalars()
            .first()
        )
        deployment.agent_version_id = version.id
        await db.commit()


async def _activate_workspace(session_factory, workspace_id, owner_id) -> None:
    async with session_factory() as db:
        db.add(WorkspaceMemberModel(workspace_id=workspace_id, user_id=owner_id, role=WorkspaceRole.ADMIN))
        await db.commit()
        receipt = await KillSwitchService(db).activate(
            workspace_id=workspace_id,
            actor_id=owner_id,
            scope="workspace",
            reason="integration test",
            operation_id="t4-policy-freeze",
        )
        assert receipt.outcome == "activated"


async def _set_lifecycle(session_factory, agent_id, lifecycle: PrincipalLifecycle) -> None:
    async with session_factory() as db:
        principal = (
            (await db.execute(select(AgentPrincipalModel).where(AgentPrincipalModel.agent_id == agent_id)))
            .scalars()
            .first()
        )
        principal.lifecycle = lifecycle
        await db.commit()


async def _approval_count(session_factory) -> int:
    async with session_factory() as db:
        return (await db.execute(select(func.count()).select_from(ApprovalAuthorityModel))).scalar_one()


async def _approval(session_factory, approval_ref: str) -> ApprovalAuthorityModel | None:
    async with session_factory() as db:
        return (
            (
                await db.execute(
                    select(ApprovalAuthorityModel).where(ApprovalAuthorityModel.approval_ref == approval_ref)
                )
            )
            .scalars()
            .first()
        )


async def _evidence(session_factory, origin: str = PREFLIGHT) -> list[ToolDecisionModel]:
    async with session_factory() as db:
        rows = (
            (await db.execute(select(ToolDecisionModel).where(ToolDecisionModel.evidence_origin == origin)))
            .scalars()
            .all()
        )
    return list(rows)


def _assert_refused_before_approval(
    business: RecordingExecutor,
    asks: list[dict[str, Any]],
    approvals: int,
    evidence: list[ToolDecisionModel],
    layer: str,
    violation: str,
) -> None:
    assert asks == [], "a refused action never asks a human"
    assert business.calls == [], "a refused action never reaches the business boundary"
    assert approvals == 0, "a refused action never mints an approval record"
    assert evidence, "the pre-approval refusal leaves authoritative evidence"
    last = evidence[-1]
    assert (last.decision, last.decision_layer, last.violation) == ("deny", layer, violation)
    assert last.policy_version and last.policy_digest, "refusals still name the effective policy"
    assert last.input_attributes["tool_metadata"]["name"] == T3_TOOL, "trusted registry facts were read"


async def _approve(
    env: Any,
    task_uuid: uuid.UUID,
    *,
    approval_ref: str | None,
    wait_token: str | None,
    expected_revision: int,
    decided_by: str,
) -> None:
    async with env["session_factory"]() as db:
        service = TaskControlService(
            db,
            store=env["suite"].store,
            recorder=env["suite"].recorder,
            backend="postgres",
            ledger_source="core",
            session_factory=env["session_factory"],
            dispatcher=None,
            worker=None,
        )
        await ApprovalDecisionService.of(service).submit_decision(
            HWS,
            task_uuid,
            operation_id=f"op-approve-{uuid.uuid4().hex[:8]}",
            approval_ref=approval_ref,
            decision="approve",
            reason="test approve",
            wait_token=wait_token,
            expected_revision=expected_revision,
            decided_by=decided_by,
        )


# -- Controller: real dispatcher, real registry, real port and governance ----------


async def _controller_submit(harness, goal: str) -> Any:
    import hecate.execution.task_control as task_control_module

    original_spawn = task_control_module._spawn_background
    task_control_module._spawn_background = lambda coro: coro.close()
    try:
        async with harness["session_factory"]() as db:
            return await TaskControlService(
                db,
                store=harness["store"],
                recorder=harness["store"],
                backend="postgres",
                ledger_source="core",
                session_factory=harness["session_factory"],
            ).submit(
                workspace_id=WS,
                user_id=OWNER,
                goal=goal,
                agent_id=harness["agent_id"],
                input={"messages": [{"role": "user", "content": "ship it"}]},
            )
    finally:
        task_control_module._spawn_background = original_spawn


async def _controller_run_once(harness, task_ref) -> Any:
    from hecate_durable.worker import DurableWorker

    from hecate.execution.task_dispatcher import PlatformTaskDispatcher

    worker = DurableWorker(
        harness["store"],
        PlatformTaskDispatcher(harness["store"], harness["session_factory"]),
        leases=harness["store"].leases,
    )
    await worker.dispatch_once(task_ref)
    return harness["store"].get_task_state(task_ref)


@pytest.mark.parametrize(
    ("case", "layer", "violation"),
    [
        ("schema", "parameters", "parameter_invalid"),
        ("principal_revoked", "hard_deny", "principal_revoked"),
        ("kill_switch", "hard_deny", "kill_switch_workspace"),
    ],
)
async def test_controller_refuses_before_asking_through_the_real_chain(
    harness, llm_stub, business, asks, monkeypatch, case, layer, violation
) -> None:
    """Schema, revocation and kill-switch refusals never reach the approval callback."""
    await _declare(harness["session_factory"], harness["agent_id"], WS, version_no=2)
    result = await _controller_submit(harness, f"t3 controller {case}")
    if case == "principal_revoked":
        seen = _freeze(monkeypatch, violation)
    elif case == "kill_switch":

        async def activate_before_tool():
            await _activate_workspace(harness["session_factory"], WS, OWNER)

        llm_stub.before_proposal = activate_before_tool
    state = await _controller_run_once(harness, result.task_ref)
    if case == "principal_revoked":
        await _assert_verified_scope(harness, uuid.UUID(result.task_ref.id), WS, seen)
    assert state.lifecycle_state.value != "waiting_approval", state.extra
    _assert_refused_before_approval(
        business,
        asks,
        await _approval_count(harness["session_factory"]),
        await _evidence(harness["session_factory"]),
        layer,
        violation,
    )


async def test_controller_asks_once_for_an_admissible_action(harness, llm_stub, business, asks) -> None:
    await _declare(harness["session_factory"], harness["agent_id"], WS, version_no=2)
    llm_stub.arguments = VALID_ARGS
    result = await _controller_submit(harness, "t3 controller admissible")
    state = await _controller_run_once(harness, result.task_ref)
    # Admissible: the approval callback is consulted exactly once and nothing
    # is dispatched before the decision.
    assert asks == [{"tool": T3_TOOL, "arguments": VALID_ARGS}]
    assert business.calls == []
    assert state.lifecycle_state.value == "waiting_approval", state.extra
    assert await _approval_count(harness["session_factory"]) == 1
    evidence = await _evidence(harness["session_factory"])
    assert evidence[-1].decision == "require_approval" and evidence[-1].decision_layer == "approval"


# -- Deep Agents: real harness gateway, real registry, real port and governance ----


@pytest.fixture
async def harness_real(harness_env, monkeypatch):  # noqa: F811 - pytest fixture
    """``harness_env`` with the PRODUCTION port: only the model and the business
    boundary are doubles; the registry, the governance facade and the Deep
    Agents gateway are the real assembly."""
    import hecate.core.composition.entry_assembly as entry_assembly
    import hecate.core.composition.guardrail_platform as guardrail_platform
    import hecate.execution.harness_migration as harness_migration

    executor = RecordingExecutor()

    def _build(db, skill_ref_manifest=None, *, workspace_id=None, **kwargs):
        from hecate.tools.tool.registry import ToolRegistry

        return ToolRegistry(db=db, builtin_executor=executor, workspace_id=workspace_id)

    async def _load_tools(db, tool_names, *, workspace_id=None):
        return [{"type": "function", "function": {"name": T3_TOOL, "description": "ship", "parameters": LOOSE_SCHEMA}}]

    async def _guardrails(*args: Any, **kwargs: Any) -> Any:
        return SimpleNamespace(
            rules=list(ASK_BUNDLE_RULES),
            access_policy=None,
            approval_callback=None,
            middleware_chains=None,
            denial_tracker=None,
        )

    persist_binding = harness_migration.persist_harness_binding

    async def start_transaction_and_persist(db, *args, **kwargs):
        from sqlalchemy import text

        await db.execute(text("BEGIN"))
        await persist_binding(db, *args, **kwargs)

    monkeypatch.setattr(entry_assembly, "build_tool_registry", _build)
    monkeypatch.setattr(entry_assembly, "load_agent_tools", _load_tools)
    monkeypatch.setattr(entry_assembly, "get_shared_event_store", lambda: None)
    monkeypatch.setattr(guardrail_platform, "assemble_guardrails", _guardrails)
    monkeypatch.setattr(harness_migration, "persist_harness_binding", start_transaction_and_persist)
    await _declare(harness_env["session_factory"], harness_env["agent_id"], HWS, version_no=2)
    harness_env["business"] = executor
    return harness_env


async def _harness_submit(env, worker) -> uuid.UUID:
    """Submit without the background dispatch; the test drives the worker."""
    import hecate.execution.task_control as task_control_module

    original_spawn = task_control_module._spawn_background
    task_control_module._spawn_background = lambda coro: coro.close()
    try:
        async with env["session_factory"]() as db:
            result = await TaskControlService(
                db,
                store=env["suite"].store,
                recorder=env["suite"].recorder,
                backend="postgres",
                ledger_source="core",
                session_factory=env["session_factory"],
                dispatcher=None,
                worker=worker,
            ).submit(
                workspace_id=HWS,
                user_id=HOWNER,
                goal="run the harness loop",
                agent_id=env["agent_id"],
                input={
                    "messages": [{"role": "user", "content": "check the stock"}],
                    "controller_loop": True,
                    "controller": {"max_turns": 4},
                },
            )
    finally:
        task_control_module._spawn_background = original_spawn
    return uuid.UUID(result.task_ref.id)


async def _harness_worker(env):
    from hecate_durable.worker import DurableWorker

    from hecate.execution.task_dispatcher import PlatformTaskDispatcher

    return DurableWorker(
        env["store"], PlatformTaskDispatcher(env["store"], env["session_factory"]), leases=env["store"].leases
    )


@pytest.mark.parametrize(
    ("case", "layer", "violation"),
    [
        ("schema", "parameters", "parameter_invalid"),
        ("kill_switch", "hard_deny", "kill_switch_workspace"),
    ],
)
async def test_harness_withholds_before_the_approval_gate_through_the_real_chain(
    harness_real, llm_stub, case, layer, violation
) -> None:
    """The gateway withholds a refused action: no gate consultation, no durable approval, no dispatch."""
    env = harness_real
    worker = await _harness_worker(env)
    task_uuid = await _harness_submit(env, worker)
    if case == "kill_switch":
        await _activate_workspace(env["session_factory"], HWS, HOWNER)
    await worker.dispatch_once(task_ref_of(task_uuid))
    record = await _wait_terminal(env, task_uuid, waiting_ok=True)
    # Never an approval wait: the task finishes on the withheld receipt.
    assert record.lifecycle_state is TaskLifecycleState.SUCCEEDED, record.extra
    assert all(name != T3_TOOL for name, _ in env["business"].calls)
    _assert_refused_before_approval(
        env["business"],
        [],
        await _approval_count(env["session_factory"]),
        await _evidence(env["session_factory"]),
        layer,
        violation,
    )


@pytest.mark.parametrize("revocation", [None, "principal_revoked", "kill_switch_workspace"])
async def test_harness_asks_once_and_rechecks_approval_on_resume(harness_real, llm_stub, revocation) -> None:
    """Admissible: one park with a PENDING approval and zero dispatch. Revoked
    before the resume, the approved action is neither consumed nor dispatched:
    the platform records a denial against the original action identity."""
    env = harness_real
    llm_stub.arguments = VALID_ARGS
    approver = uuid.uuid4()
    async with env["session_factory"]() as db:
        db.add(UserModel(id=approver, email=f"approver-{approver.hex[:8]}@example.com", hashed_password="x"))
        await db.commit()
    worker = await _harness_worker(env)
    task_uuid = await _harness_submit(env, worker)
    await worker.dispatch_once(task_ref_of(task_uuid))
    record = await _wait_terminal(env, task_uuid, waiting_ok=True)
    assert record.lifecycle_state is TaskLifecycleState.WAITING_APPROVAL, record.extra
    wait = (record.extra or {}).get("wait") or {}
    contract = wait.get("contract_ref") or {}
    assert contract.get("tool_name") == T3_TOOL
    assert env["business"].calls == [] and await _approval_count(env["session_factory"]) == 1
    ask = (await _evidence(env["session_factory"]))[-1]
    assert ask.decision == "require_approval"

    await _approve(
        env,
        task_uuid,
        approval_ref=contract.get("approval_ref"),
        wait_token=wait.get("wait_token"),
        expected_revision=record.revision,
        decided_by=str(approver),
    )
    if revocation is None:
        await worker.dispatch_once(task_ref_of(task_uuid))
        record = await _wait_terminal(env, task_uuid)
        rows = await _evidence(env["session_factory"], "platform-boundary")
        assert env["business"].calls == [(T3_TOOL, VALID_ARGS)], (
            record.lifecycle_state,
            [(row.decision, row.reason, row.action_ref) for row in rows],
        )
        assert rows[-1].decision == "allow" and rows[-1].action_ref == ask.action_ref
        binding = await _approval(env["session_factory"], str(contract.get("approval_ref")))
        assert binding is not None and binding.consumed_by_invocation_id == ask.action_ref
        return

    # The principal is revoked while the approved action waits for its resume.
    if revocation == "kill_switch_workspace":
        await _activate_workspace(env["session_factory"], HWS, HOWNER)
    else:
        await _set_lifecycle(env["session_factory"], env["agent_id"], PrincipalLifecycle.REVOKED)
    await worker.dispatch_once(task_ref_of(task_uuid))
    record = await _wait_terminal(env, task_uuid)
    assert record.lifecycle_state is not TaskLifecycleState.WAITING_APPROVAL, record.extra
    rows = await _evidence(env["session_factory"])
    denials = [row for row in rows if row.action_ref == ask.action_ref and row.decision == "deny"]
    # Either recovery guard may fire first, both before any consumption or
    # dispatch: the gateway's authoritative preflight records the revocation
    # against the ORIGINAL action identity, or the dispatcher's resume
    # admission re-validation stops the pass before the harness is assembled
    # again (the principal is no longer active -> reconciliation on the same
    # identity).
    if denials:
        denial = denials[-1]
        assert (denial.decision, denial.decision_layer, denial.violation) == (
            "deny",
            "hard_deny",
            revocation,
        )
        assert denial.action_ref == ask.action_ref
    else:
        assert revocation == "principal_revoked"
        assert record.lifecycle_state is TaskLifecycleState.RECONCILIATION_REQUIRED, (
            record.extra,
            [(row.decision, row.decision_layer, row.violation, row.action_ref) for row in rows],
        )
        assert "principal is not active" in str(record.extra)
    assert env["business"].calls == [], "zero dispatch after the revocation"
    binding = await _approval(env["session_factory"], str(contract.get("approval_ref")))
    assert binding is not None and binding.consumed_by_invocation_id is None, "the approval was never consumed"
    async with env["session_factory"]() as db:
        run = (await db.execute(select(RunModel).where(RunModel.task_id == task_uuid))).scalars().first()
    assert run is not None
    actions = await asyncio.to_thread(env["store"].list_run_actions, BackendRef(RefKind.RUN, "hecate", str(run.id)))
    assert not [action for action in actions if (action.get("intent") or {}).get("action_name") == T3_TOOL]
