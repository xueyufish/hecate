"""Persist local restrictions and the latest directory restriction boundary."""

import sqlalchemy as sa
from alembic import op

revision = "008_scim_restrictions"
down_revision = "007_scim_evidence"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Preserve restrictions without inferring unavailable historical timestamps."""
    op.add_column("users", sa.Column("scim_last_restriction_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("users", sa.Column("local_restricted", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("users", sa.Column("local_disabled_at", sa.DateTime(timezone=True), nullable=True))
    op.execute(
        """
        UPDATE users
        SET local_restricted = NOT active OR scim_disabled_at IS NOT NULL,
            scim_last_restriction_at = scim_disabled_at,
            active = false
        WHERE NOT active OR scim_disabled_at IS NOT NULL OR deleted
        """
    )


def downgrade() -> None:
    """Refuse to discard live restrictions that the old writer cannot preserve."""
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM users
                WHERE NOT deleted AND (
                    scim_disabled_at IS NOT NULL OR (local_restricted AND scim_organization_id IS NOT NULL)
                )
            ) THEN
                RAISE EXCEPTION 'Cannot downgrade with restricted directory identities';
            END IF;
        END;
        $$;
        """
    )
    for column in ("local_disabled_at", "local_restricted", "scim_last_restriction_at"):
        op.drop_column("users", column)
