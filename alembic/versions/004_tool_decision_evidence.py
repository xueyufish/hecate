"""Add policy decision evidence columns to tool decisions (M2-T3)."""

import sqlalchemy as sa
from alembic import op

revision: str = "004_tool_decision_evidence"
down_revision: str = "003_harness_run_record"
branch_labels: None = None
depends_on: None = None


def upgrade() -> None:
    """Extend every tool decision row with the authoritative boundary evidence."""
    op.add_column(
        "tool_decisions", sa.Column("decision_layer", sa.String(length=32), nullable=False, server_default="")
    )
    op.add_column("tool_decisions", sa.Column("violation", sa.String(length=64), nullable=False, server_default=""))
    op.add_column(
        "tool_decisions", sa.Column("policy_decision", sa.String(length=32), nullable=False, server_default="")
    )
    op.add_column("tool_decisions", sa.Column("rule_id", sa.String(length=255), nullable=False, server_default=""))
    op.add_column("tool_decisions", sa.Column("rule_ids", sa.JSON(), nullable=False, server_default=sa.text("'[]'")))
    op.add_column("tool_decisions", sa.Column("policy_digest", sa.String(length=64), nullable=False, server_default=""))
    op.add_column("tool_decisions", sa.Column("scope_basis", sa.JSON(), nullable=True))
    op.add_column("tool_decisions", sa.Column("input_attributes", sa.JSON(), nullable=True))
    op.add_column("tool_decisions", sa.Column("task_ref", sa.String(length=255), nullable=True))
    op.add_column("tool_decisions", sa.Column("run_ref", sa.String(length=255), nullable=True))
    op.add_column("tool_decisions", sa.Column("action_ref", sa.String(length=255), nullable=True))
    op.add_column(
        "tool_decisions", sa.Column("evidence_schema_version", sa.Integer(), nullable=False, server_default="0")
    )
    op.add_column(
        "tool_decisions", sa.Column("evidence_origin", sa.String(length=32), nullable=False, server_default="")
    )
    op.create_index("ix_tool_decision_action_ref", "tool_decisions", ["action_ref"], unique=False)
    # The decision timestamp was ``timestamp without time zone`` while the
    # model default and every query bound are aware UTC values (PostgreSQL
    # refuses the mix). Existing naive values are UTC wall-clock readings.
    op.alter_column(
        "tool_decisions",
        "timestamp",
        type_=sa.DateTime(timezone=True),
        existing_type=sa.DateTime(),
        existing_nullable=False,
        postgresql_using="timestamp AT TIME ZONE 'UTC'",
    )


def downgrade() -> None:
    """Drop the decision evidence columns."""
    op.alter_column(
        "tool_decisions",
        "timestamp",
        type_=sa.DateTime(),
        existing_type=sa.DateTime(timezone=True),
        existing_nullable=False,
        postgresql_using="timestamp AT TIME ZONE 'UTC'",
    )
    op.drop_index("ix_tool_decision_action_ref", table_name="tool_decisions")
    for column in (
        "evidence_origin",
        "evidence_schema_version",
        "action_ref",
        "run_ref",
        "task_ref",
        "input_attributes",
        "scope_basis",
        "policy_digest",
        "rule_ids",
        "rule_id",
        "policy_decision",
        "violation",
        "decision_layer",
    ):
        op.drop_column("tool_decisions", column)
