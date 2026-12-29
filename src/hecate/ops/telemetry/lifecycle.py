"""Internal ownership for the telemetry resources of one application lifespan."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from threading import RLock
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from opentelemetry.sdk.trace import TracerProvider

    from hecate.ops.evaluation.observation import EvaluationObserver
    from hecate.ops.span_processor import HecateTraceSpanProcessor
    from hecate.ops.telemetry.genai import Signals

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TelemetryResources:
    """The signal pipelines that belong to a configured scope."""

    provider: TracerProvider
    providers: tuple[Any, ...]
    signals: Signals
    observe_evaluation: EvaluationObserver
    db_processor: HecateTraceSpanProcessor | None


@dataclass(eq=False)
class TelemetryScope:
    """A generation token inherited by requests and app-created tasks."""

    resources: TelemetryResources | None = None
    closed: bool = False
    span_ids: set[str] = field(default_factory=set)


# Only startup and detach take the lifecycle lock. Readers see an immutable
# snapshot, so a slow SDK setup cannot serialize requests in another app.
lifecycle_lock = RLock()
_active: tuple[TelemetryScope, ...] = ()
_unavailable = TelemetryScope(closed=True)
_bound: ContextVar[TelemetryScope | None] = ContextVar("hecate_telemetry_scope", default=None)


def register(scope: TelemetryScope) -> None:
    """Make a lifespan visible to context-free compatibility callers."""
    global _active
    with lifecycle_lock:
        _active += (scope,)


def unregister(scope: TelemetryScope) -> None:
    """Remove only the ending lifespan from compatibility routing."""
    global _active
    with lifecycle_lock:
        scope.closed = True
        _active = tuple(active for active in _active if active is not scope)


def has_observers() -> bool:
    """Return whether another registered scope still owns signal pipelines."""
    return any(scope.resources is not None for scope in _active)


@contextmanager
def bind(scope: TelemetryScope | None) -> Iterator[None]:
    """Bind a generation, or suppress telemetry for an uninitialized request."""
    token = _bound.set(scope if scope is not None else _unavailable)
    try:
        yield
    finally:
        _bound.reset(token)


def current() -> TelemetryScope | None:
    """Resolve explicit ownership first, then the single-app compatibility path."""
    if (scope := _bound.get()) is not None:
        return scope if not scope.closed else None
    scopes = _active
    if len(scopes) == 1:
        return scopes[0] if not scopes[0].closed else None
    if scopes:
        logger.debug("Telemetry dropped without application ownership")
    return None


def is_standalone() -> bool:
    """Check that no request, lifespan or configured app owns this call."""
    return _bound.get() is None and not _active
