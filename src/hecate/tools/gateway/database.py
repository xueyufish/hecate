"""Fixed, read-only PostgreSQL queries behind a Gateway resource grant."""

from __future__ import annotations

import asyncio
import os
import re
from ipaddress import ip_address
from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator

from hecate.tools.gateway.errors import GatewayError


class DatabaseReadConfig(BaseModel):
    """Operator-owned query and credential reference for one approved operation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    statement: str = Field(min_length=1, max_length=16384)
    parameters: tuple[str, ...]
    role: str = Field(min_length=1)
    password_ref: str = Field(pattern=r"^HECATE_GATEWAY_SECRET_[A-Z0-9_]+$")
    verify_tls: bool = True

    @field_validator("statement")
    @classmethod
    def select_only(cls, statement: str) -> str:
        """Keep the connector surface read-only before reaching PostgreSQL."""
        if not re.match(r"\s*SELECT\s", statement, re.IGNORECASE) or ";" in statement:
            raise ValueError("database operation requires a single SELECT statement")
        return statement


def database_endpoint(destination: str) -> tuple[str, int, str]:
    """Parse a pinned TCP PostgreSQL endpoint that contains no credentials or options."""
    try:
        url = urlsplit(destination)
        if (
            url.scheme != "postgresql"
            or not url.hostname
            or url.username is not None
            or url.password is not None
            or url.query
            or url.fragment
            or not re.fullmatch(r"/[A-Za-z0-9_][A-Za-z0-9_-]*", url.path)
        ):
            raise ValueError
        return url.hostname, url.port or 5432, url.path[1:]
    except ValueError:
        raise GatewayError("Invalid controlled PostgreSQL destination") from None


async def execute_database_read(
    config: DatabaseReadConfig, *, destination: str, workspace_id: str, arguments: dict[str, Any]
) -> dict[str, Any]:
    """Execute a parameterized query under a fresh least-privilege, read-only connection.

    The first bound parameter is always the verified workspace. Remaining
    parameters arrive in the order declared by the server-side configuration.
    """
    import asyncpg

    host, port, database = database_endpoint(destination)
    if not config.verify_tls:
        try:
            local = ip_address(host).is_loopback
        except ValueError:
            local = False
        if not local:
            raise GatewayError("Controlled PostgreSQL requires verified TLS")
    if len(config.parameters) != len(set(config.parameters)) or arguments.keys() != set(config.parameters):
        raise GatewayError("Database arguments do not match the registered projection")
    values = [arguments[key] for key in config.parameters]
    if any(value is not None and type(value) not in (str, int, float, bool) for value in values):
        raise GatewayError("Database arguments must be scalar values")
    password = os.environ.get(config.password_ref)
    if not password:
        raise GatewayError("Database credential reference is unavailable")
    try:
        async with asyncio.timeout(8):
            connection = await asyncpg.connect(
                host=host,
                port=port,
                database=database,
                user=config.role,
                password=password,
                ssl="verify-full" if config.verify_tls else False,
                timeout=5,
                command_timeout=3,
            )
            try:
                async with connection.transaction(readonly=True):
                    elevated = await connection.fetchval(
                        "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"
                    )
                    if elevated is not False:
                        raise GatewayError("Database connector requires a restricted role")
                    await connection.fetchval("SELECT set_config('hecate.workspace_id', $1, true)", workspace_id)
                    row = await connection.fetchrow(config.statement, workspace_id, *values)
                    if row is None:
                        raise GatewayError("Database operation returned no visible result")
                    return dict(row)
            finally:
                await connection.close(timeout=2)
    except (OSError, TimeoutError, asyncpg.PostgresError, asyncpg.InterfaceError):
        raise GatewayError("Controlled PostgreSQL read failed") from None
