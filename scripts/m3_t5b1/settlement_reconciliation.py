"""List workspace reservations that need manual quota reconciliation."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
import uuid
from collections.abc import AsyncIterator

from sqlalchemy import and_, or_, select, text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from hecate.core.database import async_postgresql_url
from hecate.models.quota import QuotaReservationModel, QuotaSettlementTarget


async def reconciliation_rows(conn: AsyncConnection, workspace_id: uuid.UUID) -> AsyncIterator[dict[str, str]]:
    """Yield pseudonymous references for legacy, reset and released-but-held rows.

    Settled rows without a trusted usage target, rows whose target was reset,
    and unsettled rows that still say both released and held (written before
    the hold invariant and not attributable to one attempt) all need an
    operator; the ledger keeps their budget held until one resolves them.
    """
    stmt = (
        select(
            QuotaReservationModel.id,
            QuotaReservationModel.settlement_target,
            QuotaReservationModel.released,
        )
        .where(
            QuotaReservationModel.scope == "workspace",
            QuotaReservationModel.scope_id == workspace_id,
            QuotaReservationModel.deleted.is_(False),
            or_(
                and_(
                    QuotaReservationModel.settled.is_(True),
                    (
                        QuotaReservationModel.settlement_target.is_(None)
                        | (QuotaReservationModel.settlement_target == QuotaSettlementTarget.RESET)
                    ),
                ),
                and_(
                    QuotaReservationModel.settled.is_(False),
                    QuotaReservationModel.released.is_(True),
                    QuotaReservationModel.unknown_hold.is_(True),
                ),
            ),
        )
        .order_by(QuotaReservationModel.id)
    )
    async with conn.stream(stmt) as rows:
        async for reservation_id, target, released in rows:
            if released:
                reason = "released_unknown_hold"
            else:
                reason = "usage_was_reset" if target == QuotaSettlementTarget.RESET else "unattributed_settlement"
            yield {"reservation_ref": hashlib.sha256(reservation_id.bytes).hexdigest(), "reason": reason}


async def _report(workspace_id: uuid.UUID) -> None:
    url = async_postgresql_url(os.environ["DATABASE_URL"], entry_point="Quota reconciliation report")
    engine = create_async_engine(url, hide_parameters=True)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("SET TRANSACTION READ ONLY"))
            async for row in reconciliation_rows(conn, workspace_id):
                print(json.dumps(row))
    finally:
        await engine.dispose()


def main() -> int:
    """Print a workspace's read-only reconciliation inventory as JSON Lines."""
    parser = argparse.ArgumentParser(description=__doc__, epilog="Connect using DATABASE_URL.")
    parser.add_argument("--workspace-id", type=uuid.UUID, required=True)
    args = parser.parse_args()
    try:
        asyncio.run(_report(args.workspace_id))
    except Exception as exc:
        print(f"Could not read quota reconciliation inventory ({type(exc).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
