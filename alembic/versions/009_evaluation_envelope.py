"""Persist verified evaluation envelopes without certifying historical runs."""

import sqlalchemy as sa
from alembic import op

revision = "009_evaluation_envelope"
down_revision = "008_scim_restrictions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add nullable fields for new built-in evidence."""
    op.add_column("evaluation_runs", sa.Column("evidence_actor_id", sa.Uuid(), nullable=True))
    op.add_column("evaluation_runs", sa.Column("result_envelope", sa.JSON(), nullable=True))


def downgrade() -> None:
    """Remove the versioned evidence fields."""
    op.drop_column("evaluation_runs", "result_envelope")
    op.drop_column("evaluation_runs", "evidence_actor_id")
