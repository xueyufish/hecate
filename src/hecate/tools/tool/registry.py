"""Central tool routing service.

Routes tool execution calls by source type (builtin / custom / mcp).
Built-in tools are resolved via in-memory set lookup for fast routing;
non-builtin tools query the ``ToolModel`` database table.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hecate.core.config import settings
from hecate.models.tool import ToolModel
from hecate.tools.tool.builtin import (
    BUILTIN_TOOL_DEFINITIONS,
    BuiltInToolExecutor,
    get_memory_tool_names,
)

if TYPE_CHECKING:
    from hecate.models.gateway_target import GatewayTargetModel
    from hecate.tools.gateway.executor import RestToolExecutor
    from hecate.tools.mcp.connection import MCPClientManager
    from hecate.tools.mcp.registry import ServerInfo
    from hecate.tools.tool.cache import ToolCache

logger = logging.getLogger(__name__)

_ZERO_WORKSPACE = "00000000-0000-0000-0000-000000000000"


class _ReceiptDispatchContext(dict[str, Any]):
    """Carry a host-only recorder through the registry's normal execute method."""

    def __init__(self, context: dict[str, Any], bind: Callable[[str], Awaitable[None]]) -> None:
        super().__init__(context)
        self.bind = bind


class ToolRegistry:
    """Routes tool execution calls by source type.

    Args:
        db: Async database session for non-builtin tool lookups.
        builtin_executor: The built-in tool executor instance.
        mcp_manager: Optional MCP client manager for routing MCP tool calls.
        cache: Optional tool result cache.
        rest_executor: Optional gateway REST executor for ``source="rest"``
            tools; required only when rest tools are executed through this
            registry.
    """

    def __init__(
        self,
        db: AsyncSession,
        builtin_executor: BuiltInToolExecutor,
        mcp_manager: MCPClientManager | None = None,
        cache: ToolCache | None = None,
        rest_executor: RestToolExecutor | None = None,
        workspace_id: uuid.UUID | None = None,
    ) -> None:
        self._db = db
        self._builtin = builtin_executor
        self._mcp_manager = mcp_manager
        self._cache = cache
        self._rest_executor = rest_executor
        self._workspace_id = workspace_id
        self._builtin_names: set[str] = set(BUILTIN_TOOL_DEFINITIONS.keys()) | set(
            getattr(builtin_executor, "host_tool_names", ())
        )

    async def describe(self, name: str) -> dict[str, Any]:
        """Resolve trusted tool metadata and schemas in this registry's scope."""
        if name == "execute_skill_script":
            return {
                "name": name,
                "source": "builtin",
                "risk_level": "medium",
                "sandbox_enabled": True,
                "parameters": {
                    "type": "object",
                    "properties": {
                        "skill_version": {"type": "string", "minLength": 1},
                        "package_sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                        "script": {"type": "string", "minLength": 1},
                        "argv": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["skill_version", "package_sha256", "script", "argv"],
                    "additionalProperties": False,
                },
            }
        if name in self._builtin_names:
            if name in BUILTIN_TOOL_DEFINITIONS:
                return {
                    "name": name,
                    "source": "builtin",
                    "risk_level": "low",
                    "approval_required": False,
                    "sandbox_enabled": name == "execute_code",
                    "available_when": None,
                    "plugin_name": None,
                    "mcp_server": None,
                    **BUILTIN_TOOL_DEFINITIONS[name],
                }
            host_definition = getattr(self._builtin, "host_tool_definition", None)
            definition = host_definition(name) if callable(host_definition) else None
            if definition is not None:
                return {
                    "name": name,
                    "source": "builtin",
                    "risk_level": "low",
                    "approval_required": False,
                    "sandbox_enabled": False,
                    "available_when": None,
                    "plugin_name": None,
                    "mcp_server": None,
                    **definition,
                }
        tool = await self._registered_tool(name)
        return {
            "name": name,
            "source": tool.source,
            "risk_level": tool.risk_level,
            "approval_required": tool.approval_required,
            "sandbox_enabled": tool.sandbox_enabled,
            "available_when": tool.available_when,
            "plugin_name": None,
            "mcp_server": tool.mcp_server,
            "parameters": tool.parameters,
            "returns": tool.returns,
        }

    def can_execute_sandbox(self, name: str) -> bool:
        """Whether this tool has a built-in container execution path."""
        return name == "execute_skill_script" or (
            name == "execute_code" and callable(getattr(self._builtin, "execute_sandbox", None))
        )

    async def execute_sandbox(self, name: str, args: dict[str, Any], context: dict[str, Any] | None = None) -> Any:
        """Execute exclusively through the built-in container backend."""
        if not self.can_execute_sandbox(name):
            raise RuntimeError("sandbox execution is unavailable for this tool")
        if name == "execute_skill_script":
            from dataclasses import asdict
            from time import monotonic

            from hecate_sandbox.sandbox.skill import ApprovedSkillBundle, execute_skill_bundle

            bundle = (context or {}).get("_approved_skill_bundle")
            if (
                not isinstance(bundle, ApprovedSkillBundle)
                or self._workspace_id is None
                or bundle.workspace_id != str(self._workspace_id)
                or bundle.version != args["skill_version"]
                or bundle.script != args["script"]
            ):
                raise PermissionError("Skill script has no matching approved workspace bundle")
            execution = context or {}
            host_gateway = execution.get("_skill_gateway")

            async def gateway(tool_name: str, arguments: dict[str, Any]) -> Any:
                if not callable(host_gateway) or not execution.get("invocation_id"):
                    raise PermissionError("Skill gateway requires an authoritative parent action")
                return await host_gateway(tool_name, arguments, execution)

            started = monotonic()
            result = await execute_skill_bundle(
                bundle,
                package_sha256=args["package_sha256"],
                argv=args["argv"],
                gateway=gateway if callable(host_gateway) else None,
            )
            return {
                **asdict(result),
                "wall_time_ms": round((monotonic() - started) * 1000),
                "action_ref": execution.get("invocation_id"),
            }
        return await self._builtin.execute_sandbox(args, context)

    async def execute(
        self,
        name: str,
        args: dict[str, Any],
        context: dict[str, Any] | None = None,
    ) -> Any:
        """Execute a tool by name, routing to the appropriate executor.

        Args:
            name: The registered tool name.
            args: Tool arguments.
            context: Optional execution context (session, node, etc.).

        Returns:
            The tool's return value.

        Raises:
            ValueError: If the tool is not found.
            NotImplementedError: If the tool source routing is not yet implemented.
        """
        if isinstance(context, _ReceiptDispatchContext):
            return await self._execute(name, args, dict(context), context.bind)
        return await self._execute(name, args, context)

    async def execute_with_receipt_binding(
        self, name: str, args: dict[str, Any], context: dict[str, Any], bind: Callable[[str], Awaitable[None]]
    ) -> Any:
        """Execute through the registry and record the external route used for the result."""
        return await self.execute(name, args, _ReceiptDispatchContext(context, bind))

    async def _registered_tool(self, name: str) -> ToolModel:
        query = select(ToolModel).where(ToolModel.name == name, ~ToolModel.deleted)
        if self._workspace_id is not None:
            query = query.where(ToolModel.workspace_id == self._workspace_id)
        tool = (await self._db.execute(query.execution_options(populate_existing=True))).scalar_one_or_none()
        if tool is None:
            raise ValueError(f"Tool '{name}' not found")
        return tool

    async def _execute(
        self,
        name: str,
        args: dict[str, Any],
        context: dict[str, Any] | None,
        bind: Callable[[str], Awaitable[None]] | None = None,
    ) -> Any:
        if name in self._builtin_names:
            return await self._maybe_cache(
                name, args, context, lambda: self._builtin.execute(name, args, context), None
            )

        tool = await self._registered_tool(name)
        if tool.source == "builtin":
            return await self._maybe_cache(
                name, args, context, lambda: self._builtin.execute(name, args, context), tool
            )
        if tool.source == "custom":
            raise NotImplementedError(f"Custom tool execution not yet implemented for '{name}'")

        if tool.source == "mcp":
            manager = self._mcp_manager
            if manager is None:
                raise RuntimeError("MCPClientManager not configured in ToolRegistry")
            server_name, operation = await self._ordinary_mcp_route(tool)
            binding = self._mcp_receipt_binding(tool, operation, manager.get_server_info(server_name)) if bind else None
            result = await self._maybe_cache(
                name, args, context, lambda: manager.call_tool(server_name, operation, args), tool, binding=binding
            )
        elif tool.source == "rest":
            target = await self._ordinary_rest_target(tool)
            executor = self._rest_executor
            if executor is None:
                raise RuntimeError("REST executor not configured in ToolRegistry")
            binding = self._rest_receipt_binding(tool, target) if bind else None
            projection = tool.parameters.get("x-gateway") if isinstance(tool.parameters, dict) else None
            if isinstance(projection, dict) and str(projection.get("method")).upper() == "GET":
                result = await self._maybe_cache(
                    name, args, context, lambda: executor.execute(tool, target, args), tool, binding=binding
                )
            else:
                result = await executor.execute(tool, target, args)
        else:
            raise ValueError(f"Unknown tool source: {tool.source!r} for tool '{name}'")

        if bind is not None and binding is not None:
            await bind(binding)
        return result

    async def external_receipt_binding(self, name: str) -> str | None:
        """Return the current ordinary external route, refusing protected registrations."""
        from hecate.tools.gateway.executor import gateway_meta

        tool = await self._registered_tool(name)
        if tool.source == "mcp":
            if self._mcp_manager is None:
                raise RuntimeError("MCPClientManager not configured in ToolRegistry")
            server, operation = await self._ordinary_mcp_route(tool)
            return self._mcp_receipt_binding(tool, operation, self._mcp_manager.get_server_info(server))
        if tool.source == "rest":
            if self._rest_executor is None:
                raise RuntimeError("REST executor not configured in ToolRegistry")
            target = await self._ordinary_rest_target(tool)
            gateway_meta(tool)
            return self._rest_receipt_binding(tool, target)
        return None

    async def _ordinary_mcp_route(self, tool: ToolModel) -> tuple[str, str]:
        from hecate.models.gateway_target import GatewayTargetKind, GatewayTargetModel
        from hecate.tools.gateway.connector import is_controlled_connector, requires_resource_grant
        from hecate.tools.gateway.targets import GATEWAY_MCP_PREFIX

        server_name = tool.mcp_server
        if server_name is None:
            raise ValueError(f"MCP tool '{tool.name}' has no mcp_server configured")
        operation = tool.mcp_tool_name or tool.name
        federated_name = f"{server_name}__{operation}"
        if (
            server_name.startswith(GATEWAY_MCP_PREFIX)
            or is_controlled_connector(tool.name)
            or is_controlled_connector(federated_name)
        ):
            raise PermissionError("Controlled MCP tools require the Gateway connector outlet")
        targets = await self._db.scalars(
            select(GatewayTargetModel)
            .where(
                GatewayTargetModel.name == server_name,
                GatewayTargetModel.kind == GatewayTargetKind.MCP,
                ~GatewayTargetModel.deleted,
            )
            .execution_options(populate_existing=True)
        )
        if any(requires_resource_grant(target, federated_name) for target in targets):
            raise PermissionError("Controlled MCP tools require the Gateway connector outlet")
        return server_name, operation

    async def _ordinary_rest_target(self, tool: ToolModel) -> GatewayTargetModel:
        from hecate.models.gateway_target import GatewayTargetModel
        from hecate.tools.gateway.connector import requires_resource_grant

        target = (
            await self._db.get(GatewayTargetModel, tool.target_id, populate_existing=True)
            if tool.target_id is not None
            else None
        )
        if target is None or target.deleted or not target.is_active:
            raise ValueError(f"Gateway target unavailable for tool '{tool.name}'")
        if requires_resource_grant(target, tool.name):
            raise PermissionError("Controlled REST tools require the Gateway connector outlet")
        if target.workspace_id != tool.workspace_id and not (
            target.workspace_id is None and str(tool.workspace_id) == _ZERO_WORKSPACE
        ):
            raise PermissionError("REST tool and Gateway target have different workspace ownership")
        return target

    def _rest_receipt_binding(self, tool: ToolModel, target: GatewayTargetModel) -> str:
        profile_binding = getattr(self._rest_executor, "receipt_binding", None)
        return self._external_receipt_digest(
            tool,
            {
                "target_id": str(target.id),
                "target_workspace": str(target.workspace_id),
                "target_name": target.name,
                "destination": target.base_url,
                "target_kind": target.kind.value,
                "write_profile": profile_binding() if callable(profile_binding) else None,
            },
        )

    def _mcp_receipt_binding(self, tool: ToolModel, operation: str, server: ServerInfo | None) -> str:
        if server is None:
            raise ValueError(f"MCP server '{tool.mcp_server}' is no longer registered")
        return self._external_receipt_digest(
            tool,
            {
                "server": server.name,
                "destination": server.endpoint,
                "transport": server.transport,
                "server_workspace": server.workspace_id,
                "args": server.args,
                "operation": operation,
            },
        )

    @staticmethod
    def _external_receipt_digest(tool: ToolModel, route: dict) -> str:
        from hecate_governance.action import tool_arguments_digest

        return tool_arguments_digest(
            {
                "registration": str(tool.id),
                "workspace": str(tool.workspace_id),
                "source": tool.source,
                "parameters": tool.parameters,
                "returns": tool.returns,
                "route": route,
            }
        )

    async def _maybe_cache(
        self,
        name: str,
        args: dict[str, Any],
        context: dict[str, Any] | None,
        execute_fn: Any,
        tool: ToolModel | None,
        *,
        binding: str | None = None,
    ) -> Any:
        """Check cache before executing, store result after.

        Args:
            name: Tool name.
            args: Tool arguments.
            context: Optional execution context (for session_id).
            execute_fn: Async callable that executes the tool.
            tool: Optional ToolModel for cache metadata.

        Returns:
            Tool result (cached or fresh).
        """
        if self._cache is None:
            return await execute_fn()

        from hecate.tools.tool.cache import is_cacheable

        tool_meta: dict[str, Any] = {"name": name, "risk_level": "low"}
        if tool is not None:
            tool_meta.update(
                {
                    "risk_level": tool.risk_level,
                    "sandbox_enabled": tool.sandbox_enabled,
                    "cacheable": tool.cacheable,
                }
            )

        if not is_cacheable(tool_meta):
            return await execute_fn()

        session_id = (context or {}).get("session_id") or (context or {}).get("_session_id")
        key = self._cache.make_key(f"{name}:{binding}" if binding else name, args, session_id)

        cached = self._cache.get(key)
        if cached is not None:
            logger.debug("Cache hit for tool '%s'", name)
            return cached

        result = await execute_fn()
        ttl = tool.cache_ttl if tool and tool.cache_ttl else None
        self._cache.set(key, result, ttl, tool_name=name)
        return result


async def seed_builtin_tools(db: AsyncSession) -> int:
    """Seed built-in tool definitions to the database.

    Inserts or updates built-in tools in the ``tools`` table with
    ``source="builtin"`` and ``workspace_id=00000000``. If a tool
    already exists, its description and parameters are updated if changed.

    Args:
        db: Async database session.

    Returns:
        Number of tools inserted or updated.
    """
    count = 0
    import uuid

    zero_ws = uuid.UUID(_ZERO_WORKSPACE)
    memory_tools = get_memory_tool_names()

    # 4.21 reflection_tools seeding gate — REFLECTION_ENABLED controls
    # whether ``reflection_search`` and ``work_context_query`` enter
    # the platform surface at all. When the flag is off, the seed
    # loop skips these names and the agent cannot mount them.
    from hecate_memory.memory.tools_backend import get_visible_memory_tool_names

    visible_memory_tools = get_visible_memory_tool_names(reflection_enabled=settings.REFLECTION_ENABLED)

    for tool_name, tool_def in BUILTIN_TOOL_DEFINITIONS.items():
        # Memory tools are flag-gated at seeding: flag off → not visible to any
        # agent and the platform surface stays byte-identical.
        if tool_name in memory_tools:
            if not settings.MEMORY_TOOLS_ENABLED:
                continue
            if tool_name == "conversation_search" and not settings.RECALL_INDEXING_ENABLED:
                continue
            # 4.21 reflection_tools: skip when REFLECTION_ENABLED=false.
            if tool_name not in visible_memory_tools:
                continue
        result = await db.execute(
            select(ToolModel).where(
                ToolModel.name == tool_name,
                ToolModel.source == "builtin",
                ToolModel.workspace_id == zero_ws,
                ~ToolModel.deleted,
            )
        )
        existing = result.scalar_one_or_none()

        if existing is None:
            # Insert new builtin tool
            new_tool = ToolModel(
                workspace_id=zero_ws,
                name=tool_name,
                description=tool_def["description"],
                source="builtin",
                parameters=tool_def["parameters"],
                risk_level=str(tool_def.get("risk_level", "LOW")).upper(),
                approval_required=False,
                sandbox_enabled=(tool_name == "execute_code"),
            )
            db.add(new_tool)
            count += 1
        else:
            # Update if definition changed
            new_risk = str(tool_def.get("risk_level", "LOW")).upper()
            if (
                existing.description != tool_def["description"]
                or existing.parameters != tool_def["parameters"]
                or existing.risk_level != new_risk
            ):
                existing.description = tool_def["description"]
                existing.parameters = tool_def["parameters"]
                existing.risk_level = new_risk
                count += 1

    await db.flush()
    return count
