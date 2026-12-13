"""Create storage for durable harness run recovery records."""

import sqlalchemy as sa
from alembic import op

revision: str = "003_harness_run_record"
down_revision: str = "002_harness_checkpoint"
branch_labels: None = None
depends_on: None = None


def upgrade() -> None:
    """Create the harness run recovery record table."""
    op.create_table(
        "durable_harness_run_record",
        sa.Column("run_id", sa.String(256), nullable=False),
        sa.Column("idempotency_key", sa.String(256), nullable=False),
        sa.Column("workspace_id", sa.String(64), nullable=True),
        sa.Column("state", sa.String(32), nullable=False),
        sa.Column("binding_digest", sa.String(128), nullable=True),
        sa.Column("config_digest", sa.String(128), nullable=True),
        sa.Column("request_snapshot", sa.JSON(), nullable=False),
        sa.Column("wait", sa.JSON(), nullable=True),
        sa.Column("detail", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.String(64), nullable=False),
        sa.Column("updated_at", sa.String(64), nullable=False),
        sa.PrimaryKeyConstraint("run_id", name=op.f("pk_durable_harness_run_record")),
        sa.UniqueConstraint("idempotency_key", name=op.f("uq_durable_harness_run_record_idempotency_key")),
    )


def downgrade() -> None:
    """Drop the harness run recovery record table."""
    op.drop_table("durable_harness_run_record")
