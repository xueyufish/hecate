"""Evidence source seam for the runtime context chain (M1-T5a S07).

The runtime cannot import platform models (self-sufficiency invariant), so
the evidence READ entry into model context goes through this seam: the
platform composition registers an async source that resolves persisted
cited evidence for one workspace, already filtered by the caller's
currently granted source scopes. ``EvidencePrefetchProcessor`` consumes it
per turn — this is the production 入模 entry for cited evidence.

Fail-closed contract: a source that is not registered, or a query failure,
yields no evidence block (the turn proceeds without injected citations
rather than with unverified ones); the SOURCE itself is responsible for
withholding classified rows when the caller's grants do not cover them.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

_source: Callable[[str, str, list[str] | None], Awaitable[list[dict[str, Any]]]] | None = None


def register_evidence_source(
    source: Callable[[str, str, list[str] | None], Awaitable[list[dict[str, Any]]]] | None,
) -> None:
    """Register the platform evidence source (composition-root wiring)."""
    global _source  # noqa: PLW0603
    _source = source


def resolve_evidence_source() -> Callable[[str, str, list[str] | None], Awaitable[list[dict[str, Any]]]] | None:
    """The registered evidence source, or ``None`` when unwired."""
    return _source
