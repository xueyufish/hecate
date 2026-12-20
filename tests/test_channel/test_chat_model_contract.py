"""Acceptance of shared Chat model options and actual provider usage."""

from __future__ import annotations

import uuid

import pytest
from hecate_durable.storage import SqlDurableStore
from hecate_governance.usage import BudgetGate, MemoryBudgetLedger

from hecate.channel.api.v1 import chat as chat_module
from hecate.contracts.execution.references import BackendRef, RefKind
from hecate.core.composition import durable_platform, governance
from hecate.core.composition.durable_platform import POSTGRES_BACKEND, DurableSuite
from hecate.core.config import settings
from hecate.execution.harness_migration import load_harness_binding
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

    def __init__(self) -> None:
        super().__init__()
        self.options: list[dict] = []

    async def chat(self, *, messages, model=None, tools=None, **kwargs):
        """Record synchronous model options and return true provider usage."""
        self.options.append({key: kwargs.get(key) for key in MODEL_OPTIONS})
        response = await super().chat(messages=messages, model=model, tools=tools, **kwargs)
        response.usage = dict(ROUND_USAGE)
        return response

    async def chat_stream(self, *, messages, model=None, tools=None, **kwargs):
        """Record streaming model options and emit one provider usage chunk."""
        self.options.append({key: kwargs.get(key) for key in MODEL_OPTIONS})
        async for chunk in super().chat_stream(messages=messages, model=model, tools=tools, **kwargs):
            yield chunk
        yield {"content": "", "tool_calls": None, "usage": dict(ROUND_USAGE)}


@pytest.fixture
def durable_store(tmp_path):
    """Use the SQL durable boundary with a local SQLite database for the probe."""
    store = SqlDurableStore(f"sqlite:///{tmp_path / 'model-contract.db'}")
    store.create_schema()
    try:
        yield store
    finally:
        store.dispose()


@pytest.mark.parametrize(
    ("harness_enabled", "stream", "durable", "include_usage"),
    [
        (False, False, False, True),
        (False, True, False, True),
        (True, False, False, True),
        (True, True, False, True),
        (True, False, True, True),
        (False, True, False, False),
        (True, True, False, False),
    ],
    ids=[
        "controller-sync",
        "controller-sse",
        "deepagents-sync",
        "deepagents-sse",
        "deepagents-durable-binding",
        "controller-sse-default",
        "deepagents-sse-default",
    ],
)
async def test_shared_tool_chat_model_options_and_usage(
    client, db_session, monkeypatch, tool_executor, harness_enabled, stream, durable, include_usage, durable_store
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
    ledger = MemoryBudgetLedger(limit=1000)
    build_governance = governance.build_platform_governance

    def with_budget(*args, **kwargs):
        return build_governance(*args, **{**kwargs, "model_budget": BudgetGate(ledger), "override_model_budget": True})

    monkeypatch.setattr(governance, "build_platform_governance", with_budget)
    provider = StubMeasuredProvider()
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
            **({"stream_options": {"include_usage": True}} if include_usage else {}),
        },
    )
    assert response.status_code == 200, response.text
    await db_session.refresh(session)
    assert session.metadata_["chat_execution_path"] == ("harness" if harness_enabled else "engine")
    assert len(tool_executor.calls) == 1, response.text
    if stream:
        chunks = _parse_sse(response.text)
        assert not any("error" in chunk for chunk in chunks), chunks
        assert "data: [DONE]" in response.text
        received_usage = [chunk["usage"] for chunk in chunks if chunk.get("usage") is not None]
    else:
        received_usage = [response.json()["usage"]]

    if durable:
        run_id = response.json()["hecate_correlation"]["run_ref"]["id"]
        binding = await load_harness_binding(db_session, run_id, agent.workspace_id)
        assert binding is not None and binding.get("model_options") == MODEL_OPTIONS
        task_id = response.json()["hecate_correlation"]["task_ref"]["id"]
        task = durable_store.get_task_state(BackendRef(RefKind.TASK, "hecate", task_id))
        assert task is not None and task.extra["result"]["usage"] == TOTAL_USAGE
        assert task.extra["harness_model_usage"]["model_calls"] == 2
    expected_usage = [TOTAL_USAGE] if not stream or include_usage else []
    assert (provider.options, received_usage) == ([MODEL_OPTIONS, MODEL_OPTIONS], expected_usage)
    assert await ledger.remaining() == 1000 - TOTAL_USAGE["total_tokens"]
