"""Server-owned execution and release ceilings for platform actions."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class EnvironmentTier(StrEnum):
    """The execution boundary established by the trusted entry adapter."""

    SERVER = "T0"
    MANAGED = "T1"
    UNVERIFIED = "T2"


@dataclass(frozen=True)
class EnvironmentCeiling:
    """Bind exact release capabilities to one workspace and verified caller."""

    tier: EnvironmentTier = EnvironmentTier.UNVERIFIED
    workspace_id: str | None = None
    actor: str | None = None
    narrow_tools: frozenset[str] = frozenset()
    managed_tools: frozenset[str] = frozenset()

    def permits(self, name: str, *, workspace_id: str | None, actor: str) -> bool:
        """Check the environment only. Other grants still apply independently."""
        if self.tier is EnvironmentTier.SERVER:
            return True
        if not actor or self.actor != actor or not workspace_id or self.workspace_id != workspace_id:
            return False
        # A generic dispatcher cannot be classified as a narrow capability.
        if name == "tool_execute":
            return False
        return name in self.narrow_tools or (self.tier is EnvironmentTier.MANAGED and name in self.managed_tools)


SERVER_ENVIRONMENT = EnvironmentCeiling(tier=EnvironmentTier.SERVER)
