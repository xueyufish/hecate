"""Recoverable run bindings: stable identity, drift refusal (M2-T1b §6.1)."""

from __future__ import annotations

import pytest
from hecate_deepagents.recovery import (
    ADAPTER_VERSION,
    CHECKPOINT_FORMAT_VERSION,
    HARNESS_TYPE,
    BindingConflictError,
    HarnessBinding,
    canonical_config_digest,
    persistable_config_facts,
    validate_binding,
)
from hecate_runtime.accepted_decision import DecisionValidationError


def _facts(**overrides) -> dict:
    base = dict(
        model_config={"model": "authorized/order-model", "temperature": 0.2},
        tool_names=["lookup_order", "ship_order"],
        system_prompt="回答订单问题。",
        limits={"max_model_calls": 8, "recursion_limit": 40, "timeout_seconds": None},
        thread_files=False,
        compaction={"trigger_messages": 40, "keep_messages": 2},
    )
    base.update(overrides)
    return base


def _binding(thread_ref: str = "dar-b1", **overrides) -> HarnessBinding:
    payload = dict(
        thread_ref=thread_ref,
        harness_sdk_version="0.7.49",
        agent_version="agent-v1",
        config_digest=canonical_config_digest(_facts()),
        tool_names=("lookup_order", "ship_order"),
        compaction={"trigger_messages": 40, "keep_messages": 2},
        model_ref="authorized/order-model",
        limits=_facts()["limits"],
    )
    payload.update(overrides)
    return HarnessBinding(**payload)


def test_same_config_yields_identical_digests_across_processes():
    """Identical persistable facts hash identically regardless of dict order.

    Canonical JSON sorts object keys; list order (the authorized tool
    sequence) participates deliberately.
    """
    first = canonical_config_digest(_facts())
    reordered = canonical_config_digest(
        {
            "compaction": _facts()["compaction"],
            "thread_files": False,
            "limits": _facts()["limits"],
            "system_prompt": "回答订单问题。",
            "tool_names": ["lookup_order", "ship_order"],
            "model_config": {"temperature": 0.2, "model": "authorized/order-model"},
        }
    )
    assert first == reordered
    assert first != canonical_config_digest(_facts(system_prompt="别的指令"))


def test_replacing_runtime_object_instances_keeps_the_digest_stable():
    """Fresh callback/bridge instances with the same facts digest equally."""
    facts_a = persistable_config_facts(
        model_config={"model": "m"},
        tool_names=["t"],
        system_prompt="s",
        limits={},
        thread_files=False,
        compaction=None,
    )
    facts_b = persistable_config_facts(
        model_config={"model": "m"},
        tool_names=["t"],
        system_prompt="s",
        limits={},
        thread_files=False,
        compaction=None,
    )
    assert canonical_config_digest(facts_a) == canonical_config_digest(facts_b)


def test_authorization_change_is_visible_to_the_digest():
    changed = canonical_config_digest(_facts(tool_names=["lookup_order"]))
    original = canonical_config_digest(_facts())
    assert changed != original


def test_binding_roundtrip_preserves_identity():
    binding = _binding()
    restored = HarnessBinding.from_dict(binding.to_dict())
    assert restored == binding
    assert restored.binding_digest == binding.binding_digest


def test_binding_payload_rejects_unknown_shapes():
    with pytest.raises(DecisionValidationError):
        HarnessBinding.from_dict({"thread_ref": "t"})
    with pytest.raises(DecisionValidationError):
        _binding(thread_ref="   ")
    with pytest.raises(DecisionValidationError):
        _binding(config_digest="not-a-digest")


def test_binding_defaults_carry_the_fixed_versions():
    binding = _binding()
    assert binding.harness_type == HARNESS_TYPE
    assert binding.adapter_version == ADAPTER_VERSION
    assert binding.checkpoint_format_version == CHECKPOINT_FORMAT_VERSION


def test_validate_binding_accepts_identical_resume():
    original = _binding()
    assert validate_binding(original, _binding()) == original.binding_digest


def test_validate_binding_refuses_version_upgrade():
    original = _binding()
    upgraded = _binding(adapter_version="9.9.9")
    with pytest.raises(BindingConflictError) as excinfo:
        validate_binding(original, upgraded)
    assert "adapter_version" in excinfo.value.drift


def test_validate_binding_refuses_config_drift_and_rebinding():
    original = _binding()
    with pytest.raises(BindingConflictError) as config_drift:
        validate_binding(original, _binding(config_digest="f" * 64))
    assert "config_digest" in config_drift.value.drift
    with pytest.raises(BindingConflictError) as rebinding:
        validate_binding(original, _binding(thread_ref="dar-other"))
    assert "thread_ref" in rebinding.value.drift


def test_binding_digest_covers_the_whole_binding():
    assert _binding().binding_digest != _binding(agent_version="agent-v2").binding_digest
