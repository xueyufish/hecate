"""Resource grants and release rules shared by federated connectors."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any, Literal
from uuid import UUID

from hecate_governance.action import tool_arguments_digest
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, model_validator

from hecate.core.config import settings
from hecate.models.gateway_target import GatewayTargetModel
from hecate.tools.gateway.authz import CallerIdentity
from hecate.tools.gateway.database import DatabaseReadConfig
from hecate.tools.gateway.errors import GatewayError
from hecate.tools.gateway.token_exchange import TokenExchangeConfig
from hecate.tools.policy.environment import EnvironmentCeiling, EnvironmentTier

_IDENTITY_HEADER_MAP = {
    "actor": "x-hecate-actor",
    "on_behalf_of": "x-hecate-on-behalf-of",
    "delegation_id": "x-hecate-delegation-id",
    "deployment_id": "x-hecate-deployment",
}


def identity_headers(identity: CallerIdentity) -> dict[str, str]:
    """Verified service-identity headers for proxied business calls.

    Built exclusively from the server-verified envelope; request-asserted
    values never reach these headers.
    """
    headers: dict[str, str] = {}
    for field, header in _IDENTITY_HEADER_MAP.items():
        value = getattr(identity, field, None)
        if value:
            headers[header] = str(value)
    return headers


class ConnectorDispatch:
    """Expose a request-bound connector callback to PlatformGovernance."""

    def __init__(self, dispatch: Callable[[str, dict, dict | None], Awaitable[Any]]) -> None:
        self._dispatch = dispatch

    async def execute(self, name: str, arguments: dict, context: dict | None = None) -> Any:
        """Invoke the prepared resource outlet after governance claims the action."""
        return await self._dispatch(name, arguments, context)


class ConnectorGrant(BaseModel):
    """An operator-provisioned, expiring grant for one exact request."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    target_id: UUID
    workspace_id: UUID
    destination: str
    operation: str
    actor: str = Field(min_length=1)
    agent_principal: str | None
    deployment_id: str | None
    on_behalf_of: str | None
    delegation_id: str | None
    environment: EnvironmentTier
    arguments_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    expires_at: AwareDatetime
    action: Literal["read", "write"]
    write_receipt: Literal["native", "manual"] | None = None
    release_fields: frozenset[str] = Field(min_length=1)
    token_exchange: TokenExchangeConfig | None = None
    database: DatabaseReadConfig | None = None
    receipt_lookup: str | None = Field(default=None, pattern=r"^/[A-Za-z0-9_/-]+$")

    @model_validator(mode="after")
    def validate_write_contract(self) -> ConnectorGrant:
        """Require explicit handling for side effects and authenticated transport."""
        if self.database is not None and (self.action != "read" or self.token_exchange is not None):
            raise ValueError("database connectors only support reads with a Gateway-owned role")
        if self.action == "read" and self.write_receipt is not None:
            raise ValueError("read-only operations do not have write receipts")
        if self.action == "write" and (self.write_receipt is None or self.environment is EnvironmentTier.UNVERIFIED):
            raise ValueError("write operations require a receipt mode and verified environment")
        if self.receipt_lookup is not None and self.write_receipt != "native":
            raise ValueError("receipt lookup requires a native write contract")
        if self.write_receipt == "native" and "receipt_id" not in self.release_fields:
            raise ValueError("native write receipts must include the downstream receipt identifier")
        if "action_key" in self.release_fields:
            raise ValueError("internal action correlation is not a release field")
        return self

    def verify_write_receipt(self, payload: Any, key: str) -> None:
        """Require causal confirmation from the downstream operation itself."""
        if self.write_receipt == "manual":
            raise GatewayError("Write dispatched once and requires manual reconciliation")
        if (
            not isinstance(payload, dict)
            or payload.get("action_key") != key
            or not isinstance(payload.get("receipt_id"), str)
            or not payload["receipt_id"].strip()
            or payload["receipt_id"].strip() == key
        ):
            raise GatewayError("Downstream did not establish a causal write receipt")

    def receipt_basis(self) -> dict[str, Any]:
        """Describe the resource and fields of a release without storing credentials."""
        binding = self.model_dump(mode="json", exclude={"expires_at", "release_fields"})
        encoded = json.dumps(binding, sort_keys=True, separators=(",", ":")).encode()
        return {"binding": sha256(encoded).hexdigest(), "release_fields": sorted(self.release_fields)}

    def release(self, payload: Any) -> dict[str, Any]:
        """Project the result to explicitly released scalar fields."""
        if not isinstance(payload, dict) or not self.release_fields <= payload.keys():
            raise GatewayError("Connector response does not match the release contract")
        output = {field: payload[field] for field in sorted(self.release_fields)}
        if any(value is not None and type(value) not in (str, int, float, bool) for value in output.values()):
            raise GatewayError("Connector response contains an unapproved data shape")
        return output


def is_controlled_connector(name: str) -> bool:
    """Return whether the operator requires a resource grant for this tool."""
    return name in settings.GATEWAY_RESOURCE_GRANTS


def requires_resource_grant(target: GatewayTargetModel, name: str) -> bool:
    """Keep a protected registration closed when its grants are removed."""
    return is_controlled_connector(name) or bool((target.spec or {}).get("x-hecate-controlled"))


def connector_grant(
    name: str, arguments: dict[str, Any], identity: CallerIdentity, environment: EnvironmentCeiling
) -> ConnectorGrant | None:
    """Resolve the single current grant matching the verified call."""
    if not is_controlled_connector(name):
        return None
    try:
        grants = [ConnectorGrant.model_validate(grant) for grant in settings.GATEWAY_RESOURCE_GRANTS[name]]
    except ValidationError:
        raise GatewayError("Connector grant configuration is invalid") from None
    digest = tool_arguments_digest(arguments)
    now = datetime.now(UTC)
    matches = [
        grant
        for grant in grants
        if identity.authenticated
        and identity.workspace_id == str(grant.workspace_id)
        and identity.actor == grant.actor
        and identity.agent_principal == grant.agent_principal
        and identity.deployment_id == grant.deployment_id
        and identity.on_behalf_of == grant.on_behalf_of
        and identity.delegation_id == grant.delegation_id
        and bool(identity.on_behalf_of) == bool(identity.delegation_id)
        and (grant.token_exchange is None or bool(identity.on_behalf_of))
        and environment.tier == grant.environment
        and environment.permits(name, workspace_id=identity.workspace_id, actor=grant.actor)
        and digest == grant.arguments_digest
        and now < grant.expires_at
    ]
    if len(matches) != 1:
        raise GatewayError("Connector has no unambiguous active resource grant for this request")
    return matches[0]
