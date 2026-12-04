"""add skill version package binding columns

Revision ID: 025_skill_version_packages
Revises: 024_slack_event_observations
Create Date: 2026-12-04

M1-T3 / B — controlled package reference for skill versions: logical
storage name, object key, and hex SHA-256 of the immutable package body.
All three are nullable: snapshot-only versions (every row created before
this migration) keep resolving from their config snapshot alone. The
columns are set together and never mutated afterwards; no backfill —
existing versions have no package body to reference.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "025_skill_version_packages"
down_revision = "024_slack_event_observations"
branch_labels = None
depends_on = None

_TABLE = "skill_versions"


def upgrade() -> None:
    op.add_column(_TABLE, sa.Column("package_storage", sa.String(length=64), nullable=True))
    op.add_column(_TABLE, sa.Column("package_object_key", sa.String(length=512), nullable=True))
    op.add_column(_TABLE, sa.Column("package_sha256", sa.String(length=64), nullable=True))


def downgrade() -> None:
    op.drop_column(_TABLE, "package_sha256")
    op.drop_column(_TABLE, "package_object_key")
    op.drop_column(_TABLE, "package_storage")

