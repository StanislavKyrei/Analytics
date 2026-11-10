"""channels: review status, quick analysis result, profile

Revision ID: 0009
Revises: 0008
Create Date: 2026-11-10
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_STATUSES_OLD = "status IN ('new', 'backfill', 'active', 'paused', 'rejected')"
_STATUSES_NEW = "status IN ('new', 'review', 'backfill', 'active', 'paused', 'rejected')"
_VERDICTS = "profile_verdict IS NULL OR profile_verdict IN ('confirmed', 'partial', 'not_confirmed')"


def upgrade() -> None:
    op.drop_constraint("ck_channels_status", "channels", type_="check")
    op.create_check_constraint("ck_channels_status", "channels", _STATUSES_NEW)

    op.add_column(
        "channels",
        sa.Column("analyze_only", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column("channels", sa.Column("quick", postgresql.JSONB()))
    op.add_column("channels", sa.Column("profile", postgresql.JSONB()))
    op.add_column("channels", sa.Column("profile_text", sa.Text()))
    op.add_column("channels", sa.Column("profile_updated_at", sa.DateTime(timezone=True)))
    op.add_column("channels", sa.Column("profile_verdict", sa.String()))
    op.create_check_constraint("ck_channels_profile_verdict", "channels", _VERDICTS)


def downgrade() -> None:
    op.drop_constraint("ck_channels_profile_verdict", "channels", type_="check")
    op.drop_column("channels", "profile_verdict")
    op.drop_column("channels", "profile_updated_at")
    op.drop_column("channels", "profile_text")
    op.drop_column("channels", "profile")
    op.drop_column("channels", "quick")
    op.drop_column("channels", "analyze_only")

    # The old check has no `review`: channels waiting for review are rejected
    # (their quick-analysis result is dropped together with the column above).
    op.execute("UPDATE channels SET status = 'rejected' WHERE status = 'review'")
    op.drop_constraint("ck_channels_status", "channels", type_="check")
    op.create_check_constraint("ck_channels_status", "channels", _STATUSES_OLD)
