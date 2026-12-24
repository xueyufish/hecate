"""Create kill switch freeze state and management audit tables."""

import sqlalchemy as sa
from alembic import op

revision: str = "005_kill_switch"
down_revision: str = "004_tool_decision_evidence"
branch_labels: None = None
depends_on: None = None


def upgrade() -> None:
    """Create the freeze state and management audit tables."""
    op.create_table(
        "kill_switch_freezes",
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("scope", sa.Enum("WORKSPACE", "AGENT", "DEPLOYMENT", name="kill_switch_scope"), nullable=False),
        sa.Column("target", sa.String(length=80), nullable=False),
        sa.Column("agent_id", sa.Uuid(), nullable=True),
        sa.Column("deployment_id", sa.Uuid(), nullable=True),
        sa.Column("reason", sa.String(length=1024), nullable=False),
        sa.Column("activated_by", sa.Uuid(), nullable=False),
        sa.Column("activated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("activation_id", sa.String(length=128), nullable=False),
        sa.Column("released_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("released_by", sa.Uuid(), nullable=True),
        sa.Column("release_reason", sa.String(length=1024), nullable=True),
        sa.Column("release_id", sa.String(length=128), nullable=True),
        sa.Column("activation_count", sa.Integer(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("deleted", sa.Boolean(), server_default="0", nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("workspace_id", "target", name="uq_kill_switch_freezes_target"),
    )
    op.create_index(
        op.f("ix_kill_switch_freezes_workspace_active"),
        "kill_switch_freezes",
        ["workspace_id", "released_at"],
        unique=False,
    )
    op.create_index(
        op.f("ix_kill_switch_freezes_agent"), "kill_switch_freezes", ["agent_id", "released_at"], unique=False
    )
    op.create_index(
        op.f("ix_kill_switch_freezes_deployment"),
        "kill_switch_freezes",
        ["deployment_id", "released_at"],
        unique=False,
    )
    op.create_table(
        "kill_switch_audits",
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("operation_id", sa.String(length=128), nullable=False),
        sa.Column("operation", sa.Enum("ACTIVATE", "RELEASE", name="kill_switch_operation"), nullable=False),
        sa.Column("scope", sa.Enum("WORKSPACE", "AGENT", "DEPLOYMENT", name="kill_switch_scope"), nullable=False),
        sa.Column("target", sa.String(length=80), nullable=False),
        sa.Column("agent_id", sa.Uuid(), nullable=True),
        sa.Column("deployment_id", sa.Uuid(), nullable=True),
        sa.Column(
            "outcome",
            sa.Enum("ACTIVATED", "ALREADY_ACTIVE", "RELEASED", "NOT_FROZEN", name="kill_switch_outcome"),
            nullable=False,
        ),
        sa.Column("actor_id", sa.Uuid(), nullable=False),
        sa.Column("reason", sa.String(length=1024), nullable=False),
        sa.Column("request_digest", sa.String(length=64), nullable=False),
        sa.Column("performed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("deleted", sa.Boolean(), server_default="0", nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("workspace_id", "operation_id", name="uq_kill_switch_audits_operation"),
    )
    op.create_index(
        op.f("ix_kill_switch_audits_workspace_time"),
        "kill_switch_audits",
        ["workspace_id", "performed_at"],
        unique=False,
    )


def downgrade() -> None:
    """Drop the kill switch tables and their enum types."""
    op.drop_index(op.f("ix_kill_switch_audits_workspace_time"), table_name="kill_switch_audits")
    op.drop_table("kill_switch_audits")
    op.drop_index(op.f("ix_kill_switch_freezes_deployment"), table_name="kill_switch_freezes")
    op.drop_index(op.f("ix_kill_switch_freezes_agent"), table_name="kill_switch_freezes")
    op.drop_index(op.f("ix_kill_switch_freezes_workspace_active"), table_name="kill_switch_freezes")
    op.drop_table("kill_switch_freezes")
    sa.Enum(name="kill_switch_outcome").drop(op.get_bind(), checkfirst=True)
    sa.Enum(name="kill_switch_operation").drop(op.get_bind(), checkfirst=True)
    sa.Enum(name="kill_switch_scope").drop(op.get_bind(), checkfirst=True)
