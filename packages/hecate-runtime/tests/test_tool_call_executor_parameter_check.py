"""M2-T3: the executor's pre-approval parameter/provenance gate.

``ToolCallExecutor`` consults its injected ``parameter_check`` between the
access policy's DENY short-circuit and any approval callback. A governed
blocked outcome skips the approval entirely and reaches the port without an
approval reference (the authoritative boundary records the outcome); a hard
refusal is a denial. The ordering is the platform chain's: hard deny →
ceiling → parameters → approval → dispatch.
"""

from __future__ import annotations

import json
from typing import Any

from hecate_runtime.errors import ApprovalWaitSignal
from hecate_runtime.ports import StubRuntimePort
from hecate_runtime.tool_access import AccessDecision, ApprovalDecision
from hecate_runtime.tool_call_executor import ToolCallExecutor


class _Port(StubRuntimePort):
    def __init__(self, outcome: Any = None) -> None:
        self.calls: list[tuple[str, dict, dict]] = []
        self.sandbox_calls: list[tuple[str, dict, dict]] = []
        self.outcome = outcome

    async def tool_execute(self, name, args, context=None):
        self.calls.append((name, dict(args), dict(context or {})))
        return self.outcome if self.outcome is not None else {"ok": True}

    async def tool_execute_sandbox(self, name, args, context=None):
        self.sandbox_calls.append((name, dict(args), dict(context or {})))
        return {"sandboxed": True}


class _Policy:
    def __init__(self, decision: AccessDecision) -> None:
        self.decision = decision
        self.calls = 0

    def evaluate(self, tool_meta, rules, context, arguments=None):
        self.calls += 1
        return self.decision


class _Callback:
    def __init__(self, *, approved: bool = True, park: bool = False) -> None:
        self.approved = approved
        self.park = park
        self.calls = 0

    async def request_approval(self, tool_name, arguments, risk_level, context):
        self.calls += 1
        if self.park:
            raise ApprovalWaitSignal(
                tool_name, dict(arguments), context={"invocation_id": context.get("invocation_id")}
            )
        return ApprovalDecision(approved=self.approved, reason="test approval", approval_ref="approval-1")


def _call(arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"id": "call-1", "function": {"name": "submit_order", "arguments": arguments or {"order_ref": "PO-1"}}}


async def test_a_blocked_parameter_outcome_skips_the_approval_callback() -> None:
    request = {"status": "input_required", "contract": {"fields": ["order_ref"]}}
    # The authoritative boundary (behind the port) settles the governed
    # outcome for a call that arrives without an approval reference.
    port, callback = _Port(outcome=request), _Callback(park=True)
    checks: list[tuple[str, dict]] = []

    async def parameter_check(name, arguments, context):
        checks.append((name, dict(arguments)))
        return request

    executor = ToolCallExecutor(
        port=port,
        access_policy=_Policy(AccessDecision.REQUIRE_APPROVAL),
        approval_callback=callback,
        pre_approval_check=parameter_check,
    )
    result = await executor.execute_call(_call(), {})
    # The human was never asked; the port received the call without an
    # approval reference so the boundary settles the governed outcome.
    assert callback.calls == 0
    assert checks == [("submit_order", {"order_ref": "PO-1"})]
    assert len(port.calls) == 1 and port.calls[0][2]["approval_ref"] is None
    assert json.loads(result["content"]) == request


async def test_an_allowed_parameter_verdict_lets_the_approval_run() -> None:
    port, callback = _Port(), _Callback()
    executor = ToolCallExecutor(
        port=port,
        access_policy=_Policy(AccessDecision.REQUIRE_APPROVAL),
        approval_callback=callback,
        pre_approval_check=lambda name, args, ctx: _none(),
    )
    result = await executor.execute_call(_call(), {})
    assert callback.calls == 1
    assert port.calls[0][2]["approval_ref"] == "approval-1"
    assert not result.get("is_error")


async def test_a_rejected_approval_after_a_passing_parameter_check_still_withholds() -> None:
    port, callback = _Port(), _Callback(approved=False)
    executor = ToolCallExecutor(
        port=port,
        access_policy=_Policy(AccessDecision.REQUIRE_APPROVAL),
        approval_callback=callback,
        pre_approval_check=lambda name, args, ctx: _none(),
    )
    result = await executor.execute_call(_call(), {})
    assert callback.calls == 1 and port.calls == []
    assert "rejected" in result["content"]


async def test_a_raising_parameter_check_is_a_denial_before_approval() -> None:
    port, callback = _Port(), _Callback()

    async def refusing(name, arguments, context):
        raise PermissionError("input schema invalid: order_ref must be a string")

    executor = ToolCallExecutor(
        port=port,
        access_policy=_Policy(AccessDecision.REQUIRE_APPROVAL),
        approval_callback=callback,
        pre_approval_check=refusing,
    )
    result = await executor.execute_call(_call(), {})
    assert result["is_error"] and "denied before approval" in result["content"]
    assert callback.calls == 0 and port.calls == []


async def test_an_access_deny_remains_effective_after_the_preflight() -> None:
    port, callback = _Port(), _Callback()
    checks = 0

    async def parameter_check(name, arguments, context):
        nonlocal checks
        checks += 1
        return None

    executor = ToolCallExecutor(
        port=port,
        access_policy=_Policy(AccessDecision.DENY),
        approval_callback=callback,
        pre_approval_check=parameter_check,
    )
    result = await executor.execute_call(_call(), {})
    assert result["content"] == "Tool denied by access policy"
    assert checks == 1 and callback.calls == 0 and port.calls == []


async def test_a_blocked_outcome_without_a_configured_callback_still_reaches_the_boundary() -> None:
    port = _Port()
    executor = ToolCallExecutor(
        port=port,
        access_policy=_Policy(AccessDecision.REQUIRE_APPROVAL),
        pre_approval_check=lambda name, args, ctx: _blocked(),
    )
    result = await executor.execute_call(_call(), {})
    # Without the gate this call is refused for lacking an answerer; with a
    # blocked parameter verdict no answerer is needed at all.
    assert "no callback" not in result["content"]
    assert len(port.calls) == 1 and port.calls[0][2]["approval_ref"] is None


async def test_without_a_parameter_check_the_approval_path_is_unchanged() -> None:
    port, callback = _Port(), _Callback(park=True)
    executor = ToolCallExecutor(
        port=port,
        access_policy=_Policy(AccessDecision.REQUIRE_APPROVAL),
        approval_callback=callback,
    )
    try:
        await executor.execute_call(_call(), {})
    except ApprovalWaitSignal:
        pass
    else:
        raise AssertionError("the approval callback must still park")
    assert callback.calls == 1 and port.calls == []


async def test_sandbox_routing_and_the_approval_requirement_both_apply() -> None:
    # A sandbox-enabled tool that also needs approval: the human is asked AND
    # the dispatch is routed to the sandbox with the approval reference —
    # one constraint never relaxes the other.
    port, callback = _Port(), _Callback()
    executor = ToolCallExecutor(
        port=port,
        access_policy=_Policy(AccessDecision.REQUIRE_APPROVAL),
        approval_callback=callback,
        pre_approval_check=lambda name, args, ctx: _none(),
    )
    result = await executor.execute_call(_call(), {"sandbox_enabled": True})
    assert callback.calls == 1 and not result.get("is_error")
    assert port.calls == []
    assert len(port.sandbox_calls) == 1 and port.sandbox_calls[0][2]["approval_ref"] == "approval-1"


async def test_a_denied_call_never_reaches_the_sandbox_either() -> None:
    port, callback = _Port(), _Callback()
    executor = ToolCallExecutor(
        port=port,
        access_policy=_Policy(AccessDecision.DENY),
        approval_callback=callback,
    )
    result = await executor.execute_call(_call(), {"sandbox_enabled": True})
    assert result["is_error"] and callback.calls == 0
    assert port.calls == [] and port.sandbox_calls == []


async def _none() -> None:
    return None


async def _blocked() -> dict[str, Any]:
    return {"status": "field_provenance_refused", "reason": "duplicate"}
