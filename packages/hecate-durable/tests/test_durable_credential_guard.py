"""M1-T5a: durable kernel credential guard and zero-plaintext write boundaries.

Pins the stdlib-only guard grammar and the SQL store / in-memory stub write
boundaries: task input payloads, action outcome result payloads, the outbox
event log, and checkpoint channel state persist zero plaintext credentials.
"""

from __future__ import annotations

import hashlib
import uuid

from hecate_durable.contracts.durable import (
    ActionIntent,
    ActionOutcome,
    ActionOutcomeRecord,
    IdempotencyKey,
)
from hecate_durable.contracts.references import run_ref, task_ref
from hecate_durable.contracts.tools import ToolSideEffectClass
from hecate_durable.credential_guard import find_plaintext_credentials, redact_plaintext_credentials
from hecate_durable.storage import SqlCheckpointStore, SqlDurableStore
from hecate_durable.stub import InMemoryDurableTaskStore


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def test_guard_detects_and_redacts():
    payload = {"settings": {"api_key": "sk-plain"}, "token": "env:OK"}
    assert find_plaintext_credentials(payload) == ["settings.api_key"]
    clean, findings = redact_plaintext_credentials(payload)
    assert findings == ["settings.api_key"]
    assert clean["settings"]["api_key"]["secret_ref"].startswith("redacted:")
    assert clean["token"] == "env:OK"


def test_sql_submit_task_persists_zero_plaintext_input(tmp_path):
    store = SqlDurableStore(f"sqlite:///{tmp_path / 'guard-submit.db'}")
    store.create_schema()
    try:
        secret = "sk-inside-the-task-input"
        key = IdempotencyKey(key="k-guard", subject="user", workspace="ws", request_digest=_digest("r"))
        association = store.submit_task(
            key=key,
            task_ref=task_ref("hecate", "t-guard"),
            run_ref=run_ref("hecate", "r-guard"),
            input_payload={"objective": "go", "api_key": secret},
        )
        assert association.task_ref.id == "t-guard"
        replay_input = store.get_task_input(task_ref("hecate", "t-guard"))
        assert replay_input is not None
        assert replay_input["objective"] == "go"
        assert replay_input["api_key"]["secret_ref"].startswith("redacted:")
        assert secret not in str(replay_input)
    finally:
        store.dispose()


def test_sql_action_outcome_persists_zero_plaintext_result(tmp_path):
    store = SqlDurableStore(f"sqlite:///{tmp_path / 'guard-outcome.db'}")
    store.create_schema()
    try:
        action_key = "guard-outcome-1"
        store.record_intent_ex(
            ActionIntent(
                action_key=action_key,
                action_name="controlled_tool",
                arguments_digest=_digest("args"),
                side_effect_class=ToolSideEffectClass.NON_IDEMPOTENT_WRITE,
            ),
            task_ref=task_ref("hecate", "t-guard"),
            run_ref=run_ref("hecate", "r-guard"),
        )
        store.claim(action_key)
        secret = "Bearer sk-result-plaintext"
        store.record_outcome_ex(
            ActionOutcomeRecord(action_key=action_key, outcome=ActionOutcome.SUCCEEDED),
            result_payload={"content": secret, "api_key": "sk-in-result"},
        )
        actions = store.list_run_actions(run_ref("hecate", "r-guard"))
        assert actions and actions[0]["last_outcome"]["outcome"] == "succeeded"
        stored = actions[0]["result_payload"]
        assert stored is not None
        assert stored["api_key"]["secret_ref"].startswith("redacted:")
        assert stored["content"]["secret_ref"].startswith("redacted:")
        assert secret not in str(stored)
    finally:
        store.dispose()


def test_sql_eventlog_persists_zero_plaintext_payload(tmp_path):
    store = SqlDurableStore(f"sqlite:///{tmp_path / 'guard-eventlog.db'}")
    store.create_schema()
    try:
        secret = "tok-in-the-outbox"
        envelope = store.emit_event(
            task_ref("hecate", "t-guard"),
            run_ref("hecate", "r-guard"),
            event_type="custom_signal",
            payload={"api_key": secret, "note": "plain"},
        )
        assert envelope["payload"]["api_key"]["secret_ref"].startswith("redacted:")
        assert envelope["payload"]["note"] == "plain"
        assert secret not in str(envelope)
    finally:
        store.dispose()


def test_sql_checkpoint_persists_zero_plaintext_channel_state(tmp_path):
    store = SqlDurableStore(f"sqlite:///{tmp_path / 'guard-checkpoint.db'}")
    store.create_schema()
    checkpoints = SqlCheckpointStore(store.session_factory)
    session_id = uuid.uuid4()
    try:
        checkpoint = checkpoints.save_sync(
            session_id, 1, None, {"state": {"client_secret": "cs-plain"}, "visible": "yes"}
        )
        loaded = checkpoints.load_sync(session_id, checkpoint)
        assert loaded is not None
        assert loaded["channel_state"]["state"]["client_secret"]["secret_ref"].startswith("redacted:")
        assert loaded["channel_state"]["visible"] == "yes"
    finally:
        store.dispose()


def test_stub_task_store_persists_zero_plaintext_input():
    store = InMemoryDurableTaskStore()
    secret = "sk-in-the-stub"
    key = IdempotencyKey(key="k-stub", subject="user", workspace="ws", request_digest=_digest("r"))
    store.submit_task(
        key=key,
        task_ref=task_ref("hecate", "t-stub"),
        run_ref=run_ref("hecate", "r-stub"),
        input_payload={"api_key": secret},
    )
    stored = store.get_task_input(task_ref("hecate", "t-stub"))
    assert stored is not None
    assert stored["api_key"]["secret_ref"].startswith("redacted:")
    assert secret not in str(stored)
