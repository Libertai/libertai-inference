"""add users.default_tier

Revision ID: a7c2e9d14b38
Revises: fb3777cd4e45
Create Date: 2026-12-09 16:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a7c2e9d14b38"
down_revision: str | None = "fb3777cd4e45"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("users", sa.Column("default_tier", sa.String(), nullable=True))
    op.create_check_constraint("ck_users_default_tier", "users", "default_tier IS NULL OR default_tier IN ('payg')")


def downgrade() -> None:
    op.drop_constraint("ck_users_default_tier", "users", type_="check")
    op.drop_column("users", "default_tier")
