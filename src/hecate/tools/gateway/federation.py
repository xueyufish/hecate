"""Federated tool catalog for the MCP Gateway.

Builds the caller-visible federated tool list from gateway targets and
routes federated tool calls. ``rest`` tools come from the projected
``ToolModel`` rows; ``mcp`` tools are live-proxied through the MCP
connection manager (cached ``tools/list`` per server). Federated names are
``<target>__<tool>`` — rest names are stored that way, mcp names are
computed at presentation time.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Callable
from typing import Any

from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.models.gateway_target import GatewayTargetKind, GatewayTargetModel
from hecate.models.tool import ToolModel
from hecate.tools.gateway.connector import ConnectorGrant, is_controlled_connector, requires_resource_grant
from hecate.tools.gateway.database import execute_database_read
from hecate.tools.gateway.errors import GatewayError
from hecate.tools.gateway.executor import RestToolExecutor, gateway_meta
from hecate.tools.gateway.targets import mcp_registration_name

logger = logging.getLogger(__name__)

_MAX_CATALOG = 500


def federated_tool_name(target_name: str, tool_name: str) -> str:
    """Presentation name for a federated tool."""
    return f"{target_name}__{tool_name}"


def resolve_federated_name(
    exposed_name: str,
    target_names: list[str],
) -> tuple[str, str] | None:
    """Split ``<target>__<tool>`` into its parts by longest-prefix match.

    Args:
        exposed_name: The federated presentation name.
        target_names: Candidate target names.

    Returns:
        ``(target_name, upstream_tool_name)`` or ``None`` when no target
        name is a prefix followed by ``__``.
    """
    for candidate in sorted(target_names, key=len, reverse=True):
        prefix = candidate + "__"
        if exposed_name.startswith(prefix) and len(exposed_name) > len(prefix):
            return candidate, exposed_name[len(prefix) :]
    return None


def _schema_without_extension(schema: dict[str, Any]) -> dict[str, Any]:
    """Projection schema minus the internal ``x-gateway`` metadata."""
    public = {k: v for k, v in (schema or {}).items() if k != "x-gateway"}
    return public


class FederatedCatalog:
    """Builds the federated tool catalog and routes federated calls.

    Args:
        db_session_factory: Async session factory (one session per
            catalog operation — the middleware runs outside request DI).
        mcp_manager: MCP client manager for ``mcp``-kind targets.
        executor: REST executor for ``rest``-kind targets.
    """

    def __init__(
        self,
        db_session_factory: Callable[[], Any],
        mcp_manager: Any = None,
        executor: RestToolExecutor | None = None,
    ) -> None:
        self._session_factory = db_session_factory
        self._mcp_manager = mcp_manager
        self._executor = executor or RestToolExecutor()

    @property
    def session_factory(self) -> Callable[[], Any]:
        """Database factory shared by catalog lookups and action authority."""
        return self._session_factory

    async def _visible_targets(
        self,
        db: AsyncSession,
        workspace_id: str | None,
        include_platform: bool,
    ) -> list[GatewayTargetModel]:
        """Active targets visible to the caller (own workspace, optionally platform)."""
        result = await db.execute(
            select(GatewayTargetModel).where(
                ~GatewayTargetModel.deleted,
                GatewayTargetModel.is_active.is_(True),
            )
        )
        targets = result.scalars().all()
        visible = []
        for target in targets:
            if target.workspace_id is None:
                if include_platform:
                    visible.append(target)
            elif workspace_id is not None and str(target.workspace_id) == workspace_id:
                visible.append(target)
        return visible

    def _rest_tool_dict(self, row: ToolModel) -> dict[str, Any]:
        return {
            "name": row.name,
            "description": row.description,
            "parameters": _schema_without_extension(row.parameters),
            "source": "rest",
            "risk_level": (row.risk_level or "LOW").lower(),
        }

    async def list_federated_tools(
        self,
        workspace_id: str | None,
        include_platform: bool,
    ) -> list[dict[str, Any]]:
        """Caller-visible federated tool entries (rest projections + live mcp lists).

        Upstream ``mcp`` targets that fail discovery are skipped (listing
        stays resilient); rest projections always appear.
        """
        tools: list[dict[str, Any]] = []
        async with self._session_factory() as db:
            targets = await self._visible_targets(db, workspace_id, include_platform)
            rest_target_ids = [t.id for t in targets if t.kind == GatewayTargetKind.REST]
            if rest_target_ids:
                rows = await db.execute(
                    select(ToolModel).where(
                        ToolModel.target_id.in_(rest_target_ids),
                        ToolModel.source == "rest",
                        ~ToolModel.deleted,
                    )
                )
                tools.extend(self._rest_tool_dict(row) for row in rows.scalars().all())
            if self._mcp_manager is not None:
                for target in targets:
                    if target.kind != GatewayTargetKind.MCP:
                        continue
                    try:
                        if mcp_registration_name(target) != target.name:
                            self._verify_mcp_registration(target)
                        upstream = await self._mcp_manager.discover_tools(mcp_registration_name(target))
                    except Exception as exc:  # noqa: BLE001 — listing must stay resilient
                        logger.warning("Federated listing skipped for target '%s': %s", target.name, exc)
                        continue
                    for entry in upstream:
                        tools.append(
                            {
                                "name": federated_tool_name(target.name, entry.get("name", "")),
                                "description": entry.get("description", ""),
                                "parameters": entry.get("inputSchema") or {"type": "object", "properties": {}},
                                "source": "mcp",
                                "risk_level": "low",
                            }
                        )
        tools.sort(key=lambda t: t["name"])
        return tools[:_MAX_CATALOG]

    @staticmethod
    def _verify_target(target: GatewayTargetModel, grant: ConnectorGrant, operation: str) -> None:
        if (
            target.id != grant.target_id
            or target.workspace_id != grant.workspace_id
            or target.base_url != grant.destination
            or operation != grant.operation
            or not (target.spec or {}).get("x-hecate-controlled")
            or target.credentials
        ):
            raise GatewayError("Connector target does not match the active resource grant")

    @staticmethod
    def _verify_rest_projection(row: ToolModel, target: GatewayTargetModel, grant: ConnectorGrant) -> None:
        route = gateway_meta(row)
        method = route["method"]
        if row.workspace_id != target.workspace_id or (method == "GET") != (grant.action == "read"):
            raise GatewayError("Connector projection is outside the approved action scope")
        if ((target.spec or {}).get("x-hecate-database") is True) != (grant.database is not None):
            raise GatewayError("Connector database transport does not match the active grant")
        if (grant.token_exchange is not None or grant.action == "write") and not target.base_url.startswith("https://"):
            raise GatewayError("Connector credentials and writes require HTTPS")
        FederatedCatalog._verify_target(target, grant, f"{method} {route['path']}")

    def _verify_mcp_registration(self, target: GatewayTargetModel) -> None:
        registration = mcp_registration_name(target)
        if registration == target.name:
            raise GatewayError("Controlled MCP connector requires an isolated registration")
        server = self._mcp_manager.get_server_info(registration)
        if (
            server is None
            or server.workspace_id != str(target.workspace_id)
            or server.endpoint != target.base_url
            or server.transport != "http"
            or server.headers
        ):
            raise GatewayError("MCP registration does not match the active connector target")

    async def protected_tool(self, name: str, workspace_id: str | None, include_platform: bool) -> bool:
        """Check the target's protection marker before governance can replay a result."""
        if is_controlled_connector(name):
            return True
        async with self._session_factory() as db:
            targets = await self._visible_targets(db, workspace_id, include_platform)
            protected = [target for target in targets if requires_resource_grant(target, name)]
            if resolve_federated_name(
                name, [target.name for target in protected if target.kind == GatewayTargetKind.MCP]
            ):
                return True
            rest_ids = [target.id for target in protected if target.kind == GatewayTargetKind.REST]
            if not rest_ids:
                return False
            return bool(
                await db.scalar(
                    select(ToolModel.id)
                    .where(
                        ToolModel.target_id.in_(rest_ids),
                        ToolModel.name == name,
                        ToolModel.source == "rest",
                        ~ToolModel.deleted,
                    )
                    .limit(1)
                )
            )

    async def verify_connector_target(self, name: str, grant: ConnectorGrant) -> None:
        """Verify a current target before release, including release of a stored result."""
        async with self._session_factory() as db:
            target = await db.get(GatewayTargetModel, grant.target_id)
            if target is None or target.deleted or not target.is_active:
                raise GatewayError("Connector target is unavailable")
            if target.kind == GatewayTargetKind.REST:
                row = (
                    await db.execute(
                        select(ToolModel).where(
                            ToolModel.target_id == target.id,
                            ToolModel.workspace_id == target.workspace_id,
                            ToolModel.name == name,
                            ToolModel.source == "rest",
                            ~ToolModel.deleted,
                        )
                    )
                ).scalar_one_or_none()
                if row is None:
                    raise GatewayError("Connector projection is unavailable")
                self._verify_rest_projection(row, target, grant)
            elif target.kind == GatewayTargetKind.MCP and self._mcp_manager is not None:
                if grant.token_exchange is not None or grant.database is not None or grant.action != "read":
                    raise GatewayError("MCP connector requires a read grant without token exchange")
                resolved = resolve_federated_name(name, [target.name])
                if resolved is None:
                    raise GatewayError("MCP connector operation is unavailable")
                self._verify_target(target, grant, resolved[1])
                self._verify_mcp_registration(target)
            else:
                raise GatewayError("Connector transport is unavailable")

    async def reconcile_rest_write(
        self,
        name: str,
        grant: ConnectorGrant,
        action_key: str,
        identity_headers: dict[str, str],
        *,
        bearer_token: SecretStr | None = None,
    ) -> dict[str, Any]:
        """Fetch causal write evidence through the target's configured read-only journal."""
        from hecate_governance.claims import OutcomeUnknownError

        if grant.action != "write" or grant.write_receipt != "native" or grant.receipt_lookup is None:
            raise OutcomeUnknownError("no native reconciliation outlet is configured")
        if (bearer_token is None) != (grant.token_exchange is None):
            raise GatewayError("receipt credential scope is unavailable")
        await self.verify_connector_target(name, grant)
        async with self._session_factory() as db:
            target = await db.get(GatewayTargetModel, grant.target_id)
            if target is None or target.deleted or not target.is_active or target.kind != GatewayTargetKind.REST:
                raise GatewayError("Connector target is unavailable")
            self._verify_target(target, grant, grant.operation)
            try:
                document = await self._executor.lookup_receipt(
                    target,
                    grant.receipt_lookup,
                    action_key,
                    identity_headers,
                    bearer_token=bearer_token,
                )
                grant.verify_write_receipt(document, action_key)
                if document.get("arguments_digest") != grant.arguments_digest:
                    raise GatewayError("Receipt query returned no matching action digest")
                return grant.release(document)
            except (GatewayError, ValueError):
                raise OutcomeUnknownError("write remains pending reconciliation") from None

    async def call_federated_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        workspace_id: str | None,
        include_platform: bool,
        identity_headers: dict[str, str] | None = None,
        *,
        grant: ConnectorGrant | None = None,
        bearer_token: SecretStr | None = None,
        action_key: str | None = None,
    ) -> Any:
        """Execute a federated tool call after resolving it for the caller.

        Raises:
            GatewayError: If the name resolves to no federated tool visible
                to the caller.
        """
        if is_controlled_connector(name) and grant is None:
            raise GatewayError("Controlled connector requires a verified resource grant")
        async with self._session_factory() as db:
            targets = await self._visible_targets(db, workspace_id, include_platform)
            row = (
                await db.execute(
                    select(ToolModel).where(
                        ToolModel.name == name,
                        ToolModel.target_id.in_(
                            [target.id for target in targets if target.kind == GatewayTargetKind.REST]
                        ),
                        ToolModel.source == "rest",
                        ~ToolModel.deleted,
                    )
                )
            ).scalar_one_or_none()
            if row is not None and row.target_id is not None:
                target = await db.get(GatewayTargetModel, row.target_id)
                if target is not None and target in targets:
                    if requires_resource_grant(target, name) and grant is None:
                        raise GatewayError("REST connector requires a verified resource grant")
                    if grant is None:
                        return await self._executor.execute(row, target, arguments or {}, identity_headers)
                    self._verify_rest_projection(row, target, grant)
                    if grant.database is not None:
                        result = await execute_database_read(
                            grant.database,
                            destination=target.base_url,
                            workspace_id=str(grant.workspace_id),
                            arguments=arguments,
                        )
                        return grant.release(result)
                    if (bearer_token is None) != (grant.token_exchange is None):
                        raise GatewayError("REST connector credential scope is unavailable")
                    if grant.action == "write" and not action_key:
                        raise GatewayError("REST connector write requires an authoritative action key")
                    result = await self._executor.execute_controlled(
                        row,
                        target,
                        arguments or {},
                        identity_headers,
                        bearer_token=bearer_token,
                        action_key=action_key,
                    )
                    if grant.action == "write" and action_key is not None:
                        grant.verify_write_receipt(result, action_key)
                    return grant.release(result)

        if self._mcp_manager is not None:
            mcp_targets = [t for t in targets if t.kind == GatewayTargetKind.MCP]
            resolved = resolve_federated_name(name, [t.name for t in mcp_targets])
            if resolved is not None:
                target_name, upstream_tool = resolved
                target = next(target for target in mcp_targets if target.name == target_name)
                if requires_resource_grant(target, name) and grant is None:
                    raise GatewayError("MCP connector requires a verified resource grant")
                if grant is not None:
                    if grant.token_exchange is not None or grant.database is not None or grant.action != "read":
                        raise GatewayError("MCP connector requires a read grant without token exchange")
                    self._verify_target(target, grant, upstream_tool)
                    self._verify_mcp_registration(target)
                result = await self._mcp_manager.call_tool(
                    mcp_registration_name(target), upstream_tool, arguments or {}
                )
                if grant is None:
                    return result
                if isinstance(result, str):
                    try:
                        result = json.loads(result)
                    except json.JSONDecodeError:
                        raise GatewayError("MCP connector returned an invalid response") from None
                return grant.release(result)

        raise GatewayError(f"Unknown federated tool '{name}'")

    async def is_federated(
        self,
        name: str,
        workspace_id: str | None,
        include_platform: bool,
    ) -> bool:
        """Whether ``name`` resolves to a federated tool visible to the caller."""
        async with self._session_factory() as db:
            targets = await self._visible_targets(db, workspace_id, include_platform)
            rest_ids = [target.id for target in targets if target.kind == GatewayTargetKind.REST]
            if (
                rest_ids
                and await db.scalar(
                    select(ToolModel.id)
                    .where(
                        ToolModel.name == name,
                        ToolModel.source == "rest",
                        ~ToolModel.deleted,
                        ToolModel.target_id.in_(rest_ids),
                    )
                    .limit(1)
                )
                is not None
            ):
                return True
            mcp_names = [t.name for t in targets if t.kind == GatewayTargetKind.MCP]
            return resolve_federated_name(name, mcp_names) is not None


def make_platform_workspace_id() -> uuid.UUID:
    """The zero-UUID used for platform-scope tool rows."""
    return uuid.UUID("00000000-0000-0000-0000-000000000000")
