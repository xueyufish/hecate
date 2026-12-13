"""Create storage for durable harness checkpoints."""

import sqlalchemy as sa
from alembic import op

revision: str = "002_harness_checkpoint"
down_revision: str = "001_initial_schema"
branch_labels: None = None
depends_on: None = None


def upgrade() -> None:
    """Create the harness checkpoint table."""
    op.create_table(
        "durable_harness_checkpoint",
        sa.Column("thread_id", sa.String(256), nullable=False),
        sa.Column("checkpoint_ns", sa.String(256), nullable=False),
        sa.Column("checkpoint_id", sa.String(128), nullable=False),
        sa.Column("parent_checkpoint_id", sa.String(128), nullable=True),
        sa.Column("write_epoch", sa.Integer(), nullable=False),
        sa.Column("binding_digest", sa.String(128), nullable=True),
        sa.Column("body", sa.JSON(), nullable=False),
        sa.Column("body_sha256", sa.String(128), nullable=True),
        sa.Column("metadata_json", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.String(64), nullable=False),
        sa.PrimaryKeyConstraint(
            "thread_id",
            "checkpoint_ns",
            "checkpoint_id",
            name=op.f("pk_durable_harness_checkpoint"),
        ),
    )


def downgradedowngrade() -> None:
    """Drop the harness checkpoint table."""
    op.drop_table("durable_harness_checkpoint")
