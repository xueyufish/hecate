"""MCP boundary authentication and authorization.

Resolves the caller identity behind an MCP request (workspace-scoped DB
API keys, with legacy environment keys as platform fallback) and enforces
the tool policy pipeline at the gateway boundary — ``tools/list``
visibility filtering and ``tools/call`` execution decisions. Pipeline
exceptions fail closed.
"""

from __future__ import annotations

import hashlib
import logging
import ssl
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from hecate.core.config import settings
from hecate.models.api_key import ApiKeyScope
from hecate.tools.policy import (
    PolicyContext,
    PolicyDecision,
    ToolPolicyPipeline,
)
from hecate.tools.policy.environment import EnvironmentCeiling, EnvironmentTier
from hecate.tools.policy.policy_layers import (
    PluginAvailabilityLayer,
    ProfileLayer,
    SecurityLayer,
    VisibilityLayer,
)

logger = logging.getLogger(__name__)


@dataclass
class CallerIdentity:
    """The resolved identity behind an MCP request.

    ``workspace_id`` is set only for workspace-scoped keys; platform and
    system identities see the first-party catalog (system keys additionally
    see platform-owned federated targets).

    The step7 governance fields (``actor`` … ``deployment_id``) carry the
    server-verified identity envelope: they are populated from the verified
    credential/DB row by :func:`resolve_caller_identity`, never from
    request-asserted values.
    """

    workspace_id: str | None
    scope: str
    authenticated: bool
    actor: str | None = None
    agent_principal: str | None = None
    on_behalf_of: str | None = None
    delegation_id: str | None = None
    data_domains: tuple[str, ...] = ()
    deployment_id: str | None = None

    @property
    def include_platform_federated(self) -> bool:
        """Whether platform-owned federated targets are visible."""
        return self.scope == "system"


_PLATFORM_IDENTITY = CallerIdentity(workspace_id=None, scope="platform", authenticated=True, actor="platform")


def gateway_environment(identity: CallerIdentity, tls: dict[str, Any] | None) -> EnvironmentCeiling:
    """Bind a verified workspace API key to its operator-approved mTLS devices.

    Only the server's ASGI TLS extension can supply the verified leaf.
    Proxy headers, MCP arguments and client-provided tier labels are ignored.
    """
    workspace = identity.workspace_id
    if not identity.authenticated or identity.scope != "workspace" or not workspace or not identity.actor:
        return EnvironmentCeiling()
    tier = EnvironmentTier.UNVERIFIED
    if identity.actor.startswith("apikey:") and isinstance(tls, dict) and tls.get("client_cert_error") is None:
        key_id = identity.actor.removeprefix("apikey:")
        pins = settings.GATEWAY_MANAGED_CLIENTS.get(workspace, {}).get(key_id, ())
        chain = tls.get("client_cert_chain")
        if pins and isinstance(chain, (tuple, list)) and chain and isinstance(chain[0], str):
            try:
                leaf = ssl.PEM_cert_to_DER_cert(chain[0])
            except ValueError:
                leaf = b""
            if leaf and hashlib.sha256(leaf).hexdigest() in pins:
                tier = EnvironmentTier.MANAGED
    return EnvironmentCeiling(
        tier=tier,
        workspace_id=workspace,
        actor=identity.actor,
        narrow_tools=frozenset(settings.GATEWAY_NARROW_TOOLS.get(workspace, ())),
        managed_tools=frozenset(settings.GATEWAY_MANAGED_TOOLS.get(workspace, ())),
    )


async def resolve_caller_identity(
    db: AsyncSession,
    request_headers: dict[str, str] | None,
) -> CallerIdentity:
    """Resolve the caller identity from request headers.

    Resolution order under ``MCP_AUTH_TYPE=api_key``: DB-backed key
    (workspace or system scope) first, then the legacy environment key
    list (platform scope). Under ``jwt`` the presence of a bearer token
    is required but no workspace is derived (platform scope). Under
    ``none`` every caller is platform.

    Raises:
        PermissionError: If authentication fails.
    """
    auth_type = settings.MCP_AUTH_TYPE

    if auth_type == "none":
        return _PLATFORM_IDENTITY

    if auth_type == "api_key":
        raw = (request_headers or {}).get("x-api-key", "")
        if not raw:
            raise PermissionError("Missing x-api-key header")
        # Function-local: the tools domain must not depend on enterprise at
        # module level (layering guard); the verifier is a runtime seam.
        from hecate.enterprise.auth.api_key_service import ApiKeyService

        key = await ApiKeyService().verify_key(db, raw)
        if key is not None:
            if key.scope == ApiKeyScope.WORKSPACE and key.workspace_id is not None:
                return CallerIdentity(
                    workspace_id=str(key.workspace_id),
                    scope="workspace",
                    authenticated=True,
                    actor=f"apikey:{key.id}",
                )
            return CallerIdentity(
                workspace_id=None,
                scope="system",
                authenticated=True,
                actor=f"apikey:{key.id}",
            )
        if raw in settings.api_keys_list:
            return _PLATFORM_IDENTITY
        raise PermissionError("Invalid API key")

    if auth_type == "jwt":
        token = (request_headers or {}).get("authorization", "").removeprefix("Bearer ").strip()
        if not token:
            raise PermissionError("Missing Authorization header")
        return _PLATFORM_IDENTITY

    raise ValueError(f"Unsupported MCP_AUTH_TYPE: {auth_type}")


class GatewayAuthorizer:
    """Applies the tool policy pipeline at the gateway boundary.

    Layer stack: PluginAvailability → Profile → Visibility → Security.
    The Mode layer is agent-permission semantics and does not apply to
    the gateway path. ``REQUIRE_APPROVAL`` and ``EXECUTE_SANDBOX`` deny on
    this path — external MCP clients cannot satisfy either. Any pipeline
    exception fails closed (deny).
    """

    def __init__(self, pipeline: ToolPolicyPipeline | None = None) -> None:
        if pipeline is not None:
            self._pipeline = pipeline
        else:
            self._pipeline = ToolPolicyPipeline(
                layers=[
                    PluginAvailabilityLayer(),
                    ProfileLayer(),
                    VisibilityLayer(),
                    SecurityLayer(),
                ]
            )

    @property
    def pipeline(self) -> ToolPolicyPipeline:
        """Expose the policy engine to the shared governance composition."""
        return self._pipeline

    @staticmethod
    def _context(
        identity: CallerIdentity,
        arguments: dict[str, Any] | None = None,
    ) -> PolicyContext:
        """Build the evaluation context from the verified identity.

        ``arguments`` carries the validated call parameters so
        parameter-conditional rules evaluate on content at this boundary too;
        the governance envelope fields flow from the verified identity only.
        """
        return PolicyContext(
            workspace_id=identity.workspace_id,
            arguments=dict(arguments or {}),
            actor=identity.actor,
            agent_principal=identity.agent_principal,
            on_behalf_of=identity.on_behalf_of,
            delegation_id=identity.delegation_id,
            data_domains=identity.data_domains,
            deployment_id=identity.deployment_id,
        )

    def filter_catalog(
        self,
        tools: list[dict[str, Any]],
        identity: CallerIdentity,
    ) -> list[dict[str, Any]]:
        """Return the subset of ``tools`` visible to the caller (HIDE/DENY removed)."""
        try:
            return self._pipeline.evaluate_visibility(tools, self._context(identity))
        except Exception:  # noqa: BLE001 — visibility failure fails closed
            logger.exception("Gateway catalog filtering failed closed for workspace=%s", identity.workspace_id)
            return []

    def authorize(
        self,
        tool: dict[str, Any],
        identity: CallerIdentity,
        arguments: dict[str, Any] | None = None,
    ) -> tuple[bool, str]:
        """Execution-time decision for a single tool call.

        ``arguments`` (optional) is the validated call parameter content;
        parameter-conditional policy rules evaluate on it.

        Returns:
            ``(allowed, reason)``.
        """
        from hecate.tools.policy import ToolInfo

        info = ToolInfo(
            name=tool.get("name", ""),
            source=tool.get("source", "builtin"),
            risk_level=tool.get("risk_level", "low"),
            approval_required=bool(tool.get("approval_required", False)),
            sandbox_enabled=bool(tool.get("sandbox_enabled", False)),
            available_when=tool.get("available_when"),
            mcp_server=tool.get("mcp_server"),
            tool_def=tool,
        )
        try:
            decision, _ = self._pipeline.evaluate_execution(info, self._context(identity, arguments))
        except Exception:  # noqa: BLE001 — evaluation failure fails closed
            logger.exception("Gateway authorization failed closed for tool '%s'", tool.get("name"))
            return False, "policy evaluation failed"
        if decision in (PolicyDecision.ALLOW, PolicyDecision.PASSTHROUGH):
            return True, ""
        return False, f"denied by policy ({decision.value})"
