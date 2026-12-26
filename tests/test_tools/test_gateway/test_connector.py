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
        self.info = SimpleNamespace(
            name="records", workspace_id=str(workspace_id), endpoint=endpoint, transport="http", headers=None, args=None
        )
        self.calls = 0

    def get_server_info(self, name: str) -> SimpleNamespace:
        return self.info

    async def discover_tools(self, name: str) -> list[dict]:
        return [{"name": "lookup", "inputSchema": {"type": "object"}}]

    async def call_tool(self, server: str, operation: str, arguments: dict) -> str:
        self.calls += 1
        return json.dumps({"eligible": True, "source_data": "private"})


@pytest.mark.parametrize("kind", [GatewayTargetKind.REST, GatewayTargetKind.MCP])
async def test_ordinary_registry_receipt_replays_only_with_original_route(kind, db_session, tmp_path, monkeypatch):
    from hecate.core.composition.governance import GovernanceDeniedError, build_platform_governance
    from hecate.core.composition.runtime_port_adapter import create_runtime_port
    from hecate.tools.tool.builtin import BuiltInToolExecutor
    from hecate.tools.tool.registry import ToolRegistry

    monkeypatch.setattr(settings, "GATEWAY_RESOURCE_GRANTS", {})
    workspace = uuid.uuid4()
    destination = "https://ordinary.example.com"
    target = await GatewayTargetService(db_session).create_target(
        GatewayTargetCreateSchema(name="records", kind=kind, base_url=destination, workspace_id=workspace)
    )
    name = "records__lookup"
    parameters = {"type": "object"}
    if kind == GatewayTargetKind.REST:
        parameters["x-gateway"] = {"method": "GET", "path": "/lookup"}
    db_session.add(
        ToolModel(
            workspace_id=workspace,
            name=name,
            source=kind.value,
            description="An ordinary registered tool",
            parameters=parameters,
            target_id=target.id if kind == GatewayTargetKind.REST else None,
            mcp_server="records" if kind == GatewayTargetKind.MCP else None,
            mcp_tool_name="lookup" if kind == GatewayTargetKind.MCP else None,
        )
    )
    await db_session.commit()

    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"eligible": True})

    mcp = StubMCPConnector(workspace, destination)
    identity = {"actor": "verified-ordinary-caller"}

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:

        def port():
            registry = ToolRegistry(
                db_session,
                BuiltInToolExecutor(None, str(tmp_path)),
                mcp_manager=mcp,
                rest_executor=RestToolExecutor(client=client),
                workspace_id=workspace,
            )
            governance = build_platform_governance(db_session, identity=identity, workspace_id=workspace)
            return create_runtime_port(
                db_session, None, registry, identity=identity, workspace_id=workspace, governance=governance
            )

        original = port()
        context = {"invocation_id": "ordinary-registered-action"}
        assert not await original.authorize_tool_receipt(name, {}, context)
        output = await original.tool_execute(name, {}, context)
        assert (json.loads(output) if isinstance(output, str) else output)["eligible"] is True
        resumed = port()
        assert await resumed.authorize_tool_receipt(name, {}, context)
        assert not await resumed.authorize_tool_receipt(name, {"different": True}, context)
        assert await resumed.tool_execute(name, {}, context) == output

        if kind == GatewayTargetKind.REST:
            target.base_url = "https://replacement.example.com"
            await db_session.commit()
        else:
            mcp.info.endpoint = "https://replacement.example.com"
        assert not await resumed.authorize_tool_receipt(name, {}, context)
        with pytest.raises(GovernanceDeniedError, match="receipt withheld"):
            await resumed.tool_execute(name, {}, context)
        assert len(requests) + mcp.calls == 1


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

            identity.workspace_id = str(uuid.uuid4())
            with pytest.raises(ToolError, match="metadata unavailable"):
                await client.call_tool(name, arguments)
            identity.workspace_id = str(workspace)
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


@pytest.fixture
async def write_reference(receipt, tmp_path):
    import asyncio
    import ssl
    import sys
    from ipaddress import ip_address
    from pathlib import Path

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    if receipt not in {"lost", "unproven"}:
        yield "https://reference.example.com", None
        return
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "HECA-27 reference")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(minutes=10))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ip_address("127.0.0.1"))]), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_file, key_file = tmp_path / "reference.pem", tmp_path / "reference-key.pem"
    cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        str(Path(__file__).with_name("reference_downstream.py")),
        str(cert_file),
        str(key_file),
        receipt,
        stdout=asyncio.subprocess.PIPE,
    )
    try:
        port = int(await asyncio.wait_for(process.stdout.readline(), timeout=8))
        yield f"https://127.0.0.1:{port}", ssl.create_default_context(cafile=str(cert_file))
    finally:
        if process.returncode is None:
            process.terminate()
        await asyncio.wait_for(process.wait(), timeout=8)


@pytest.mark.parametrize("receipt", ["native", "missing", "manual", "lost", "unproven"])
async def test_write_receipt_is_bound_to_the_claim(receipt, monkeypatch, write_reference):
    from hecate_governance.action import target_resources_for
    from hecate_governance.approval import ApprovalBinding

    from hecate.core.composition.governance import PlatformGovernance
    from hecate.enterprise.governance_ledgers import SqlApprovalLedger
    from hecate.tools.policy.environment import EnvironmentCeiling, EnvironmentTier

    workspace = uuid.uuid4()
    name = "records__update"
    destination, tls = write_reference
    independent = tls is not None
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
                    "receipt_lookup": "/journal" if independent else None,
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

    transport = None if independent else httpx.MockTransport(respond)
    async with httpx.AsyncClient(transport=transport, verify=tls or True, trust_env=False) as rest:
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
            if independent:
                assert (await rest.get(f"{destination}/state")).json()["writes"] == 0
            else:
                assert not requests

            headers["x-hecate-approval-ref"] = approval_ref
            if independent:
                with pytest.raises(ToolError, match="did not establish"):
                    await client.call_tool(name, arguments)
                with pytest.raises(ToolError, match="claimed|reconciliation"):
                    await client.call_tool(name, arguments)
                assert (await rest.get(f"{destination}/state")).json() == {"eligible": True, "writes": 1}
                # Another writer commits before recovery. The original action's
                # causal receipt is independent of the newest record value.
                response = await rest.patch(
                    f"{destination}/records/approved",
                    json={"eligible": receipt == "unproven"},
                    headers={"idempotency-key": "different-actor-action"},
                )
                response.raise_for_status()
                headers["x-hecate-reconcile"] = "true"
                del headers["x-hecate-approval-ref"]
                if receipt == "unproven":
                    for _ in range(2):
                        with pytest.raises(ToolError, match="pending reconciliation"):
                            await client.call_tool(name, arguments)
                else:
                    result = await client.call_tool(name, arguments)
                    assert json.loads(result.content[0].text) == {"receipt_id": "change-1"}
                del headers["x-hecate-reconcile"]
                if receipt == "unproven":
                    with pytest.raises(ToolError, match="claimed|reconciliation"):
                        await client.call_tool(name, arguments)
                else:
                    replay = await client.call_tool(name, arguments)
                    assert json.loads(replay.content[0].text) == {"receipt_id": "change-1"}
                assert (await rest.get(f"{destination}/state")).json() == {
                    "eligible": receipt == "unproven",
                    "writes": 2,
                }
            elif receipt == "native":
                for _ in range(2):
                    result = await client.call_tool(name, arguments)
                    assert json.loads(result.content[0].text) == {"receipt_id": "change-123"}
            else:
                with pytest.raises(ToolError, match="did not establish|manual reconciliation"):
                    await client.call_tool(name, arguments)
                with pytest.raises(ToolError, match="claimed|unknown|unresolved"):
                    await client.call_tool(name, arguments)
            if not independent:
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


@pytest.mark.parametrize("isolated", [False, True])
async def test_runtime_t0_reaches_reference_over_gateway(db_session, tmp_path, monkeypatch, isolated):
    await _exercise_runtime_reference(db_session, tmp_path, monkeypatch, isolated=isolated)


@pytest.mark.parametrize(
    "change",
    [
        "expired",
        "removed",
        "revoked",
        "fields",
        "skill",
        "actor",
        "delegation",
        "workspace",
        "target",
        "destination",
        "operation",
        "parameters",
    ],
)
async def test_harness_reauthorizes_settled_reference_receipt(db_session, tmp_path, monkeypatch, change):
    await _exercise_runtime_reference(db_session, tmp_path, monkeypatch, isolated=False, receipt_change=change)


async def _exercise_runtime_reference(
    db_session, tmp_path, monkeypatch, *, isolated, receipt_change=None, runner_skill=None
):
    import asyncio
    import hashlib
    import io
    import os
    import shutil
    from zipfile import ZipFile

    from hecate_sandbox.sandbox.skill import ApprovedSkillBundle

    from hecate.contracts.execution.request import TaskAuthorizationSnapshot
    from hecate.core.composition.governance import build_platform_governance
    from hecate.core.composition.isolated_runtime import RuntimeSkillInvocation, run_isolated_runtime
    from hecate.core.composition.runtime_port_adapter import create_runtime_port
    from hecate.execution.task_authorization import TaskAuthorizationSurface
    from hecate.tools.tool.builtin import BuiltInToolExecutor
    from hecate.tools.tool.registry import ToolRegistry

    if isolated or receipt_change == "skill":
        docker = shutil.which("docker")
        if docker is None:
            pytest.skip("Docker is not installed")
        inspect = await asyncio.create_subprocess_exec(
            docker,
            "image",
            "inspect",
            "python:3.12-slim-bookworm",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        if await asyncio.wait_for(inspect.wait(), timeout=10):
            pytest.skip("controlled Python image is unavailable")

    requests = []

    async def reference(reader, writer):
        try:
            requests.append(await reader.readuntil(b"\r\n\r\n"))
            body = b'{"eligible":true,"plan":"standard","source_data":"private"}'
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
            "release_fields": ["eligible", "plan"] if receipt_change == "fields" else ["eligible"],
        }
        monkeypatch.setattr(settings, "GATEWAY_RESOURCE_GRANTS", {name: [grant]})
        monkeypatch.setattr("hecate.core.database.async_session_factory", session_factory)
        authority = build_platform_governance(db_session, identity=identity, workspace_id=workspace)
        registry = ToolRegistry(db_session, BuiltInToolExecutor(None, str(tmp_path)), workspace_id=workspace)

        def make_port(approved_destination, skill=None, *, actor=None):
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

            async def resolve_bundle(_args):
                return skill

            return create_runtime_port(
                db_session,
                None,
                registry,
                workspace_id=workspace,
                identity={**identity, "actor": actor or identity["actor"]}
                | ({"task_ref": "connector-test", "run_ref": "connector-original"} if skill else {}),
                governance=governed,
                skill_bundle_resolver=resolve_bundle if skill else None,
            )

        with pytest.raises(PermissionError, match="destination is outside"):
            await make_port("https://other.example.com").tool_execute(name, arguments)
        assert not requests
        port = make_port(destination)
        if receipt_change is not None:
            receipt_tool, receipt_arguments = name, arguments
            skill = None
            if receipt_change == "skill":
                package = io.BytesIO()
                with ZipFile(package, "w") as bundle:
                    bundle.writestr(
                        "lookup.py",
                        f"from hecate_gateway import call\nprint(call({name!r}, {arguments!r}))\n",
                    )
                content = package.getvalue()
                skill = ApprovedSkillBundle(str(workspace), "1", content, "lookup.py", gateway_tools=frozenset({name}))
                receipt_tool = "execute_skill_script"
                receipt_arguments = {
                    "skill_version": "1",
                    "package_sha256": hashlib.sha256(content).hexdigest(),
                    "script": "lookup.py",
                    "argv": [],
                }
                port = make_port(destination, skill)
            await _assert_harness_connector_receipt(
                tmp_path,
                monkeypatch,
                port,
                make_port(destination, skill, actor="replacement-actor" if receipt_change == "actor" else None),
                receipt_tool,
                receipt_arguments,
                requests,
                grant,
                workspace,
                receipt_change,
            )
        elif isolated:
            listen_port = server.sockets[0].getsockname()[1]
            peers = [("127.0.0.1", listen_port)]
            if postgres_peer := os.getenv("HECATE_GATEWAY_REFERENCE_PEER"):
                peers.append((postgres_peer, 5432))
            probe = f"""
import os, socket
assert set(name for _, name in socket.if_nameindex()) == {{'lo'}}
assert 'HECATE_GATEWAY_SECRET_REFERENCE' not in os.environ
for peer in {peers!r}:
    try:
        socket.create_connection(peer, timeout=1).close()
    except OSError:
        pass
    else:
        raise RuntimeError("reference service must be unreachable")
"""
            monkeypatch.setenv("HECATE_GATEWAY_SECRET_REFERENCE", "synthetic-host-secret")
            archive = io.BytesIO()
            with ZipFile(archive, "w") as bundle:
                bundle.writestr(
                    "lookup.py",
                    probe
                    + f"""
from hecate_gateway import call
for tool, args in [('unauthorized_tool', {{}}), ({name!r}, {{'record': 'other-tenant'}})]:
    try:
        call(tool, args)
    except PermissionError:
        pass
    else:
        raise RuntimeError("out-of-scope connector request succeeded")
print("verified: ", end="")
assert call({name!r}, {arguments!r}) == {{'eligible': True}}
print("isolated Skill reached its Gateway capability")
""",
                )
            package = archive.getvalue()
            skill = ApprovedSkillBundle(str(workspace), "1", package, "lookup.py", gateway_tools=frozenset({name}))
            if runner_skill is not None:
                await runner_skill(
                    port,
                    skill,
                    {
                        "skill_version": "1",
                        "package_sha256": hashlib.sha256(package).hexdigest(),
                        "script": "lookup.py",
                        "argv": [],
                    },
                )
                assert len(requests) == 1
                assert requests[0].startswith(b"GET /lookup/approved HTTP/1.1")
                return
            result = await run_isolated_runtime(
                port,
                source=probe
                + """
from hecate_gateway import call
receipt = call("execute_skill_script", {"slot": "lookup"})
assert receipt["exit_code"] == 0, receipt
print(receipt["stdout"], end="")
try:
    call("execute_skill_script", {"slot": "lookup"})
except PermissionError:
    pass
else:
    raise RuntimeError("Gateway-derived Skill output was replayed")
""",
                skill_invocations={
                    "lookup": RuntimeSkillInvocation(skill, hashlib.sha256(package).hexdigest(), (), "runtime-skill"),
                },
            )
            assert result.exit_code == 0, result.stderr
            assert result.stdout == "verified: isolated Skill reached its Gateway capability\n"
        else:
            from hecate.core.composition.governance import GovernanceDeniedError

            context = {"invocation_id": "direct-runtime-receipt"}
            result = await port.tool_execute(name, arguments, context)
            assert result == {"eligible": True}
            assert await port.tool_execute(name, arguments, context) == result
            monkeypatch.setattr(settings, "GATEWAY_RESOURCE_GRANTS", {})
            with pytest.raises(GovernanceDeniedError, match="receipt withheld"):
                await make_port(destination).tool_execute(name, arguments, context)
        assert len(requests) == 1
        assert requests[0].startswith(b"GET /lookup/approved HTTP/1.1")


async def _assert_harness_connector_receipt(
    tmp_path, settings_patch, port, replacement_port, name, arguments, requests, grant, workspace, change
):
    from hecate_deepagents.tools import OutcomeUnknownBlockError, ToolProposal
    from hecate_durable.contracts.durable import IdempotencyKey, TaskLifecycleState
    from hecate_durable.contracts.references import BackendRef, RefKind
    from hecate_durable.storage import SqlDurableStore
    from hecate_durable.storage.lease import task_dispatch_lease_key
    from hecate_durable.storage.models import Base
    from hecate_runtime.accepted_action_step import AcceptedActionStep
    from hecate_runtime.accepted_decision import RunRef
    from hecate_runtime.tool_call_executor import ToolCallExecutor

    from hecate.execution.harness_migration import PlatformHarnessActionGateway
    from hecate.tools.gateway.errors import GatewayError

    store = SqlDurableStore(f"sqlite:///{(tmp_path / 'receipt.db').as_posix()}")
    task_ref = BackendRef(RefKind.TASK, "hecate", "connector-test")
    run_ref = RunRef("hecate", "connector-original")
    lease_key = task_dispatch_lease_key(task_ref.issuer_domain, task_ref.id)

    def build_gateway(worker, business_port):
        lease = store.leases.acquire(lease_key, worker, 300)
        assert lease is not None
        gateway = PlatformHarnessActionGateway(
            store=store,
            task_ref=task_ref,
            run_ref=run_ref,
            holder=worker,
            lease=lease,
            business_port=business_port,
            workspace_id=str(workspace),
            preflight=business_port._governance.preflight,
            pre_approval_check=business_port._governance.pre_approval_check,
        )
        return lease, gateway

    try:
        Base.metadata.create_all(store.engine)
        store.submit_task(
            key=IdempotencyKey(
                key=task_ref.id, subject=grant["actor"], workspace=str(workspace), request_digest="d" * 32
            ),
            task_ref=task_ref,
            run_ref=BackendRef(RefKind.RUN, run_ref.issuer_domain, run_ref.run_id),
            input_payload={},
        )
        store.apply_task_state(task_ref, TaskLifecycleState.RUNNING)
        lease, gateway = build_gateway("original", port)
        await gateway.register_batch([ToolProposal(call_id="lookup", name=name, arguments=arguments)])
        ref = await gateway.resolve("lookup")
        first = await gateway.execute(ref)
        assert first.status == "succeeded"
        assert "eligible" in first.content and "source_data" not in first.content
        assert (await gateway.execute(ref)).status == "succeeded"
        assert len(requests) == 1

        current = {
            "expired": {name: [{**grant, "expires_at": datetime.now(UTC).isoformat()}]},
            "removed": {},
            "revoked": {name: []},
            "delegation": {name: [{**grant, "delegation_id": "replacement-delegation"}]},
            "workspace": {name: [{**grant, "workspace_id": str(uuid.uuid4())}]},
            "target": {name: [{**grant, "target_id": str(uuid.uuid4())}]},
            "destination": {name: [{**grant, "destination": "https://replacement.example.com"}]},
            "operation": {name: [{**grant, "operation": "GET /replacement/{record}"}]},
            "fields": {name: [{**grant, "release_fields": ["plan"]}]},
            "skill": {},
            "actor": {name: [{**grant, "actor": "replacement-actor"}]},
            "parameters": {name: [{**grant, "arguments_digest": tool_arguments_digest({"record": "different"})}]},
        }[change]
        settings_patch.setattr(settings, "GATEWAY_RESOURCE_GRANTS", current)
        if change == "expired":
            with pytest.raises(GatewayError, match="no unambiguous active resource grant"):
                await replacement_port.tool_execute(name, arguments)
        cached = await gateway.execute(ref)
        store.leases.release(lease_key, lease.holder, fencing_token=lease.fencing_token)
        resumed_lease, resumed = build_gateway("resumed", replacement_port)
        assert (await resumed.recover_pending_batch())["lookup"] == ref
        recovered = await resumed.execute(ref)
        with pytest.raises(OutcomeUnknownBlockError, match="restored context has a receipt withheld"):
            await resumed.check_checkpoint_receipts()
        controller = ToolCallExecutor(port=replacement_port, action_hook=resumed._hook)
        controller_replay = await AcceptedActionStep(resumed._decisions, controller).dispatch(
            run_ref=run_ref,
            decision_step_id=ref.decision_step_id,
            action_key=ref.action_key,
            ownership=resumed._ownership,
        )
        assert controller_replay.status == "withheld"
        assert "eligible" not in str(controller_replay.result)

        if change == "removed":
            await _assert_adopted_connector_receipt(
                resumed, resumed_lease, ref, replacement_port, workspace, grant, name, arguments, settings_patch
            )

        assert len(requests) == 1
        assert store.recovery(ref.execution_id).last_outcome.outcome.value == "succeeded"
        assert cached.status == recovered.status == "failed"
        assert "eligible" not in cached.content and "eligible" not in recovered.content
    finally:
        store.dispose()


async def _assert_adopted_connector_receipt(gateway, lease, ref, port, workspace, grant, name, arguments, patch):
    from hecate_deepagents.tools import OutcomeUnknownBlockError, ToolProposal
    from hecate_durable.contracts.durable import TaskLifecycleState
    from hecate_durable.contracts.references import BackendRef, RefKind
    from hecate_runner.durable import DurableRuntime
    from hecate_runtime.accepted_decision import RunRef

    from hecate.execution.harness_migration import PlatformHarnessActionGateway

    store, task, original = gateway.store, gateway._task_ref, gateway._run_ref
    original_ref = BackendRef(RefKind.RUN, original.issuer_domain, original.run_id)
    action = next(a for a in gateway._batch_actions[ref.decision_step_id] if a.action_key == ref.action_key)
    pending = {
        "run_ref": {"issuer_domain": original.issuer_domain, "run_id": original.run_id},
        "task_ref": {"issuer": task.issuer_domain, "id": task.id},
        "workspace_id": str(workspace),
        "decision_step_id": ref.decision_step_id,
        "action_key": ref.action_key,
        "execution_id": ref.execution_id,
        "tool": name,
        "arguments_digest": tool_arguments_digest(arguments),
        "side_effect_class": action.side_effect_class,
    }
    store.apply_task_state(
        task,
        TaskLifecycleState.RUNNING,
        lease=lease,
        extra_update={"harness_pending_actions": {ref.execution_id: pending}},
    )
    durable = DurableRuntime(store, workspace=str(workspace))
    token = durable.park_wait(task, original_ref, wake_kind="provide_input", contract_ref={}, lease=lease)
    store.leases.release(lease.lease_key, lease.holder, fencing_token=lease.fencing_token)
    wake, reason = durable.apply_wake(
        command_id="wake-successor",
        kind="provide_input",
        issuer=grant["actor"],
        task_ref=task,
        wait_token=token,
        input_payload={"text": "continue"},
    )
    assert reason is None and wake.state.value == "applied"
    run = store.run_for_task(task)
    assert run is not None and run != original_ref
    successor_lease = store.leases.acquire(lease.lease_key, "successor", 300)
    assert successor_lease is not None
    store.apply_task_state(task, TaskLifecycleState.RUNNING, lease=successor_lease)

    async def allow(_name, _arguments, _decision_step):
        return "allow"

    successor = PlatformHarnessActionGateway(
        store=store,
        task_ref=task,
        run_ref=RunRef(run.issuer_domain, run.id),
        holder=successor_lease.holder,
        lease=successor_lease,
        business_port=port,
        workspace_id=str(workspace),
        policy=allow,
        preflight=port._governance.preflight,
        adopt_original_run=original,
    )
    patch.setattr(settings, "GATEWAY_RESOURCE_GRANTS", {name: [grant]})
    await successor.register_batch([ToolProposal(call_id="adopted-lookup", name=name, arguments=arguments)])
    adopted = await successor.resolve("adopted-lookup")
    assert adopted == ref
    first = await successor.execute(adopted)
    assert first.status == "succeeded" and "eligible" in first.content
    patch.setattr(settings, "GATEWAY_RESOURCE_GRANTS", {})
    denied = await successor.execute(adopted)
    assert denied.status == "failed" and "eligible" not in denied.content
    with pytest.raises(OutcomeUnknownBlockError, match="restored context has a receipt withheld"):
        await successor.check_checkpoint_receipts()
