"""channels: nullable tg_id, error column, unique live username

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-09
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # A channel is added by username first; tg_id is filled in by the worker later.
    # The unique constraint on tg_id stays (NULLs do not collide in PostgreSQL).
    op.alter_column("channels", "tg_id", existing_type=sa.BigInteger(), nullable=True)
    op.add_column("channels", sa.Column("error", sa.Text()))
    op.create_index(
        "uq_channels_username_live",
        "channels",
        [sa.text("lower(username)")],
        unique=True,
        postgresql_where=sa.text("status <> 'rejected'"),
    )


def downgrade() -> None:
    op.drop_index("uq_channels_username_live", table_name="channels")
    op.drop_column("channels", "error")
    op.alter_column("channels", "tg_id", existing_type=sa.BigInteger(), nullable=False)
