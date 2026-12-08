"""M1-T5a: runtime kernel credential guard and zero-plaintext write boundaries.

The guard is a pure-stdlib copy of the governance grammar (self-contained
kernel); these tests pin both the grammar and the runtime write boundaries
(event store, session state, checkpoint store).
"""

from __future__ import annotations

import asyncio
import hashlib
import uuid

from hecate_runtime.credential_guard import (
    find_plaintext_credentials,
    redact_plaintext_credentials,
)
from hecate_runtime.eventstore import Event, EventType, InMemoryEventStore
from hecate_runtime.session_state import InMemoryCheckpointStore, InMemorySessionStateStore, SessionState


def test_guard_detects_and_redacts_recursively():
    payload = {
        "api_key": "sk-plain",
        "nested": {"access_token": "at-plain", "ref": "env:OK"},
        "list": [{"private_key": "pk"}],
        "flag": {"rotate_token": True},
    }
    assert find_plaintext_credentials(payload) == ["api_key", "nested.access_token", "list[0].private_key"]
    clean, findings = redact_plaintext_credentials(payload)
    assert findings == ["api_key", "nested.access_token", "list[0].private_key"]
    assert clean["api_key"]["secret_ref"].startswith("redacted:")
    assert clean["nested"]["ref"] == "env:OK"
    assert clean["flag"]["rotate_token"] is True
    assert payload["api_key"] == "sk-plain"  # input untouched


def test_event_store_persists_zero_plaintext_credentials():
    async def scenario() -> None:
        store = InMemoryEventStore()
        session_id = uuid.uuid4()
        secret = "sk-leaks-into-the-log"  # noqa: S105 - synthetic fixture plaintext
        event = Event(
            session_id=session_id,
            superstep=1,
            event_type=EventType.TOOL_RESULT,
            payload={"result": {"api_key": secret, "answer": "42"}, "ref": "vault://kv/key"},
        )
        await store.append(event)
        stored = (await store.get_events(session_id))[0]
        assert stored.payload["result"]["api_key"]["secret_ref"].startswith("redacted:")
        assert secret not in str(stored.payload)
        assert stored.payload["result"]["answer"] == "42"
        assert stored.payload["ref"] == "vault://kv/key"

    asyncio.run(scenario())


def test_session_state_store_persists_zero_plaintext_credentials():
    async def scenario() -> None:
        store = InMemorySessionStateStore()
        secret = "tok-agent-state"  # noqa: S105 - synthetic fixture plaintext
        state = SessionState(
            channel_state={"messages": []},
            agent_state={"api_key": secret},
            event_position=1,
            metadata={"db_password": "pw-plain"},
            intent={},
        )
        org_id, user_id, session_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        await store.save(org_id, user_id, session_id, state)
        loaded = await store.load(org_id, user_id, session_id)
        assert loaded is not None
        expected_ref = f"redacted:{hashlib.sha256(secret.encode()).hexdigest()[:12]}"
        assert loaded.agent_state["api_key"]["secret_ref"] == expected_ref
        assert secret not in loaded.model_dump_json()
        assert loaded.metadata["db_password"]["secret_ref"].startswith("redacted:")

    asyncio.run(scenario())


def test_in_memory_checkpoint_store_persists_zero_plaintext_credentials():
    async def scenario() -> None:
        store = InMemoryCheckpointStore()
        session_id = uuid.uuid4()
        await store.save(
            session_id,
            superstep=2,
            node_id="node",
            channel_state={"channel": {"credential": "cred-plain"}, "plan": "keep"},
            metadata={"admin_token": "tok-plain"},
        )
        loaded = await store.load(session_id)
        assert loaded is not None
        assert loaded["channel_state"]["channel"]["credential"]["secret_ref"].startswith("redacted:")
        assert loaded["channel_state"]["plan"] == "keep"
        assert loaded["metadata"]["admin_token"]["secret_ref"].startswith("redacted:")

    asyncio.run(scenario())
