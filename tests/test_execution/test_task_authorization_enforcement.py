"""S01 task authorization limit baseline (M1-T5a) — rework round.

Task-level static authorization snapshots: the server freezes the snapshot
AND its enforcement surface from authoritative principal metadata at
submission (never client-reported); the durable submission, the registered
run and every fresh attempt carry the same frozen pair; replay and resume
verify the pair against the durable submission (a persisted mutation — even
a structurally valid one — closes the dispatch), and actions exceeding the
frozen ``max_grantable_scope`` or violating ``egress_policy`` are
hard-denied BEFORE dispatch with a visible denial receipt — zero approval
records — while legal steps of the same task continue.

Layers covered here:

- the durable task-control flow on the shared test harness (real
  TaskControlService → durable submission → registration → run snapshot →
  admission validation → conservative recovery), reusing the existing
  durable-store test facilities instead of a file-local engine;
- the dispatch-time wrapper, which enforces against the FROZEN surface
  (never the live principal configuration);
- a real-executor regression: the full dispatch chain with a scripted
  model proposing an out-of-scope write and then a legal read — the
  denial receipt is visible, approval records stay at zero, and the legal
  action executes in the same task.
"""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import func, select, update

from hecate.contracts.execution.request import TaskAuthorizationSnapshot
from hecate.execution.task_authorization import (
    DENIAL_SCOPE_EXCEEDED,
    PrincipalTaskAuthorizationPolicy,
    TaskActionDenial,
    TaskAuthorizationSurface,
    TaskAuthorizedAccessPolicy,
    check_task_action_authorization,
)
from hecate.execution.task_control import TaskControlService
from hecate.execution.task_run_registry import TaskRunRegistry, TaskRunValidationError
from hecate.models.agent_principal import AgentPrincipalModel
from hecate.models.agent_version import AgentVersionModel
from hecate.models.approval import ApprovalAuthorityModel
from hecate.models.run import RunModel
from hecate.models.tool import ToolModel
from hecate.models.workspace_member import WorkspaceMemberModel, WorkspaceRole
from tests.test_execution.conftest import HARNESS_OWNER as OWNER
from tests.test_execution.conftest import HARNESS_WS as WS

DENIED_TOOL = "calendar_write"
LEGAL_TOOL = "docs_search"

SURFACE_DICT = {
    "scope_tool_patterns": {"docs:read": ["docs_*"], "calendar:write": ["calendar_*"]},
    "destination_arg_keys": ["url"],
}
SNAPSHOT_DICT = {
    "max_grantable_scope": ["docs:read"],
    "source_scopes": ["docs:read"],
    "egress_policy": {"allowed_destinations": ["vendor:openai"], "hard_deny_destinations": ["external:*"]},
}
SURFACE = TaskAuthorizationSurface.from_dict(SURFACE_DICT)


class ScriptedLLM:
    """Provider-boundary double: out-of-scope write, legal read, final answer.

    Termination rule (receipt-count based - the denial receipt text does
    not name the tool): after TWO tool receipts the model answers finally,
    whatever the receipts say (granted flow: one denial + one business
    result; ungranted flow: two denials).
    """

    def __init__(self) -> None:
        self.calls: list[list[dict]] = []

    @staticmethod
    def _tool_receipt_count(messages: list[dict]) -> int:
        return sum(1 for m in messages if isinstance(m, dict) and m.get("role") == "tool")

    def _stage(self, messages: list[dict]) -> str:
        count = self._tool_receipt_count(messages)
        if count == 0:
            return "out-of-scope"
        if count == 1:
            return "legal"
        return "final"

    async def chat(self, *, messages, model=None, tools=None, **_kwargs):
        self.calls.append([dict(m) for m in messages])
        stage = self._stage(messages)
        if stage == "final":
            return SimpleNamespace(
                content="final answer",
                model=model or "stub-model",
                tool_calls=None,
                finish_reason="stop",
                usage={"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
            )
        tool_name = LEGAL_TOOL if stage == "legal" else DENIED_TOOL
        arguments = '{"query": "q4"}' if stage == "legal" else '{"event": "board"}'
        call_id = "c1" if stage == "out-of-scope" else "c2"
        return SimpleNamespace(
            content="",
            model=model or "stub-model",
            tool_calls=[{"id": call_id, "type": "function", "function": {"name": tool_name, "arguments": arguments}}],
            finish_reason="tool_calls",
            usage={"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
        )

    async def chat_stream(self, *, messages, model=None, tools=None, **_kwargs):
        self.calls.append(list(messages))
        stage = self._stage(messages)
        if stage == "final":
            for token in ("final", " answer"):
                yield {"content": token, "tool_calls": None}
            yield {"content": "", "finish_reason": "stop", "tool_calls": None}
            return
        tool_name = LEGAL_TOOL if stage == "legal" else DENIED_TOOL
        arguments = '{"query": "q4"}' if stage == "legal" else '{"event": "board"}'
        call_id = "c1" if stage == "out-of-scope" else "c2"
        yield {
            "content": "",
            "tool_calls": [
                SimpleNamespace(
                    index=0,
                    id=call_id,
                    type="function",
                    function=SimpleNamespace(name=tool_name, arguments=arguments),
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
        return f"{name}-ok" if name == LEGAL_TOOL else "denied-write-should-not-happen"


@pytest.fixture
def llm_stub(monkeypatch: pytest.MonkeyPatch) -> ScriptedLLM:
    stub = ScriptedLLM()
    import hecate_llm.service as llm_module

    monkeypatch.setattr(llm_module, "llm_service", stub)
    return stub


@pytest.fixture
def tool_executor(monkeypatch: pytest.MonkeyPatch) -> RecordingExecutor:
    from hecate.tools.tool.builtin import BUILTIN_TOOL_DEFINITIONS
    from hecate.tools.tool.registry import ToolRegistry

    for name, spec in (
        (
            DENIED_TOOL,
            {
                "risk_level": "HIGH",
                "approval_required": False,
                "parameters": {"type": "object", "properties": {"event": {"type": "string"}}},
                "returns": {"type": "string"},
            },
        ),
        (
            LEGAL_TOOL,
            {
                "risk_level": "LOW",
                "approval_required": False,
                "parameters": {"type": "object", "properties": {"query": {"type": "string"}}},
                "returns": {"type": "string"},
            },
        ),
    ):
        monkeypatch.setitem(BUILTIN_TOOL_DEFINITIONS, name, spec)
    executor = RecordingExecutor()

    def _build(db, skill_ref_manifest=None, *, workspace_id=None):
        registry = ToolRegistry(db=db, builtin_executor=executor, workspace_id=workspace_id)
        registry._builtin_names = {DENIED_TOOL, LEGAL_TOOL}
        return registry

    import hecate.core.composition.entry_assembly as entry_assembly

    monkeypatch.setattr(entry_assembly, "build_tool_registry", _build)
    return executor


@pytest.fixture
async def authorized_agent(harness):
    """Give the harness agent a governed principal with server-side task
    authorization metadata and a version declaring both tools."""
    async with harness["session_factory"]() as db:
        principal = await db.get(AgentPrincipalModel, harness["agent_id"])
        principal.extra_metadata = {
            "task_authorization": {
                "max_grantable_scope": ["docs:read"],
                "source_scopes": ["docs:read"],
                "egress_policy": {"allowed_destinations": ["vendor:openai"], "hard_deny_destinations": ["external:*"]},
                "scope_tool_patterns": SURFACE_DICT["scope_tool_patterns"],
                "destination_arg_keys": SURFACE_DICT["destination_arg_keys"],
            }
        }
        db.add(
            ToolModel(
                name=DENIED_TOOL,
                description="Calendar write (out of the task's granted scopes)",
                parameters={"type": "object", "properties": {"event": {"type": "string"}}},
                source="builtin",
                workspace_id=WS,
            )
        )
        db.add(
            ToolModel(
                name=LEGAL_TOOL,
                description="Docs search (granted scope)",
                parameters={"type": "object", "properties": {"query": {"type": "string"}}},
                source="builtin",
                workspace_id=WS,
            )
        )
        agent_id = harness["agent_id"]
        version = AgentVersionModel(
            agent_id=agent_id,
            version=2,
            config_snapshot={"model": "stub-model", "tools": [DENIED_TOOL, LEGAL_TOOL]},
            content_hash="b" * 64,
        )
        db.add(version)
        await db.commit()

    from hecate.models.agent_deployment import AgentDeploymentModel

    async with harness["session_factory"]() as db:
        deployment = (
            (await db.execute(select(AgentDeploymentModel).where(AgentDeploymentModel.agent_id == agent_id)))
            .scalars()
            .first()
        )
        deployment.agent_version_id = version.id
        await db.commit()


def _platform_dispatcher(harness):
    from hecate.execution.task_dispatcher import PlatformTaskDispatcher

    return PlatformTaskDispatcher(harness["store"], harness["session_factory"])


async def _submit(harness, goal: str = "summarize the docs") -> Any:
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
                input={"messages": [{"role": "user", "content": "go"}]},
            )
    finally:
        task_control_module._spawn_background = original_spawn


async def _run_row(harness, task_id: uuid.UUID) -> RunModel:
    async with harness["session_factory"]() as db:
        run = (
            (await db.execute(select(RunModel).where(RunModel.task_id == task_id).order_by(RunModel.attempt_no)))
            .scalars()
            .first()
        )
        assert run is not None
        return run


class TestCheckActionAuthorization:
    def test_ungated_action_passes(self):
        snapshot = TaskAuthorizationSnapshot.from_dict(SNAPSHOT_DICT)
        assert check_task_action_authorization(snapshot, SURFACE, "write_report", {"path": "reports/q7.md"}) is None

    def test_granted_scope_passes(self):
        snapshot = TaskAuthorizationSnapshot.from_dict(SNAPSHOT_DICT)
        assert check_task_action_authorization(snapshot, SURFACE, "docs_search", {"query": "q"}) is None

    def test_exceeding_scope_is_denied(self):
        snapshot = TaskAuthorizationSnapshot.from_dict(SNAPSHOT_DICT)
        denial = check_task_action_authorization(snapshot, SURFACE, DENIED_TOOL, {})
        assert isinstance(denial, TaskActionDenial)
        assert denial.code == DENIAL_SCOPE_EXCEEDED
        assert "calendar:write" in denial.reason

    def test_hard_deny_destination_beats_allowlist(self):
        snapshot = TaskAuthorizationSnapshot.from_dict(SNAPSHOT_DICT)
        denial = check_task_action_authorization(snapshot, SURFACE, "web_post", {"url": "external:public-web"})
        assert denial is not None and denial.code == "egress_destination_hard_denied"

    def test_allowlist_denies_unlisted_destinations_and_receipt_omits_the_address(self):
        limits = dict(SNAPSHOT_DICT)
        limits["egress_policy"] = {"allowed_destinations": ["vendor:openai"]}
        snapshot = TaskAuthorizationSnapshot.from_dict(limits)
        denial = check_task_action_authorization(snapshot, SURFACE, "web_post", {"url": "https://other.example.com"})
        assert denial is not None and denial.code == "egress_destination_not_allowed"
        assert "other.example.com" not in denial.reason, "the receipt never carries the raw destination address"
        assert check_task_action_authorization(snapshot, SURFACE, "web_post", {"url": "vendor:openai"}) is None

    def test_empty_egress_allowlist_denies_destinations(self):
        snapshot = TaskAuthorizationSnapshot((), (), {"allowed_destinations": []})
        denial = check_task_action_authorization(snapshot, SURFACE, "web_post", {"url": "vendor:openai"})
        assert denial is not None and denial.code == "egress_destination_not_allowed"

    def test_nested_and_listed_destination_arguments_are_checked(self):
        snapshot = TaskAuthorizationSnapshot.from_dict(SNAPSHOT_DICT)
        denial = check_task_action_authorization(snapshot, SURFACE, "http_call", {"options": {"url": "external:evil"}})
        assert denial is not None and denial.code == "egress_destination_hard_denied"
        listed = check_task_action_authorization(
            snapshot, SURFACE, "http_call", {"targets": [{"url": "external:evil"}]}
        )
        assert listed is not None and listed.code == "egress_destination_hard_denied"


class TestContractFailClosed:
    def test_wire_shape_is_strict(self):
        with pytest.raises(ValueError):
            TaskAuthorizationSnapshot.from_dict({"max_grantable_scope": ["a"], "source_scopes": ["a"]})
        with pytest.raises(ValueError):
            TaskAuthorizationSnapshot.from_dict(
                {
                    "max_grantable_scope": ["a"],
                    "source_scopes": ["a"],
                    "egress_policy": {},
                    "extra": True,
                }
            )

    def test_non_string_scope_rejected(self):
        with pytest.raises(ValueError):
            TaskAuthorizationSnapshot(max_grantable_scope=("a", 1), source_scopes=(), egress_policy={})

    def test_snapshot_returns_detached_copies(self):
        policy = {"allowed_destinations": ["a"]}
        snapshot = TaskAuthorizationSnapshot((), (), policy)
        policy["allowed_destinations"].append("b")
        snapshot.egress_policy["allowed_destinations"].append("c")
        snapshot.to_dict()["egress_policy"]["allowed_destinations"].append("d")
        assert snapshot.egress_policy["allowed_destinations"] == ["a"]
        assert snapshot.to_dict()["egress_policy"]["allowed_destinations"] == ["a"]

    def test_surface_roundtrip_and_fail_closed(self):
        restored = TaskAuthorizationSurface.from_dict(SURFACE_DICT)
        assert restored.to_dict() == SURFACE_DICT
        with pytest.raises(ValueError):
            TaskAuthorizationSurface.from_dict({"scope_tool_patterns": {}})
        with pytest.raises(ValueError):
            TaskAuthorizationSurface.from_dict({"scope_tool_patterns": {1: ["x"]}, "destination_arg_keys": []})


class TestFrozenBasis:
    async def test_submit_freezes_snapshot_and_surface_into_run(self, harness, authorized_agent):
        result = await _submit(harness)
        run = await _run_row(harness, uuid.UUID(result.task_ref.id))
        snapshot_dict = (run.execution_snapshot or {}).get("authorization_snapshot")
        surface_dict = (run.execution_snapshot or {}).get("authorization_surface")
        assert snapshot_dict == SNAPSHOT_DICT
        assert surface_dict == SURFACE_DICT

    async def test_submit_without_principal_metadata_keeps_legacy_behavior(self, harness, authorized_agent):
        async with harness["session_factory"]() as db:
            principal = await db.get(AgentPrincipalModel, harness["agent_id"])
            principal.extra_metadata = {}
            await db.commit()
        result = await _submit(harness)
        run = await _run_row(harness, uuid.UUID(result.task_ref.id))
        snapshot = (run.execution_snapshot or {}).get("authorization_snapshot")
        assert snapshot is None and (run.execution_snapshot or {}).get("authorization_surface") is None

    async def test_registration_refuses_diverging_admitted_snapshot(self, harness, authorized_agent):
        result = await _submit(harness)
        run = await _run_row(harness, uuid.UUID(result.task_ref.id))

        from hecate.contracts.execution.references import BackendRef
        from hecate.execution.task_registration import ensure_submission_registration

        payload = {
            "workspace_id": str(WS),
            "identity_chain": run.identity_chain,
            "platform_run_id": str(run.id),
            "deployment_id": str(run.deployment_id),
            "backend_run_ref": run.backend_ref,
            "goal": "summarize the docs",
            "authorization_snapshot": {
                "max_grantable_scope": ["admin:all"],
                "source_scopes": [],
                "egress_policy": {},
            },
        }
        async with harness["session_factory"]() as db:
            with pytest.raises(TaskRunValidationError, match="authorization snapshot differs"):
                await ensure_submission_registration(
                    db, BackendRef.from_dict(result.task_ref.to_dict()), payload, sql_store=True
                )

    async def test_resume_closes_dispatch_on_persisted_valid_structured_surface_change(self, harness, authorized_agent):
        """A persisted mutation that is still structurally valid (widening the
        frozen surface) is caught against the durable submission at resume:
        the attempt converges to reconciliation instead of dispatching."""
        result = await _submit(harness)
        task_ref = result.task_ref
        run = await _run_row(harness, uuid.UUID(task_ref.id))

        widened = {**SURFACE_DICT, "scope_tool_patterns": {**SURFACE_DICT["scope_tool_patterns"], "admin:all": ["*"]}}
        async with harness["session_factory"]() as db:
            stored = await db.get(RunModel, run.id)
            assert stored is not None
            stored.execution_snapshot = {**(stored.execution_snapshot or {}), "authorization_surface": widened}
            await db.commit()

        from hecate_durable.worker import DurableWorker

        import hecate.execution.task_control as task_control_module

        original_spawn = task_control_module._spawn_background
        task_control_module._spawn_background = lambda coro: coro.close()
        try:
            worker = DurableWorker(harness["store"], _platform_dispatcher(harness), leases=harness["store"].leases)
            await worker.reconcile()
        finally:
            task_control_module._spawn_background = original_spawn

        state = harness["store"].get_task_state(task_ref)
        assert state.lifecycle_state.value == "reconciliation_required", state.extra
        reason = (state.extra or {}).get("reconciliation_reason", "")
        assert "authorization basis differs" in reason or "authorization surface differs" in reason, reason

    async def test_validate_refuses_corrupt_surface(self, harness, authorized_agent):
        result = await _submit(harness)
        run = await _run_row(harness, uuid.UUID(result.task_ref.id))
        async with harness["session_factory"]() as db:
            stored = await db.get(RunModel, run.id)
            assert stored is not None
            stored.execution_snapshot = {
                **(stored.execution_snapshot or {}),
                "authorization_surface": {"scope_tool_patterns": {}},
            }
            await db.commit()
        async with harness["session_factory"]() as db:
            registry = TaskRunRegistry(db)
            stored = await registry.get_run(run.id, WS)
            with pytest.raises(TaskRunValidationError, match="authorization surface is invalid"):
                await registry.validate_run_execution(stored)

    async def test_validate_refuses_surface_without_snapshot(self, harness, authorized_agent):
        result = await _submit(harness)
        run = await _run_row(harness, uuid.UUID(result.task_ref.id))
        async with harness["session_factory"]() as db:
            stored = await db.get(RunModel, run.id)
            assert stored is not None
            stored.execution_snapshot = {
                k: v for k, v in (stored.execution_snapshot or {}).items() if k != "authorization_snapshot"
            }
            await db.commit()
        async with harness["session_factory"]() as db:
            registry = TaskRunRegistry(db)
            stored = await registry.get_run(run.id, WS)
            with pytest.raises(TaskRunValidationError, match="must be admitted together"):
                await registry.validate_run_execution(stored)


class TestFrozenSurfaceEnforcement:
    async def test_dispatch_enforces_the_frozen_surface_not_the_live_config(self, harness, authorized_agent):
        """Changing the live principal metadata after admission cannot
        reinterpret the frozen limits: the dispatch wrapper is built from
        the surface frozen with the snapshot, and the enforcement denies
        out-of-frozen-surface actions even when the live grant widened."""
        from hecate_runtime.tool_access import AccessDecision

        async def scenario() -> Any:
            # Widen the LIVE principal config well beyond the frozen basis.
            async with harness["session_factory"]() as db:
                principal = await db.get(AgentPrincipalModel, harness["agent_id"])
                principal.extra_metadata = {
                    "task_authorization": {
                        "max_grantable_scope": ["docs:read", "calendar:write", "admin:all"],
                        "source_scopes": ["docs:read", "calendar:write"],
                        "egress_policy": {},
                        "scope_tool_patterns": SURFACE_DICT["scope_tool_patterns"],
                        "destination_arg_keys": SURFACE_DICT["destination_arg_keys"],
                    }
                }
                await db.commit()

            dispatcher = _platform_dispatcher(harness)
            dispatch_context = SimpleNamespace(workspace_id=WS, agent_id=harness["agent_id"])
            session_factory = harness["session_factory"]
            async with session_factory() as db:
                return await dispatcher._authorized_access_policy(
                    db,
                    dispatch_context,
                    {"authorization_snapshot": SNAPSHOT_DICT, "authorization_surface": SURFACE_DICT},
                    None,
                )

        wrapper = await scenario()
        assert isinstance(wrapper, TaskAuthorizedAccessPolicy)
        assert wrapper._surface.to_dict() == SURFACE_DICT, "the wrapper carries the frozen surface"
        assert wrapper._snapshot.max_grantable_scope == ("docs:read",), "the wrapper carries the frozen limits"

        assert wrapper.evaluate({"name": DENIED_TOOL}, [], {"tool_name": DENIED_TOOL}, {}) == AccessDecision.DENY

    def test_wrapper_denies_with_receipt_and_zero_approval_and_legal_continues(self):
        from hecate_runtime.decision_sink import decision_emitter
        from hecate_runtime.tool_access import AccessDecision

        class _RecordingInner:
            def __init__(self) -> None:
                self.calls: list[str] = []

            def evaluate(self, tool_meta, rules, context, arguments=None):
                self.calls.append(context.get("tool_name") or tool_meta.get("name"))
                return "execute"

        class _RecordingSink:
            def __init__(self) -> None:
                self.events: list[dict] = []

            def emit(self, event: dict) -> None:
                self.events.append(event)

        inner = _RecordingInner()
        sink = _RecordingSink()
        decision_emitter.set_sink(sink)
        try:
            wrapper = TaskAuthorizedAccessPolicy(
                inner,
                TaskAuthorizationSnapshot.from_dict(SNAPSHOT_DICT),
                SURFACE,
            )
            denied = wrapper.evaluate({"name": DENIED_TOOL, "risk_level": "HIGH"}, [], {"tool_name": DENIED_TOOL}, {})
            assert denied == AccessDecision.DENY
            assert inner.calls == [], "a hard deny must never reach the regular policy or approval path"
            receipt = sink.events[-1]
            assert receipt["decision"] == "deny"
            assert f"task_authorization: {DENIAL_SCOPE_EXCEEDED}" in receipt["reason"]

            legal = wrapper.evaluate({"name": LEGAL_TOOL}, [], {"tool_name": LEGAL_TOOL}, {"query": "q"})
            assert legal == "execute"
            assert inner.calls == [LEGAL_TOOL], "legal steps of the same task continue unaffected"
        finally:
            decision_emitter.disable()


class TestDerivedArtifacts:
    async def test_declared_artifacts_inherit_the_frozen_source_scopes(self, harness, authorized_agent, monkeypatch):
        """M1-T5a S07: artifacts the task declares derive from its inputs —
        the entry stamps the admitted snapshot's source_scopes onto the
        accepted artifact refs (and only those)."""
        from types import SimpleNamespace

        from hecate.execution.entry_service import EntryExecutionService
        from hecate.models.evidence import EvidenceModel

        result = await _submit(harness)
        run = await _run_row(harness, uuid.UUID(result.task_ref.id))

        own_evidence = EvidenceModel(
            session_id=uuid.uuid4(),
            workspace_id=WS,
            tool_name=LEGAL_TOOL,
            provenance={"source_scopes": ["origin:read"]},
        )
        foreign_evidence = EvidenceModel(session_id=uuid.uuid4(), workspace_id=WS, tool_name=LEGAL_TOOL)
        async with harness["session_factory"]() as db:
            db.add(own_evidence)
            db.add(foreign_evidence)
            await db.commit()

        async with harness["session_factory"]() as db:
            # Verify the artifact against the OWN evidence row only: the
            # foreign id stays unverifiable (workspace ownership check).
            await db.execute(select(EvidenceModel.id).where(EvidenceModel.id == own_evidence.id))
        service = EntryExecutionService.__new__(EntryExecutionService)
        service._db = None
        service._entry_name = "task-control"
        service._registry_session_factory = harness["session_factory"]

        declared = [
            {"kind": "artifact", "issuer_domain": "hecate", "id": str(own_evidence.id)},
            {"kind": "artifact", "issuer_domain": "hecate", "id": str(foreign_evidence.id)},
        ]
        # Mark the second row deleted so the ownership verification refuses
        # it (the extraction accepts only live workspace-owned rows).
        async with harness["session_factory"]() as db:
            stored = await db.get(EvidenceModel, foreign_evidence.id)
            stored.deleted = True
            await db.commit()

        correlation = SimpleNamespace(
            task_ref=SimpleNamespace(issuer_domain="hecate"),
            run_ref=SimpleNamespace(id=str(run.id)),
        )
        accepted, rejected = await service._extract_artifacts(
            {"declared_artifacts": declared},
            correlation,
            WS,
        )
        assert len(accepted) == 1 and accepted[0]["id"] == str(own_evidence.id)
        assert accepted[0]["source_scopes"] == ["docs:read", "origin:read"]
        assert all("source_scopes" not in ref for ref in rejected), "rejected refs carry no provenance stamp"
        async with harness["session_factory"]() as db:
            stored = await db.get(EvidenceModel, own_evidence.id)
            assert stored.provenance["source_scopes"] == ["docs:read", "origin:read"]

        async def unavailable(*args):
            raise RuntimeError("provenance storage unavailable")

        monkeypatch.setattr(service, "_persist_artifact_provenance", unavailable)
        accepted, rejected = await service._extract_artifacts({"declared_artifacts": declared[:1]}, correlation, WS)
        assert accepted == []
        assert rejected[0]["reason"] == "artifact provenance could not be verified"

    async def test_referencing_an_existing_artifact_preserves_trusted_sources_without_a_new_grant(self, harness):
        """Declaration metadata cannot erase or replace the persisted source dependency."""
        from hecate.execution.entry_service import EntryExecutionService
        from hecate.models.evidence import EvidenceModel

        result = await _submit(harness)
        run = await _run_row(harness, uuid.UUID(result.task_ref.id))
        evidence = EvidenceModel(
            session_id=uuid.uuid4(),
            workspace_id=WS,
            tool_name=LEGAL_TOOL,
            provenance={"source_scopes": ["docs:read", "crm:read"]},
        )
        async with harness["session_factory"]() as db:
            db.add(evidence)
            await db.commit()
        service = EntryExecutionService.__new__(EntryExecutionService)
        service._db = None
        service._entry_name = "task-control"
        service._registry_session_factory = harness["session_factory"]
        correlation = SimpleNamespace(
            task_ref=SimpleNamespace(issuer_domain="hecate"),
            run_ref=SimpleNamespace(id=str(run.id)),
        )
        reference = {
            "kind": "artifact",
            "issuer_domain": "hecate",
            "id": str(evidence.id),
            "source_scopes": ["client-supplied"],
        }
        accepted, rejected = await service._extract_artifacts(
            {"declared_artifacts": [reference, reference.copy()]}, correlation, WS
        )

        assert rejected == []
        assert accepted == [{**reference, "source_scopes": ["crm:read", "docs:read"]}]

    async def test_source_evidence_read_withholds_malformed_classification(self, db_session, default_workspace):
        """Malformed authority cannot turn protected evidence into legacy unclassified data."""
        from hecate.core.composition.runtime_port_adapter import create_runtime_port
        from hecate.models.evidence import EvidenceModel

        session_id = uuid.uuid4()
        for tool_name, provenance in (
            ("legacy", None),
            ("explicitly_unclassified", {"source_scopes": []}),
            ("authorized", {"source_scopes": ["docs:read"]}),
            ("missing_scope", {"source_scopes": ["docs:read", "finance:read"]}),
            ("malformed_empty", {"source_scopes": ""}),
            ("malformed_type", {"source_scopes": 0}),
            ("malformed_provenance", []),
        ):
            db_session.add(
                EvidenceModel(
                    session_id=session_id,
                    workspace_id=default_workspace.id,
                    tool_name=tool_name,
                    provenance=provenance,
                )
            )
        await db_session.flush()
        port = create_runtime_port(
            db_session,
            llm_service=None,
            workspace_id=default_workspace.id,
            identity={"allowed_source_scopes": ["docs:read"]},
        )

        assert {row["tool_name"] for row in await port.evidence_query(session_id)} == {
            "legacy",
            "explicitly_unclassified",
            "authorized",
        }


class TestPerPrincipalAndLiveResolution:
    async def test_principal_scopes_override_derives_per_calling_user(self, harness, authorized_agent):
        """Two calling principals on the same agent derive their own frozen
        grants from the server-side principal_scopes overrides."""
        other_user = "user-two"
        async with harness["session_factory"]() as db:
            principal = await db.get(AgentPrincipalModel, harness["agent_id"])
            principal.extra_metadata = {
                "task_authorization": {
                    "max_grantable_scope": ["docs:read"],
                    "source_scopes": ["docs:read"],
                    "egress_policy": {},
                    "principal_scopes": {
                        other_user: {
                            "max_grantable_scope": ["calendar:read"],
                            "source_scopes": ["calendar:read"],
                            "egress_policy": {},
                        }
                    },
                }
            }
            await db.commit()
            policy = PrincipalTaskAuthorizationPolicy()
            owner_grant = await policy.derive(db, workspace_id=WS, agent_id=harness["agent_id"], user_id=str(OWNER))
            other_grant = await policy.derive(db, workspace_id=WS, agent_id=harness["agent_id"], user_id=other_user)
        assert owner_grant.snapshot.max_grantable_scope == ("docs:read",)
        assert other_grant.snapshot.max_grantable_scope == ("calendar:read",)

    async def test_dispatcher_resolver_resolves_live_and_fail_closed(self, harness, authorized_agent):
        """The dispatch-stamped resolver re-derives the VERIFIED calling
        principal's scopes on every invocation, on its own session: a
        mid-run revocation reaches the next retrieval without re-dispatch,
        and resolution failure hides classified material."""
        dispatcher = _platform_dispatcher(harness)
        result = await _submit(harness)
        payload = harness["store"].get_task_input(result.task_ref)
        context = dispatcher._context_of(result.task_ref, payload)
        resolver = dispatcher._allowed_source_scopes(context)

        assert await resolver() == ["docs:read"]

        # Live revocation: clear the server-side metadata; the SAME resolver
        # fails closed on the next read.
        async with harness["session_factory"]() as db:
            principal = await db.get(AgentPrincipalModel, harness["agent_id"])
            principal.extra_metadata = {}
            await db.commit()
        assert await resolver() == []

    async def test_historical_derivation_uses_the_frozen_window_runs(self, harness, authorized_agent):
        """Derive scopes from message sessions, including runs admitted before the window."""

        from hecate_memory.memory.consolidation import ConsolidationUnit

        from hecate.execution.task_authorization import principal_source_scope_provider
        from hecate.models.memory import RecallMessageModel

        first = await _submit(harness, "window task A")

        async with harness["session_factory"]() as db:
            principal = await db.get(AgentPrincipalModel, harness["agent_id"])
            principal.extra_metadata = {
                "task_authorization": {
                    "max_grantable_scope": ["docs:read", "calendar:write"],
                    "source_scopes": ["docs:read", "calendar:write"],
                    "egress_policy": {},
                    "scope_tool_patterns": SURFACE_DICT["scope_tool_patterns"],
                    "destination_arg_keys": SURFACE_DICT["destination_arg_keys"],
                }
            }
            await db.commit()
        second = await _submit(harness, "window task B")

        provider = principal_source_scope_provider()
        unit = ConsolidationUnit(workspace_id=WS, agent_id=harness["agent_id"])
        first_run = await _run_row(harness, uuid.UUID(first.task_ref.id))
        second_run = await _run_row(harness, uuid.UUID(second.task_ref.id))
        window_start = datetime.now(UTC) + timedelta(days=1)
        window_end = window_start + timedelta(hours=1)

        def transcript(run, position):
            return RecallMessageModel(
                workspace_id=WS,
                agent_id=unit.agent_id,
                session_id=uuid.UUID(run.backend_ref["id"]),
                user_id=OWNER,
                role="assistant",
                content="derived test memory",
                content_hash=uuid.uuid4().hex,
                seq=position,
                created_at=window_start + timedelta(minutes=position),
            )

        async with harness["session_factory"]() as db:
            db.add(transcript(first_run, 1))
            await db.flush()
            assert await provider(db, unit, window_start, window_end) == ["docs:read"]

            db.add(transcript(second_run, 2))
            await db.flush()
            assert await provider(db, unit, window_start, window_end) == ["calendar:write", "docs:read"]
            assert await provider(db, unit, window_end, window_end + timedelta(hours=1)) == []


class TestKnownCredentialRegistry:
    @staticmethod
    def _digest(value: str) -> str:
        return hashlib.sha256(value.encode()).hexdigest()

    def test_collect_and_redact_server_known_credentials(self):
        """Composition collects settings-held plaintext credentials and the
        guards reference-ize their values inside free text."""

        from pydantic import SecretStr

        from hecate.core.composition.credential_registry import (
            collect_server_known_credentials,
            register_server_known_credentials,
        )

        class _FakeSettings:
            HECATE_API_KEYS = "s07known-alpha-credential,s07known-beta-credential"
            JWT_SECRET = SecretStr("s07known-jwt-secret-value,with-comma")
            EMBEDDING_API_KEY = ""

        values = collect_server_known_credentials(_FakeSettings())
        assert set(values) == {
            "s07known-alpha-credential",
            "s07known-beta-credential",
            "s07known-jwt-secret-value,with-comma",
        }

        from hecate_governance.secrets import (
            find_plaintext_secrets,
            known_credentials,
            redact_plaintext_secrets,
            register_known_credentials,
        )

        register_known_credentials(values)
        assert "s07known-alpha-credential" in known_credentials()
        payload = {"note": "header key-one s07known-alpha-credential inside"}
        clean, findings = redact_plaintext_secrets(payload)
        assert findings == ["note"]
        assert "s07known-alpha-credential" not in str(clean)
        assert "[secret_ref:redacted:" in clean["note"]
        assert find_plaintext_secrets(payload) == ["note"]
        assert "s07known-alpha-credential" not in str(redact_plaintext_secrets(payload)[0])

        # The production hook registers whatever the real settings hold
        # (the hermetic test settings declare none) without raising.
        assert register_server_known_credentials() >= 0

    def test_runtime_guard_redacts_registered_values(self):
        from hecate_runtime.credential_guard import (
            find_plaintext_credentials,
            redact_plaintext_credentials,
            register_known_credentials,
        )

        secret = "s07runtime-known-credential"
        register_known_credentials([secret])
        payload = {"log_line": f"request used {secret} at the edge"}
        assert find_plaintext_credentials(payload) == ["log_line"]
        clean, _findings = redact_plaintext_credentials(payload)
        assert secret not in str(clean)
        assert "[secret_ref:redacted:" in clean["log_line"]

    async def test_durable_persisted_rows_redact_registered_values(self, tmp_path):
        from hecate_durable.contracts.tools import ToolSideEffectClass
        from hecate_durable.credential_guard import register_known_credentials
        from hecate_durable.storage import SqlDurableStore

        from hecate.contracts.execution.durable import ActionIntent, ActionOutcome, ActionOutcomeRecord
        from hecate.contracts.execution.references import run_ref as backend_run_ref
        from hecate.contracts.execution.references import task_ref as backend_task_ref

        secret = "s07durable-known-credential"
        register_known_credentials([secret])
        store = SqlDurableStore(f"sqlite:///{tmp_path / 's07-known.db'}")
        store.create_schema()
        try:
            action_key = "s07-known-value-action"
            store.record_intent_ex(
                ActionIntent(
                    action_key=action_key,
                    action_name="free_text_action",
                    arguments_digest=self._digest("args"),
                    side_effect_class=ToolSideEffectClass.NON_IDEMPOTENT_WRITE,
                ),
                task_ref=backend_task_ref("hecate", "t-known"),
                run_ref=backend_run_ref("hecate", "r-known"),
            )
            store.claim(action_key)
            store.record_outcome_ex(
                ActionOutcomeRecord(action_key=action_key, outcome=ActionOutcome.SUCCEEDED),
                result_payload={"output": f"called with {secret} inline"},
            )
            actions = store.list_run_actions(backend_run_ref("hecate", "r-known"))
            serialized = str(actions[0]["result_payload"])
            assert secret not in serialized
            assert "[secret_ref:redacted:" in serialized
        finally:
            store.dispose()


class TestCitedEvidenceProductionChain:
    async def test_real_capture_read_and_revocation_for_two_principals(
        self, harness, authorized_agent, llm_stub, tool_executor, monkeypatch
    ):
        """The REAL cited-evidence chain: a dispatched task captures its tool
        outcomes with frozen provenance (production write, trusted sources
        at write time) → persisted rows → the evidence read boundary
        resolves each verified calling principal's CURRENT scopes, so two
        same-agent principals see different content and a mid-life
        revocation hides the content from the next inference read. Derived
        artifacts (backed by the same rows) are equally rejected."""
        from hecate_governance.secrets import register_known_credentials

        from hecate.core.composition.runtime_port_adapter import create_runtime_port
        from hecate.models.evidence import EvidenceModel
        from hecate.models.user import UserModel

        second_user = str(uuid.UUID(int=0xB2))
        sample_credential = "review-known-evidence-credential"
        register_known_credentials([sample_credential])
        execute_tool = tool_executor.execute

        async def execute_with_credential(*args, **kwargs):
            return f"{await execute_tool(*args, **kwargs)} {sample_credential}"

        monkeypatch.setattr(tool_executor, "execute", execute_with_credential)
        async with harness["session_factory"]() as db:
            principal = await db.get(AgentPrincipalModel, harness["agent_id"])
            principal.extra_metadata = {
                "task_authorization": {
                    "max_grantable_scope": ["docs:read"],
                    "source_scopes": ["docs:read"],
                    "egress_policy": {},
                    "scope_tool_patterns": SURFACE_DICT["scope_tool_patterns"],
                    "destination_arg_keys": SURFACE_DICT["destination_arg_keys"],
                    "principal_scopes": {
                        second_user: {
                            "max_grantable_scope": [],
                            "source_scopes": [],
                            "egress_policy": {},
                        }
                    },
                }
            }
            db.add(UserModel(id=uuid.UUID(int=0xB2), email="user-two@example.com", hashed_password="x" * 12))
            await db.commit()

        result = await _submit(harness, "cited evidence task")
        task_ref = result.task_ref

        from hecate_durable.worker import DurableWorker

        import hecate.execution.task_control as task_control_module

        original_spawn = task_control_module._spawn_background
        task_control_module._spawn_background = lambda coro: coro.close()
        try:
            worker = DurableWorker(harness["store"], _platform_dispatcher(harness), leases=harness["store"].leases)
            await worker.dispatch_once(task_ref)
        finally:
            task_control_module._spawn_background = original_spawn

        state = harness["store"].get_task_state(task_ref)
        assert state.lifecycle_state.value == "succeeded", state.extra

        async with harness["session_factory"]() as db:
            captured = list((await db.scalars(select(EvidenceModel).where(EvidenceModel.workspace_id == WS))).all())
        restricted_row = next(row for row in captured if "docs_search-ok" in (row.raw_content or ""))
        assert restricted_row.provenance["source_scopes"] == ["docs:read"]
        assert sample_credential not in (restricted_row.raw_content or "")
        assert sample_credential not in str(restricted_row.normalized_content)
        assert "[secret_ref:redacted:" in (restricted_row.raw_content or "")

        # The read boundary resolves each principal live: the granted
        # principal sees the evidence the inference would inject...
        dispatcher = _platform_dispatcher(harness)
        run = await _run_row(harness, uuid.UUID(task_ref.id))
        engine_session = str(run.backend_ref["id"])

        from dataclasses import replace

        payload = harness["store"].get_task_input(task_ref)
        context = dispatcher._context_of(task_ref, payload)

        async def read_as(user_id: str) -> list[EvidenceModel]:
            async with harness["session_factory"]() as db:
                resolver = dispatcher._allowed_source_scopes(replace(context, user_id=uuid.UUID(user_id)))
                port = create_runtime_port(
                    db,
                    llm_service=None,
                    workspace_id=WS,
                    identity={"resolve_source_scopes": resolver},
                )
                rows = await port.evidence_query(uuid.UUID(engine_session))
            return rows

        async with harness["session_factory"]() as db:
            granted_rows = await read_as(str(OWNER))
        granted_names = {row["tool_name"] for row in granted_rows}
        assert LEGAL_TOOL in granted_names and DENIED_TOOL in granted_names
        granted_docs = next(row for row in granted_rows if row["tool_name"] == LEGAL_TOOL)
        assert "docs_search-ok" in granted_docs["raw_content"]

        # ...the ungranted same-agent principal never receives any of it
        # (neither the legal result nor the denial receipt).
        ungranted_rows = await read_as(second_user)
        assert ungranted_rows == []
        assert all("docs_search-ok" not in str(row["raw_content"]) for row in ungranted_rows)

        # Mid-life revocation of the granted principal: the NEXT inference
        # read no longer injects the restricted evidence.
        import copy

        async with harness["session_factory"]() as db:
            principal = await db.get(AgentPrincipalModel, harness["agent_id"])
            block = copy.deepcopy(principal.extra_metadata["task_authorization"])
            block["principal_scopes"][str(OWNER)] = {
                "max_grantable_scope": [],
                "source_scopes": [],
                "egress_policy": {},
            }
            principal.extra_metadata = {"task_authorization": block}
            await db.commit()
        revoked_rows = await read_as(str(OWNER))
        assert revoked_rows == []
        assert all("docs_search-ok" not in str(row["raw_content"]) for row in revoked_rows)


class TestRealExecutorRegression:
    async def test_denied_receipt_visible_zero_approvals_legal_step_continues(
        self, harness, authorized_agent, llm_stub, tool_executor
    ):
        """The full real chain: dispatch → executor → denial receipt → the
        same task continues with the legal action; approval records stay at
        zero and the task completes."""
        result = await _submit(harness, "board notes summary")
        task_ref = result.task_ref
        # Promote the original initiator after admission. The approved tool
        # sees current membership; the out-of-scope write sees the old ceiling.
        async with harness["session_factory"]() as db:
            await db.execute(
                update(WorkspaceMemberModel)
                .where(WorkspaceMemberModel.workspace_id == WS, WorkspaceMemberModel.user_id == OWNER)
                .values(role=WorkspaceRole.ADMIN)
            )
            await db.commit()

        from hecate_durable.worker import DurableWorker

        import hecate.execution.task_control as task_control_module

        original_spawn = task_control_module._spawn_background
        task_control_module._spawn_background = lambda coro: coro.close()
        try:
            worker = DurableWorker(harness["store"], _platform_dispatcher(harness), leases=harness["store"].leases)
            await worker.dispatch_once(task_ref)
        finally:
            task_control_module._spawn_background = original_spawn

        state = harness["store"].get_task_state(task_ref)
        assert state.lifecycle_state.value == "succeeded", state.extra

        # The legal action executed exactly once; the out-of-scope write never did.
        assert [name for name, _args in tool_executor.calls] == [LEGAL_TOOL], tool_executor.calls

        # The denial receipt is visible in the conversation the model saw.
        denied_receipts = [
            message
            for call in llm_stub.calls
            for message in call
            if isinstance(message, dict)
            and message.get("role") == "tool"
            and "denied" in str(message.get("content", "")).lower()
        ]
        assert denied_receipts, "the hard deny must return a visible rejection receipt to the task"

        # Zero approval records: the hard deny never minted an authority row.
        async with harness["session_factory"]() as db:
            approvals = (await db.execute(select(func.count()).select_from(ApprovalAuthorityModel))).scalar_one()
        assert approvals == 0

        # The attempt carries the frozen basis.
        run = await _run_row(harness, uuid.UUID(task_ref.id))
        assert (run.execution_snapshot or {}).get("authorization_snapshot") == SNAPSHOT_DICT
        assert (run.execution_snapshot or {}).get("authorization_surface") == SURFACE_DICT


@pytest.mark.parametrize("authority_failure", ["expired", "unavailable"])
async def test_initial_authority_hold_never_calls_model_tools_or_approval(
    harness, authorized_agent, llm_stub, tool_executor, monkeypatch, authority_failure
):
    from hecate_durable.worker import DurableWorker

    store = harness["store"]
    worker = DurableWorker(store, _platform_dispatcher(harness), leases=store.leases)
    async with harness["session_factory"]() as db:
        if authority_failure == "expired":
            await db.execute(
                update(AgentPrincipalModel)
                .where(AgentPrincipalModel.agent_id == harness["agent_id"])
                .values(
                    identity_provider="test-idp",
                    idp_subject="test-principal",
                    idp_valid_until=datetime.now(UTC) - timedelta(seconds=1),
                )
            )
            await db.commit()
        else:

            async def unavailable(*args, **kwargs):
                raise OSError("identity source unavailable")

            monkeypatch.setattr("hecate.execution.wake_authorization.read_principal_authority", unavailable)

        task = await TaskControlService(
            db, store=store, recorder=store, backend="postgres", ledger_source="core", worker=worker
        ).submit(
            workspace_id=WS,
            agent_id=harness["agent_id"],
            user_id=OWNER,
            goal="protected model task",
            input={"messages": [{"role": "user", "content": "load the authorized reference"}], "approval_wait": True},
            wait=True,
        )
        assert (await db.scalar(select(func.count()).select_from(ApprovalAuthorityModel))) == 0
    state = await asyncio.to_thread(store.get_task_state, task.task_ref)
    assert state.lifecycle_state.value == "queued"
    assert state.extra["authority_hold_reason"] == (
        "identity_evidence_expired" if authority_failure == "expired" else "revocation_unverified"
    )
    assert llm_stub.calls == tool_executor.calls == []
    assert store.list_run_actions(task.run_ref) == []


class TestCitedEvidenceInModelInjection:
    """S07 acceptance, actual model requests: the evidence prefetch context
    processor (production 入模 entry) queries the persisted cited evidence
    with the VERIFIED calling principal's live scopes, so the real model
    request carries only approved citations; the ungranted same-agent
    principal's request never carries the restricted content, and a
    mid-life revocation removes it from the next inference request."""

    async def test_model_requests_carry_only_approved_evidence(
        self, harness, authorized_agent, llm_stub, tool_executor, monkeypatch
    ):

        from hecate.core.composition.evidence_source import workspace_evidence_source
        from hecate.models.evidence import EvidenceModel
        from hecate.models.user import UserModel

        # Bind the runtime evidence source to the hermetic harness database
        # (production wires the global factory in the composition lifespan).
        monkeypatch.setattr(
            "hecate_runtime.evidence_source._source",
            workspace_evidence_source(harness["session_factory"]),
        )

        second_user_id = uuid.UUID(int=0xB3)
        async with harness["session_factory"]() as db:
            principal = await db.get(AgentPrincipalModel, harness["agent_id"])
            block = dict(principal.extra_metadata["task_authorization"])
            block["principal_scopes"] = {
                str(second_user_id): {"max_grantable_scope": [], "source_scopes": [], "egress_policy": {}}
            }
            principal.extra_metadata = {"task_authorization": block}
            db.add(UserModel(id=second_user_id, email="inj-user@example.com", hashed_password="x" * 12))
            db.add(WorkspaceMemberModel(workspace_id=WS, user_id=second_user_id, role=WorkspaceRole.EDITOR))
            await db.commit()

        # Dispatch A: the granted principal's task runs the legal tool; the
        # production capture persists the outcome with frozen provenance.
        first = await _submit(harness, "evidence source task")
        from hecate_durable.worker import DurableWorker

        import hecate.execution.task_control as task_control_module

        original_spawn = task_control_module._spawn_background
        task_control_module._spawn_background = lambda coro: coro.close()
        try:
            worker = DurableWorker(harness["store"], _platform_dispatcher(harness), leases=harness["store"].leases)
            await worker.dispatch_once(first.task_ref)
        finally:
            task_control_module._spawn_background = original_spawn
        first_state = harness["store"].get_task_state(first.task_ref)
        assert first_state.lifecycle_state.value == "succeeded", first_state.extra

        deadline = asyncio.get_running_loop().time() + 10
        while asyncio.get_running_loop().time() < deadline:
            async with harness["session_factory"]() as db:
                rows = (
                    (
                        await db.execute(
                            select(EvidenceModel).where(
                                EvidenceModel.workspace_id == WS,
                                EvidenceModel.tool_name == LEGAL_TOOL,
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
            if rows:
                break
            await asyncio.sleep(0.1)
        assert rows, "the captured evidence must be persisted before the next inference"
        async with harness["session_factory"]() as db:
            db.add(
                EvidenceModel(
                    session_id=uuid.uuid4(),
                    workspace_id=WS,
                    tool_name="private_tool",
                    raw_content="unclassified data from another session",
                    provenance={},
                )
            )
            await db.commit()

        # Dispatch B: the UNGRANTED same-agent principal's next inference.
        # The actual model request must not carry the restricted evidence.
        # (llm_stub.calls accumulates across dispatches - slice to task B.)
        calls_after_first = len(llm_stub.calls)
        async with harness["session_factory"]() as db:
            service = TaskControlService(
                db,
                store=harness["store"],
                recorder=harness["store"],
                backend="postgres",
                ledger_source="core",
                session_factory=harness["session_factory"],
            )
            second = await service.submit(
                workspace_id=WS,
                user_id=second_user_id,
                goal="next inference as the ungranted principal",
                agent_id=harness["agent_id"],
                input={"messages": [{"role": "user", "content": "go"}]},
            )
        try:
            worker = DurableWorker(harness["store"], _platform_dispatcher(harness), leases=harness["store"].leases)
            await worker.dispatch_once(second.task_ref)
        finally:
            task_control_module._spawn_background = original_spawn
        deadline_b = asyncio.get_running_loop().time() + 15
        while True:
            second_state = harness["store"].get_task_state(second.task_ref)
            if second_state.lifecycle_state.value in ("succeeded", "failed", "reconciliation_required"):
                break
            if asyncio.get_running_loop().time() > deadline_b:
                break
            await asyncio.sleep(0.2)
        assert second_state.lifecycle_state.value == "succeeded", second_state.extra
        second_request_text = str(llm_stub.calls[calls_after_first:])
        assert "[evidence_context]" not in second_request_text, "the ungranted principal gets no evidence injection"
        assert "docs_search-ok" not in second_request_text

        # Dispatch C has one authorized inference, then loses its source
        # grant before the next turn of that same dispatch.
        calls_before_third = len(llm_stub.calls)
        chat = llm_stub.chat
        chat_stream = llm_stub.chat_stream
        revoked = False

        async def revoke_after_first_request():
            nonlocal revoked
            if not revoked and len(llm_stub.calls) == calls_before_third + 1:
                revoked = True
                async with harness["session_factory"]() as db:
                    principal = await db.get(AgentPrincipalModel, harness["agent_id"])
                    block = dict(principal.extra_metadata["task_authorization"])
                    overrides = dict(block["principal_scopes"])
                    overrides[str(OWNER)] = {
                        key: block[key] for key in ("max_grantable_scope", "egress_policy", "scope_tool_patterns")
                    }
                    overrides[str(OWNER)]["source_scopes"] = []
                    block["principal_scopes"] = overrides
                    principal.extra_metadata = {"task_authorization": block}
                    await db.commit()

        async def chat_then_revoke(**kwargs):
            answer = await chat(**kwargs)
            await revoke_after_first_request()
            return answer

        async def stream_then_revoke(**kwargs):
            async for part in chat_stream(**kwargs):
                await revoke_after_first_request()
                yield part

        monkeypatch.setattr(llm_stub, "chat", chat_then_revoke)
        monkeypatch.setattr(llm_stub, "chat_stream", stream_then_revoke)
        async with harness["session_factory"]() as db:
            service = TaskControlService(
                db,
                store=harness["store"],
                recorder=harness["store"],
                backend="postgres",
                ledger_source="core",
                session_factory=harness["session_factory"],
            )
            third = await service.submit(
                workspace_id=WS,
                user_id=OWNER,
                goal="next inference as the granted principal",
                agent_id=harness["agent_id"],
                input={"messages": [{"role": "user", "content": "go"}]},
            )
        try:
            worker = DurableWorker(harness["store"], _platform_dispatcher(harness), leases=harness["store"].leases)
            await worker.dispatch_once(third.task_ref)
        finally:
            task_control_module._spawn_background = original_spawn
        deadline_c = asyncio.get_running_loop().time() + 15
        while True:
            third_state = harness["store"].get_task_state(third.task_ref)
            if third_state.lifecycle_state.value in ("succeeded", "failed", "reconciliation_required"):
                break
            if asyncio.get_running_loop().time() > deadline_c:
                break
            await asyncio.sleep(0.2)
        assert third_state.lifecycle_state.value == "succeeded", third_state.extra
        requests = llm_stub.calls[calls_before_third:]
        assert revoked and len(requests) > 1
        assert "[evidence_context]" in str(requests[0])
        assert "docs_search-ok" in str(requests[0])
        assert "unclassified data from another session" not in str(requests[0])
        assert "[evidence_context]" not in str(requests[1:])
        assert "docs_search-ok" not in str(requests[1:])


async def test_dispatched_evidence_retrieval_keeps_the_admitted_source_ceiling(
    harness, authorized_agent, llm_stub, tool_executor, monkeypatch
):
    """A live grant expansion cannot add evidence sources to an admitted task."""
    from hecate_durable.worker import DurableWorker

    from hecate.core.composition.evidence_source import workspace_evidence_source
    from hecate.models.evidence import EvidenceModel

    monkeypatch.setattr(
        "hecate_runtime.evidence_source._source",
        workspace_evidence_source(harness["session_factory"]),
    )
    monkeypatch.setattr("hecate.execution.task_control._spawn_background", lambda coro: coro.close())
    admitted = await _submit(harness)
    async with harness["session_factory"]() as db:
        principal = await db.get(AgentPrincipalModel, harness["agent_id"])
        block = dict(principal.extra_metadata["task_authorization"])
        block["source_scopes"] = ["docs:read", "finance:read"]
        principal.extra_metadata = {"task_authorization": block}
        db.add_all(
            [
                EvidenceModel(
                    session_id=uuid.uuid4(),
                    workspace_id=WS,
                    tool_name="docs_source",
                    raw_content="fixture-approved-citation",
                    provenance={"source_scopes": ["docs:read"]},
                ),
                EvidenceModel(
                    session_id=uuid.uuid4(),
                    workspace_id=WS,
                    tool_name="finance_source",
                    raw_content="fixture-outside-admitted-ceiling",
                    provenance={"source_scopes": ["finance:read"]},
                ),
            ]
        )
        await db.commit()

    worker = DurableWorker(harness["store"], _platform_dispatcher(harness), leases=harness["store"].leases)
    await worker.dispatch_once(admitted.task_ref)

    assert llm_stub.calls
    assert "fixture-approved-citation" in str(llm_stub.calls[0])
    assert "fixture-outside-admitted-ceiling" not in str(llm_stub.calls)


@pytest.mark.parametrize("prefetch", [False, True], ids=["write-only", "mixed-surface"])
async def test_controller_entry_blocks_prefetched_evidence_with_uncontrolled_write(
    harness, authorized_agent, llm_stub, monkeypatch, caplog, prefetch
):
    """The actual Controller entry must count protected prefetch in its effective surface."""
    from hecate_durable.worker import DurableWorker

    from hecate.core.composition.evidence_source import workspace_evidence_source
    from hecate.models.evidence import EvidenceModel

    monkeypatch.setattr(
        "hecate_runtime.evidence_source._source",
        workspace_evidence_source(harness["session_factory"]),
    )
    monkeypatch.setattr("hecate.execution.task_control._spawn_background", lambda coro: coro.close())
    async with harness["session_factory"]() as db:
        if not prefetch:
            principal = await db.get(AgentPrincipalModel, harness["agent_id"])
            block = {**principal.extra_metadata["task_authorization"], "source_scopes": []}
            principal.extra_metadata = {"task_authorization": block}
        version = await db.scalar(
            select(AgentVersionModel).where(
                AgentVersionModel.agent_id == harness["agent_id"], AgentVersionModel.version == 2
            )
        )
        version.config_snapshot = {"model": "stub-model", "tools": ["write_file"]}
        db.add_all(
            [
                ToolModel(
                    name="write_file",
                    description="Write a file",
                    parameters={"type": "object"},
                    source="builtin",
                    workspace_id=WS,
                ),
                EvidenceModel(
                    session_id=uuid.uuid4(),
                    workspace_id=WS,
                    tool_name="docs_source",
                    raw_content="fixture-protected-prefetch",
                    provenance={"source_scopes": ["docs:read"]},
                ),
            ]
        )
        await db.commit()

    async def finish(*, messages, tools=None, **_kwargs):
        llm_stub.calls.append((messages, tools))
        yield {"content": "fixture answer", "tool_calls": None, "finish_reason": "stop"}

    monkeypatch.setattr(llm_stub, "chat_stream", finish)
    admitted = await _submit(harness)
    worker = DurableWorker(harness["store"], _platform_dispatcher(harness), leases=harness["store"].leases)
    await worker.dispatch_once(admitted.task_ref)

    assert harness["store"].list_run_actions(admitted.run_ref) == []
    if prefetch:
        assert llm_stub.calls == []
        assert "skill_governance_blocked: Rule of Two" in caplog.text
    else:
        assert harness["store"].get_task_state(admitted.task_ref).lifecycle_state.value == "succeeded"
        [(messages, tools)] = llm_stub.calls
        assert "fixture-protected-prefetch" not in str(messages)
        assert [tool["function"]["name"] for tool in tools] == ["write_file"]
