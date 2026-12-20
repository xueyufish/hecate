"""Pure observation-window rules shared by autonomous execution hosts."""

from __future__ import annotations

import hashlib
from typing import Any

from hecate_runtime.accepted_decision import DecisionStoreUnavailableError, canonical_json


class NoProgressLimitError(RuntimeError):
    """A verified observation window reached its declared stop bound."""

    def __init__(self, evidence: dict[str, Any]) -> None:
        self.evidence = evidence
        super().__init__("no-progress observations reached the declared limit")


def observation_signature(identities: list[dict[str, Any]]) -> str | None:
    """Hash ordered observation identities without model-selected call IDs."""
    for identity in identities:
        digest = identity.get("result_digest")
        if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise DecisionStoreUnavailableError("no-progress observation has no verifiable ledger result digest")
    if not identities:
        return None
    return hashlib.sha256(canonical_json(identities).encode("utf-8")).hexdigest()


def advance_observation(
    previous: str | None, streak: int, signature: str | None, saw_unobserved: bool
) -> tuple[str | None, int]:
    """Fold one settled observation turn, using the controller window semantics."""
    if saw_unobserved or signature is None:
        return None, 0
    return signature, streak + 1 if previous == signature else 1
