"""Tests for the versioned business handler registry (M1-T2)."""

from __future__ import annotations

import pytest

from hecate.execution.versioned_handlers import (
    HandlerRedefinitionError,
    UnknownHandlerError,
    VersionedHandlerRegistry,
    default_handler_registry,
)


def _handler_a() -> str:
    return "a"


def _handler_b() -> str:
    return "b"


class TestRegisterAndResolve:
    def test_register_resolves_exact_version(self) -> None:
        registry = VersionedHandlerRegistry()
        binding = registry.register("suggestions", 1, _handler_a, digest="decl-1")
        resolved = registry.resolve("suggestions", 1)
        assert resolved is binding
        assert resolved.func is _handler_a
        assert resolved.to_dict() == {
            "handler": "suggestions",
            "handler_version": 1,
            "handler_digest": binding.digest,
        }

    def test_versions_are_isolated(self) -> None:
        registry = VersionedHandlerRegistry()
        first = registry.register("suggestions", 1, _handler_a, digest="decl-1")
        second = registry.register("suggestions", 2, _handler_b, digest="decl-2")
        assert first.digest != second.digest
        assert registry.resolve("suggestions", 1).func is _handler_a
        assert registry.resolve("suggestions", 2).func is _handler_b

    def test_unknown_pair_raises(self) -> None:
        registry = VersionedHandlerRegistry()
        with pytest.raises(UnknownHandlerError):
            registry.resolve("suggestions", 1)
        with pytest.raises(UnknownHandlerError):
            registry.resolve("suggestions", 2)  # version 1 registered elsewhere must not leak

    def test_binding_for_returns_none_when_unbound(self) -> None:
        registry = VersionedHandlerRegistry()
        assert registry.binding_for("opening", 1) is None
        registry.register("opening", 1, _handler_a, digest="decl")
        assert registry.binding_for("opening", 1)["handler"] == "opening"


class TestRedefinitionRefusal:
    def test_same_pair_different_function_is_refused(self) -> None:
        registry = VersionedHandlerRegistry()
        registry.register("suggestions", 1, _handler_a, digest="decl-1")
        with pytest.raises(HandlerRedefinitionError):
            registry.register("suggestions", 1, _handler_b, digest="decl-1")

    def test_same_pair_different_declared_digest_is_refused(self) -> None:
        registry = VersionedHandlerRegistry()
        registry.register("suggestions", 1, _handler_a, digest="decl-1")
        with pytest.raises(HandlerRedefinitionError):
            registry.register("suggestions", 1, _handler_a, digest="decl-2")

    def test_identical_reregistration_is_idempotent(self) -> None:
        registry = VersionedHandlerRegistry()
        first = registry.register("suggestions", 1, _handler_a, digest="decl-1")
        second = registry.register("suggestions", 1, _handler_a, digest="decl-1")
        assert first.digest == second.digest


class TestDigestPinning:
    def test_digest_is_stable_for_identical_facts(self) -> None:
        registry = VersionedHandlerRegistry()
        first = registry.register("suggestions", 1, _handler_a, digest="decl-1")
        other = VersionedHandlerRegistry()
        second = other.register("suggestions", 1, _handler_a, digest="decl-1")
        assert first.digest == second.digest

    def test_digest_differs_across_functions_and_declarations(self) -> None:
        registry = VersionedHandlerRegistry()
        first = registry.register("suggestions", 1, _handler_a, digest="decl-1")
        second = registry.register("suggestions", 2, _handler_b, digest="decl-1")
        third = registry.register("opening", 1, _handler_a, digest="decl-2")
        assert len({first.digest, second.digest, third.digest}) == 3


class TestValidation:
    @pytest.mark.parametrize(
        ("name", "version", "digest"),
        [("", 1, "d"), (" x ", 1, "d"), ("ok", 0, "d"), ("ok", -1, "d"), ("ok", 1, "")],
    )
    def test_invalid_registration_is_refused(self, name: str, version: int, digest: str) -> None:
        registry = VersionedHandlerRegistry()
        with pytest.raises(ValueError):
            registry.register(name, version, _handler_a, digest=digest)

    def test_default_registry_is_shared(self) -> None:
        assert isinstance(default_handler_registry, VersionedHandlerRegistry)
