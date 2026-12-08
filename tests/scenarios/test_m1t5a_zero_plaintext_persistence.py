"""S07 baseline (M1-T5a): the four persistence write boundaries carry zero
plaintext credentials.

One offline drill over the named boundaries — EventStore, CheckpointStore,
Action Ledger, Trace — asserting detected plaintext is stored as
``secret_ref`` references (or as ``env:``/``file:``/``ref:``/``vault://``
references the writer already carried), never as cleartext. The runtime and
durable kernels keep their own stdlib-only guards (self-contained packages);
the platform boundaries use the governance scanner.

The platform PostgreSQL event store runs the same redaction call and is
verified against real PostgreSQL in CI's matrix job; the SQLite-tier stores
are fully exercised here.
"""

from __future__ import annotations

import asyncio
import hashlib
import uuid

import pytest
from hecate_durable.contracts.durable import ActionIntent, ActionOutcome, ActionOutcomeRecord, IdempotencyKey
from hecate_durable.contracts.references import run_ref, task_ref
from hecate_durable.contracts.tools import ToolSideEffectClass
from hecate_durable.storage import SqlCheckpointStore, SqlDurableStore
from hecate_runtime.eventstore import Event, EventType, InMemoryEventStore
from hecate_runtime.session_state import InMemoryCheckpointStore

from hecate.ops.span_processor import _build_metadata, _build_output_data

API_KEY = "sk-s07-boundary-plaintext"
TOKEN = "tok-s07-boundary-plaintext"


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _assert_referenced(stored: object) -> None:
    text_value = str(stored)
    assert API_KEY not in text_value
    assert TOKEN not in text_value
    assert "secret_ref" in text_value


class TestEventStoreBoundary:
    def test_event_store_persists_references(self):
        async def scenario() -> None:
            store = InMemoryEventStore()
            session_id = uuid.uuid4()
            await store.append(
                Event(
                    session_id=session_id,
                    superstep=1,
                    event_type=EventType.TOOL_RESULT,
                    payload={"tool_result": {"api_key": API_KEY, "session_token": TOKEN, "answer": "42"}},
                )
            )
            stored = (await store.get_events(session_id))[0]
            _assert_referenced(stored.payload)
            assert stored.payload["tool_result"]["answer"] == "42"

        asyncio.run(scenario())


class TestCheckpointStoreBoundary:
    def test_runtime_in_memory_checkpoint(self):
        async def scenario() -> None:
            store = InMemoryCheckpointStore()
            session_id = uuid.uuid4()
            await store.save(session_id, 1, "node", channel_state={"state": {"api_key": API_KEY, "plan": "visible"}})
            loaded = await store.load(session_id)
            assert loaded is not None
            _assert_referenced(loaded["channel_state"])
            assert loaded["channel_state"]["state"]["plan"] == "visible"

        asyncio.run(scenario())

    def test_durable_sql_checkpoint(self, tmp_path):
        store = SqlDurableStore(f"sqlite:///{tmp_path / 's07-checkpoint.db'}")
        store.create_schema()
        checkpoints = SqlCheckpointStore(store.session_factory)
        session_id = uuid.uuid4()
        try:
            checkpoint = checkpoints.save_sync(
                session_id, 1, "node", {"state": {"api_key": API_KEY}, "metadata_token": TOKEN}
            )
            loaded = checkpoints.load_sync(session_id, checkpoint)
            assert loaded is not None
            _assert_referenced(loaded["channel_state"])
        finally:
            store.dispose()


class TestActionLedgerBoundary:
    def test_outcome_result_payload_is_referenceized(self, tmp_path):
        store = SqlDurableStore(f"sqlite:///{tmp_path / 's07-ledger.db'}")
        store.create_schema()
        try:
            action_key = "s07-controlled-write"
            store.record_intent_ex(
                ActionIntent(
                    action_key=action_key,
                    action_name="controlled_service_simulation.write_once",
                    arguments_digest=_digest("args"),
                    side_effect_class=ToolSideEffectClass.NON_IDEMPOTENT_WRITE,
                ),
                task_ref=task_ref("hecate", "t-s07"),
                run_ref=run_ref("hecate", "r-s07"),
            )
            store.claim(action_key)
            store.record_outcome_ex(
                ActionOutcomeRecord(action_key=action_key, outcome=ActionOutcome.SUCCEEDED),
                result_payload={
                    "receipt": {"api_key": API_KEY, "session_token": TOKEN},
                    # Value-shape detection: a standalone Bearer credential
                    # inside a non-secret-shaped field is reference-ized too.
                    "authorization_header": f"Bearer {TOKEN}",
                    "status": "written",
                },
            )
            actions = store.list_run_actions(run_ref("hecate", "r-s07"))
            assert actions and actions[0]["result_payload"] is not None
            _assert_referenced(actions[0]["result_payload"])
            assert actions[0]["result_payload"]["status"] == "written"
            # The verification reads the PERSISTED rows, not the in-memory
            # arguments: raw serialized column text carries no credential.
            from sqlalchemy import select

            with store.engine.connect() as conn:
                raw_rows = conn.execute(
                    select(
                        __import__(
                            "hecate_durable.storage.models", fromlist=["ActionOutcomeRow"]
                        ).ActionOutcomeRow.result_payload
                    )
                ).all()
                serialized = str([row[0] for row in raw_rows])
                assert API_KEY not in serialized
                assert TOKEN not in serialized
                assert "secret_ref" in serialized
        finally:
            store.dispose()


class TestTraceBoundary:
    def _span(self, attributes: dict):
        from types import SimpleNamespace

        ctx = SimpleNamespace(trace_id=0x1234567890ABCDEF1234567890ABCDEF, span_id=0x1234567890ABCDEF)
        return SimpleNamespace(get_span_context=lambda: ctx, attributes=attributes)

    def test_span_metadata_stores_references(self):
        span = self._span({"http.api_key": API_KEY, "agent.id": "agent-1", "session.token": TOKEN})
        metadata = _build_metadata(span)
        _assert_referenced(metadata)
        assert metadata["agent.id"] == "agent-1"
        assert "otel.trace_id" in metadata

    def test_span_output_data_stores_references(self):
        span = self._span({"output.api_key": API_KEY, "output.answer": "done"})
        output = _build_output_data(span)
        assert output is not None
        _assert_referenced(output)
        assert output["answer"] == "done"


def test_durable_outbox_event_log_stores_references(tmp_path):
    store = SqlDurableStore(f"sqlite:///{tmp_path / 's07-eventlog.db'}")
    store.create_schema()
    try:
        key = IdempotencyKey(key="k-s07", subject="user", workspace="ws", request_digest=_digest("r"))
        store.submit_task(
            key=key,
            task_ref=task_ref("hecate", "t-s07"),
            run_ref=run_ref("hecate", "r-s07"),
            input_payload={"api_key": API_KEY},
        )
        envelope = store.emit_event(
            task_ref("hecate", "t-s07"),
            run_ref("hecate", "r-s07"),
            event_type="custom_signal",
            payload={"session_token": TOKEN},
        )
        _assert_referenced(envelope)
    finally:
        store.dispose()


class TestServerKnownCredentialBoundaries:
    """M1-T5a: credentials the SERVER itself holds (registered at
    composition time) are reference-ized inside free-text payloads AND
    mapping keys at every one of the four production boundaries — verified
    from the actual persisted/serialized outputs, each boundary separately.
    """

    KNOWN = "sk-server-known-materialized-credential"

    def _register(self, value=None):
        value = value or self.KNOWN
        from hecate_durable.credential_guard import known_credentials as _durable_known
        from hecate_durable.credential_guard import register_known_credentials as _durable
        from hecate_governance.secrets import known_credentials as _governance_known
        from hecate_governance.secrets import register_known_credentials as _governance
        from hecate_runtime.credential_guard import known_credentials as _runtime_known
        from hecate_runtime.credential_guard import register_known_credentials as _runtime

        for register, known in (
            (_governance, _governance_known),
            (_durable, _durable_known),
            (_runtime, _runtime_known),
        ):
            register([value])
            assert value in known()

    @pytest.mark.parametrize("value", [KNOWN, "q7Z"])
    def test_event_store_boundary(self, value):
        import json

        from hecate_runtime.eventstore import Event, EventType, InMemoryEventStore

        self._register(value)
        store = InMemoryEventStore()
        session_id = uuid.uuid4()

        async def scenario() -> str:
            await store.append(
                Event(
                    session_id=session_id,
                    superstep=1,
                    event_type=EventType.TOOL_RESULT,
                    payload={"log": f"called with {value} inline", "note": "plain"},
                )
            )
            stored = (await store.get_events(session_id))[0]
            return json.dumps(stored.payload, ensure_ascii=False)

        serialized = asyncio.run(scenario())
        assert value not in serialized
        assert "[secret_ref:redacted:" in serialized

    @pytest.mark.parametrize("value", [KNOWN, "q7Z"])
    def test_checkpoint_store_boundary(self, tmp_path, value):
        from hecate_durable.storage import SqlCheckpointStore
        from hecate_durable.storage.checkpoints import CheckpointRow
        from sqlalchemy import select

        self._register(value)
        store = SqlDurableStore(f"sqlite:///{tmp_path / 's07-known-checkpoint.db'}")
        store.create_schema()
        checkpoints = SqlCheckpointStore(store.session_factory)
        session_id = uuid.uuid4()
        try:
            checkpoints.save_sync(session_id, 1, "node", {"trace": f"resolved {value} for the call"})
            with store.engine.connect() as conn:
                raw = conn.execute(select(CheckpointRow.channel_state)).scalar_one()
            assert isinstance(raw, (str, dict))
            assert value not in str(raw)
            assert "secret_ref" in str(raw)
        finally:
            store.dispose()

    @pytest.mark.parametrize("value", [KNOWN, "q7Z"])
    def test_action_ledger_boundary(self, tmp_path, value):
        from hecate_durable.contracts.durable import ActionIntent, ActionOutcome, ActionOutcomeRecord
        from hecate_durable.contracts.references import run_ref, task_ref
        from hecate_durable.contracts.tools import ToolSideEffectClass
        from hecate_durable.credential_guard import register_known_credentials
        from hecate_durable.storage import SqlDurableStore
        from hecate_durable.storage.models import ActionOutcomeRow
        from sqlalchemy import select

        register_known_credentials([value])
        store = SqlDurableStore(f"sqlite:///{tmp_path / 's07-known-ledger.db'}")
        store.create_schema()
        try:
            action_key = "s07-known-credential-action"
            store.record_intent_ex(
                ActionIntent(
                    action_key=action_key,
                    action_name="known_credential_action",
                    arguments_digest=_digest("args"),
                    side_effect_class=ToolSideEffectClass.NON_IDEMPOTENT_WRITE,
                ),
                task_ref=task_ref("hecate", "t-known"),
                run_ref=run_ref("hecate", "r-known"),
            )
            store.claim(action_key)
            store.record_outcome_ex(
                ActionOutcomeRecord(action_key=action_key, outcome=ActionOutcome.SUCCEEDED),
                result_payload={"summary": f"used {value} during the call"},
            )
            with store.engine.connect() as conn:
                raw = conn.execute(
                    select(ActionOutcomeRow.result_payload).where(ActionOutcomeRow.action_key == action_key)
                ).scalar_one()
            assert value not in str(raw)
            assert "[secret_ref:redacted:" in str(raw)
        finally:
            store.dispose()

    @pytest.mark.parametrize("value", [KNOWN, "q7Z"])
    async def test_trace_boundary(self, db_session, monkeypatch, value):
        from contextlib import asynccontextmanager
        from types import SimpleNamespace

        from hecate.models.trace import TraceModel
        from hecate.ops.span_processor import HecateTraceSpanProcessor

        self._register(value)

        @asynccontextmanager
        async def factory():
            yield db_session

        processor = HecateTraceSpanProcessor(db_session_factory=factory)
        monkeypatch.setattr(processor, "_ensure_consumer", lambda: None)
        ctx = SimpleNamespace(trace_id=0x1234567890ABCDEF1234567890ABCDEF, span_id=0x1234567890ABCDEF)
        span = SimpleNamespace(
            name=f"tool:resolved {value}",
            get_span_context=lambda: ctx,
            parent=None,
            status=None,
            attributes={"output.summary": f"resolved {value} at runtime"},
        )
        processor.on_start(span)
        processor.on_end(span)
        await processor._flush_batch([processor._queue.get_nowait(), processor._queue.get_nowait()])

        row = await db_session.get(TraceModel, span._hecate_record_id)
        assert row is not None
        assert row.status == "completed"
        for field in (row.name, row.metadata_, row.output_data):
            assert value not in str(field)
            assert "[secret_ref:redacted:" in str(field)

    def test_known_credential_inside_mapping_keys(self):
        from hecate_runtime.credential_guard import (
            find_plaintext_credentials,
            redact_plaintext_credentials,
        )

        self._register()
        payload = {self.KNOWN: {"plan": "value under a credential-valued key"}}
        # The key is both secret-shaped and carries a known credential value:
        # the subtree under it is reference-ized wholesale (conservative).
        assert find_plaintext_credentials(payload) == [self.KNOWN, f"{self.KNOWN}:key"]
        clean, _findings = redact_plaintext_credentials(payload)
        assert all(self.KNOWN not in str(key) for key in clean), "the credential-valued key is reference-ized"
        assert all(isinstance(value, dict) and isinstance(value.get("secret_ref"), str) for value in clean.values()), (
            "the subtree under a credential-valued key is reference-ized"
        )


def test_short_credential_preserves_structural_fields():
    from hecate_runtime.credential_guard import redact_plaintext_credentials, register_known_credentials

    register_known_credentials(["q7Z"])
    clean, findings = redact_plaintext_credentials({"q7Z_payload": "used q7Z during the call"})
    assert findings == ["q7Z_payload"]
    assert clean["q7Z_payload"].startswith("used [secret_ref:")
    assert " q7Z " not in clean["q7Z_payload"]
