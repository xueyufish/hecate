"""Persist trusted agent bindings and tenant-scoped SCIM authority."""

import sqlalchemy as sa
from alembic import op

revision: str = "006_principal_authority"
down_revision: str = "005_kill_switch"
branch_labels: None = None
depends_on: None = None


def upgrade() -> None:
    """Add authority evidence without trusting historical rows."""
    for name in ("idp_valid_until", "sponsor_bound_at", "lifecycle_changed_at"):
        op.add_column("agent_principals", sa.Column(name, sa.DateTime(timezone=True), nullable=True))
    op.create_index(
        "uq_agent_principals_verified_idp",
        "agent_principals",
        ["identity_provider", "idp_subject"],
        unique=True,
        postgresql_where=sa.text("idp_valid_until IS NOT NULL"),
    )
    op.add_column("users", sa.Column("scim_organization_id", sa.Uuid(), nullable=True))
    for name in ("scim_valid_until", "scim_disabled_at"):
        op.add_column("users", sa.Column(name, sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    """Remove the identity authority evidence."""
    for name in ("scim_disabled_at", "scim_valid_until", "scim_organization_id"):
        op.drop_column("users", name)
    op.drop_index("uq_agent_principals_verified_idp", table_name="agent_principals")
    for name in ("lifecycle_changed_at", "sponsor_bound_at", "idp_valid_until"):
        op.drop_column("agent_principals", name)
