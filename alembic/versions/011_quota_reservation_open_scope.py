"""Scope the open quota reservation uniqueness to the tenant holding it."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy import select

revision = "011_quota_reservation_open_scope"
down_revision = "010_quota_settlement_target"
branch_labels = None
depends_on = None

_OPEN_SQLITE = "released = 0 AND settled = 0"
_OPEN_POSTGRESQL = "released = false AND settled = false"


def upgrade() -> None:
    """Let each tenant hold the same invocation key without sharing budget state.

    The index keeps its name and predicate, so it still refuses a second open
    reservation for one key across windows or resources inside a tenant; only
    the tenant (``scope_id``) joins the key.
    """
    op.drop_index("uq_quota_reservations_open", table_name="quota_reservations")
    op.create_index(
        "uq_quota_reservations_open",
        "quota_reservations",
        ["scope_id", "invocation_key"],
        unique=True,
        sqlite_where=sa.text(_OPEN_SQLITE),
        postgresql_where=sa.text(_OPEN_POSTGRESQL),
    )


def downgrade() -> None:
    """Restore the global key index, refusing while two tenants hold one key open.

    Recreating the historical index would fail opaquely on such rows, so the
    operator releases or settles them first.
    """
    reservations = sa.table(
        "quota_reservations",
        sa.column("invocation_key"),
        sa.column("released", sa.Boolean()),
        sa.column("settled", sa.Boolean()),
    )
    duplicates = (
        op.get_bind()
        .execute(
            select(reservations.c.invocation_key)
            .where(reservations.c.released.is_(False), reservations.c.settled.is_(False))
            .group_by(reservations.c.invocation_key)
            .having(sa.func.count() > 1)
            .limit(1)
        )
        .fetchall()
    )
    if duplicates:
        raise RuntimeError(
            "quota_reservations has the same invocation key open in several tenants; "
            "release or settle those reservations before downgrading"
        )
    op.drop_index("uq_quota_reservations_open", table_name="quota_reservations")
    op.create_index(
        "uq_quota_reservations_open",
        "quota_reservations",
        ["invocation_key"],
        unique=True,
        sqlite_where=sa.text(_OPEN_SQLITE),
        postgresql_where=sa.text(_OPEN_POSTGRESQL),
    )
