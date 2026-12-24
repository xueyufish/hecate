"""Gateway target registration and management.

Provides :class:`GatewayTargetService` — CRUD for gateway targets with the
egress baseline (HTTPS enforced on non-loopback hosts) and credential
redaction. ``mcp``-kind targets are additionally registered with the MCP
connection manager so their tools can be federated lazily.
"""

from __future__ import annotations

import logging
import re
import uuid
from ipaddress import ip_address
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

if TYPE_CHECKING:
    from hecate.tools.mcp.connection import MCPClientManager

from hecate.models.gateway_target import (
    GatewayTargetCreateSchema,
    GatewayTargetKind,
    GatewayTargetModel,
    GatewayTargetUpdateSchema,
)
from hecate.tools.gateway.database import database_endpoint
from hecate.tools.gateway.errors import (
    DuplicateTargetError,
    EgressPolicyError,
    GatewayError,
    TargetNotFoundError,
)

logger = logging.getLogger(__name__)

_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


GATEWAY_MCP_PREFIX = "gateway-target-"


def mcp_registration_name(target: GatewayTargetModel) -> str:
    """Isolate protected target sessions from the shared MCP name space."""
    if target.kind == GatewayTargetKind.MCP and (target.spec or {}).get("x-hecate-controlled"):
        return f"{GATEWAY_MCP_PREFIX}{target.id}"
    return target.name


def validate_base_url(base_url: str) -> None:
    """Validate a target base URL against the egress baseline.

    HTTPS is required for non-loopback hosts; plain HTTP is allowed on
    loopback only (development convenience). Any scheme other than
    http/https is rejected.

    Args:
        base_url: The URL to validate.

    Raises:
        EgressPolicyError: If the URL violates the baseline.
    """
    parsed = urlparse(base_url)
    if parsed.scheme not in ("http", "https"):
        raise EgressPolicyError(f"Unsupported URL scheme: {parsed.scheme!r}")
    host = (parsed.hostname or "").lower()
    if not host:
        raise EgressPolicyError("URL has no host")
    try:
        is_loopback = ip_address(host).is_loopback
    except ValueError:
        is_loopback = host == "localhost"
    if parsed.scheme == "http" and not is_loopback:
        raise EgressPolicyError("HTTPS is required for non-loopback hosts")


def _validate_registration(kind: GatewayTargetKind, url: str, spec: dict, credentials: dict) -> None:
    if spec.get("x-hecate-database") is True:
        if kind != GatewayTargetKind.REST or spec.get("x-hecate-controlled") is not True or credentials:
            raise EgressPolicyError("Database projection requires a protected target and server-owned credentials")
        try:
            database_endpoint(url)
        except GatewayError as exc:
            raise EgressPolicyError(str(exc)) from None
    else:
        validate_base_url(url)


def redact_credentials(credentials: dict) -> dict:
    """Return a copy of ``credentials`` with every leaf value replaced.

    Keys (e.g. header names) are preserved so operators can see the
    credential structure; values never leave the service layer.
    """
    redacted: dict = {}
    for key, value in credentials.items():
        if isinstance(value, dict):
            redacted[key] = redact_credentials(value)
        else:
            redacted[key] = "***"
    return redacted


class GatewayTargetService:
    """CRUD and lifecycle management for gateway targets.

    Args:
        db: Async database session.
        mcp_manager: Optional MCP client manager; when set, ``mcp``-kind
            targets are registered/unregistered with it on create,
            update, and deactivate.
    """

    def __init__(self, db: AsyncSession, mcp_manager: MCPClientManager | None = None) -> None:
        self._db = db
        self._mcp_manager = mcp_manager

    async def create_target(
        self,
        payload: GatewayTargetCreateSchema,
        created_by: uuid.UUID | None = None,
    ) -> GatewayTargetModel:
        """Register a new gateway target.

        Args:
            payload: Target registration payload.
            created_by: Optional user ID of the installer.

        Returns:
            The created model.

        Raises:
            EgressPolicyError: If the base URL violates the egress baseline.
            DuplicateTargetError: If the name is taken in the workspace.
        """
        _validate_registration(payload.kind, payload.base_url, payload.spec or {}, payload.credentials or {})
        if payload.name.startswith(GATEWAY_MCP_PREFIX):
            raise EgressPolicyError("Target name uses the reserved Gateway MCP prefix")
        existing = await self._find_by_name(payload.name, payload.workspace_id)
        if existing is not None:
            raise DuplicateTargetError(f"Target '{payload.name}' already exists in this workspace")
        target = GatewayTargetModel(
            name=payload.name,
            kind=payload.kind,
            base_url=payload.base_url,
            spec=payload.spec or {},
            credentials=payload.credentials or {},
            workspace_id=payload.workspace_id,
            created_by=created_by,
        )
        self._db.add(target)
        await self._db.flush()
        await self._db.refresh(target)
        self._register_with_mcp_manager(target)
        logger.info(
            "Gateway target '%s' created (kind=%s, workspace=%s)",
            target.name,
            target.kind,
            target.workspace_id,
        )
        return target

    async def get_target(self, target_id: object) -> GatewayTargetModel:
        """Fetch an active target by ID.

        Raises:
            TargetNotFoundError: If no active target with that ID exists.
        """
        key = uuid.UUID(str(target_id)) if not isinstance(target_id, uuid.UUID) else target_id
        target = await self._db.get(GatewayTargetModel, key)
        if target is None or target.deleted or not target.is_active:
            raise TargetNotFoundError(f"Gateway target {target_id} not found")
        return target

    async def get_target_scoped(
        self, target_id: uuid.UUID, workspace_id: uuid.UUID | None, *, include_global: bool = False
    ) -> GatewayTargetModel:
        """Fetch an active target in the permitted workspace or global scope."""
        query = self._active_targets().where(
            GatewayTargetModel.id == target_id, self._scope_filter(workspace_id, include_global)
        )
        target = (await self._db.execute(query)).scalar_one_or_none()
        if target is None:
            raise TargetNotFoundError(f"Gateway target {target_id} not found")
        return target

    @staticmethod
    def _active_targets():
        return select(GatewayTargetModel).where(~GatewayTargetModel.deleted, GatewayTargetModel.is_active.is_(True))

    @staticmethod
    def _scope_filter(workspace_id: uuid.UUID | None, include_global: bool):
        scope = GatewayTargetModel.workspace_id == workspace_id
        return or_(scope, GatewayTargetModel.workspace_id.is_(None)) if include_global else scope

    async def list_targets(
        self, workspace_id: uuid.UUID | None = None, *, include_global: bool = False
    ) -> list[GatewayTargetModel]:
        """List active targets, optionally scoped to one workspace.

        Args:
            workspace_id: When set, only targets owned by that workspace
                are returned by default.
            include_global: Include global targets alongside the workspace,
                or list only global targets when no workspace was selected.
                With both arguments omitted, list all active targets.
        """
        query = self._active_targets()
        if workspace_id is not None or include_global:
            query = query.where(self._scope_filter(workspace_id, include_global))
        result = await self._db.execute(query.order_by(GatewayTargetModel.name))
        return list(result.scalars().all())

    async def update_target(self, target_id: object, payload: GatewayTargetUpdateSchema) -> GatewayTargetModel:
        """Update mutable target fields (base_url, spec, credentials, is_active).

        Re-registers with the MCP connection manager when connectivity-
        relevant fields change on an ``mcp`` target.
        """
        target = await self.get_target(target_id)
        previous_registration = mcp_registration_name(target)
        next_spec = payload.spec if payload.spec is not None else target.spec or {}
        if bool((target.spec or {}).get("x-hecate-database")) != bool(next_spec.get("x-hecate-database")):
            raise EgressPolicyError("Database target transport is immutable")
        _validate_registration(
            target.kind,
            payload.base_url if payload.base_url is not None else target.base_url,
            next_spec,
            payload.credentials if payload.credentials is not None else target.credentials or {},
        )
        connectivity_changed = False
        if payload.base_url is not None and payload.base_url != target.base_url:
            target.base_url = payload.base_url
            connectivity_changed = True
        if payload.spec is not None:
            if (target.spec or {}).get("x-hecate-controlled") and not payload.spec.get("x-hecate-controlled"):
                raise EgressPolicyError("A protected target must retain its resource grant requirement")
            target.spec = payload.spec
            connectivity_changed |= mcp_registration_name(target) != previous_registration
        if payload.credentials is not None:
            target.credentials = payload.credentials
            connectivity_changed = True
        if payload.is_active is not None:
            target.is_active = payload.is_active
            connectivity_changed = True
        await self._db.flush()
        await self._db.refresh(target)
        if target.kind == "mcp":
            if target.is_active and connectivity_changed:
                if self._mcp_manager is not None and (
                    previous_registration != mcp_registration_name(target)
                    or previous_registration.startswith(GATEWAY_MCP_PREFIX)
                ):
                    self._mcp_manager.unregister_server(previous_registration)
                self._register_with_mcp_manager(target, replace=True)
            elif not target.is_active:
                self._unregister_from_mcp_manager(target)
        return target

    async def deactivate_target(self, target_id: object) -> GatewayTargetModel:
        """Deactivate a target (soft delete) and remove its MCP registration."""
        target = await self.get_target(target_id)
        target.deleted = True
        target.is_active = False
        await self._db.flush()
        self._unregister_from_mcp_manager(target)
        logger.info("Gateway target '%s' deactivated", target.name)
        return target

    async def _find_by_name(self, name: str, workspace_id: object | None) -> GatewayTargetModel | None:
        query = select(GatewayTargetModel).where(
            GatewayTargetModel.name == name,
            ~GatewayTargetModel.deleted,
        )
        if workspace_id is None:
            query = query.where(GatewayTargetModel.workspace_id.is_(None))
        else:
            query = query.where(GatewayTargetModel.workspace_id == workspace_id)
        result = await self._db.execute(query)
        return result.scalar_one_or_none()

    def _register_with_mcp_manager(self, target: GatewayTargetModel, replace: bool = False) -> None:
        """Register an ``mcp`` target with the connection manager (lazy connect)."""
        if self._mcp_manager is None or target.kind != "mcp":
            return
        registration = mcp_registration_name(target)
        if replace and registration == target.name:
            self._mcp_manager.registry.unregister(registration)
        headers = target.credentials.get("headers") if isinstance(target.credentials, dict) else None
        self._mcp_manager.register_server(
            name=registration,
            endpoint=target.base_url,
            transport="http",
            workspace_id=str(target.workspace_id) if target.workspace_id else None,
            headers=headers if isinstance(headers, dict) else None,
        )

    def _unregister_from_mcp_manager(self, target: GatewayTargetModel) -> None:
        if self._mcp_manager is None or target.kind != "mcp":
            return
        registration = mcp_registration_name(target)
        if registration != target.name:
            self._mcp_manager.unregister_server(registration)
        else:
            self._mcp_manager.registry.unregister(registration)
