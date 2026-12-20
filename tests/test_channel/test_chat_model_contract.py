"""Acceptance of shared Chat model options and actual provider usage."""

from __future__ import annotations

import asyncio
import os
import uuid

import pytest
from hecate_durable.storage import SqlDurableStore
from hecate_durable.storage.harness_checkpoints import attach_harness_run_record_store
from hecate_governance.usage import BudgetGate, MemoryBudgetLedger, ReservationOutcome, ReservationStatus

from hecate.channel.api.v1 import chat as chat_module
from hecate.contracts.execution.references import BackendRef, RefKind
from hecate.core.composition import durable_platform, governance
from hecate.core.composition.durable_platform import POSTGRES_BACKEND, DurableSuite
from hecate.core.config import settings
from hecate.execution.harness_migration import load_harness_binding
from hecate.execution.task_run_registry import TaskRunRegistry
from hecate.models.model_provider import ModelProviderModel, ModelRegistryModel
from hecate.models.session import SessionModel
from tests.test_channel.test_chat_engine_g3_entry import StubLLMService, _agent_with_tool, _parse_sse
from tests.test_channel.test_chat_engine_g3_entry import engine_path as engine_path
from tests.test_channel.test_chat_engine_g3_entry import tool_executor as tool_executor
from tests.test_channel.test_chat_engine_g3_entry import wired_stores as wired_stores

ROUND_USAGE = {"prompt_tokens": 7, "completion_tokens": 4, "total_tokens": 11}
TOTAL_USAGE = {"prompt_tokens": 14, "completion_tokens": 8, "total_tokens": 22}
MODEL_OPTIONS = {"temperature": 0.31, "max_tokens": 123, "timeout": 13, "num_retries": 2}


class StubMeasuredProvider(StubLLMService):
    """Record actual provider kwargs and supply measured usage in every round."""

    def __init__(self, repair: str | None = None) -> None:
        super().__init__()
        self.options: list[dict] = []
        self.repair = repair

    @staticmethod
    def _repair_requested(messages: list[dict]) -> bool:
        return messages[-1].get("content", "").startswith("Your response violates the required output schema:")

    async def chat(self, *, messages, model=None, tools=None, **kwargs):
        """Record synchronous model options and return true provider usage."""
        self.options.append({key: kwargs.get(key) for key in MODEL_OPTIONS})
        response = await super().chat(messages=messages, model=model, tools=tools, **kwargs)
        if self._repair_requested(messages):
            assert tools is None
            response.content = self.repair
        elif self.repair == "already_valid" and self._saw_tool_result(messages):
            response.content = '{"answer": 5}'
        response.usage = dict(ROUND_USAGE)
        return response

    async def chat_stream(self, *, messages, model=None, tools=None, **kwargs):
        """Record streaming model options and emit one provider usage chunk."""
        self.options.append({key: kwargs.get(key) for key in MODEL_OPTIONS})
        if self._repair_requested(messages):
            assert tools is None
            self.stream_calls.append(list(messages))
            yield {"content": self.repair, "tool_calls": None, "finish_reason": "stop"}
        elif self.repair == "already_valid" and self._saw_tool_result(messages):
            self.stream_calls.append(list(messages))
            yield {"content": '{"answer": 5}', "tool_calls": None, "finish_reason": "stop"}
        else:
            async for chunk in super().chat_stream(messages=messages, model=model, tools=tools, **kwargs):
                yield chunk
        yield {"content": "", "tool_calls": None, "usage": dict(ROUND_USAGE)}


@pytest.fixture
async def durable_store(tmp_path, durable):
    """Use SQLite or the explicitly configured isolated PostgreSQL acceptance database."""
    pg_url = os.environ.get("HECATE_STEP6_POSTGRES_URL") if durable else None
    if pg_url:
        from sqlalchemy import create_engine

        from tests.test_execution.conftest import _harness_schema_name, _pg_url_with_schema

        schema = _harness_schema_name(tmp_path)

        def schema_command(command):
            engine = create_engine(pg_url)
            try:
                with engine.begin() as connection:
                    connection.exec_driver_sql(
                        f'{command} "{schema}"' + (" CASCADE" if command == "DROP SCHEMA" else "")
                    )
            finally:
                engine.dispose()

        await asyncio.to_thread(schema_command, "CREATE SCHEMA")
        store = SqlDurableStore(_pg_url_with_schema(pg_url, schema))
    else:
        store = SqlDurableStore(f"sqlite:///{tmp_path / 'model-contract.db'}")
    try:
        await asyncio.to_thread(store.create_schema)
        yield store
    finally:
        await asyncio.to_thread(store.dispose)
        if pg_url:
            await asyncio.to_thread(schema_command, "DROP SCHEMA")


@pytest.mark.parametrize(
    ("harness_enabled", "stream", "durable", "include_usage", "repair"),
    [
        (False, False, False, True, None),
        (False, True, False, True, None),
        (True, False, False, True, None),
        (True, True, False, True, None),
        (True, False, True, True, None),
        (False, True, False, False, None),
        (True, True, False, False, None),
        (False, True, False, True, "already_valid"),
        (True, True, False, True, "already_valid"),
        (True, True, True, False, "already_valid"),
        (False, True, False, True, '{"answer": 5}'),
        (True, True, False, True, '{"answer": 5}'),
        (True, True, True, True, '{"answer": 5}'),
        (True, True, True, False, '{"answer": 5}'),
        (True, False, True, True, '{"answer": 5}'),
        (True, False, True, True, "still invalid"),
        (True, False, True, True, "budget_refused"),
        (True, True, True, True, "still invalid"),
    ],
    ids=[
        "controller-sync",
        "controller-sse",
        "deepagents-sync",
        "deepagents-sse",
        "deepagents-durable-binding",
        "controller-sse-default",
        "deepagents-sse-default",
        "controller-structured-sse-valid",
        "deepagents-structured-sse-valid",
        "deepagents-durable-structured-sse-valid-default",
        "controller-structured-sse-repair",
        "deepagents-structured-sse-repair",
        "deepagents-durable-structured-sse-repair",
        "deepagents-durable-structured-sse-default",
        "deepagents-durable-sync-repair",
        "deepagents-durable-sync-invalid",
        "deepagents-durable-sync-budget-refused",
        "deepagents-durable-sse-invalid",
    ],
)
async def test_shared_tool_chat_model_options_and_usage(
    client,
    db_session,
    monkeypatch,
    tool_executor,
    harness_enabled,
    stream,
    durable,
    include_usage,
    repair,
    durable_store,
):
    """Both model rounds keep resolved parameters and project their summed usage."""
    monkeypatch.setattr(settings, "CHAT_TOOL_LOOP_ENGINE_ENABLED", False)
    monkeypatch.setattr(settings, "DEEPAGENTS_HARNESS_ENABLED", harness_enabled)
    monkeypatch.setattr(settings, "HECATE_DURABLE_BACKEND", "stub")
    if durable:
        suite = DurableSuite(
            store=durable_store,
            recorder=durable_store,
            ledger=durable_store,
            backend=POSTGRES_BACKEND,
            ledger_source="core",
        )
        monkeypatch.setattr(settings, "HECATE_DURABLE_BACKEND", POSTGRES_BACKEND)
        monkeypatch.setattr(durable_platform, "get_durable_suite", lambda: suite)

    # Real budget gate/ledger, small enough that dropping max_tokens
    # (default reserve 4096) would refuse before either provider round.
    class RepairBudgetLedger(MemoryBudgetLedger):
        async def reserve(self, invocation_id, units):
            if repair == "budget_refused" and await self.remaining() == 1000 - TOTAL_USAGE["total_tokens"]:
                return ReservationOutcome(ReservationStatus.INSUFFICIENT)
            return await super().reserve(invocation_id, units)

    ledger = RepairBudgetLedger(limit=1000)
    build_governance = governance.build_platform_governance

    def with_budget(*args, **kwargs):
        return build_governance(*args, **{**kwargs, "model_budget": BudgetGate(ledger), "override_model_budget": True})

    monkeypatch.setattr(governance, "build_platform_governance", with_budget)
    provider = StubMeasuredProvider(repair)
    monkeypatch.setattr(chat_module, "llm_service", provider)
    agent = await _agent_with_tool(db_session, uuid.UUID(int=0), with_deployment=True)
    model_provider = ModelProviderModel(
        name="acceptance-provider",
        display_name="Acceptance provider",
        api_key_encrypted="unused-stub-key",
        config={"timeout": MODEL_OPTIONS["timeout"], "max_retries": MODEL_OPTIONS["num_retries"]},
    )
    db_session.add(model_provider)
    await db_session.flush()
    db_session.add(
        ModelRegistryModel(provider_id=model_provider.id, model_id="stub-model", display_name="Acceptance model")
    )
    session = SessionModel(agent_id=agent.id, workspace_id=agent.workspace_id)
    db_session.add(session)
    await db_session.flush()

    response = await client.post(
        f"/v1/agents/{agent.id}/chat/completions",
        json={
            "messages": [{"role": "user", "content": "calculate"}],
            "session_id": str(session.id),
            "temperature": MODEL_OPTIONS["temperature"],
            "max_tokens": MODEL_OPTIONS["max_tokens"],
            "timeout": 99,
            "num_retries": 99,
            "stream": stream,
            **(
                {
                    "output_schema": {
                        "type": "object",
                        "properties": {"answer": {"type": "number"}},
                        "required": ["answer"],
                    }
                }
                if repair is not None
                else {}
            ),
            **({"stream_options": {"include_usage": True}} if include_usage else {}),
        },
    )
    invalid = repair in ("still invalid", "budget_refused")
    error_category = "budget_exhausted" if repair == "budget_refused" else "invalid_output"
    assert response.status_code == (409 if invalid and not stream else 200), response.text
    await db_session.refresh(session)
    assert session.metadata_["chat_execution_path"] == ("harness" if harness_enabled else "engine")
    assert len(tool_executor.calls) == 1, response.text
    rounds = 2 if repair in (None, "already_valid", "budget_refused") else 3
    expected = {key: value * rounds for key, value in ROUND_USAGE.items()}
    final_content = '{"answer": 5}' if repair == "already_valid" else repair
    if stream:
        chunks = _parse_sse(response.text)
        assert "data: [DONE]" in response.text
        errors = [chunk["error"] for chunk in chunks if "error" in chunk]
        correlation = next(
            chunk.get("hecate_correlation") or chunk.get("correlation")
            for chunk in chunks
            if "hecate_correlation" in chunk or "correlation" in chunk
        )
        if not invalid and repair:
            assert any(
                choice["delta"]["content"] == final_content for chunk in chunks for choice in chunk.get("choices", [])
            )
        received_usage = [chunk["usage"] for chunk in chunks if chunk.get("usage") is not None]
    else:
        payload = response.json()
        correlation = payload.get("hecate_correlation") or payload.get("correlation")
        errors = [payload["error"]] if invalid else []
        received_usage = [] if invalid else [payload["usage"]]
        if not invalid and repair:
            assert payload["choices"][0]["message"]["content"] == final_content
    if invalid:
        assert errors[0]["reason_category"] == error_category
    else:
        assert not errors

    if durable:
        run_id = correlation["run_ref"]["id"]
        binding = await load_harness_binding(db_session, run_id, agent.workspace_id)
        assert binding is not None and binding.get("model_options") == MODEL_OPTIONS
        task_id = correlation["task_ref"]["id"]
        task = durable_store.get_task_state(BackendRef(RefKind.TASK, "hecate", task_id))
        assert task is not None and task.extra["result"]["usage"] == expected
        assert task.extra["harness_model_usage"]["model_calls"] == rounds
        assert task.lifecycle_state.value == ("failed" if invalid else "succeeded")
        run = await TaskRunRegistry(db_session).get_run(uuid.UUID(run_id), agent.workspace_id)
        assert run.projection["state"] == task.lifecycle_state.value
        if invalid:
            assert run.projection["error_category"] == task.extra["result"]["error_category"] == error_category
        elif repair:
            assert run.projection["summary"] == task.extra["result"]["content"] == final_content
        if repair is not None:
            record = attach_harness_run_record_store(durable_store).load_by_idempotency_key_sync(
                f"harness-entry:{agent.workspace_id}:{run_id}", str(agent.workspace_id)
            )
            assert record["state"] == task.lifecycle_state.value
            terminal = [event for event in record["detail"]["event_tail"]["events"] if event["type"] == "run_result"]
            assert len(terminal) == 1 and terminal[0]["status"] == task.lifecycle_state.value
            assert terminal[0]["usage"]["total_tokens"] == expected["total_tokens"]
            if not invalid:
                assert terminal[0]["final_text"] == final_content
            page = durable_store.read_committed_events(BackendRef(RefKind.RUN, "hecate", run_id))
            outbox = [event.payload for event in page.events if event.payload.get("event_type") == "run_terminal"]
            assert len(outbox) == 1
            assert outbox[0]["status"] == task.lifecycle_state.value
            assert outbox[0]["content"] == task.extra["result"]["content"]
            assert outbox[0]["usage"] == expected
            # The relay can reconstruct the same projection if the entry
            # process died after committing Task + event but before Run.
            registry = TaskRunRegistry(db_session)
            projection = dict(run.projection)
            await registry.update_projection(run.id, agent.workspace_id, projection={"entry_name": "http-chat"})
            await registry.converge_terminal_projection(
                run.id, agent.workspace_id, state=outbox[0]["status"], outcome=outbox[0]
            )
            assert run.projection == projection
    expected_usage = [expected] if not invalid and (not stream or include_usage) else []
    assert (provider.options, received_usage) == ([MODEL_OPTIONS] * rounds, expected_usage)
    assert await ledger.remaining() == 1000 - expected["total_tokens"]


def test_structured_schema_persistence_rejects_credential_literals(monkeypatch):
    """Property definitions remain valid while known or credential-shaped literals are refused."""
    from hecate_durable import credential_guard

    from hecate.core.output_schema import check_persistable_output_schema

    secret = "test-only-credential-structured-acceptance"
    monkeypatch.setattr(credential_guard, "_KNOWN_CREDENTIALS", {secret})
    check_persistable_output_schema(
        {
            "type": "object",
            "properties": {"password": {"type": "string"}, "token": {"type": "string"}},
        }
    )
    for schema in (
        {"const": secret},
        {"enum": ["Bearer synthetic-auth-value"]},
        {"const": {"password": "synthetic-cleartext"}},
        {"properties": {secret: {"type": "string"}}},
    ):
        with pytest.raises(ValueError, match="contains credential material"):
            check_persistable_output_schema(schema)
