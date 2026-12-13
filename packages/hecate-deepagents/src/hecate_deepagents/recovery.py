"""Recoverable run bindings for the Deep Agents harness (M2-T1b).

A fresh process can reassemble the same reasoning environment only when the
stable facts of the original run were frozen somewhere durable. This module
owns those facts for the Deep Agents adapter:

- :class:`HarnessBinding` — the frozen, JSON-serializable identity of one
  run's harness assembly (harness and adapter versions, authorized tool
  set, thread reference, checkpoint format, compaction strategy, model
  reference and execution limits) with a deterministic
  :attr:`HarnessBinding.binding_digest`;
- :func:`canonical_config_digest` — a normalized digest over persistable
  configuration facts, deliberately excluding runtime Python objects
  (callbacks, bridge instances) so a digest never depends on object
  identity or process memory;
- :func:`validate_binding` — the resume-time check that refuses silent
  version or configuration upgrades on an existing reasoning session.

Binding rules (plan §6.1): versions apply only to NEW runs; an original
version becoming unavailable is an explicit recovery decision, never a
quiet switch; the same reasoning thread never silently binds two runs;
long-lived credentials and non-JSON values are refused.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any

from hecate_runtime.accepted_decision import DecisionValidationError, canonical_json

ADAPTER_VERSION = "0.2.0"
HARNESS_TYPE = "deepagents"
CHECKPOINT_FORMAT_VERSION = 1

_BINDING_KEYS = (
    "harness_type",
    "harness_sdk_version",
    "adapter_version",
    "agent_version",
    "config_digest",
    "thread_ref",
    "checkpoint_format_version",
    "tool_names",
    "compaction",
    "model_ref",
    "limits",
)


class BindingConflictError(ValueError):
    """A resume presented a binding that disagrees with the frozen original.

    Carries the per-field drift so callers can report exactly what moved
    (an upgrade, a config change, or a thread rebinding attempt).
    """

    def __init__(self, original_digest: str, attempted_digest: str, drift: dict[str, Any]) -> None:
        super().__init__(f"binding conflict (original={original_digest}, attempted={attempted_digest}, drift={drift})")
        self.original_digest = original_digest
        self.attempted_digest = attempted_digest
        self.drift = drift


def canonical_config_digest(facts: dict[str, Any]) -> str:
    """Deterministic digest over persistable configuration facts.

    ``facts`` must already be plain JSON values (see
    :func:`persistable_config_facts`); canonical JSON keeps the digest
    stable across processes regardless of dict insertion order.
    """

    return hashlib.sha256(canonical_json(facts).encode("utf-8")).hexdigest()


def persistable_config_facts(
    *,
    model_config: dict[str, Any] | None,
    tool_names: list[str],
    system_prompt: str,
    limits: dict[str, Any],
    thread_files: bool,
    compaction: dict[str, Any] | None,
) -> dict[str, Any]:
    """Extract the JSON-safe configuration facts a digest may cover.

    Runtime objects — the managed stream callback and the tool bridge —
    are intentionally excluded: they are reassembled by the host on
    resume. Only their *authorized tool names* participate, so replacing
    Python instances keeps the digest stable while an authorization change
    does not.
    """

    facts: dict[str, Any] = {
        "model_config": model_config or {},
        "tool_names": sorted(tool_names),
        "system_prompt": system_prompt,
        "limits": limits,
        "thread_files": bool(thread_files),
        "compaction": compaction or {},
    }
    # Refuse non-JSON payloads instead of hashing an unstable repr — a
    # digest must never silently cover an object address.
    canonical_json(facts)
    return facts


@dataclass(frozen=True)
class HarnessBinding:
    """Frozen harness identity of one run (plan §6.1 field table)."""

    thread_ref: str
    harness_sdk_version: str
    agent_version: str
    config_digest: str
    harness_type: str = HARNESS_TYPE
    adapter_version: str = ADAPTER_VERSION
    checkpoint_format_version: int = CHECKPOINT_FORMAT_VERSION
    tool_names: tuple[str, ...] = ()
    compaction: dict[str, Any] = field(default_factory=dict)
    model_ref: str = ""
    limits: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.thread_ref, str) or not self.thread_ref.strip():
            raise DecisionValidationError("binding thread_ref must be a nonblank string")
        if not isinstance(self.config_digest, str) or len(self.config_digest) != 64:
            raise DecisionValidationError("binding config_digest must be a sha256 hex digest")
        canonical_json(self.to_dict())
        # JSON round-trips normalize tuples to lists — restore the frozen
        # in-memory shapes so a restored binding compares equal to its
        # original.
        object.__setattr__(self, "tool_names", tuple(self.tool_names))
        object.__setattr__(self, "compaction", dict(self.compaction))
        object.__setattr__(self, "limits", dict(self.limits))

    @property
    def binding_digest(self) -> str:
        """Deterministic digest of the whole binding (thread ref included)."""

        return canonical_config_digest(self.to_dict())

    def to_dict(self) -> dict[str, Any]:
        """JSON-safe detached representation (ordered by the binding keys)."""

        payload = {
            "harness_type": self.harness_type,
            "harness_sdk_version": self.harness_sdk_version,
            "adapter_version": self.adapter_version,
            "agent_version": self.agent_version,
            "config_digest": self.config_digest,
            "thread_ref": self.thread_ref,
            "checkpoint_format_version": self.checkpoint_format_version,
            "tool_names": list(self.tool_names),
            "compaction": self.compaction,
            "model_ref": self.model_ref,
            "limits": self.limits,
        }
        return {key: payload[key] for key in _BINDING_KEYS}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> HarnessBinding:
        """Restore a binding; unknown payloads fail closed."""

        try:
            payload = {key: data[key] for key in _BINDING_KEYS}
        except KeyError as exc:
            raise DecisionValidationError(f"binding payload is missing {exc.args[0]!r}") from exc
        return cls(**payload)


def validate_binding(original: HarnessBinding, attempted: HarnessBinding) -> str:
    """Return the original digest when a resume matches, else raise.

    The attempted binding must be byte-equivalent to the frozen original —
    a newer adapter or SDK version, a different tool authorization, a
    changed model reference or a different thread all refuse with
    :class:`BindingConflictError`. New versions apply only to new runs.
    """

    if original == attempted:
        return original.binding_digest
    attempted_digest = attempted.binding_digest
    drift = {
        key: {"original": original_dict[key], "attempted": attempted_dict[key]}
        for key in _BINDING_KEYS
        for original_dict, attempted_dict in [(original.to_dict(), attempted.to_dict())]
        if original_dict[key] != attempted_dict[key]
    }
    raise BindingConflictError(original.binding_digest, attempted_digest, drift)
