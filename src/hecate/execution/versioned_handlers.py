"""Versioned business handler registry for fixed processes (M1-T2).

Graph-era fixed processes (suggestion generation, opening remarks, and
provably-equivalent legacy graph workflows) bind explicitly to versioned
handler functions here instead of executing on the retired graph stack.
Every binding pins a caller-declared digest: redefining a handler under
the same ``(name, version)`` pair is refused, so a later rebind can never
silently reinterpret a record that pinned the earlier definition.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

__all__ = ["HandlerBinding", "HandlerRedefinitionError", "UnknownHandlerError", "VersionedHandlerRegistry"]


class UnknownHandlerError(KeyError):
    """No handler is registered for the requested name and version."""


class HandlerRedefinitionError(ValueError):
    """A ``(name, version)`` pair was registered twice with different facts."""


def _digest_of(func: Callable[..., Any], declared: str) -> str:
    """Combine the declared digest with the function's identity.

    The declared digest is the authoritative pin (callers own it); the
    function's qualified name and module are folded in so a same-name
    redefinition in another module cannot masquerade as the original.
    """
    identity = f"{func.__module__}.{func.__qualname__}".encode()
    return hashlib.sha256(declared.encode() + b"\0" + identity).hexdigest()


@dataclass(frozen=True)
class HandlerBinding:
    """One pinned handler binding: exact name, exact version, stable digest."""

    name: str
    version: int
    digest: str
    func: Callable[..., Any]

    def to_dict(self) -> dict[str, Any]:
        """Audit-safe facts for records that pin this binding."""
        return {"handler": self.name, "handler_version": self.version, "handler_digest": self.digest}


class VersionedHandlerRegistry:
    """Exact-version handler resolution with redefinition refusal."""

    def __init__(self) -> None:
        self._bindings: dict[tuple[str, int], HandlerBinding] = {}

    def register(
        self,
        name: str,
        version: int,
        func: Callable[..., Any],
        *,
        digest: str,
    ) -> HandlerBinding:
        """Register one handler version; refuse conflicting redefinition.

        ``digest`` is the caller-declared definition pin. The same pair may
        be re-registered only when name, version, declared digest and the
        function identity all match (idempotent re-registration).
        """
        if not isinstance(name, str) or not name or name != name.strip():
            raise ValueError("handler name must be nonblank and trimmed")
        if type(version) is not int or version < 1:
            raise ValueError("handler version must be a positive integer")
        if not isinstance(digest, str) or not digest:
            raise ValueError("handler digest must be a nonblank string")
        binding = HandlerBinding(name=name, version=version, digest=_digest_of(func, digest), func=func)
        key = (name, version)
        existing = self._bindings.get(key)
        if existing is not None and existing != binding:
            raise HandlerRedefinitionError(
                f"handler {name!r} version {version} is already bound to a different definition"
            )
        self._bindings[key] = binding
        return binding

    def resolve(self, name: str, version: int) -> HandlerBinding:
        """Resolve an exact ``(name, version)`` binding; never fuzzy-match."""
        try:
            return self._bindings[(name, version)]
        except KeyError as exc:
            raise UnknownHandlerError(f"no handler bound for {name!r} version {version}") from exc

    def binding_for(self, name: str, version: int) -> dict[str, Any] | None:
        """Record-facing view of a binding; ``None`` when unbound."""
        binding = self._bindings.get((name, version))
        return binding.to_dict() if binding is not None else None


default_handler_registry = VersionedHandlerRegistry()
