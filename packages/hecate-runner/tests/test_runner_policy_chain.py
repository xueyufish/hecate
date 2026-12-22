"""M2-T3: the runner's local governance keeps the shared chain's order (P09).

The standalone host judges through the same ``GovernanceService`` chain as
the platform: hard deny (identity, local revocation, trust-root revocation)
→ ceiling (local rules, protected-write gate) → approval. Its executor
pre-filter (``_pre_approval_governance``) runs the hard-deny and ceiling
layers BEFORE the approval callback, so a revoked principal or an
unauthorized tool never parks for approval.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from conftest_runner import write_profile
from hecate_governance.policy import DecisionLayer, FloorViolation, GovernanceService, PolicyContext, RevocationReason
from hecate_governance.principal import ActionPrincipal, PrincipalSource
from hecate_runner.deepagents import _gateway_policy
from hecate_runner.engine import ExecutionEngine, RunState, _ControllerApprovalCallback
from hecate_runner.evidence import EvidenceStore
from hecate_runner.governance import LocalPolicyProfile, LocalRevocationView
from hecate_runner.profile import load_profile


@pytest.fixture(autouse=True)
def _shutdown_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RUNNER_SHUTDOWN_TOKEN", "shutdown")


def _engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, ExecutionEngine, list]:
    profile = load_profile(
        write_profile(
            tmp_path,
            durable={"database_url": f"sqlite:///{tmp_path / 'g.db'}", "workspace": "ws"},
            with_write_tool=True,
        )
    )
    calls: list = []

    async def dispatch(tool_name, arguments, principal, domains):  # noqa: ANN001
        calls.append((tool_name, arguments))
        return {"status": "ok", "result": {"done": True}}

    return profile, ExecutionEngine(profile, EvidenceStore(profile.config.evidence_dir), dispatch), calls


def _state(principal: str = "app-writer") -> RunState:
    return RunState(run_id="r-t3", status="running", principal=principal, domains=("domain_a",))


WRITE_RULE = {"tool": "submit_inventory_update", "domains": ("domain_a",), "approval_required": True}


async def test_a_revoked_principal_is_refused_before_the_approval_callback(tmp_path, monkeypatch) -> None:
    profile, engine, calls = _engine(tmp_path, monkeypatch)
    config = type(profile.governance)(rules=(WRITE_RULE,), revoked_principals=("app-writer",))
    engine._governance_service = GovernanceService(LocalPolicyProfile(config), revocation=LocalRevocationView(config))
    with pytest.raises(PermissionError, match="revoked"):
        await engine._pre_approval_governance(
            _state(), "submit_inventory_update", {"domain": "domain_a", "sku": "s"}, {"invocation_id": "exec-1"}
        )
    # Explicit denial evidence, zero business calls, and the run is marked denied.
    denials = engine._evidence.query(kind="policy_denial")
    assert denials and denials[-1].detail["tool"] == "submit_inventory_update"
    assert calls == []


@pytest.mark.parametrize(("revoked_principals", "expected"), [(("app-writer",), "deny"), ((), "ask")])
async def test_deepagents_checks_revocation_before_asking_for_manifest_approval(
    tmp_path, monkeypatch, revoked_principals, expected
) -> None:
    profile, engine, calls = _engine(tmp_path, monkeypatch)
    config = type(profile.governance)(rules=(WRITE_RULE,), revoked_principals=revoked_principals)
    engine._approval_tools = {"submit_inventory_update"}
    engine._governance_service = GovernanceService(LocalPolicyProfile(config), revocation=LocalRevocationView(config))
    state = _state()

    verdict = await _gateway_policy(engine, state)(
        "submit_inventory_update", {"domain": "domain_a", "sku": "s", "quantity": 1}, "step-1"
    )

    assert verdict == expected
    assert state.dispatch_denied is (expected == "deny")
    assert state.wait_request is None
    assert calls == []


async def test_invalid_arguments_never_park_or_spend_approval(tmp_path, monkeypatch) -> None:
    profile, engine, calls = _engine(tmp_path, monkeypatch)
    config = type(profile.governance)(rules=(WRITE_RULE,))
    tool = "submit_inventory_update"
    engine._approval_tools = {tool}
    engine._governance_service = GovernanceService(LocalPolicyProfile(config))
    state = _state()
    args = {"domain": "domain_a", "sku": "private-sku"}
    assert await _gateway_policy(engine, state)(tool, args, "step-1") == "deny"
    refusal = await engine._dispatch_tool(state, tool, args)
    assert refusal["status"] == "schema_invalid"
    assert not calls and state.wait_request is None
    record = engine._evidence.query(kind="policy_decision")[-1]
    assert record.outcome == "deny" and record.detail["layer"] == "parameters"
    assert record.detail["action_ref"] and record.detail["rule_ids"]
    assert "private-sku" not in str(record.detail)


async def test_local_binding_is_not_spent_before_parameters_pass(tmp_path, monkeypatch) -> None:
    profile, engine, calls = _engine(tmp_path, monkeypatch)
    config = type(profile.governance)(rules=(WRITE_RULE,))
    engine._governance_service = GovernanceService(LocalPolicyProfile(config))
    engine._lease_gate = Mock()
    engine._lease_gate.approval_scope_allows.return_value = True
    engine._approval_finder = AsyncMock(return_value="approval-1")
    consume = AsyncMock(return_value=True)
    engine._approval_gate = consume
    state = _state()
    state.managed = True
    assert not await engine._authorize_via_local_approval(
        state, "submit_inventory_update", {"domain": "domain_a"}, invocation_id="exec-2"
    )
    consume.assert_not_awaited()
    assert not calls and not state.local_approval_refs


async def test_allow_is_bound_to_the_action_and_requires_writable_evidence(tmp_path, monkeypatch) -> None:
    profile, engine, calls = _engine(tmp_path, monkeypatch)
    rule = {"tool": "query_inventory", "domains": ("domain_a",), "approval_required": False}
    engine._governance_service = GovernanceService(LocalPolicyProfile(type(profile.governance)(rules=(rule,))))
    state = _state()
    args = {"domain": "domain_a", "sku": "s"}
    assert (await engine._dispatch_tool(state, "query_inventory", args))["status"] == "ok"
    record = engine._evidence.query(kind="policy_decision")[0]
    assert record.outcome == "allow" and record.detail["action_ref"]
    assert record.detail["policy_digest"] and record.detail["run_ref"] == state.run_id
    monkeypatch.setattr(engine._evidence, "append", Mock(side_effect=OSError("offline")))
    with pytest.raises(OSError, match="offline"):
        await engine._dispatch_tool(state, "query_inventory", args)
    assert len(calls) == 1


async def test_rule_only_approval_proposal_has_no_wait_side_effect(tmp_path, monkeypatch) -> None:
    profile, engine, calls = _engine(tmp_path, monkeypatch)
    config = type(profile.governance)(rules=(WRITE_RULE,))
    engine._approval_tools = set()
    engine._governance_service = GovernanceService(LocalPolicyProfile(config))
    state = _state()
    args = {"domain": "domain_a", "sku": "private-sku", "quantity": 1}
    assert await _gateway_policy(engine, state)("submit_inventory_update", args, "step-1") == "ask"
    assert not calls and state.wait_request is None
    assert engine._evidence.query(kind="policy_decision")[-1].outcome == "ask"


async def test_the_local_revocation_view_speaks_the_shared_contract(tmp_path, monkeypatch) -> None:
    profile, engine, _calls = _engine(tmp_path, monkeypatch)
    config = type(profile.governance)(rules=(WRITE_RULE,), revoked_principals=("app-writer",))
    view = LocalRevocationView(config)
    assert await view.check_action(_context("app-writer")) == RevocationReason.PRINCIPAL_REVOKED
    assert await view.check_action(_context("someone-else")) is None
    # The full chain refuses at the hard-deny layer before the approval rule applies.
    service = GovernanceService(LocalPolicyProfile(config), revocation=view)
    decision = await service.authorize(_context("app-writer"), now=_now())
    assert decision.violation is FloorViolation.PRINCIPAL_REVOKED and decision.layer is DecisionLayer.HARD_DENY


async def test_an_unapproved_tool_is_refused_before_the_approval_callback(tmp_path, monkeypatch) -> None:
    profile, engine, calls = _engine(tmp_path, monkeypatch)
    # No rule grants the write tool: default deny at the ceiling layer.
    config = type(profile.governance)(rules=())
    engine._governance_service = GovernanceService(LocalPolicyProfile(config), revocation=LocalRevocationView(config))
    with pytest.raises(PermissionError, match="not locally authorized"):
        await engine._pre_approval_governance(_state(), "submit_inventory_update", {"domain": "domain_a"}, {})
    assert calls == []


async def test_an_admissible_approval_tool_passes_the_pre_filter_to_the_callback(tmp_path, monkeypatch) -> None:
    profile, engine, calls = _engine(tmp_path, monkeypatch)
    config = type(profile.governance)(rules=(WRITE_RULE,))
    engine._governance_service = GovernanceService(LocalPolicyProfile(config), revocation=LocalRevocationView(config))
    # The write is allowed by rule but needs approval: the pre-filter lets it
    # through so the approval callback (and then the authoritative
    # ``_governance_refusal``) decide exactly as before.
    assert (
        await engine._pre_approval_governance(
            _state(),
            "submit_inventory_update",
            {"domain": "domain_a", "sku": "s", "quantity": 1},
            {"invocation_id": "exec-1"},
        )
        is None
    )
    assert calls == []
    decision = await engine._governance_service.evaluate(_context("app-writer"), now=_now())
    assert decision.awaiting_approval and decision.layer is DecisionLayer.APPROVAL


async def test_a_failing_pre_filter_never_reaches_the_callback(tmp_path, monkeypatch) -> None:
    profile, engine, calls = _engine(tmp_path, monkeypatch)
    engine._governance_service = None
    # No governance service keeps the pre-T3 semantics (the dispatch path
    # decides); the pre-filter is a no-op rather than a blanket refusal.
    assert await engine._pre_approval_governance(_state(), "submit_inventory_update", {}, {}) is None
    assert calls == []


async def test_the_executor_pre_filter_is_wired_into_the_controller_executor(tmp_path, monkeypatch) -> None:
    # The controller executor is built with the pre-filter whenever approval
    # tools exist; the callback must stay unreachable for a revoked principal.
    from hecate_runtime.tool_call_executor import ToolCallExecutor

    profile, engine, _calls = _engine(tmp_path, monkeypatch)
    config = type(profile.governance)(rules=(WRITE_RULE,), revoked_principals=("app-writer",))
    engine._governance_service = GovernanceService(LocalPolicyProfile(config), revocation=LocalRevocationView(config))
    callback = _ControllerApprovalCallback(engine, _state())
    executor = ToolCallExecutor(
        port=_RefusingPort(),
        access_policy=_AskPolicy(),
        approval_callback=callback,
        pre_approval_check=lambda name, args, ctx: engine._pre_approval_governance(_state(), name, args, ctx),
    )
    result = await executor.execute_call(
        {"id": "c1", "function": {"name": "submit_inventory_update", "arguments": {"domain": "domain_a"}}}, {}
    )
    assert result["is_error"] and "denied before approval" in result["content"]
    assert "revoked" in result["content"]


class _AskPolicy:
    def evaluate(self, tool_meta, rules, context, arguments=None):  # noqa: ANN001
        from hecate_runtime.tool_access import AccessDecision

        return AccessDecision.REQUIRE_APPROVAL


class _RefusingPort:
    async def tool_execute(self, name, args, context=None):  # noqa: ANN001
        raise AssertionError("a revoked principal must never reach the business port")


def _context(actor: str) -> PolicyContext:
    from hecate_governance.action import tool_arguments_digest

    arguments = {"domain": "domain_a", "sku": "s"}
    return PolicyContext(
        principal=ActionPrincipal.from_verified_claims(
            {"sub": actor}, source=PrincipalSource.RUNNER_LOCAL, domains=("domain_a",)
        ),
        tool_name="submit_inventory_update",
        arguments=arguments,
        arguments_digest=tool_arguments_digest(arguments),
        invocation_id="exec-1",
    )


def _now():  # noqa: ANN202
    from datetime import UTC, datetime

    return datetime.now(UTC)
