"""posts.origin_post_id: link reposts and forwards to the original post

Revision ID: 0020
Revises: 0019
Create Date: 2026-11-15
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0020"
down_revision: str | None = "0019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

MIN_REPOST_CHARS = 200
REPOST_WINDOW_DAYS = 7
MAX_COMPRESS_ROUNDS = 10


def upgrade() -> None:
    op.add_column(
        "posts",
        sa.Column("origin_post_id", sa.Integer(), sa.ForeignKey("posts.id", ondelete="SET NULL")),
    )
    op.create_index("ix_posts_origin_post_id", "posts", ["origin_post_id"])
    _link_origins()


def _link_origins() -> None:
    conn = op.get_bind()
    # (a) forwards whose source channel is in the database: same bare channel id and message id.
    conn.execute(
        sa.text(
            "UPDATE posts p SET origin_post_id = o.id "
            "FROM channels oc JOIN posts o ON o.channel_id = oc.id "
            "WHERE p.fwd_from_chat_id IS NOT NULL AND p.fwd_from_msg_id IS NOT NULL "
            "AND oc.tg_id = p.fwd_from_chat_id AND o.tg_msg_id = p.fwd_from_msg_id "
            "AND o.channel_id <> p.channel_id"
        )
    )
    # (b) long reposts without (a): the earliest post of another channel with the same text hash,
    # at most 7 days earlier.
    conn.execute(
        sa.text(
            "UPDATE posts p SET origin_post_id = ("
            "SELECT o.id FROM posts o WHERE o.channel_id <> p.channel_id "
            "AND o.text_hash = p.text_hash AND o.date < p.date "
            "AND p.date - o.date <= make_interval(days => :days) "
            "ORDER BY o.date, o.id LIMIT 1) "
            "WHERE p.origin_post_id IS NULL AND p.text_hash IS NOT NULL "
            "AND length(btrim(p.text)) >= :min_chars"
        ),
        {"days": REPOST_WINDOW_DAYS, "min_chars": MIN_REPOST_CHARS},
    )
    # Compress chains to the root; the round limit guards against cycles in broken (a) data.
    for _ in range(MAX_COMPRESS_ROUNDS):
        result = conn.execute(
            sa.text(
                "UPDATE posts p SET origin_post_id = o.origin_post_id "
                "FROM posts o WHERE p.origin_post_id = o.id "
                "AND o.origin_post_id IS NOT NULL AND o.origin_post_id <> p.id"
            )
        )
        if not result.rowcount:
            break


def downgrade() -> None:
    op.drop_index("ix_posts_origin_post_id", table_name="posts")
    op.drop_column("posts", "origin_post_id")
