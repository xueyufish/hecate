"""Integration tests for the protected PostgreSQL Gateway outlet."""

from __future__ import annotations

import json
import os
import uuid
from datetime import UTC, datetime, timedelta

import asyncpg
import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from hecate_governance.action import tool_arguments_digest

from hecate.core.config import settings
from hecate.models.gateway_target import GatewayTargetCreateSchema, GatewayTargetKind
from hecate.models.tool import ToolModel
from hecate.tools.gateway.authz import CallerIdentity, GatewayAuthorizer
from hecate.tools.gateway.federation import FederatedCatalog
from hecate.tools.gateway.middleware import GatewayMiddleware
from hecate.tools.gateway.targets import GatewayTargetService
from tests.conftest import test_session_factory as session_factory


async def test_real_postgresql_releases_only_the_current_tenant(db_session, monkeypatch):
    destination = os.getenv("HECATE_GATEWAY_REFERENCE_DATABASE")
    admin_dsn = os.getenv("HECATE_GATEWAY_REFERENCE_ADMIN_DSN")
    if not destination or not admin_dsn or not os.getenv("HECATE_GATEWAY_SECRET_REFERENCE_READER"):
        pytest.skip("independent PostgreSQL reference service is not configured")

    workspace, other_workspace = uuid.uuid4(), uuid.uuid4()
    name = "data__eligible"
    arguments = {"record": "shared-record-id"}
    table = f"reference_record_{uuid.uuid4().hex}"
    admin = await asyncpg.connect(admin_dsn, timeout=5, command_timeout=5)
    try:
        await admin.execute(f"""
            CREATE TABLE {table}(workspace uuid, id text, eligible boolean, internal text);
            ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;
            ALTER TABLE {table} FORCE ROW LEVEL SECURITY;
            CREATE POLICY tenant ON {table}
                USING (workspace = current_setting('hecate.workspace_id', true)::uuid);
            GRANT SELECT ON {table} TO hecate_reference_reader;
        """)
        await admin.executemany(
            f"INSERT INTO {table} VALUES ($1, $2, $3, $4)",  # noqa: S608 - generated UUID identifier
            [
                (workspace, arguments["record"], True, "private"),
                (other_workspace, arguments["record"], False, "foreign"),
            ],
        )
    finally:
        await admin.close()

    target = await GatewayTargetService(db_session).create_target(
        GatewayTargetCreateSchema(
            name="data",
            kind=GatewayTargetKind.REST,
            base_url=destination,
            workspace_id=workspace,
            spec={"x-hecate-controlled": True, "x-hecate-database": True},
        )
    )
    db_session.add(
        ToolModel(
            workspace_id=workspace,
            name=name,
            source="rest",
            description="Scoped eligibility lookup",
            parameters={
                "type": "object",
                "x-gateway": {"method": "GET", "path": "/eligibility", "query_params": ["record"]},
            },
            target_id=target.id,
        )
    )
    await db_session.commit()
    identity = CallerIdentity(str(workspace), "workspace", True, actor="verified-caller")
    grant = {
        "target_id": str(target.id),
        "workspace_id": str(workspace),
        "destination": destination,
        "operation": "GET /eligibility",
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
        "database": {
            "statement": (
                f"SELECT eligible, internal FROM {table} "  # noqa: S608 - generated UUID identifier
                "WHERE id = $2 AND $1::text = current_setting('hecate.workspace_id')"
            ),
            "parameters": ["record"],
            "role": "hecate_reference_reader",
            "password_ref": "HECATE_GATEWAY_SECRET_REFERENCE_READER",
            "verify_tls": False,
        },
    }
    monkeypatch.setattr(settings, "GATEWAY_RESOURCE_GRANTS", {name: [grant]})
    monkeypatch.setattr(settings, "GATEWAY_NARROW_TOOLS", {str(workspace): [name], str(other_workspace): [name]})

    async def resolve_identity(self):
        return identity

    monkeypatch.setattr(GatewayMiddleware, "_identity", resolve_identity)
    gateway = FastMCP("database-test")
    gateway.add_middleware(GatewayMiddleware(FederatedCatalog(session_factory), GatewayAuthorizer()))
    async with Client(gateway) as client:
        receipt = await client.call_tool(name, arguments)
        assert json.loads(receipt.content[0].text) == {"eligible": True}

        identity.workspace_id = str(other_workspace)
        with pytest.raises(ToolError, match="metadata unavailable"):
            await client.call_tool(name, arguments)

        identity.workspace_id = str(workspace)
        with pytest.raises(ToolError, match="no unambiguous active resource grant"):
            await client.call_tool(name, {"record": "foreign-only"})
