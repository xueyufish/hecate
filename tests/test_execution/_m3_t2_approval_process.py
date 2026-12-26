"""Process-side S06 exercise of the production approval and action claim stores."""

from __future__ import annotations

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

from hecate_governance.action import target_resources_for, tool_arguments_digest
from hecate_governance.approval import ApprovalBinding
from sqlalchemy import update

from hecate.core.composition.governance import (
    GovernanceDeniedError,
    GovernanceMode,
    GovernanceService,
    PlatformGovernance,
)
from hecate.enterprise.governance_ledgers import SqlActionClaimLedger, SqlApprovalLedger
from hecate.execution.governance_revocation import PrincipalLifecycleRevocation
from hecate.models.agent_principal import AgentPrincipalModel, PrincipalLifecycle
from hecate.ops.tool_decisions import SqlDecisionEvidenceWriter
from hecate.tools.policy.governance_adapter import PipelinePolicyProfile
from hecate.tools.policy.policy_pipeline import (
    LayerVerdict,
    PolicyContext,
    PolicyDecision,
    PolicyLayer,
    ToolInfo,
    ToolPolicyPipeline,
)

TOOL = "inventory.write"
ARGUMENTS = {"sku": "order-1"}


def _identity(task_id: str) -> dict[str, str]:
    return {"actor": "agent:m3t2-drill", "task_ref": task_id, "task_scope": task_id}


async def save_approval(sessions, task_id: str, approval_ref: str) -> None:
    """Approve the original action, arguments, resource and task binding."""
    principal = PlatformGovernance.build_principal({}, _identity(task_id))
    store = SqlApprovalLedger(None, session_factory=sessions)
    now = datetime.now(UTC)
    await store.save(
        ApprovalBinding(
            approval_ref=approval_ref,
            principal_fingerprint=principal.fingerprint(),
            tool_name=TOOL,
            arguments_digest=tool_arguments_digest(ARGUMENTS),
            target_resources=target_resources_for(ARGUMENTS),
            task_scope=task_id,
            issued_at=now,
            expires_at=now + timedelta(minutes=5) if approval_ref == "approval-expiring-across-process" else None,
        )
    )
    await store.decide(approval_ref, approved=True, reason="test approval", decided_by="test approver")


async def run_approval(sessions, mode: str, task_id: str, payload: dict[str, Any]) -> None:
    """Drive the authorization, CAS and dispatch path from this process."""

    class Registry:
        calls = 0

        async def describe(self, name: str) -> dict[str, Any]:
            if mode.startswith("approval-race"):
                barrier = Path(os.environ["HECATE_M3_T2_APPROVAL_BARRIER"])
                (barrier / mode).touch()
                async with asyncio.timeout(12):
                    while not all((barrier / f"approval-race-{suffix}").is_file() for suffix in ("a", "b")):
                        await asyncio.sleep(0.02)
            return {"name": name, "risk_level": "low"}

        async def execute(self, name, args, context=None):
            self.calls += 1
            return {"status": "ok"}

    class Governance(PlatformGovernance):
        async def begin_claim(self, *args, **kwargs):
            claim = await super().begin_claim(*args, **kwargs)
            if mode == "approval-revoked-after-claim":
                async with sessions.begin() as db:
                    await db.execute(
                        update(AgentPrincipalModel)
                        .where(AgentPrincipalModel.agent_id == UUID(payload["agent_id"]))
                        .values(lifecycle=PrincipalLifecycle.REVOKED)
                    )
            return claim

    ref = "approval-race" if mode.startswith("approval-race") or mode == "approval-changed" else mode

    class EnterpriseHardDeny(PolicyLayer):
        hard_deny_capable = True

        @property
        def name(self) -> str:
            return "test-enterprise-hard-deny"

        def evaluate(self, tool: ToolInfo, context: PolicyContext) -> PolicyDecision:
            return PolicyDecision.DENY

        def judge(self, tool: ToolInfo, context: PolicyContext) -> LayerVerdict:
            return LayerVerdict(PolicyDecision.DENY, "test policy hard ban", "test:hard-deny", hard_deny=True)

    rules = [{"action": "ask", "tool_pattern": TOOL, "priority": 5}]
    profile = (
        PipelinePolicyProfile(ToolPolicyPipeline(layers=[EnterpriseHardDeny()]))
        if mode == "approval-hard-deny"
        else PipelinePolicyProfile(rules=rules)
    )
    registry = Registry()
    async with sessions() as db:
        governance = Governance(
            GovernanceService(
                profile,
                approval_ledger=SqlApprovalLedger(None, session_factory=sessions),
                revocation=PrincipalLifecycleRevocation(db),
            ),
            GovernanceMode.ENFORCED,
            workspace_id=payload["workspace_id"],
            identity=_identity(task_id),
            action_claims=SqlActionClaimLedger(None, session_factory=sessions),
            evidence_writer=SqlDecisionEvidenceWriter(session_factory=sessions),
        )
        context = {"invocation_id": mode, "approval_ref": ref}
        arguments = {"sku": "order-2"} if mode == "approval-changed" else ARGUMENTS
        violation = None
        layer = None
        try:
            await governance.execute_tool(registry, TOOL, arguments, context)
        except GovernanceDeniedError as exc:
            violation = exc.violation.value if exc.violation is not None else "denied"
            layer = exc.layer.value if exc.layer is not None else None
        print(
            json.dumps({"pid": os.getpid(), "business_calls": registry.calls, "violation": violation, "layer": layer})
        )
