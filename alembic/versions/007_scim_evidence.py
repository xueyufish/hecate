"""Persist the trusted SCIM subject and its latest source observation."""

import sqlalchemy as sa
from alembic import op

revision = "007_scim_evidence"
down_revision = "006_principal_authority"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Preserve existing authority and index verified directory bindings."""
    op.add_column("users", sa.Column("scim_subject", sa.String(255), nullable=True))
    op.add_column("users", sa.Column("scim_source_version", sa.BigInteger(), nullable=True))
    op.add_column("users", sa.Column("scim_source_effective_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("uq_users_scim_subject", "users", ["scim_organization_id", "scim_subject"], unique=True)


def downgrade() -> None:
    """Remove source observations while preserving SCIM restriction facts."""
    op.drop_index("uq_users_scim_subject", table_name="users")
    for column in ("scim_source_effective_at", "scim_source_version", "scim_subject"):
        op.drop_column("users", column)
