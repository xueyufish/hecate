"""Preserve the original quota usage row for future settlement revisions."""

import sqlalchemy as sa
from alembic import op

revision = "010_quota_settlement_target"
down_revision = "009_evaluation_envelope"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add nullable targets while leaving historical settlements unattributed."""
    op.add_column("quota_reservations", sa.Column("settled_usage_id", sa.Uuid(), nullable=True))
    op.add_column("quota_reservations", sa.Column("settlement_target", sa.String(length=16), nullable=True))
    op.create_foreign_key(
        "fk_quota_reservations_settled_usage",
        "quota_reservations",
        "quota_usage",
        ["settled_usage_id"],
        ["id"],
    )
    op.create_index("ix_quota_reservations_settled_usage_id", "quota_reservations", ["settled_usage_id"])


def downgrade() -> None:
    """Remove settlement attribution when reverting an isolated schema."""
    op.drop_index("ix_quota_reservations_settled_usage_id", table_name="quota_reservations")
    op.drop_constraint("fk_quota_reservations_settled_usage", "quota_reservations", type_="foreignkey")
    op.drop_column("quota_reservations", "settlement_target")
    op.drop_column("quota_reservations", "settled_usage_id")
