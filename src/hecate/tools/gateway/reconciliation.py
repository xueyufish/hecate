"""Read-only recovery of Gateway actions with a matching native receipt."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from hecate_governance.action import tool_arguments_digest
from hecate_governance.claims import OutcomeUnknownError, identity_matches

from hecate.tools.gateway.connector import ConnectorGrant
from hecate.tools.gateway.errors import GatewayError

if TYPE_CHECKING:
    from hecate.core.composition.governance import PlatformGovernance
    from hecate.enterprise.governance_ledgers import SqlActionClaimLedger


def write_scope(grant: ConnectorGrant) -> str:
    """Bind a write and its receipt outlet to the exact original resource."""
    scope = json.dumps([str(grant.target_id), grant.destination, grant.operation, grant.receipt_lookup])
    return "gw:" + hashlib.sha256(scope.encode()).hexdigest()[:36]


async def reconcile_write(
    governance: PlatformGovernance,
    claims: SqlActionClaimLedger,
    name: str,
    arguments: dict[str, Any],
    context: dict[str, Any],
    scope: str,
    lookup: Callable[[str], Awaitable[dict[str, Any]]],
) -> Any:
    """Resolve a pending claim only after a verified lookup and a fresh policy check."""
    key = governance._claim_key(name, arguments, context)
    record = await claims.resolve(key)
    if (
        record is None
        or record.side_effect_class != scope
        or not identity_matches(
            record, name, tool_arguments_digest(arguments), governance.claim_principal(context).fingerprint()
        )
    ):
        raise GatewayError("Reconciliation requires a matching dispatched action")
    if not record.completed:
        action_context = {**context, "invocation_id": key}
        verdict = await governance.preflight(name, arguments, action_context)
        if not verdict.allowed:
            raise GatewayError(verdict.reason)
        receipt = await lookup(key)
        verdict = await governance.preflight(name, arguments, action_context, receipt_only=True)
        if not verdict.allowed:
            raise GatewayError(verdict.reason)
        await governance.finish_claim(key, succeeded=True, result=receipt)
    replayed, result = await governance.completed_result(name, arguments, context)
    if not replayed:
        raise OutcomeUnknownError("claimed action does not have a verifiable receipt")
    return result
