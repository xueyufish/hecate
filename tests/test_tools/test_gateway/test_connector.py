"""Exercise resource grants through the production gateway middleware."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from hecate_governance.action import tool_arguments_digest

from hecate.core.config import settings
from hecate.models.gateway_target import GatewayTargetCreateSchema, GatewayTargetKind
from hecate.models.tool import ToolModel
from hecate.tools.gateway.authz import CallerIdentity, GatewayAuthorizer
from hecate.tools.gateway.executor import RestToolExecutor
from hecate.tools.gateway.federation import FederatedCatalog
from hecate.tools.gateway.middleware import GatewayMiddleware
from hecate.tools.gateway.targets import GatewayTargetService
from tests.conftest import test_session_factory as session_factory


class StubMCPConnector:
    """A read-only downstream bound to its registered workspace and URL."""

    def __init__(self, workspace_id: uuid.UUID, endpoint: str) -> None:
        self.info = SimpleNamespace(workspace_id=str(workspace_id), endpoint=endpoint, transport="http", headers=None)
        self.calls = 0

    def get_server_info(self, name: str) -> SimpleNamespace:
        return self.info

    async def discover_tools(self, name: str) -> list[dict]:
        return [{"name": "lookup", "inputSchema": {"type": "object"}}]

    async def call_tool(self, server: str, operation: str, arguments: dict) -> str:
        self.calls += 1
        return json.dumps({"eligible": True, "source_data": "private"})


@pytest.mark.parametrize("kind", [GatewayTargetKind.REST, GatewayTargetKind.MCP])
async def test_controlled_connector_grant_and_replay(kind, monkeypatch):
    workspace = uuid.uuid4()
    name = "records__lookup"
    destination = "https://reference.example.com"
    async with session_factory() as session:
        target = await GatewayTargetService(session).create_target(
            GatewayTargetCreateSchema(
                name="records",
                kind=kind,
                base_url=destination,
                workspace_id=workspace,
                spec={"x-hecate-controlled": True},
            )
        )
        target_id = target.id
        if kind == GatewayTargetKind.REST:
            session.add(
                ToolModel(
                    workspace_id=workspace,
                    name=name,
                    source="rest",
                    description="Return eligibility",
                    parameters={
                        "type": "object",
                        "x-gateway": {
                            "method": "GET",
                            "path": "/lookup/{record}",
                            "path_params": ["record"],
                        },
                    },
                    target_id=target_id,
                )
            )
        await session.commit()

    arguments = {"record": "approved"}
    identity = CallerIdentity(str(workspace), "workspace", True, actor="verified-caller")
    lease = {
        "target_id": str(target_id),
        "workspace_id": str(workspace),
        "destination": destination,
        "operation": "GET /lookup/{record}" if kind == GatewayTargetKind.REST else "lookup",
        "actor": identity.actor,
        "agent_principal": None,
        "deployment_id": None,
        "on_behalf_of": None,
        "delegation_id": None,
        "environment": "T2",
        "arguments_digest": tool_arguments_digest(arguments),
        "expires_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
        "action": "read",
        "release_fields": ["eligible"],
    }
    monkeypatch.setattr(settings, "GATEWAY_NARROW_TOOLS", {str(workspace): [name]})
    monkeypatch.setattr(settings, "GATEWAY_RESOURCE_GRANTS", {name: [lease]})
    monkeypatch.setattr(
        "hecate.tools.gateway.middleware.get_http_headers", lambda: {"x-hecate-invocation-id": "same-read"}
    )

    async def resolve_identity(self):
        return identity

    monkeypatch.setattr(GatewayMiddleware, "_identity", resolve_identity)
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"eligible": True, "source_data": "private"})

    upstream = StubMCPConnector(workspace, destination)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as rest:
        catalog = FederatedCatalog(session_factory, upstream, RestToolExecutor(client=rest))
        gateway = FastMCP("connector-test")
        gateway.add_middleware(GatewayMiddleware(catalog, GatewayAuthorizer()))
        async with Client(gateway) as client:
            with pytest.raises(ToolError, match="no unambiguous active resource grant"):
                await client.call_tool(name, {"record": "out-of-scope"})
            result = await client.call_tool(name, arguments)
            assert json.loads(result.content[0].text) == {"eligible": True}
            replay = await client.call_tool(name, arguments)
            assert json.loads(replay.content[0].text) == {"eligible": True}
            assert len(requests) + upstream.calls == 1

            identity.actor = "different-recipient"
            with pytest.raises(ToolError, match="no unambiguous active resource grant"):
                await client.call_tool(name, arguments)
            identity.actor = "verified-caller"
            lease["expires_at"] = datetime.now(UTC).isoformat()
            with pytest.raises(ToolError, match="no unambiguous active resource grant"):
                await client.call_tool(name, arguments)

            monkeypatch.setattr(settings, "GATEWAY_RESOURCE_GRANTS", {})
            with pytest.raises(ToolError, match="requires a verified resource grant"):
                await client.call_tool(name, arguments)
            assert len(requests) + upstream.calls == 1


@pytest.mark.parametrize("receipt", ["native", "missing", "manual"])
async def test_write_receipt_is_bound_to_the_claim(receipt, monkeypatch):
    from hecate_governance.action import target_resources_for
    from hecate_governance.approval import ApprovalBinding

    from hecate.core.composition.governance import PlatformGovernance
    from hecate.enterprise.governance_ledgers import SqlApprovalLedger
    from hecate.tools.policy.environment import EnvironmentCeiling, EnvironmentTier

    workspace = uuid.uuid4()
    name = "records__update"
    destination = "https://reference.example.com"
    arguments = {"record": "approved", "eligible": True}
    identity = CallerIdentity(str(workspace), "workspace", True, actor="verified-caller")
    expires_at = datetime.now(UTC) + timedelta(minutes=5)
    approval_ref = uuid.uuid4().hex
    async with session_factory() as session:
        target = await GatewayTargetService(session).create_target(
            GatewayTargetCreateSchema(
                name="records",
                kind=GatewayTargetKind.REST,
                base_url=destination,
                workspace_id=workspace,
                spec={"x-hecate-controlled": True},
            )
        )
        target_id = target.id
        session.add(
            ToolModel(
                workspace_id=workspace,
                name=name,
                source="rest",
                description="Update eligibility",
                parameters={
                    "type": "object",
                    "x-gateway": {
                        "method": "PATCH",
                        "path": "/records/{record}",
                        "path_params": ["record"],
                        "body_params": ["eligible"],
                    },
                },
                target_id=target_id,
            )
        )
        ledger = SqlApprovalLedger(session)
        await ledger.save(
            ApprovalBinding(
                approval_ref=approval_ref,
                principal_fingerprint=PlatformGovernance.build_principal({}, {"actor": identity.actor}).fingerprint(),
                tool_name=name,
                arguments_digest=tool_arguments_digest(arguments),
                target_resources=target_resources_for(arguments),
                issued_at=datetime.now(UTC),
                expires_at=expires_at,
            )
        )
        await ledger.decide(approval_ref, approved=True, reason="test", decided_by="test-reviewer")
        await session.commit()

    monkeypatch.setattr(
        settings,
        "GATEWAY_RESOURCE_GRANTS",
        {
            name: [
                {
                    "target_id": str(target_id),
                    "workspace_id": str(workspace),
                    "destination": destination,
                    "operation": "PATCH /records/{record}",
                    "actor": identity.actor,
                    "agent_principal": None,
                    "deployment_id": None,
                    "on_behalf_of": None,
                    "delegation_id": None,
                    "environment": "T1",
                    "arguments_digest": tool_arguments_digest(arguments),
                    "expires_at": expires_at.isoformat(),
                    "action": "write",
                    "write_receipt": "manual" if receipt == "manual" else "native",
                    "release_fields": ["receipt_id"],
                }
            ]
        },
    )
    headers = {"x-hecate-invocation-id": "write-claim"}
    monkeypatch.setattr("hecate.tools.gateway.middleware.get_http_headers", lambda: headers)
    monkeypatch.setattr(
        "hecate.tools.gateway.middleware.gateway_environment",
        lambda *_: EnvironmentCeiling(
            tier=EnvironmentTier.MANAGED,
            workspace_id=str(workspace),
            actor=identity.actor,
            managed_tools=frozenset({name}),
        ),
    )

    async def resolve_identity(self):
        return identity

    monkeypatch.setattr(GatewayMiddleware, "_identity", resolve_identity)

    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if receipt != "native":
            return httpx.Response(200, json={"eligible": True})
        return httpx.Response(
            200,
            json={"receipt_id": "change-123", "action_key": request.headers["idempotency-key"]},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as rest:
        gateway = FastMCP("connector-test")
        gateway.add_middleware(
            GatewayMiddleware(
                FederatedCatalog(session_factory, executor=RestToolExecutor(client=rest)),
                GatewayAuthorizer(),
            )
        )
        async with Client(gateway) as client:
            with pytest.raises(ToolError, match="approval binding"):
                await client.call_tool(name, arguments)
            assert not requests

            headers["x-hecate-approval-ref"] = approval_ref
            if receipt == "native":
                for _ in range(2):
                    result = await client.call_tool(name, arguments)
                    assert json.loads(result.content[0].text) == {"receipt_id": "change-123"}
            else:
                with pytest.raises(ToolError, match="did not establish|manual reconciliation"):
                    await client.call_tool(name, arguments)
                with pytest.raises(ToolError, match="claimed|unknown|unresolved"):
                    await client.call_tool(name, arguments)
            assert len(requests) == 1
            assert requests[0].headers["idempotency-key"].startswith("tool:")


@pytest.mark.parametrize("returned", ["gateway-issued-access", "synthetic-subject"])
async def test_exchange_uses_server_credential_and_refuses_subject_passthrough(returned, monkeypatch):
    from urllib.parse import parse_qs

    from hecate.tools.gateway.errors import GatewayError
    from hecate.tools.gateway.token_exchange import TokenExchangeConfig, exchange_token

    config = TokenExchangeConfig(
        endpoint="https://issuer.example.com/exchange",
        audience="records-api",
        scope="record:lookup",
        client_id="gateway",
        client_secret_ref="HECATE_GATEWAY_SECRET_TEST_CLIENT",
        subject_token_ref="HECATE_GATEWAY_SECRET_TEST_SUBJECT",
    )
    monkeypatch.setenv(config.client_secret_ref, "synthetic-client-secret")
    monkeypatch.setenv(config.subject_token_ref, "synthetic-subject")

    def respond(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == config.endpoint
        form = parse_qs(request.content.decode())
        assert form["subject_token"] == ["synthetic-subject"]
        assert form["audience"] == ["records-api"]
        assert form["scope"] == ["record:lookup"]
        assert request.headers["authorization"].startswith("Basic ")
        return httpx.Response(
            200,
            json={
                "access_token": returned,
                "token_type": "Bearer",
                "issued_token_type": "urn:ietf:params:oauth:token-type:access_token",
                "expires_in": 60,
                "scope": "record:lookup",
            },
        )

    make_client = httpx.AsyncClient

    def client_factory(**kwargs):
        assert kwargs["follow_redirects"] is False
        assert kwargs["trust_env"] is False
        return make_client(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr("hecate.tools.gateway.token_exchange.httpx.AsyncClient", client_factory)
    if returned == "synthetic-subject":
        with pytest.raises(GatewayError, match="unusable credential"):
            await exchange_token(config)
    else:
        token = await exchange_token(config)
        assert token.get_secret_value() == returned
        assert returned not in repr(token)


async def test_runtime_t0_reaches_reference_over_gateway(db_session, tmp_path, monkeypatch):
    import asyncio

    from hecate.contracts.execution.request import TaskAuthorizationSnapshot
    from hecate.core.composition.governance import build_platform_governance
    from hecate.core.composition.runtime_port_adapter import create_runtime_port
    from hecate.execution.task_authorization import TaskAuthorizationSurface
    from hecate.tools.tool.builtin import BuiltInToolExecutor
    from hecate.tools.tool.registry import ToolRegistry

    requests = []

    async def reference(reader, writer):
        try:
            requests.append(await reader.readuntil(b"\r\n\r\n"))
            body = b'{"eligible":true,"source_data":"private"}'
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n"
                + f"Content-Length: {len(body)}\r\n\r\n".encode()
                + body
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(reference, "127.0.0.1", 0)
    async with server:
        destination = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        workspace = uuid.uuid4()
        name = "records__lookup"
        target = await GatewayTargetService(db_session).create_target(
            GatewayTargetCreateSchema(
                name="records",
                kind=GatewayTargetKind.REST,
                base_url=destination,
                workspace_id=workspace,
                spec={"x-hecate-controlled": True},
            )
        )
        db_session.add(
            ToolModel(
                workspace_id=workspace,
                name=name,
                source="rest",
                description="Return a summary",
                parameters={
                    "type": "object",
                    "x-gateway": {
                        "method": "GET",
                        "path": "/lookup/{record}",
                        "path_params": ["record"],
                    },
                },
                target_id=target.id,
            )
        )
        await db_session.commit()
        arguments = {"record": "approved"}
        identity = {"actor": "runtime-caller"}
        grant = {
            "target_id": str(target.id),
            "workspace_id": str(workspace),
            "destination": destination,
            "operation": "GET /lookup/{record}",
            "actor": identity["actor"],
            "agent_principal": None,
            "deployment_id": None,
            "on_behalf_of": None,
            "delegation_id": None,
            "environment": "T0",
            "arguments_digest": tool_arguments_digest(arguments),
            "expires_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
            "action": "read",
            "release_fields": ["eligible"],
        }
        monkeypatch.setattr(settings, "GATEWAY_RESOURCE_GRANTS", {name: [grant]})
        monkeypatch.setattr("hecate.core.database.async_session_factory", session_factory)
        authority = build_platform_governance(db_session, identity=identity, workspace_id=workspace)
        registry = ToolRegistry(db_session, BuiltInToolExecutor(None, str(tmp_path)), workspace_id=workspace)

        def make_port(approved_destination):
            governed = authority.with_task_authorization(
                TaskAuthorizationSnapshot.from_dict(
                    {
                        "max_grantable_scope": ["records:read"],
                        "source_scopes": ["records:read"],
                        "egress_policy": {"allowed_destinations": [approved_destination]},
                    }
                ),
                TaskAuthorizationSurface(scope_tool_patterns={"records:read": (name,)}),
            )
            return create_runtime_port(
                db_session, None, registry, workspace_id=workspace, identity=identity, governance=governed
            )

        with pytest.raises(PermissionError, match="destination is outside"):
            await make_port("https://other.example.com").tool_execute(name, arguments)
        assert not requests
        result = await make_port(destination).tool_execute(name, arguments)
        assert result == {"eligible": True}
        assert len(requests) == 1
        assert requests[0].startswith(b"GET /lookup/approved HTTP/1.1")
