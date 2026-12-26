"""Exercise platform disclosure at the Chat, IM, and A2A delivery boundaries."""

from __future__ import annotations

import asyncio
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from hecate_llm.service import LLMResponse

from hecate.channel.a2a.server.app import router as a2a_router
from hecate.channel.a2a.types import Task, TaskState, TaskStatus
from hecate.channel.ai_disclosure import AI_GENERATED_HEADER
from hecate.channel.capabilities import ChannelCapabilities
from hecate.channel.im.message_bus import IMMessageBus
from hecate.channel.types import CanonicalMessage, MessageContent
from hecate.core.config import settings
from hecate.core.database import get_db

_RESULT = '{"result":"confirmed"}'


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("mode", ["required", "off"])
async def test_chat_disclosure_preserves_schema_output(client, monkeypatch, stream, mode):
    monkeypatch.setattr(settings, "AI_DISCLOSURE_MODE", mode)

    async def fake_chat(*args, **kwargs):
        return LLMResponse(
            content=_RESULT,
            model="stub",
            finish_reason="stop",
            usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        )

    monkeypatch.setattr("hecate.channel.api.v1.chat.llm_service.chat", fake_chat)
    response = await client.post(
        "/v1/chat/completions",
        json={
            "model": "stub",
            "messages": [{"role": "user", "content": "Status"}],
            "stream": stream,
            "ai_disclosure": "off",
            "output_schema": {"type": "object", "required": ["result"], "properties": {"result": {"type": "string"}}},
        },
    )
    assert response.status_code == 200
    assert response.headers.get_list(AI_GENERATED_HEADER) == (["true"] if mode == "required" else [])
    if stream:
        assert "confirmed" in response.text and "data: [DONE]" in response.text
    else:
        assert response.json()["choices"][0]["message"]["content"] == _RESULT
    assert "[AI-generated]" not in response.text


class StubWorkflow:
    """Supply a generated answer to the unmodified IM queue and delivery code."""

    def __init__(self):
        self.result = {"text": _RESULT}

    async def execute(self, **kwargs):
        """Return the shared response envelope."""
        return self.result


class StubIMAdapter:
    """Capture the payload actually dispatched by the IM worker."""

    def __init__(self):
        self.responses = asyncio.Queue()

    async def respond(self, message_id, payload):
        """Record the delivery for the test."""
        await self.responses.put((message_id, payload))


@pytest.mark.parametrize("mode", ["required", "off"])
async def test_im_disclosure_applies_at_delivery_only(monkeypatch, mode):
    monkeypatch.setattr(settings, "AI_DISCLOSURE_MODE", mode)
    workflow = StubWorkflow()
    delivery = StubIMAdapter()
    bus = IMMessageBus(workflow_service=workflow)
    message = CanonicalMessage(uuid4(), "feishu", "current-user", None, MessageContent("Hello"))
    await bus.start(worker_count=1)
    try:
        await bus.enqueue(message, delivery, uuid4(), "conversation", ChannelCapabilities())
        message_id, payload = await asyncio.wait_for(delivery.responses.get(), timeout=3)
    finally:
        await bus.stop()
    assert message_id == str(message.id) and payload["chat_id"] == "conversation"
    assert payload["text"] == (f"[AI-generated]\n{_RESULT}" if mode == "required" else _RESULT)
    assert workflow.result["text"] == _RESULT


@pytest.mark.parametrize("mode", ["required", "off"])
async def test_a2a_disclosure_applies_to_results_and_once_to_final_stream_event(db_session, monkeypatch, mode):
    monkeypatch.setattr(settings, "AI_DISCLOSURE_MODE", mode)
    monkeypatch.setattr(settings, "A2A_AUTH_MODE", "none")
    app = FastAPI()
    app.include_router(a2a_router)

    async def request_session():
        yield db_session

    app.dependency_overrides[get_db] = request_session

    async def execute(_self, message, task_id, context_id):
        return Task(id=task_id, context_id=context_id, status=TaskStatus(state=TaskState.COMPLETED))

    monkeypatch.setattr("hecate.channel.a2a.server.executor.HecateAgentExecutor.execute", execute)
    request = {"jsonrpc": "2.0", "id": 1, "params": {"message": {"parts": []}, "ai_disclosure": "off"}}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        normal = await client.post("/a2a/", json={**request, "method": "SendMessage"})
        stream = await client.post("/a2a/", json={**request, "method": "SendStreamingMessage"})
    assert normal.status_code == stream.status_code == 200
    metadata = normal.json()["result"]["task"]["metadata"]
    assert metadata == ({"hecate.aiGenerated": True} if mode == "required" else {})
    assert stream.text.count("hecate.aiGenerated") == (1 if mode == "required" else 0)
    assert '"final": true' in stream.text.strip().split("\n\n")[-1]
