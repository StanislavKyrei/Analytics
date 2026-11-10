"""settings, channels, posts

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-09
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SEARCH_EXPR = (
    "to_tsvector('russian'::regconfig, coalesce(text, '')) || "
    "to_tsvector('english'::regconfig, coalesce(text, ''))"
)

INITIAL_SETTINGS = {
    "roles": [
        "Аналитик",
        "Статистик / данные",
        "Экономист / рынки",
        "Новостной агрегатор",
        "Голос стороны",
        "Инсайдер",
    ],
    "schools": [],
    "poll_interval_hours": 3,
    "request_pause_seconds": 1,
}


def upgrade() -> None:
    settings = op.create_table(
        "settings",
        sa.Column("key", sa.String(), primary_key=True),
        sa.Column("value", JSONB(), nullable=False),
    )
    op.bulk_insert(settings, [{"key": k, "value": v} for k, v in INITIAL_SETTINGS.items()])

    op.create_table(
        "channels",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tg_id", sa.BigInteger(), nullable=False),
        sa.Column("username", sa.String()),
        sa.Column("title", sa.String()),
        sa.Column("description", sa.Text()),
        sa.Column("lang", sa.String()),
        sa.Column("role_main", sa.String()),
        sa.Column("role_extra", sa.String()),
        sa.Column("purpose", sa.Text()),
        sa.Column("side", sa.String()),
        sa.Column("school", sa.String()),
        sa.Column("status", sa.String(), nullable=False, server_default="new"),
        sa.Column("backfill_months", sa.Integer()),
        sa.Column("backfill_since", sa.DateTime(timezone=True)),
        sa.Column("backfill_offset_id", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("backfill_done", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("backfill_total", sa.Integer()),
        sa.Column("last_msg_id", sa.Integer()),
        sa.Column("last_polled_at", sa.DateTime(timezone=True)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("tg_id"),
        sa.CheckConstraint(
            "status IN ('new', 'backfill', 'active', 'paused', 'rejected')",
            name="ck_channels_status",
        ),
    )

    op.create_table(
        "posts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("channel_id", sa.Integer(), sa.ForeignKey("channels.id"), nullable=False),
        sa.Column("tg_msg_id", sa.Integer(), nullable=False),
        sa.Column("date", sa.DateTime(timezone=True), nullable=False),
        sa.Column("edit_date", sa.DateTime(timezone=True)),
        sa.Column("text", sa.Text()),
        sa.Column("views", sa.Integer()),
        sa.Column("forwards", sa.Integer()),
        sa.Column("fwd_from_chat_id", sa.BigInteger()),
        sa.Column("fwd_from_msg_id", sa.Integer()),
        sa.Column("url", sa.String()),
        sa.Column("is_backfill", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("status", sa.String(), nullable=False, server_default="new"),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("search", TSVECTOR(), sa.Computed(SEARCH_EXPR, persisted=True)),
        sa.UniqueConstraint("channel_id", "tg_msg_id", name="uq_posts_channel_msg"),
        sa.CheckConstraint("status IN ('new', 'skipped', 'done', 'error')", name="ck_posts_status"),
    )
    op.create_index("ix_posts_channel_date", "posts", ["channel_id", "date"])
    op.create_index("ix_posts_search", "posts", ["search"], postgresql_using="gin")


def downgrade() -> None:
    op.drop_table("posts")
    op.drop_table("channels")
    op.drop_table("settings")
