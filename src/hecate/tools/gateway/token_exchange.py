"""Gateway-owned OAuth token exchange for explicitly bound REST connectors."""

from __future__ import annotations

import os
import re

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from hecate.tools.gateway.errors import GatewayError

_RFC_ACCESS_TYPE = "urn:ietf:params:oauth:token-type:access_token"


class TokenExchangeConfig(BaseModel):
    """Operator-provisioned credential references for one resource grant."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    endpoint: str
    audience: str = Field(min_length=1)
    scope: str = Field(min_length=1)
    client_id: str = Field(min_length=1)
    client_secret_ref: str = Field(pattern=r"^HECATE_GATEWAY_SECRET_[A-Z0-9_]+$")
    subject_token_ref: str = Field(pattern=r"^HECATE_GATEWAY_SECRET_[A-Z0-9_]+$")


class _TokenResponse(BaseModel):
    access_token: SecretStr
    issued_token_type: str
    token_type: str
    expires_in: int = Field(gt=0, le=300)
    scope: str | None = None


async def exchange_token(config: TokenExchangeConfig) -> SecretStr:
    """Exchange a Gateway-owned subject credential for one short-lived access token."""
    try:
        endpoint = httpx.URL(config.endpoint)
    except httpx.InvalidURL:
        raise GatewayError("Connector token exchange endpoint is invalid") from None
    if endpoint.scheme != "https" or not endpoint.host or endpoint.userinfo or endpoint.query or endpoint.fragment:
        raise GatewayError("Connector token exchange endpoint must use a fixed HTTPS URL")
    client_secret = os.environ.get(config.client_secret_ref)
    subject_token = os.environ.get(config.subject_token_ref)
    if not client_secret or not subject_token:
        raise GatewayError("Connector credential reference is unavailable")

    try:
        async with httpx.AsyncClient(timeout=10, follow_redirects=False, trust_env=False) as client:
            response = await client.post(
                endpoint,
                auth=(config.client_id, client_secret),
                data={
                    "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
                    "subject_token": subject_token,
                    "subject_token_type": _RFC_ACCESS_TYPE,
                    "requested_token_type": _RFC_ACCESS_TYPE,
                    "audience": config.audience,
                    "scope": config.scope,
                },
            )
            response.raise_for_status()
            token = _TokenResponse.model_validate(response.json())
    except (httpx.HTTPError, ValidationError, ValueError):
        raise GatewayError("Connector token exchange failed") from None

    secret = token.access_token.get_secret_value()
    if (
        token.issued_token_type != _RFC_ACCESS_TYPE
        or token.token_type.lower() != "bearer"
        or set((token.scope or config.scope).split()) != set(config.scope.split())
        or not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", secret)
        or secret in {subject_token, client_secret}
    ):
        raise GatewayError("Connector token exchange returned an unusable credential")
    return token.access_token
