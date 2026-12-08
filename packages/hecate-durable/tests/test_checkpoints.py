"""Checkpoint identity and session isolation regressions."""

import uuid

from hecate_durable.storage import SqlCheckpointStore, SqlDurableStore


def test_checkpoint_id_cannot_read_another_session(tmp_path):
    store = SqlDurableStore(f"sqlite:///{tmp_path / 'checkpoints.db'}")
    store.create_schema()
    checkpoints = SqlCheckpointStore(store.session_factory)
    first, second = uuid.uuid4(), uuid.uuid4()
    try:
        checkpoint = checkpoints.save_sync(first, 1, None, {"note": "first session"})
        loaded = checkpoints.load_sync(first, checkpoint)
        assert loaded is not None
        assert loaded["channel_state"]["note"] == "first session"
        assert checkpoints.load_sync(second, checkpoint) is None
    finally:
        store.dispose()


def test_checkpoint_persists_zero_plaintext_credentials(tmp_path):
    """M1-T5a: a secret-shaped plaintext value is stored as a secret_ref
    reference, never as cleartext."""
    store = SqlDurableStore(f"sqlite:///{tmp_path / 'checkpoints-secret.db'}")
    store.create_schema()
    checkpoints = SqlCheckpointStore(store.session_factory)
    session_id = uuid.uuid4()
    try:
        checkpoint = checkpoints.save_sync(
            session_id,
            1,
            None,
            {
                "api_key": "sk-supersecret-plaintext",
                "nested": {"auth_token": "tok-plaintext", "ref": "env:RUNNER_TOKEN"},
                "plan": "visible text",
            },
            metadata={"rotate_password": True, "db_password": "pw-plaintext"},
        )
        loaded = checkpoints.load_sync(session_id, checkpoint)
        assert loaded is not None
        state = loaded["channel_state"]
        assert state["api_key"]["secret_ref"].startswith("redacted:")
        assert "sk-supersecret-plaintext" not in str(state)
        assert state["nested"]["auth_token"]["secret_ref"].startswith("redacted:")
        assert state["nested"]["ref"] == "env:RUNNER_TOKEN"  # a reference stays
        assert state["plan"] == "visible text"
        metadata = loaded["metadata"]
        assert metadata["rotate_password"] is True  # boolean flags are config
        assert metadata["db_password"]["secret_ref"].startswith("redacted:")
    finally:
        store.dispose()
