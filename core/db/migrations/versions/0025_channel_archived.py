"""channels: status `archived` (kept history, neither collected nor analysed)

Revision ID: 0025
Revises: 0024
Create Date: 2026-11-20
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0025"
down_revision: str | None = "0024"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Literal copies: migrations must not import application code.
_STATUSES_OLD = "status IN ('new', 'review', 'backfill', 'active', 'paused', 'rejected')"
_STATUSES_NEW = (
    "status IN ('new', 'review', 'backfill', 'active', 'paused', 'archived', 'rejected')"
)


def upgrade() -> None:
    op.drop_constraint("ck_channels_status", "channels", type_="check")
    op.create_check_constraint("ck_channels_status", "channels", _STATUSES_NEW)


def downgrade() -> None:
    # The old check has no `archived`: such channels go back to `paused` (still live, not polled).
    op.execute("UPDATE channels SET status = 'paused' WHERE status = 'archived'")
    op.drop_constraint("ck_channels_status", "channels", type_="check")
    op.create_check_constraint("ck_channels_status", "channels", _STATUSES_OLD)
