"""FastMCP middleware for the MCP Gateway.

Two hooks carry the whole boundary:

- ``on_list_tools`` — authenticates the caller, merges the federated
  catalog into the first-party listing, and filters the union through
  the policy pipeline (visibility).
- ``on_call_tool`` — authenticates, authorizes, and routes federated
  calls (rest executor / MCP forwarding) before fastmcp's own tools run.

Requests whose caller cannot be authenticated raise :class:`ToolError`,
which surfaces as a JSON-RPC error without executing any tool.
"""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any

from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_headers, get_http_request
from fastmcp.server.middleware import Middleware
from fastmcp.tools import Tool, ToolResult

from hecate.core.database import async_session_factory
from hecate.tools.gateway.authz import CallerIdentity, GatewayAuthorizer, gateway_environment, resolve_caller_identity
from hecate.tools.gateway.connector import ConnectorDispatch, connector_grant
from hecate.tools.gateway.connector import identity_headers as _identity_headers
from hecate.tools.gateway.errors import GatewayError
from hecate.tools.gateway.federation import FederatedCatalog
from hecate.tools.gateway.reconciliation import reconcile_write, write_scope
from hecate.tools.gateway.token_exchange import exchange_token

logger = logging.getLogger(__name__)


def _get_tracer() -> Any:
    try:
        from opentelemetry import trace
    except ImportError:
        return None
    return trace.get_tracer(__name__)


class _NullSpan:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc: Any) -> None:
        return None

    def set_attributes(self, attrs: dict[str, Any]) -> None:
        return None


def _tool_to_dict(tool: Tool) -> dict[str, Any]:
    """First-party Tool → pipeline input dict."""
    return {
        "name": tool.name,
        "description": tool.description or "",
        "parameters": tool.parameters or {"type": "object", "properties": {}},
        "source": "builtin",
        "risk_level": "low",
    }


class GatewayMiddleware(Middleware):
    """Authenticates, authorizes, and federates at the MCP boundary.

    Args:
        catalog: Federated catalog (rest projections + mcp live proxy).
        authorizer: Policy pipeline boundary authorizer.
    """

    def __init__(self, catalog: FederatedCatalog, authorizer: GatewayAuthorizer) -> None:
        self._catalog = catalog
        self._authorizer = authorizer

    async def _identity(self) -> CallerIdentity:
        headers = get_http_headers()
        try:
            async with async_session_factory() as db:
                return await resolve_caller_identity(db, headers)
        except PermissionError as exc:
            raise ToolError(str(exc)) from exc

    @staticmethod
    def _verified_identity_headers(identity: CallerIdentity) -> dict[str, str]:
        return _identity_headers(identity)

    async def on_list_tools(self, context, call_next):
        """Merge federated tools into the first-party listing, then filter."""
        identity = await self._identity()
        first_party: list[Tool] = list(await call_next(context))
        federated = await self._catalog.list_federated_tools(identity.workspace_id, identity.include_platform_federated)
        federated_tools = [
            Tool(
                name=entry["name"],
                description=entry.get("description", ""),
                parameters=entry.get("parameters") or {"type": "object", "properties": {}},
            )
            for entry in federated
        ]
        entries = [(t, _tool_to_dict(t)) for t in first_party] + [
            (t, dict(e)) for t, e in zip(federated_tools, federated, strict=True)
        ]
        visible = self._authorizer.filter_catalog([d for _, d in entries], identity)
        visible_names = {d["name"] for d in visible}
        return [t for t, _ in entries if t.name in visible_names]

    async def on_call_tool(self, context, call_next):
        """Dispatch first-party and federated calls through the shared authority."""
        from hecate.core.composition.governance import build_platform_governance
        from hecate.enterprise.governance_ledgers import SqlActionClaimLedger, SqlApprovalLedger
        from hecate.tools.policy.governance_adapter import PipelinePolicyProfile

        identity = await self._identity()
        name = context.message.name
        arguments = dict(context.message.arguments or {})
        federated = await self._catalog.is_federated(name, identity.workspace_id, identity.include_platform_federated)
        entries = (
            await self._catalog.list_federated_tools(identity.workspace_id, identity.include_platform_federated)
            if federated
            else []
        )
        metadata = next((dict(entry) for entry in entries if entry["name"] == name), None)
        if metadata is None and context.fastmcp_context is not None:
            tool = await context.fastmcp_context.fastmcp.get_tool(name)
            if tool is not None:
                metadata = _tool_to_dict(tool)
        if metadata is None:
            raise ToolError(f"Tool '{name}' metadata unavailable")
        output_schema = metadata.pop("returns", None)
        envelope = asdict(identity)
        workspace = uuid.UUID(identity.workspace_id) if identity.workspace_id else None
        try:
            tls = get_http_request().scope.get("extensions", {}).get("tls")
        except RuntimeError:
            tls = None  # No verified transport evidence on non-HTTP transports.
        environment = gateway_environment(identity, tls)
        try:
            grant = connector_grant(name, arguments, identity, environment)
            if (
                grant is None
                and federated
                and await self._catalog.protected_tool(name, identity.workspace_id, identity.include_platform_federated)
            ):
                raise GatewayError("Connector requires a verified resource grant")
            if grant is not None:
                if not federated:
                    raise GatewayError("Controlled connector is unavailable")
                await self._catalog.verify_connector_target(name, grant)
                if grant.action == "write":
                    metadata["approval_required"] = True
        except GatewayError as exc:
            raise ToolError(str(exc)) from exc
        async with self._catalog.session_factory() as db:
            governance = build_platform_governance(
                db,
                workspace_id=workspace,
                identity=envelope,
                environment=environment,
                profile=PipelinePolicyProfile(self._authorizer.pipeline, allow_sandbox=False),
            )
            if grant is not None and governance.evidence_writer is None:
                raise ToolError("Controlled connector requires authoritative decision evidence")
            headers = get_http_headers()
            request_id = headers.get("x-hecate-invocation-id")
            if grant is not None and grant.action == "write" and not request_id:
                raise ToolError("Connector write requires a stable invocation identifier")
            request_id = request_id or str(uuid.uuid4())
            if grant is not None:
                request_id = f"resource:{grant.target_id}:{request_id}"
            call_context = {
                "invocation_id": f"gateway:{identity.actor}:{identity.workspace_id}:{request_id}",
                "tool_metadata": metadata,
                "approval_ref": headers.get("x-hecate-approval-ref"),
                "tool_side_effect": grant.action if grant is not None else None,
            }

            reconcile_requested = headers.get("x-hecate-reconcile") == "true"
            scope = write_scope(grant) if grant is not None and grant.action == "write" else None
            claims = SqlActionClaimLedger(db, session_factory=self._catalog.session_factory)
            claim_key = governance._claim_key(name, arguments, call_context) if scope else None

            async def lookup_receipt(key: str) -> dict:
                if grant is None:
                    raise GatewayError("Reconciliation requires a controlled write grant")
                token = await exchange_token(grant.token_exchange) if grant.token_exchange is not None else None
                if connector_grant(name, arguments, identity, environment) != grant:
                    raise GatewayError("Connector grant changed before receipt lookup")
                evidence = await self._catalog.reconcile_rest_write(
                    name,
                    grant,
                    key,
                    _identity_headers(identity),
                    bearer_token=token,
                )
                if connector_grant(name, arguments, identity, environment) != grant:
                    raise GatewayError("Connector grant changed during receipt lookup")
                await self._catalog.verify_connector_target(name, grant)
                return evidence

            async def dispatch(tool_name, tool_arguments, tool_context):
                if federated:
                    dispatch_grant = connector_grant(name, tool_arguments, identity, environment)
                    if dispatch_grant != grant:
                        raise GatewayError("Connector grant changed before dispatch")
                    token = None
                    if dispatch_grant is not None and dispatch_grant.token_exchange is not None:
                        token = await exchange_token(dispatch_grant.token_exchange)
                        current_grant = connector_grant(name, tool_arguments, identity, environment)
                        if current_grant != dispatch_grant:
                            raise GatewayError("Connector grant changed during token exchange")
                        recheck = await governance.preflight(name, tool_arguments, tool_context, receipt_only=True)
                        if not recheck.allowed:
                            raise GatewayError("Connector authority changed during token exchange")
                    if dispatch_grant is not None and dispatch_grant.action == "write":
                        approval_ref = tool_context.get("approval_ref")
                        binding = (
                            await SqlApprovalLedger(db, session_factory=self._catalog.session_factory).get(approval_ref)
                            if approval_ref
                            else None
                        )
                        if (
                            binding is None
                            or not binding.one_time
                            or binding.revoked
                            or binding.expires_at is None
                            or binding.expires_at <= datetime.now(UTC)
                            or binding.consumed_by_invocation_id != tool_context["invocation_id"]
                            or binding.tool_name != name
                            or binding.arguments_digest != dispatch_grant.arguments_digest
                            or binding.principal_fingerprint != governance.claim_principal(tool_context).fingerprint()
                        ):
                            raise GatewayError("Connector write has no consumed matching approval")
                        if scope is None or claim_key != tool_context["invocation_id"]:
                            raise GatewayError("Connector write has no bound resource scope")
                        if not await claims.bind_open_scope(claim_key, scope):
                            raise GatewayError("Connector write resource scope could not be bound")
                        recheck = await governance.preflight(name, tool_arguments, tool_context, receipt_only=True)
                        if not recheck.allowed or connector_grant(name, tool_arguments, identity, environment) != grant:
                            raise GatewayError("Connector authority changed before write dispatch")
                    tracer = _get_tracer()
                    cm = tracer.start_as_current_span("gateway.tool_call") if tracer is not None else _NullSpan()
                    try:
                        with cm as span:
                            if span is not None:
                                span.set_attributes(
                                    {
                                        "gateway.target": name.split("__", 1)[0],
                                        "workspace_id": identity.workspace_id or "platform",
                                        "tool.name": name,
                                        "caller.scope": identity.scope,
                                    }
                                )
                            result = await self._catalog.call_federated_tool(
                                tool_name,
                                tool_arguments,
                                identity.workspace_id,
                                identity.include_platform_federated,
                                identity_headers=_identity_headers(identity),
                                grant=dispatch_grant,
                                bearer_token=token,
                                action_key=tool_context["invocation_id"]
                                if dispatch_grant is not None and dispatch_grant.action == "write"
                                else None,
                            )
                    except GatewayError as exc:
                        raise ToolError(str(exc)) from exc
                    if grant is not None:
                        return result
                    if output_schema:
                        from hecate_governance.claims import OutcomeUnknownError
                        from jsonschema import Draft202012Validator

                        if list(Draft202012Validator(output_schema).iter_errors(result)):
                            raise OutcomeUnknownError("federated result violates output schema")
                    return ToolResult(content=json.dumps(result) if not isinstance(result, str) else result).model_dump(
                        mode="json"
                    )
                result = await call_next(context)
                return result.model_dump(mode="json")

            registry = ConnectorDispatch(dispatch)
            try:
                if reconcile_requested:
                    if scope is None:
                        raise GatewayError("Reconciliation requires a controlled write grant")
                    result = await reconcile_write(
                        governance, claims, name, arguments, call_context, scope, lookup_receipt
                    )
                else:
                    record = await claims.resolve(claim_key) if claim_key is not None else None
                    if record is not None and record.side_effect_class not in ("unknown", scope):
                        raise GatewayError("Action claim resource scope changed")
                    result = await governance.execute_tool(registry, name, arguments, call_context)
                if claim_key is not None:
                    record = await claims.resolve(claim_key)
                    if (
                        record is None
                        or record.side_effect_class != scope
                        or not (record.completed and record.succeeded)
                    ):
                        raise GatewayError("Action receipt has no matching settled resource scope")
                    result = record.result
                if grant is not None:
                    current_grant = connector_grant(name, arguments, identity, environment)
                    if current_grant != grant:
                        raise GatewayError("Connector grant changed before result release")
                    await self._catalog.verify_connector_target(name, grant)
                    return ToolResult(content=json.dumps(grant.release(result)))
                if federated and await self._catalog.protected_tool(
                    name, identity.workspace_id, identity.include_platform_federated
                ):
                    raise GatewayError("Connector requires a verified resource grant")
            except Exception as exc:
                raise ToolError(str(exc)) from exc
        from mcp.types import CallToolResult

        return ToolResult.from_mcp_result(
            CallToolResult(
                content=result["content"],
                structured_content=result.get("structured_content"),
                is_error=result.get("is_error", False),
                _meta=result.get("meta"),
            )
        )
