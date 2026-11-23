"""table channel_views, prompt kind channel_view

Revision ID: 0028
Revises: 0027
Create Date: 2026-11-23
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0028"
down_revision: str | None = "0027"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Literal copies: migrations must not import application code.
KINDS_OLD = (
    "extraction",
    "metric_only",
    "digest",
    "channel_quick",
    "profile",
    "draft",
    "theses",
    "forecast_link",
    "outcome_hint",
)
KINDS_NEW = (*KINDS_OLD, "channel_view")


def _in_list(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def upgrade() -> None:
    op.create_table(
        "channel_views",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("channel_id", sa.Integer(), sa.ForeignKey("channels.id"), nullable=False),
        sa.Column("period_from", sa.DateTime(timezone=True), nullable=False),
        sa.Column("period_to", sa.DateTime(timezone=True), nullable=False),
        sa.Column("content", JSONB(), nullable=False),
        sa.Column("model", sa.String(), nullable=False),
        sa.Column(
            "snapshot_hash",
            sa.String(),
            sa.ForeignKey("prompt_snapshots.hash"),
            nullable=False,
        ),
        sa.Column("cost_usd", sa.Float(), nullable=False, server_default="0"),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index(
        "ix_channel_views_channel_created", "channel_views", ["channel_id", "created_at"]
    )
    op.drop_constraint("ck_prompts_kind", "prompts", type_="check")
    op.create_check_constraint("ck_prompts_kind", "prompts", _in_list("kind", KINDS_NEW))


def downgrade() -> None:
    op.drop_index("ix_channel_views_channel_created", table_name="channel_views")
    op.drop_table("channel_views")
    # The old check has no `channel_view`: drop those prompts (snapshots keep their text, lose the link).
    op.execute(
        "UPDATE prompt_snapshots SET prompt_id = NULL "
        "WHERE prompt_id IN (SELECT id FROM prompts WHERE kind = 'channel_view')"
    )
    op.execute("DELETE FROM prompts WHERE kind = 'channel_view'")
    op.drop_constraint("ck_prompts_kind", "prompts", type_="check")
    op.create_check_constraint("ck_prompts_kind", "prompts", _in_list("kind", KINDS_OLD))
