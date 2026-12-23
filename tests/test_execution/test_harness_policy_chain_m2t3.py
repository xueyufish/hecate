"""M2-T3: the Deep Agents governed gateway keeps the boundary's order.

``PlatformHarnessActionGateway`` runs the boundary's authoritative
pre-approval evaluation (``PlatformGovernance.pre_approval_check``: hard
deny, ceiling, parameters and provenance, sandbox feasibility) BEFORE its
approval gate: an action any layer refuses is withheld, never put to a
human, never recorded or consumed as a durable approval and never
dispatched. A governed layer-3 outcome skips approval and settles at the
boundary instead; an admissible action asks exactly once. On recovery the
resumed worker re-checks the current revocation before the gate and before
consumption, reuses the original action identity, and replays settled
receipts without re-evaluating or re-dispatching them.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from hecate_deepagents.tools import HarnessPauseRequested, OutcomeUnknownBlockError, ToolProposal
from hecate_durable.contracts.durable import IdempotencyKey, TaskLifecycleState
from hecate_durable.contracts.references import BackendRef, RefKind
from hecate_durable.storage import SqlDurableStore
from hecate_durable.storage.lease import task_dispatch_lease_key
from hecate_durable.storage.models import Base
from hecate_governance.policy import PolicyContext, RevocationReason, RevocationView
from hecate_runtime.accepted_decision import RunRef

from hecate.core.composition.governance import GovernanceMode, GovernanceService, PlatformGovernance
from hecate.core.composition.runtime_port_adapter import _ProductionRuntimePort
from hecate.execution.harness_migration import PlatformHarnessActionGateway
from hecate.tools.policy.governance_adapter import PipelinePolicyProfile

ISSUER = "hecate"


class _SwitchableRevocation(RevocationView):
    """The shared ``check_action`` contract with a mutable freeze state."""

    def __init__(self) -> None:
        self.verdict: str | None = None
        self.calls = 0

    async def is_revoked(self, principal: Any) -> bool:
        return self.verdict == RevocationReason.PRINCIPAL_REVOKED

    async def check_action(self, context: PolicyContext) -> str | None:
        self.calls += 1
        return self.verdict


class _Registry:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def describe(self, name: str) -> dict[str, Any]:
        return {"name": name, "risk_level": "low"}

    async def execute(self, name: str, args: dict, context: dict | None = None) -> Any:
        self.calls.append((name, dict(args)))
        return {"status": "ok"}


class _Guard:
    def __init__(self, verdict: Any) -> None:
        self.verdict = verdict
        self.checked = 0

    async def check(self, name: str, arguments: dict, context: dict) -> Any:
        self.checked += 1
        return self.verdict

    def prepare_business_result(self, result: Any) -> Any:
        return result


class _Rig:
    """One harness worker: durable store, lease, boundary-backed port and gateway."""

    def __init__(
        self,
        tmp_path: Any,
        guard: _Guard,
        *,
        revocation: _SwitchableRevocation | None = None,
        gate_verdicts: list[str] | None = None,
    ) -> None:
        url = f"sqlite:///{(tmp_path / f'{uuid.uuid4().hex}.db').as_posix()}"
        self.store = SqlDurableStore(url)
        Base.metadata.create_all(self.store.engine)
        task_id = f"t3-{uuid.uuid4().hex[:12]}"
        self.run_id = f"run-{uuid.uuid4().hex[:12]}"
        self.task_ref = BackendRef(RefKind.TASK, ISSUER, task_id)
        self.lease_key = task_dispatch_lease_key(ISSUER, task_id)
        self.lease = self.store.leases.acquire(self.lease_key, "worker", 900)
        assert self.lease is not None
        self.store.submit_task(
            key=IdempotencyKey(key=f"idem-{self.run_id}", subject="s", workspace="ws-1", request_digest="d" * 32),
            task_ref=self.task_ref,
            run_ref=BackendRef(RefKind.RUN, ISSUER, self.run_id),
            input_payload={"messages": [{"role": "user", "content": "ship"}]},
        )
        self.store.apply_task_state(self.task_ref, TaskLifecycleState.RUNNING)
        self.registry = _Registry()
        self.revocation = revocation
        self.gate_verdicts = list(gate_verdicts or [])
        self.governance = PlatformGovernance(
            GovernanceService(PipelinePolicyProfile(), revocation=revocation),
            GovernanceMode.ENFORCED,
            identity={"actor": "agent:7"},
        ).with_field_guard(guard)
        self.port = _ProductionRuntimePort(
            db=None, llm_service=None, tool_registry=self.registry, governance=self.governance
        )
        self.gate_calls: list[dict[str, Any]] = []
        self.waits: list[dict[str, Any]] = []
        self.gateway = self._build_gateway(self.lease)

    def _build_gateway(self, lease: Any) -> PlatformHarnessActionGateway:
        return PlatformHarnessActionGateway(
            store=self.store,
            task_ref=self.task_ref,
            run_ref=RunRef(ISSUER, self.run_id),
            holder=lease.holder,
            lease=lease,
            policy=self._policy,
            approval_gate=self._gate,
            record_wait=self._record_wait,
            business_port=self.port,
            workspace_id="ws-1",
            # The boundary's authoritative pre-approval evaluation and
            # preflight: the same chain the executor path consults.
            pre_approval_check=self.governance.pre_approval_check,
            preflight=self.governance.preflight,
        )

    def resume(self) -> PlatformHarnessActionGateway:
        """A successor worker over the same durable facts: fresh lease, fresh gateway."""
        self.store.leases.release(self.lease_key, self.lease.holder, fencing_token=self.lease.fencing_token)
        lease = self.store.leases.acquire(self.lease_key, "resumed-worker", 900)
        assert lease is not None and lease.fencing_token > self.lease.fencing_token
        return self._build_gateway(lease)

    async def _policy(self, tool: str, arguments: dict[str, Any], action_key: str) -> str:
        return "ask"

    async def _gate(self, view: dict[str, Any]) -> str:
        self.gate_calls.append(dict(view))
        return self.gate_verdicts.pop(0) if self.gate_verdicts else "approved"

    async def _record_wait(self, wait: dict[str, Any]) -> None:
        self.waits.append(dict(wait))

    async def propose(self) -> Any:
        await self.gateway.register_batch(
            [ToolProposal(call_id="c1", name="submit_order", arguments={"order_ref": "PO-1"})]
        )
        return await self.gateway.resolve("c1")

    def local_approval(self, ref: Any) -> Any:
        return self.store.read_local_approval(self.gateway._approval_ref(ref.execution_id))

    def dispose(self) -> None:
        self.store.dispose()


async def test_a_refused_write_is_settled_without_ever_asking_a_human(tmp_path: Any) -> None:
    rig = _Rig(tmp_path, _Guard({"status": "field_provenance_refused", "reason": "conflict"}))
    try:
        ref = await rig.propose()
        result = await rig.gateway.execute(ref)
        # The governed refusal is the action's recorded outcome: no approval
        # was requested, recorded or consumed, and the business never ran.
        assert result.status == "succeeded" and "field_provenance_refused" in result.content
        assert rig.gate_calls == [] and rig.waits == []
        assert rig.local_approval(ref) is None
        assert rig.registry.calls == []
        assert rig.governance.last_evidence is not None and rig.governance.last_evidence.layer == "parameters"
    finally:
        rig.dispose()


async def test_an_admissible_write_asks_exactly_once_then_dispatches_once(tmp_path: Any) -> None:
    rig = _Rig(tmp_path, _Guard(None))
    try:
        ref = await rig.propose()
        result = await rig.gateway.execute(ref)
        assert result.status == "succeeded" and rig.registry.calls == [("submit_order", {"order_ref": "PO-1"})]
        assert len(rig.gate_calls) == 1
        assert rig.local_approval(ref)["judgment"] == "approved"
        # The durable approval was consumed by this original execution only.
        assert rig.local_approval(ref)["consumed_by"] == ref.execution_id
        assert rig.governance.last_evidence is not None and rig.governance.last_evidence.layer == "dispatch"
    finally:
        rig.dispose()


async def test_a_hard_parameter_refusal_blocks_before_the_approval_gate(tmp_path: Any) -> None:
    rig = _Rig(tmp_path, _Guard({"status": "field_provenance_refused", "reason": "unavailable"}))
    try:
        ref = await rig.propose()

        async def refusing(tool: str, arguments: dict[str, Any], context: dict[str, Any]) -> Any:
            raise PermissionError("input schema invalid: order_ref must be a string")

        rig.gateway._pre_approval_check = refusing
        with pytest.raises(OutcomeUnknownBlockError, match="pre-approval evaluation could not verify"):
            await rig.gateway.execute(ref)
        assert rig.gate_calls == [] and rig.registry.calls == []
        assert rig.local_approval(ref) is None
    finally:
        rig.dispose()


async def test_the_plain_gateway_keeps_its_approval_flow_without_a_guard(tmp_path: Any) -> None:
    rig = _Rig(tmp_path, _Guard({"status": "field_provenance_refused", "reason": "conflict"}))
    try:
        # Without the layer-3 gate the legacy order would ask first — which is
        # exactly what the guard exists to prevent; here it proves the gate,
        # not the policy, changed the order.
        rig.gateway._pre_approval_check = None
        ref = await rig.propose()
        await rig.gateway.execute(ref)
        assert len(rig.gate_calls) == 1
        assert rig.registry.calls == []  # the boundary still refuses before any business effect
    finally:
        rig.dispose()


async def test_a_resumed_worker_rechecks_revocation_before_the_gate_and_consumption(tmp_path: Any) -> None:
    """A parked approval wait resumes under the original action identity: a
    revocation that happened meanwhile withholds the action before the gate is
    consulted again, before the approval is consumed and before any dispatch."""
    revocation = _SwitchableRevocation()
    rig = _Rig(tmp_path, _Guard(None), revocation=revocation, gate_verdicts=["pending"])
    try:
        ref = await rig.propose()
        with pytest.raises(HarnessPauseRequested):
            await rig.gateway.execute(ref)
        assert len(rig.gate_calls) == 1 and len(rig.waits) == 1
        assert rig.local_approval(ref) is None and rig.registry.calls == []

        revocation.verdict = RevocationReason.PRINCIPAL_REVOKED
        resumed = rig.resume()
        recovered = await resumed.recover_pending_batch()
        assert recovered["c1"] == ref, "the resume reuses the original action identity"
        result = await resumed.execute(ref)
        assert result.status == "failed" and "revoked" in result.content
        # Zero asks (the gate was not consulted again), zero consumption, zero dispatch.
        assert len(rig.gate_calls) == 1
        assert rig.local_approval(ref) is None
        assert rig.registry.calls == []
        denial = rig.governance.last_evidence
        assert denial is not None
        assert (denial.decision, denial.layer, denial.violation) == ("deny", "hard_deny", "principal_revoked")
        assert denial.action_ref == ref.execution_id
    finally:
        rig.dispose()


async def test_a_resumed_worker_replays_a_settled_receipt_without_re_dispatch(tmp_path: Any) -> None:
    """A settled action replays its receipt on recovery: no re-evaluation of
    its parameters, no second approval, no second dispatch."""
    guard = _Guard(None)
    rig = _Rig(tmp_path, guard)
    try:
        ref = await rig.propose()
        first = await rig.gateway.execute(ref)
        assert first.status == "succeeded" and rig.registry.calls == [("submit_order", {"order_ref": "PO-1"})]
        assert rig.local_approval(ref)["consumed_by"] == ref.execution_id
        checked = guard.checked
        assert checked > 0

        resumed = rig.resume()
        recovered = await resumed.recover_pending_batch()
        assert recovered["c1"] == ref
        replay = await resumed.execute(ref)
        # The replayed receipt is the settled outcome (the durable form may
        # differ in JSON quoting from the first-run message).
        assert replay.status == "succeeded" and "ok" in replay.content
        assert rig.registry.calls == [("submit_order", {"order_ref": "PO-1"})], "settled actions never re-dispatch"
        assert len(rig.gate_calls) == 1 and rig.local_approval(ref)["consumed_by"] == ref.execution_id
        assert guard.checked == checked
    finally:
        rig.dispose()
