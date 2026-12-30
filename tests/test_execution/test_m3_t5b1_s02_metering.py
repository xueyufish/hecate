"""Verify S02 artifact reuse and revocation against the production quota ledger."""

from __future__ import annotations

import json

import pytest
from sqlalchemy import func, select

from hecate.contracts.execution.durable import TaskLifecycleState
from hecate.core.config import settings
from hecate.execution.task_control import task_ref_of
from hecate.models.quota import QuotaReservationModel, QuotaUsageModel
from hecate.ops.budget_reservations import MODEL_TOKEN_UNIT_SCALE
from tests.test_execution.conftest import HARNESS_WS as WS
from tests.test_execution.test_agent_child_run import _worker_of
from tests.test_execution.test_m2_t5_r1_artifact_transport import (
    READ,
    SELECTED,
    _assert_projection,
    _reader,
    _revoke_read_scope,
)
from tests.test_execution.test_m2_t5_r1_artifact_transport import artifact_sample as artifact_sample
from tests.test_execution.test_unified_entry_cross_surface import StubReportProvider
from tests.test_execution.test_unified_entry_cross_surface import report_entry as report_entry


async def test_artifact_delivery_charges_only_actual_model_calls(harness, report_entry, artifact_sample, monkeypatch):
    """Meter the producer and actual consumers once, including replay and revoked requests."""
    reference, _ = artifact_sample
    monkeypatch.setattr(settings, "QUOTA_ENABLED", True)
    calls: list[list[dict]] = []
    respond = StubReportProvider._response

    def provider_response(messages, tools):
        calls.append(messages)
        if any(message.get("content") == READ for message in messages):
            _assert_projection(messages, reference)
            return SELECTED, None, None
        return respond(messages, tools)

    monkeypatch.setattr(StubReportProvider, "_response", staticmethod(provider_response))

    async def verify_meter() -> None:
        async with harness["session_factory"]() as db:
            used = await db.scalar(
                select(func.sum(QuotaUsageModel.used_value)).where(QuotaUsageModel.workspace_id == WS)
            )
            settled = list(
                await db.scalars(
                    select(QuotaReservationModel).where(
                        QuotaReservationModel.scope_id == WS,
                        QuotaReservationModel.invocation_key.like("model-%"),
                    )
                )
            )
        unit = 5 * MODEL_TOKEN_UNIT_SCALE
        assert used == pytest.approx(len(calls) * unit)
        assert len(settled) == len(calls)
        assert all(row.settled_usage_id is not None and row.settled_units == pytest.approx(unit) for row in settled)

    producer_id = harness["agent_id"]
    produced = await report_entry.client.post(
        f"/v1/agents/{producer_id}/chat/completions",
        json={"messages": [{"role": "user", "content": "Produce the stock report"}]},
    )
    assert produced.status_code == 200 and len(report_entry.calls) == 1
    assert len(calls) == 2
    await verify_meter()

    reader = await _reader(harness, "metered artifact reader")
    inputs = {"messages": [{"role": "user", "content": READ}], "input_artifact_refs": [reference]}
    body = {"agent_id": str(reader), "goal": READ, "idempotency_key": "heca48-metered-artifact", "input": inputs}
    request = await report_entry.client.post("/api/tasks", json=body)
    assert request.status_code == 201, request.text
    replay = await report_entry.client.post("/api/tasks", json=body)
    assert replay.status_code == 200 and replay.json()["task_id"] == request.json()["task_id"]
    assert len(calls) == 2
    await verify_meter()

    task = task_ref_of(request.json()["task_id"])
    assert await _worker_of(harness).dispatch_once(task)
    assert harness["store"].get_task_state(task).lifecycle_state is TaskLifecycleState.SUCCEEDED
    assert len(calls) == 3
    await verify_meter()

    chat = await report_entry.client.post(f"/v1/agents/{reader}/chat/completions", json=inputs)
    assert chat.status_code == 200 and SELECTED in json.dumps(chat.json())
    assert len(calls) == 4
    await verify_meter()

    await _revoke_read_scope(harness, reader)
    denied = await report_entry.client.post(f"/v1/agents/{reader}/chat/completions", json=inputs)
    assert denied.status_code == 409 and len(calls) == 4
    await verify_meter()


def _meter_provider(harness, monkeypatch, respond):
    """Observe committed reservations where the provider actually receives each request."""
    calls = {}
    original_stream, original_chat = StubReportProvider.chat_stream, StubReportProvider.chat
    reservation = QuotaReservationModel

    async def usage():
        async with harness["session_factory"]() as db:
            invocations = await db.scalars(
                select(reservation.invocation_key).where(
                    reservation.scope_id == WS,
                    reservation.invocation_key.like("model-%"),
                    reservation.settled.is_(False),
                    reservation.released.is_(False),
                )
            )
        [invocation] = list(invocations)
        assert invocation not in calls
        tokens = 5 + len(calls)
        calls[invocation] = tokens
        return {"prompt_tokens": tokens - 2, "completion_tokens": 2, "total_tokens": tokens}

    async def stream(self, **kwargs):
        reported = await usage()
        async for delta in original_stream(self, **kwargs):
            yield {**delta, "usage": reported} if delta.get("usage") else delta

    async def chat(self, **kwargs):
        reported = await usage()
        result = await original_chat(self, **kwargs)
        result.usage = reported
        return result

    monkeypatch.setattr(settings, "QUOTA_ENABLED", True)
    monkeypatch.setattr(StubReportProvider, "_response", staticmethod(respond))
    monkeypatch.setattr(StubReportProvider, "chat_stream", stream)
    monkeypatch.setattr(StubReportProvider, "chat", chat)
    return calls


async def _committed_meter(harness, calls):
    """Correlate each provider call with its settlement and actual quota period."""
    from hecate.models.quota import QuotaModel

    reservation = QuotaReservationModel
    async with harness["session_factory"]() as db:
        rows = list(
            await db.scalars(
                select(reservation).where(reservation.scope_id == WS, reservation.invocation_key.like("model-%"))
            )
        )
        usage_rows = list(
            (
                await db.execute(
                    select(QuotaUsageModel, QuotaModel)
                    .join(QuotaModel, QuotaUsageModel.quota_id == QuotaModel.id)
                    .where(QuotaUsageModel.workspace_id == WS)
                )
            ).all()
        )
    assert len(rows) == len(calls)
    assert {row.invocation_key for row in rows} == calls.keys()
    [entry] = usage_rows
    usage, quota = entry
    assert quota.workspace_id == quota.scope_id == WS
    assert (quota.resource_type, quota.scope, quota.window_type) == ("cost", "workspace", "monthly")
    assert usage.used_value == pytest.approx(sum(calls.values()) * MODEL_TOKEN_UNIT_SCALE)
    for row in rows:
        assert row.settled and not row.unknown_hold and row.usage_status == "actual"
        assert row.settled_usage_id == usage.id
        assert row.settled_units == pytest.approx(calls[row.invocation_key] * MODEL_TOKEN_UNIT_SCALE)
    return usage.used_value


async def _task(harness, entry, agent_id, reference, **input_options):
    response = await entry.client.post(
        "/api/tasks",
        json={
            "agent_id": str(agent_id),
            "goal": READ,
            "input": {
                "messages": [{"role": "user", "content": READ}],
                "input_artifact_refs": [reference],
                "controller_loop": True,
                **input_options,
            },
        },
    )
    assert response.status_code == 201, response.text
    task = task_ref_of(response.json()["task_id"])
    assert await _worker_of(harness).dispatch_once(task)
    return task, harness["store"].get_task_state(task)


async def test_s02_segments_and_frozen_skill_settle_actual_calls(harness, report_entry, artifact_sample, monkeypatch):
    """Meter the private read/Skill segment and the separate projected Gateway write."""
    from hecate.core.canonical_hash import canonical_hash
    from hecate.models.agent_version import AgentVersionModel
    from hecate.models.skill import ControllerSkillCatalogModel, SkillModel
    from hecate.models.skill_version import SkillVersionModel
    from hecate.tools.skill.versioning import snapshot_skill
    from tests.scenarios.test_controller_rest_write_account import (
        ACCOUNT_A,
        TOOL,
        _declaration,
        _receivers,
        _register_crm,
    )
    from tests.test_execution.test_m2_t5_r1_artifact_transport import _chat_produce

    reference, _ = artifact_sample
    reader = await _reader(harness, "frozen skill reader")
    writer = await _reader(harness, "segmented writer")
    skill_name = "reconcile-stock"
    instructions = "reconcile-stock-pinned-instructions"
    monkeypatch.setattr(settings, "DEEPAGENTS_HARNESS_ENABLED", False)
    respond_original = StubReportProvider._response
    segment = "produce"
    observed = []

    def respond(messages, tools):
        observed.append(segment)
        if segment == "produce":
            return respond_original(messages, tools)
        _assert_projection(messages, reference)
        names = {tool["function"]["name"] for tool in tools or []}
        tool_results = [message["content"] for message in messages if message["role"] == "tool"]
        if segment == "read":
            assert names == {"load_skill"}
            if not tool_results:
                return None, "load_skill", {"skill_name": skill_name}
            assert instructions in json.dumps(tool_results)
            return SELECTED, None, None
        assert names == {TOOL}
        assert instructions not in json.dumps(messages)
        if tool_results:
            return SELECTED, None, None
        projection = next(
            json.loads(message["content"])["artifact_fields"]
            for message in messages
            if str(message.get("content")).startswith('{"artifact_fields"')
        )
        assert projection == [{"quantity": SELECTED}]
        return None, TOOL, {"account_id": ACCOUNT_A, "note": projection[0]["quantity"]}

    calls = _meter_provider(harness, monkeypatch, respond)
    await _chat_produce(harness, report_entry, reference)
    assert observed == ["produce", "produce"]
    produced_usage = await _committed_meter(harness, calls)

    async with _receivers("accept") as (receiver,):
        async with harness["session_factory"]() as db:
            skill = SkillModel(
                workspace_id=WS,
                name=skill_name,
                source="user",
                description="Reconcile stock",
                instructions=instructions,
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
                    content_hash=canonical_hash(
                        {
                            key: snapshot[key]
                            for key in ("name", "instructions", "allowed_tools", "scripts", "references")
                        }
                    ),
                )
            )
            read_version = await db.scalar(select(AgentVersionModel).where(AgentVersionModel.agent_id == reader))
            read_version.config_snapshot = {**read_version.config_snapshot, "skills": [skill_name]}
            read_version.ref_manifest = [
                {"resource_type": "skill", "resource_id": skill_name, "skill_id": str(skill.id), "version": 1}
            ]
            target = await _register_crm(db, receiver, workspace_id=WS)
            write_version = await db.scalar(select(AgentVersionModel).where(AgentVersionModel.agent_id == writer))
            write_version.config_snapshot = {
                **write_version.config_snapshot,
                "tools": [TOOL],
                "rest_write": _declaration(receiver, target),
            }
            await db.commit()

        segment = "read"
        read_task, read = await _task(harness, report_entry, reader, reference, controller={"skill_catalog": True})
        assert read.lifecycle_state is TaskLifecycleState.SUCCEEDED, read.extra
        assert observed == ["produce", "produce", "read", "read"]
        read_usage = await _committed_meter(harness, calls)
        assert read_usage - produced_usage == pytest.approx((7 + 8) * MODEL_TOKEN_UNIT_SCALE)
        assert receiver.requests == []
        async with harness["session_factory"]() as db:
            from uuid import UUID

            catalog = await db.scalar(
                select(ControllerSkillCatalogModel).where(ControllerSkillCatalogModel.task_id == UUID(read_task.id))
            )
            assert catalog.pins[skill_name]["version"] == 1

        segment = "write"
        write_task, write = await _task(harness, report_entry, writer, reference)
        assert write.lifecycle_state is TaskLifecycleState.SUCCEEDED, write.extra
        assert observed == ["produce", "produce", "read", "read", "write", "write"]
        write_usage = await _committed_meter(harness, calls)
        assert write_usage - read_usage == pytest.approx((9 + 10) * MODEL_TOKEN_UNIT_SCALE)
        assert [json.loads(request["body"]) for request in receiver.requests] == [{"note": SELECTED}]
        assert harness["store"].run_for_task(read_task) != harness["store"].run_for_task(write_task)


async def test_s02_tool_denial_keeps_only_actual_model_usage(harness, report_entry, artifact_sample, monkeypatch):
    """Exercise an account refusal after model inference and match all committed charges."""
    from hecate.models.agent_version import AgentVersionModel
    from tests.scenarios.test_controller_rest_write_account import (
        ACCOUNT_B,
        TOOL,
        _declaration,
        _receivers,
        _register_crm,
    )
    from tests.test_execution.test_m2_t5_r1_artifact_transport import _chat_produce

    reference, _ = artifact_sample
    writer = await _reader(harness, "account denial writer")
    tool_results = []
    respond_original = StubReportProvider._response
    produce = True

    def respond(messages, tools):
        if produce:
            return respond_original(messages, tools)
        _assert_projection(messages, reference)
        assert {tool["function"]["name"] for tool in tools or []} == {TOOL}
        results = [message["content"] for message in messages if message["role"] == "tool"]
        if results:
            tool_results.extend(results)
            return "Write refused", None, None
        return None, TOOL, {"account_id": ACCOUNT_B, "note": SELECTED}

    calls = _meter_provider(harness, monkeypatch, respond)
    await _chat_produce(harness, report_entry, reference)
    assert list(calls.values()) == [5, 6]
    before = await _committed_meter(harness, calls)
    produce = False
    monkeypatch.setattr(settings, "DEEPAGENTS_HARNESS_ENABLED", True)
    async with _receivers("accept") as (receiver,):
        async with harness["session_factory"]() as db:
            target = await _register_crm(db, receiver, workspace_id=WS)
            version = await db.scalar(select(AgentVersionModel).where(AgentVersionModel.agent_id == writer))
            version.config_snapshot = {
                **version.config_snapshot,
                "tools": [TOOL],
                "rest_write": _declaration(receiver, target),
            }
            await db.commit()

        task, state = await _task(harness, report_entry, writer, reference)
        assert state.lifecycle_state is TaskLifecycleState.SUCCEEDED, state.extra
        assert len(tool_results) == 1 and "account_denied" in str(tool_results[0])
        assert receiver.requests == receiver.writes == []
        assert list(calls.values()) == [5, 6, 7, 8]
        used = await _committed_meter(harness, calls)
        assert used - before == pytest.approx((7 + 8) * MODEL_TOKEN_UNIT_SCALE)
        assert not await _worker_of(harness).dispatch_once(task)
        assert await _committed_meter(harness, calls) == used
