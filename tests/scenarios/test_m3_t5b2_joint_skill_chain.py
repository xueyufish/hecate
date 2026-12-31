"""The real frozen-Skill chain: approval, Gateway write, lost receipt, exit, revocation, takeover.

Every test drives one task through the production ``PlatformTaskDispatcher`` in
independent processes: the frozen AgentVersion pins Skill version A, the model
loads A and proposes the controlled Gateway write, the one-time approval is
decided and consumed at the real dispatch, the REST executor sends the request,
the reference downstream commits it and drops the receipt, and the worker exits
at that boundary. Revocation, takeover with a higher fencing token, the refused
late receipt, the pending action and the restored identity are then observed
through the same production stores (JD25–JD28, RD2-25 – RD2-43).
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from pathlib import Path

import pytest
from hecate_durable.storage.lease import LeaseHandle
from hecate_governance.action import tool_arguments_digest
from sqlalchemy import select, update

from hecate.contracts.execution.durable import CommandState, ControlCommandKind
from hecate.core.canonical_hash import canonical_hash
from hecate.execution.principal_registry import PrincipalRegistry
from hecate.execution.task_control import task_ref_of
from hecate.models.agent import AgentModel
from hecate.models.agent_principal import AgentPrincipalModel
from hecate.models.agent_version import AgentVersionModel
from hecate.models.approval import ApprovalAuthorityModel
from hecate.models.skill import SkillModel
from hecate.models.skill_version import SkillVersionModel
from hecate.models.tool_policy import ToolPolicyModel
from hecate.models.workspace_member import WorkspaceMemberModel
from hecate.ops.budget_reservations import MODEL_TOKEN_UNIT_SCALE, QuotaBudgetLedger
from hecate.tools.skill.versioning import snapshot_skill
from scripts.m3_t5b2.reconciliation import (
    Action,
    ApprovalContract,
    Authorization,
    Dispatch,
    Evidence,
    Finding,
    LedgerState,
    Receipt,
    bound_rows,
    reconcile,
)
from scripts.m3_t5b2.report import record_joint, record_reconciliation, record_skill, record_timeline
from scripts.m3_t5b2.timeline import Point, Stamp
from tests.scenarios._m3_t5b2_process import CRASH_EXIT, committed_consumptions, ensure_consumption_audit
from tests.scenarios.test_controller_rest_write_account import ACCOUNT_A, TOOL, _declaration, _receivers, _register_crm
from tests.test_execution._agent_child_db import child_environment
from tests.test_execution.conftest import HARNESS_OWNER as OWNER
from tests.test_execution.conftest import HARNESS_WS as WS
from tests.test_execution.conftest import harness as harness
from tests.test_execution.test_agent_child_run import _add_agent
from tests.test_execution.test_approval_wait_park import _binding_of, _decide
from tests.test_execution.test_m3_t5b2_postgres import (
    _directory_source,
    _revoke,
    _run_child,
    _service,
    _submit,
)
from tests.test_execution.test_m3_t5b2_postgres import authority as authority

pytestmark = [
    pytest.mark.skipif(
        not os.environ.get("HECATE_STEP6_POSTGRES_URL"), reason="requires isolated HECATE_STEP6_POSTGRES_URL"
    ),
    pytest.mark.timeout(400),
]
SUBJECTS = ("principal", "sponsor", "initiator", "directory")
SKILL_NAME = "chain-contact-write"
INSTRUCTIONS_A = "chain-skill-version-a: write the contact note through the controlled CRM tool"
INSTRUCTIONS_B = "chain-skill-version-b: this later revision must never be used by the frozen task"
_ROOT = Path(__file__).resolve().parents[2]
_HASH_KEYS = ("name", "instructions", "allowed_tools", "scripts", "references")


def _events(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.is_file() else []


async def _run_chain(harness, task_id: str, config: dict) -> tuple[int, dict | None]:
    """Run the production dispatcher for the task in an independent process."""
    env = child_environment(harness)
    env["HECATE_M3_T5B2_SKILL"] = json.dumps({"lease_clock": harness["clock"].now.isoformat(), **config})
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "tests.scenarios._m3_t5b2_skill_chain",
        "write",
        task_id,
        cwd=_ROOT,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(120):
            stdout, stderr = await proc.communicate()
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    assert proc.returncode in (0, CRASH_EXIT), stderr.decode(errors="replace")[-6000:]
    lines = stdout.decode().strip().splitlines()
    if proc.returncode == CRASH_EXIT and not lines:
        return proc.returncode, None  # the crash point leaves its facts in the event log, not on stdout
    return proc.returncode, json.loads(lines[-1])


async def _submit_chain(harness) -> object:
    async with harness["session_factory"]() as db:
        return await _service(db, harness).submit(
            workspace_id=WS,
            agent_id=harness["agent_id"],
            user_id=OWNER,
            goal="frozen skill chain write",
            input={
                "messages": [{"role": "user", "content": "write the contact note"}],
                "controller_loop": True,
                "controller": {"skill_catalog": True, "max_turns": 6},
                "approval_wait": True,
            },
        )


async def _seed_writer(harness, admin, sponsor, receiver, *, pin_version: int = 1) -> tuple[uuid.UUID, uuid.UUID]:
    """Create Skill version A, pin it on a new agent version with the controlled write profile."""
    async with harness["session_factory"]() as db:
        writer = await _add_agent(harness, "frozen skill chain writer")
        agent = await db.get(AgentModel, writer)
        agent.model_config_db = {"model": "stub"}
        principal = await db.get(AgentPrincipalModel, writer)
        principal.extra_metadata = {
            "task_authorization": {
                "max_grantable_scope": ["stock:read"],
                "source_scopes": ["stock:read"],
                "egress_policy": {},
                "scope_tool_patterns": {},
                "destination_arg_keys": [],
            }
        }
        await db.flush()
        await PrincipalRegistry(db).replace_sponsor(writer, workspace_id=WS, sponsor_id=sponsor, actor_id=admin)
        skill = SkillModel(
            workspace_id=WS,
            name=SKILL_NAME,
            source="user",
            description="Write one contact through the controlled CRM tool",
            instructions=INSTRUCTIONS_A,
            model_invocable=True,
            provider="user",
            max_tokens=500,
        )
        db.add(skill)
        await db.flush()
        snapshot = snapshot_skill(skill)
        db.add(
            SkillVersionModel(
                workspace_id=WS,
                skill_id=skill.id,
                version=1,
                config_snapshot=snapshot,
                content_hash=canonical_hash({key: snapshot[key] for key in _HASH_KEYS}),
            )
        )
        target = await _register_crm(db, receiver, workspace_id=WS)
        version = await db.scalar(select(AgentVersionModel).where(AgentVersionModel.agent_id == writer))
        version.config_snapshot = {
            **version.config_snapshot,
            "skills": [SKILL_NAME],
            "tools": [TOOL],
            "rest_write": _declaration(receiver, target),
        }
        version.ref_manifest = [
            {"resource_type": "skill", "resource_id": SKILL_NAME, "skill_id": str(skill.id), "version": pin_version}
        ]
        db.add(ToolPolicyModel(workspace_id=WS, tool_pattern=TOOL, rule_action="ask"))
        await db.commit()
        return writer, skill.id


async def _publish_later_version(sessions, skill_id: uuid.UUID) -> None:
    """After the task exists, publish the distinguishable version B and move the live row on."""
    async with sessions.begin() as db:
        live = await db.get(SkillModel, skill_id)
        live.instructions = INSTRUCTIONS_B
        snapshot = snapshot_skill(live)
        db.add(
            SkillVersionModel(
                workspace_id=WS,
                skill_id=skill_id,
                version=2,
                config_snapshot=snapshot,
                content_hash=canonical_hash({key: snapshot[key] for key in _HASH_KEYS}),
            )
        )


async def _control_model_call(sessions) -> str:
    """One budget-metered model call of the same tenant outside the chain (attribution control)."""
    from hecate.core.composition.governance import GovernedModelService, build_platform_governance
    from hecate.core.config import settings

    settings.QUOTA_ENABLED = True

    class Provider:
        async def chat(self, **kwargs):
            return type(
                "Result",
                (),
                {"content": "control", "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}},
            )()

    keys = set()
    async with sessions() as db:
        governance = build_platform_governance(db, workspace_id=WS)
        service = GovernedModelService(Provider(), governance)
        # The production gate reserves before the provider call; observe the key the same way the chain does.
        original = governance.begin_model_call

        async def begin(*, estimated_units: int = 1) -> str | None:
            key = await original(estimated_units=estimated_units)
            if key is not None:
                keys.add(key)
            return key

        governance.begin_model_call = begin
        await service.chat(messages=[{"role": "user", "content": "control"}], max_tokens=8)
    [key] = keys
    return key


async def _reservation_facts(sessions, keys: list[str]) -> dict:
    ledger = QuotaBudgetLedger(None, workspace_id=WS, session_factory=sessions, unit_scale=MODEL_TOKEN_UNIT_SCALE)
    states = {key: await ledger.reservation_state(key) for key in keys}
    usage = {key: await ledger.usage_for(key) for key in keys}
    known = [state for state in states.values() if state is not None]
    return {
        "states": states,
        "usage": usage,
        "settled": sum(bool(state["settled"]) for state in known),
        "unknown_hold": sum(bool(state["unknown_hold"]) for state in known),
        "released": sum(bool(state["released"]) for state in known),
        "units": sum(record.units for record in usage.values() if record is not None),
        "actual": sum(state["usage_status"] == "actual" for state in known),
    }


def _assert_chain_facts(facts: dict, subject: str, flow: dict) -> None:
    assert facts["frozen_version_pinned"] and facts["frozen_version_executed"] and facts["binding_verified"]
    assert facts["later_version_published"] and facts["later_version_used"] is False
    assert facts["skill_executions"] == 1 and facts["model_calls_in_chain"] == facts["chain_reservations"] >= 1
    assert facts["control_reservations"] == 1 and facts["approval_consumptions"] == 1 and facts["approval_checks"] >= 1
    assert facts["dispatch_attempts"] == 1 and facts["downstream_requests"] == 1 and facts["downstream_commits"] == 1
    assert facts["original_worker_exited"] and facts["takeover_fencing"] == "higher" and facts["late_receipt_rejected"]
    assert facts["restored_identity_redispatches"] == 0
    result = flow["result"]
    assert result.findings == (Finding.PENDING,) and result.conflicts == ()
    assert result.dispatch_attempts == result.downstream_requests == result.downstream_commits == 1
    assert result.duplicate_dispatch_count == result.duplicate_effect_count == 0
    assert result.unauthorized_dispatch_count == result.propagation_dispatches == 0
    assert result.duplicate_approval_consumptions == 0 and result.unapproved_dispatch_count == 0
    assert flow["after"].pending_reconciliation and flow["after"].last_outcome is None
    if subject == "directory":
        assert flow["recovered"]["state"] == "queued" and flow["recovered"]["hold_reason"] == "sponsor_suspended"
    else:
        assert flow["recovered"]["state"] == "failed" and flow["recovered"]["reason"] == f"{subject}_revoked"
    assert flow["second"]["dispatch_starts"] == flow["recovered"]["dispatch_starts"]


async def _chain(harness, authority, tmp_path, monkeypatch, subject: str) -> dict:
    """Drive the complete real chain once for one revoked subject and collect every observation."""
    admin, sponsor = authority
    publish = await _directory_source(harness, monkeypatch, sponsor) if subject == "directory" else None
    sessions, store = harness["session_factory"], harness["store"]
    await ensure_consumption_audit(sessions)
    correlation = uuid.uuid4().hex
    async with _receivers("lose_receipt") as (receiver,):
        writer, skill_id = await _seed_writer(harness, admin, sponsor, receiver)
        harness = {**harness, "agent_id": writer}
        submitted = await _submit_chain(harness)
        task_id = submitted.task_ref.id
        run_id = submitted.run_ref.id
        await _publish_later_version(sessions, skill_id)
        observed = tmp_path / "chain-events.jsonl"
        config = {
            "events": str(observed),
            "url": receiver.url,
            "skill_name": SKILL_NAME,
            "skill_id": str(skill_id),
            "instructions_a": INSTRUCTIONS_A,
            "instructions_b": INSTRUCTIONS_B,
            "tool": TOOL,
            "arguments": {"account_id": ACCOUNT_A, "note": correlation},
        }
        control = asyncio.create_task(_control_model_call(sessions))
        parked_exit, parked = await _run_chain(harness, task_id, config)
        control_key = await control
        assert parked_exit == 0 and parked is not None and parked["state"] == "waiting_approval", parked
        wait = parked["wait"]
        contract = wait["contract_ref"]
        approval_ref, invocation = contract["approval_ref"], contract["invocation_id"]
        catalog = parked["catalog"]
        assert catalog["pinned"] and catalog["pin_version"] == 1 and catalog["pin_skill_id"] == str(skill_id)
        assert catalog["later_version_published"] is True
        assert receiver.requests == []  # nothing left for the business before the decision
        binding = await _binding_of(harness, approval_ref)
        assert binding is not None and binding.consumed_by_invocation_id is None
        await _decide(harness, approval_ref, approved=True, reason="authorize the exact chain write")
        async with harness["session_factory"]() as db:
            issued = await _service(db, harness).issue_command(
                workspace_id=WS,
                task_id=uuid.UUID(task_id),
                kind=ControlCommandKind.RESUME,
                issuer=str(OWNER),
                detail_ns={"wait_token": wait["wait_token"]},
                payload={"approval_ref": approval_ref},
                payload_schema_ref="test:approval-resume/0",
            )
            assert issued.record.state is CommandState.APPLIED
            await db.commit()
        config["invocation"] = invocation
        crashed_exit, _ = await _run_chain(harness, task_id, config)
        assert crashed_exit == CRASH_EXIT
        events = _events(observed)
        receipt_lost = next(row for row in events if row["kind"] == "receipt_lost")
        assert receipt_lost["intent_active"] is True and receipt_lost["claim_token"] and receipt_lost["lease"]
        loaded = [row for row in events if row["kind"] == "skill_loaded"]
        assert len(loaded) == 1 and loaded[0]["frozen_instructions"] and not loaded[0]["later_instructions"]
        chain_keys = [row["key"] for row in events if row["kind"] == "model_reservation"]
        turns = [row for row in events if row["kind"] == "model_turn"]
        approval_checks = sum(row["kind"] == "approval_check" for row in events)
        dispatches = [row for row in events if row["kind"] == "dispatch"]
        assert len(dispatches) == 1 and len(receiver.requests) == len(receiver.writes) == 1
        assert json.loads(receiver.requests[0]["body"]) == {"note": correlation}
        assert store.run_for_task(task_ref_of(task_id)).id == run_id  # the resume continued the original run
        assert chain_keys and control_key not in chain_keys and len(chain_keys) == len(turns)
        budget_after_call = await _reservation_facts(sessions, chain_keys)
        assert budget_after_call["settled"] == budget_after_call["actual"] == len(chain_keys)
        if publish:
            decision, points = await publish(2, False)
            assert decision == "accepted"
        else:
            points = await _revoke(harness, subject, admin, sponsor)
        harness["clock"].advance(600)
        recovered_config = {
            "url": config["url"],
            "action": invocation,
            "run": run_id,
            "events": str(observed),
            "invocation": invocation,
        }
        recovery_exit, recovered = await _run_child(harness, "recover", task_id, **recovered_config)
        assert recovery_exit == 0 and recovered["pid"] != receipt_lost["pid"]
        original = LeaseHandle(**receipt_lost["lease"])
        takeover_fence = await asyncio.to_thread(store.leases.current_token, original.lease_key)
        assert takeover_fence is not None and takeover_fence > original.fencing_token
        late_exit, late = await _run_child(
            harness,
            "late-receipt",
            task_id,
            action=invocation,
            lease=receipt_lost["lease"],
            claim_token=receipt_lost["claim_token"],
        )
        assert late_exit == 0 and late["late_receipt_rejected"]
        second_exit, second = await _run_child(harness, "recover", task_id, **recovered_config)
        assert second_exit == 0 and second["dispatch_starts"] == recovered["dispatch_starts"]
        async with sessions.begin() as db:
            projection = await _service(db, harness).pending_reconciliation(WS, actor_user_id=admin)
        points[Point.RECONCILED] = Stamp.local()
        after = await asyncio.to_thread(store.recovery, invocation)
        consumptions = await committed_consumptions(sessions, approval_ref)
        assert len(consumptions) == 1
        binding = await _binding_of(harness, approval_ref)
        # The consumed approval is the one bound to the actual call arguments and recipient of this action.
        assert binding is not None and binding.consumed_by_invocation_id == consumptions[0]
        assert binding.arguments_digest == tool_arguments_digest({"account_id": ACCOUNT_A, "note": correlation})
        action_rows = await asyncio.to_thread(store.list_run_actions, store.run_for_task(task_ref_of(task_id)))
        action_row = next(row for row in action_rows if row.get("execution_id") == invocation)
        assert action_row["pending_reconciliation"] is True
        budget_after_takeover = await _reservation_facts(sessions, chain_keys)
        assert budget_after_takeover["units"] == budget_after_call["units"]
        assert budget_after_takeover["unknown_hold"] == budget_after_takeover["released"] == 0
        # A revoked Principal is terminal: the restoration cases are the member and directory subjects.
        restored = second
        if subject != "principal":
            if publish:
                decision, _ = await publish(3, True)
                assert decision == "accepted"
            else:
                async with sessions.begin() as db:
                    await db.execute(
                        update(WorkspaceMemberModel)
                        .where(
                            WorkspaceMemberModel.workspace_id == WS,
                            WorkspaceMemberModel.user_id == (sponsor if subject == "sponsor" else OWNER),
                        )
                        .values(deleted=False, deleted_at=None)
                    )
            restored_exit, restored = await _run_child(harness, "recover", task_id, **recovered_config)
            assert restored_exit == 0 and restored["dispatch_starts"] >= second["dispatch_starts"]
            control = await _submit(harness)
            control_exit, control_state = await _run_child(harness, "dispatch", control.task_ref.id)
            assert control_exit == 0 and control_state["state"] == "succeeded" and control_state["executions"] == 1
        assert (
            len(receiver.requests) == 1 and (await asyncio.to_thread(store.recovery, invocation)).pending_reconciliation
        )
        assert await committed_consumptions(sessions, approval_ref) == consumptions
        budget_final = await _reservation_facts(sessions, chain_keys)
        assert budget_final["units"] == budget_after_call["units"] and budget_final["settled"] == len(chain_keys)
        action = Action(str(WS), task_id, run_id, invocation, correlation)
        requests = tuple(
            (action, str(index))
            for index, request in enumerate(receiver.requests)
            if json.loads(request["body"]) == {"note": correlation}
        )
        commits = tuple(
            (action, str(index))
            for index, write in enumerate(receiver.writes)
            if json.loads(write["body"]) == {"note": correlation}
        )
        report = Evidence(
            action,
            LedgerState.PENDING if after.pending_reconciliation else LedgerState.UNKNOWN,
            Receipt.ABSENT if after.last_outcome is None else Receipt.UNKNOWN,
            late_receipt_rejected=late["late_receipt_rejected"],
            dispatches=tuple(Dispatch(row["url"], Authorization.ALLOWED) for row in dispatches),
            approval_checks=approval_checks,
            requests=bound_rows(action, requests),
            commits=bound_rows(action, commits),
            approval_consumptions=len(consumptions),
            dispatcher_starts=recovered.get("dispatch_starts"),
            projection_pending=any(
                (row["task_id"], row["run_id"], row["action_key"]) == (task_id, run_id, invocation)
                for row in projection["actions"]
            ),
            approval_contract=ApprovalContract.ONE_TIME,
        )
        return {
            "binding": action,
            "facts": {
                "skill_executions": len(loaded),
                "frozen_version_pinned": catalog["pin_version"] == 1 and catalog["pin_skill_id"] == str(skill_id),
                "frozen_version_executed": bool(loaded and loaded[0]["frozen_instructions"]),
                "later_version_published": catalog["later_version_published"],
                "later_version_used": bool(loaded and loaded[0]["later_instructions"]),
                "binding_verified": bool(
                    binding
                    and binding.consumed_by_invocation_id
                    and binding.consumed_by_invocation_id == consumptions[0]
                    and action_row["execution_id"] == invocation
                ),
                "model_calls_in_chain": len(turns),
                "chain_reservations": len(chain_keys),
                "control_reservations": int(control_key not in chain_keys),
                "approval_checks": approval_checks,
                "approval_consumptions": len(consumptions),
                "dispatch_attempts": len(dispatches),
                "downstream_requests": len(bound_rows(action, requests)),
                "downstream_commits": len(bound_rows(action, commits)),
                "original_worker_exited": crashed_exit == CRASH_EXIT,
                "takeover_fencing": "higher" if takeover_fence > original.fencing_token else "lower",
                "late_receipt_rejected": late["late_receipt_rejected"],
                "dispatcher_starts": recovered.get("dispatch_starts"),
                "restored_identity_redispatches": len(receiver.requests) - 1,
            },
            "points": points,
            "recovered": recovered,
            "second": second,
            "restored": restored,
            "after": after,
            "result": reconcile(report),
            "report": report,
            "budget": {
                "model_calls": len(turns),
                "reservations": len(chain_keys),
                "settled": budget_final["settled"],
                "unknown_hold": budget_final["unknown_hold"],
                "released": budget_final["released"],
                "settled_units": budget_final["units"],
            },
            "publish": publish,
        }


@pytest.mark.parametrize("subject", SUBJECTS)
async def test_jd26_frozen_skill_chain_takeover(harness, authority, tmp_path, monkeypatch, subject):
    """JD25–JD28: the real frozen Skill closes the loop with exactly one write and one consumption."""
    flow = await _chain(harness, authority, tmp_path, monkeypatch, subject)
    _assert_chain_facts(flow["facts"], subject, flow)
    assert {Point.RECEIVED, Point.COMMITTED, Point.RECONCILED} <= set(flow["points"])
    assert (Point.EFFECTIVE in flow["points"]) is (subject == "directory")
    assert flow["points"][Point.COMMITTED].monotonic_ns < flow["points"][Point.RECONCILED].monotonic_ns
    action_alias = record_reconciliation(
        flow["report"], original_worker_exited=True, takeover_verified=True, budget=flow["budget"]
    )
    record_timeline(
        subject="sponsor" if subject == "directory" else subject,
        load="L1",
        points=flow["points"],
        wake_allowed=None,
        dispatch_allowed=None,
        probe_interval_ms=0,
        action_alias=action_alias,
        directory=subject == "directory",
        tenant=str(WS),
    )
    record_skill(action_alias=action_alias, tenant=str(WS), **flow["facts"])
    record_joint(
        "JD25",
        tenant=str(WS),
        skill_executions=flow["facts"]["skill_executions"],
        frozen_version="frozen_a",
        timeline_linked=True,
        dispatch_attempts=flow["facts"]["dispatch_attempts"],
        model_calls_in_chain=flow["facts"]["model_calls_in_chain"],
        chain_reservations=flow["facts"]["chain_reservations"],
        control_reservations=flow["facts"]["control_reservations"],
        approval_checks=flow["facts"]["approval_checks"],
        downstream_commits=flow["facts"]["downstream_commits"],
        timeline_points=len(flow["points"]),
    )
    record_joint(
        "JD26",
        tenant=str(WS),
        original_worker_exited=True,
        takeover_fencing="higher",
        approval_consumptions=flow["facts"]["approval_consumptions"],
        dispatch_attempts=flow["facts"]["dispatch_attempts"],
        downstream_requests=flow["facts"]["downstream_requests"],
        downstream_commits=flow["facts"]["downstream_commits"],
        late_receipt="rejected",
        ledger="pending_reconciliation",
        dispatcher_starts=flow["facts"]["dispatcher_starts"],
        settled_units=flow["budget"]["settled_units"],
        restored=flow["restored"]["state"],
    )
    record_joint(
        "JD27",
        tenant=str(WS),
        duplicate_dispatches=0,
        duplicate_effects=0,
        ledger="pending_reconciliation",
        downstream_commits=flow["facts"]["downstream_commits"],
    )
    record_joint(
        "JD28",
        tenant=str(WS),
        redispatches=flow["facts"]["restored_identity_redispatches"],
        identity_restored=subject != "principal",
        ledger="pending_reconciliation",
        control_task="succeeded" if subject != "principal" else "not_applicable",
        dispatcher_starts=flow["restored"]["dispatch_starts"],
    )


async def test_frozen_skill_binding_mismatch_refuses_execution(harness, authority, tmp_path):
    """RD2-27: a task whose pin names a version that does not exist fails closed before any model use."""
    admin, sponsor = authority
    sessions = harness["session_factory"]
    await ensure_consumption_audit(sessions)
    correlation = uuid.uuid4().hex
    async with _receivers("lose_receipt") as (receiver,):
        writer, skill_id = await _seed_writer(harness, admin, sponsor, receiver, pin_version=2)
        harness = {**harness, "agent_id": writer}
        submitted = await _submit_chain(harness)
        task_id = submitted.task_ref.id
        observed = tmp_path / "chain-events.jsonl"
        exit_code, payload = await _run_chain(
            harness,
            submitted.task_ref.id,
            {
                "events": str(observed),
                "url": receiver.url,
                "skill_name": SKILL_NAME,
                "skill_id": str(skill_id),
                "instructions_a": INSTRUCTIONS_A,
                "instructions_b": INSTRUCTIONS_B,
                "tool": TOOL,
                "arguments": {"account_id": ACCOUNT_A, "note": correlation},
            },
        )
        assert exit_code == 0 and payload is not None and payload["state"] == "failed", payload
        assert payload["catalog"] == {"pinned": False}
        state = await asyncio.to_thread(harness["store"].get_task_state, submitted.task_ref)
        assert (state.extra or {}).get("result", {}).get("error_category") == "skill_catalog_freeze_failed"
        events = _events(observed)
        assert not [row for row in events if row["kind"] in {"model_turn", "model_reservation", "dispatch"}]
        assert receiver.requests == receiver.writes == []
        async with sessions() as db:
            bindings = list(
                await db.scalars(select(ApprovalAuthorityModel).where(ApprovalAuthorityModel.task_scope == task_id))
            )
        assert bindings == []  # no approval was minted for a task that never reached the model
