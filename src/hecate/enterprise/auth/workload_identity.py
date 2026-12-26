"""Trusted enterprise workload identity verification through IdP introspection."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit
from uuid import UUID

import httpx

from hecate.core.config import settings


class WorkloadIdentityError(ValueError):
    """The enterprise source cannot attest the requested workload binding."""


@dataclass(frozen=True, slots=True)
class WorkloadAttestation:
    """Fresh, tenant-scoped workload facts from a configured authority."""

    issuer: str
    subject: str
    organization_id: UUID
    workspace_id: UUID
    agent_id: UUID
    valid_until: datetime


async def verify_workload_identity(
    token: str, *, organization_id: UUID, workspace_id: UUID, agent_id: UUID
) -> WorkloadAttestation:
    """Authenticate to the configured IdP and validate workload and destination."""
    source = settings.AGENT_IDENTITY_PROVIDERS.get(organization_id)
    if source is None or urlsplit(source.issuer).scheme != "https" or source.introspection_url.scheme != "https":
        raise WorkloadIdentityError("workload_source_untrusted")

    # Use the configured endpoint only. Redirects could disclose credentials.
    try:
        async with httpx.AsyncClient(timeout=5, follow_redirects=False) as client:
            response = await client.post(
                str(source.introspection_url),
                data={"token": token},
                auth=(source.client_id, source.client_secret.get_secret_value()),
            )
            response.raise_for_status()
            claims = response.json()
    except (httpx.HTTPError, ValueError):
        raise WorkloadIdentityError("workload_source_unavailable") from None

    if not isinstance(claims, dict):
        raise WorkloadIdentityError("workload_claims_invalid")
    issuer = source.issuer
    subject = claims.get("sub")
    audience = claims.get("aud")
    expiration = claims.get("exp")
    if (
        claims.get("active") is not True
        or claims.get("iss") != issuer
        or not isinstance(subject, str)
        or not 0 < len(subject) <= 500
        or len(issuer) > 255
        or claims.get("identity_type") != "workload"
        or not (audience == source.audience or isinstance(audience, list) and source.audience in audience)
        or type(expiration) is not int
    ):
        raise WorkloadIdentityError("workload_claims_invalid")

    binding = source.subjects.get(subject)
    if binding is None or binding.workspace_id != workspace_id or binding.agent_id != agent_id:
        raise WorkloadIdentityError("workload_binding_untrusted")

    observed_at = datetime.now(UTC)
    try:
        expires_at = datetime.fromtimestamp(expiration, UTC)
    except (ValueError, OverflowError, OSError):
        raise WorkloadIdentityError("workload_claims_invalid") from None
    if expires_at <= observed_at:
        raise WorkloadIdentityError("workload_evidence_expired")
    return WorkloadAttestation(
        issuer,
        subject,
        organization_id,
        workspace_id,
        agent_id,
        min(expires_at, observed_at + timedelta(seconds=settings.AGENT_IDENTITY_MAX_AGE_SECONDS)),
    )
