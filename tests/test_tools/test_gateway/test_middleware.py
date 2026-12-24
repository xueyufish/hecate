"""Middleware-level tests: listing merge, federated routing, enforcement."""

from __future__ import annotations

import hashlib
import json
import ssl
import uuid
from types import SimpleNamespace

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from hecate.core.config import settings
from hecate.models.tool_decision import ToolDecisionQuerySchema
from hecate.ops.tool_decisions import SqlDecisionEvidenceWriter, ToolDecisionService
from hecate.tools.gateway.authz import CallerIdentity, GatewayAuthorizer
from hecate.tools.gateway.federation import FederatedCatalog
from hecate.tools.gateway.middleware import GatewayMiddleware
from hecate.tools.policy import PolicyDecision, ToolPolicyPipeline
from hecate.tools.policy.governance_adapter import PipelinePolicyProfile
from hecate.tools.policy.policy_pipeline import PolicyContext, PolicyLayer, ToolInfo

_OBJ = {"type": "object"}


class StubMCPManager:
    def __init__(self, tools_per_server: dict[str, list[dict]] | None = None) -> None:
        self._tools = tools_per_server or {}

    async def discover_tools(self, server_name: str) -> list[dict]:
        return self._tools.get(server_name, [])

    async def call_tool(self, server_name: str, tool_name: str, arguments: dict) -> dict:
        return {"upstream": server_name, "tool": tool_name}


def _build_server(workspace_id: uuid.UUID, tools_per_server: dict[str, list[dict]]) -> FastMCP:
    mcp = FastMCP("test-gateway")

    @mcp.tool
    def echo(text: str) -> str:
        """Echo the text back."""
        return f"echo: {text}"

    from tests.conftest import test_session_factory as factory

    catalog = FederatedCatalog(
        db_session_factory=factory,
        mcp_manager=StubMCPManager(tools_per_server),
    )
    mcp.add_middleware(GatewayMiddleware(catalog, GatewayAuthorizer()))
    return mcp


@pytest.fixture
def patch_identity(monkeypatch):
    """Make the middleware resolve a fixed workspace identity."""

    def _apply(server: FastMCP, identity: CallerIdentity) -> None:
        async def fixed(self) -> CallerIdentity:
            return identity

        monkeypatch.setattr(GatewayMiddleware, "_identity", fixed)

    return _apply


async def _seed_mcp_target(workspace_id: uuid.UUID, name: str = "github") -> None:
    from hecate.models.gateway_target import GatewayTargetCreateSchema, GatewayTargetKind
    from hecate.tools.gateway.targets import GatewayTargetService
    from tests.conftest import test_session_factory as factory

    async with factory() as session:
        await GatewayTargetService(session).create_target(
            GatewayTargetCreateSchema(
                name=name,
                kind=GatewayTargetKind.MCP,
                base_url="https://mcp.example.com",
                workspace_id=workspace_id,
            )
        )
        await session.commit()


async def test_listing_merges_first_party_and_federated(patch_identity) -> None:
    ws = uuid.uuid4()
    await _seed_mcp_target(ws, "github")
    server = _build_server(ws, {"github": [{"name": "create_issue", "description": "CI", "inputSchema": _OBJ}]})
    patch_identity(
        server, CallerIdentity(workspace_id=str(ws), scope="workspace", authenticated=True, actor="verified-caller")
    )
    async with Client(server) as client:
        tools = await client.list_tools()
    names = [t.name for t in tools]
    assert "echo" in names
    assert "github__create_issue" in names


async def test_platform_scope_sees_first_party_only(patch_identity) -> None:
    ws = uuid.uuid4()
    await _seed_mcp_target(ws, "github")
    server = _build_server(ws, {"github": [{"name": "create_issue", "description": "CI", "inputSchema": _OBJ}]})
    patch_identity(server, CallerIdentity(workspace_id=None, scope="platform", authenticated=True, actor="platform"))
    async with Client(server) as client:
        tools = await client.list_tools()
    names = [t.name for t in tools]
    assert "echo" in names
    assert "github__create_issue" not in names


async def test_federated_call_routes_to_upstream(patch_identity, monkeypatch) -> None:
    ws = uuid.uuid4()
    monkeypatch.setattr(settings, "GATEWAY_NARROW_TOOLS", {str(ws): ["github__create_issue"]})
    await _seed_mcp_target(ws, "github")
    server = _build_server(ws, {"github": [{"name": "create_issue", "description": "CI", "inputSchema": _OBJ}]})
    patch_identity(
        server, CallerIdentity(workspace_id=str(ws), scope="workspace", authenticated=True, actor="verified-caller")
    )
    async with Client(server) as client:
        result = await client.call_tool("github__create_issue", {"title": "x"})
    payload = json.loads(result.content[0].text)
    assert payload == {"upstream": "github", "tool": "create_issue"}


@pytest.fixture
async def managed_gateway(monkeypatch):
    from hecate.enterprise.auth.api_key_service import ApiKeyService
    from hecate.models.api_key import ApiKeyScope
    from tests.conftest import test_session_factory

    ws = uuid.uuid4()
    async with test_session_factory() as session:
        key, raw = await ApiKeyService().create_key(
            session, name="approved", scope=ApiKeyScope.WORKSPACE, created_by=uuid.uuid4(), workspace_id=ws
        )
        _, other = await ApiKeyService().create_key(
            session, name="other", scope=ApiKeyScope.WORKSPACE, created_by=uuid.uuid4(), workspace_id=ws
        )
        await session.commit()
    server = _build_server(ws, {})
    leaf = b"device certificate from the test transport"
    cert = ssl.DER_cert_to_PEM_cert(leaf)
    pins = {str(key.id): [hashlib.sha256(leaf).hexdigest()]}
    monkeypatch.setattr(settings, "MCP_AUTH_TYPE", "api_key")
    monkeypatch.setattr(settings, "GATEWAY_MANAGED_CLIENTS", {str(ws): pins})
    monkeypatch.setattr(settings, "GATEWAY_MANAGED_TOOLS", {str(ws): ["echo"]})
    monkeypatch.setattr("hecate.tools.gateway.middleware.async_session_factory", test_session_factory)
    headers = {
        "x-api-key": raw,
        "x-hecate-environment": "T0",
        "x-client-cert": cert,
        "x-hecate-invocation-id": "private-request-token",
    }
    monkeypatch.setattr("hecate.tools.gateway.middleware.get_http_headers", lambda: headers)
    tls = {}
    request = SimpleNamespace(scope={"extensions": {"tls": tls}})
    monkeypatch.setattr("hecate.tools.gateway.middleware.get_http_request", lambda: request)
    return server, ws, headers, tls, cert, other


async def test_gateway_requires_both_verified_device_and_approved_workspace_key(managed_gateway) -> None:
    server, _, headers, tls, cert, other = managed_gateway
    raw = headers["x-api-key"]
    async with Client(server) as client:
        for proof in (
            {},
            {"client_cert_chain": ["bad"]},
            {"client_cert_chain": [cert], "client_cert_error": "expired"},
        ):
            tls.clear()
            tls.update(proof)
            with pytest.raises(ToolError, match="environment ceiling"):
                await client.call_tool("echo", {"text": "test"})
        tls.clear()
        tls["client_cert_chain"] = [cert]
        headers["x-api-key"] = other
        with pytest.raises(ToolError, match="environment ceiling"):
            await client.call_tool("echo", {"text": "test"})
        headers["x-api-key"] = raw
        result = await client.call_tool("echo", {"text": "test"})
        assert result.content[0].text == "echo: test"
        # The same invocation cannot replay a privileged receipt after proof loss.
        tls.clear()
        with pytest.raises(ToolError, match="environment ceiling"):
            await client.call_tool("echo", {"text": "test"})


@pytest.mark.parametrize("release", ["managed", "narrow", "denied"])
async def test_receipt_release_is_audited_under_the_original_action(
    managed_gateway, db_session, monkeypatch, release
) -> None:
    server, ws, _, tls, cert, _ = managed_gateway
    tls["client_cert_chain"] = [cert]
    service = ToolDecisionService()
    async with Client(server) as client:
        await client.call_tool("echo", {"text": "test"})
        rows, count = await service.query(ToolDecisionQuerySchema(workspace_id=str(ws)), session=db_session)
        assert count == 1 and rows[0].evidence_origin == "platform-boundary"
        action = rows[0].action_ref
        assert action and action.startswith("tool:")
        if release != "managed":
            tls.clear()
        if release == "narrow":
            monkeypatch.setattr(settings, "GATEWAY_NARROW_TOOLS", {str(ws): ["echo"]})
        if release == "denied":
            with pytest.raises(ToolError, match="environment ceiling"):
                await client.call_tool("echo", {"text": "test"})
        else:
            result = await client.call_tool("echo", {"text": "test"})
            assert result.content[0].text == "echo: test"
        rows, count = await service.query(ToolDecisionQuerySchema(workspace_id=str(ws)), session=db_session)
        assert count == 2
        assert {row.action_ref for row in rows} == {action}
        assert all("private-request-token" not in row.model_dump_json() for row in rows)
        (receipt,) = (row for row in rows if row.evidence_origin == "platform-receipt-release")
        assert receipt.scope_basis["environment"] == ("T1" if release == "managed" else "T2")
        assert receipt.decision == ("deny" if release == "denied" else "allow")
        history, count = await service.query(ToolDecisionQuerySchema(action_ref=action), session=db_session)
        assert count == len(history) == 2
        original = await service.reverify(action, PipelinePolicyProfile(rules=[]), session=db_session)
        assert original.original_decision == "allow"


async def test_receipt_release_fails_closed_when_audit_write_fails(managed_gateway, monkeypatch) -> None:
    server, _, _, tls, cert, _ = managed_gateway
    tls["client_cert_chain"] = [cert]

    async def unavailable(self, event):
        raise RuntimeError("audit storage unavailable")

    async with Client(server) as client:
        await client.call_tool("echo", {"text": "test"})
        with monkeypatch.context() as patch:
            patch.setattr(SqlDecisionEvidenceWriter, "persist_required", unavailable)
            with pytest.raises(ToolError, match="evidence could not be persisted"):
                await client.call_tool("echo", {"text": "test"})
        result = await client.call_tool("echo", {"text": "test"})
        assert result.content[0].text == "echo: test"


async def test_denied_federated_call_raises(patch_identity, monkeypatch) -> None:
    ws = uuid.uuid4()
    monkeypatch.setattr(settings, "GATEWAY_NARROW_TOOLS", {str(ws): ["github__create_issue"]})
    await _seed_mcp_target(ws, "github")
    server = _build_server(ws, {"github": [{"name": "create_issue", "description": "CI", "inputSchema": _OBJ}]})
    patch_identity(
        server, CallerIdentity(workspace_id=str(ws), scope="workspace", authenticated=True, actor="verified-caller")
    )

    class DenyAll(PolicyLayer):
        @property
        def name(self) -> str:
            return "deny-all"

        def evaluate(self, tool: ToolInfo, context: PolicyContext) -> PolicyDecision:
            return PolicyDecision.DENY

    gateway_mw = next(m for m in server.middleware if isinstance(m, GatewayMiddleware))
    gateway_mw._authorizer = GatewayAuthorizer(pipeline=ToolPolicyPipeline(layers=[DenyAll()]))
    async with Client(server) as client:
        with pytest.raises(ToolError):
            await client.call_tool("github__create_issue", {"title": "x"})


async def test_unauthenticated_listing_rejected(monkeypatch) -> None:
    ws = uuid.uuid4()
    server = _build_server(ws, {})
    monkeypatch.setattr(settings, "MCP_AUTH_TYPE", "api_key")
    monkeypatch.setattr(settings, "HECATE_API_KEYS", "")
    from mcp.shared.exceptions import MCPError

    async with Client(server) as client:
        # call_tool errors surface as ToolError; list_tools errors are
        # wrapped into a protocol-level MCPError by the server.
        with pytest.raises((ToolError, MCPError)):
            await client.list_tools()
