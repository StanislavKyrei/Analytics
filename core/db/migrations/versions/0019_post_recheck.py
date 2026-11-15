"""post fields for re-checking (replies, albums, media, reactions, deletion, text hash) and post_versions

Revision ID: 0019
Revises: 0018
Create Date: 2026-11-15
"""

import hashlib
import re
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0019"
down_revision: str | None = "0018"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

BATCH = 500

# Literal copy of core/extraction/quotes.normalize (migrations must not import application
# code); keep the two identical: tests compare migration_text_hash() with store.text_hash().
_QUOTES_RE = re.compile("[«»„“”‟″‹›‘’‚‛′`'\"]")
_DASHES_RE = re.compile("[‐‑‒–—―−﹘﹣－]")
_SPACES_RE = re.compile(r"\s+")


def migration_normalize(text: str | None) -> str:
    """Copy of `core/extraction/quotes.normalize`, keep it identical."""
    if not text:
        return ""
    result = text.lower().replace("ё", "е")
    result = _QUOTES_RE.sub('"', result)
    result = _DASHES_RE.sub("-", result)
    return _SPACES_RE.sub(" ", result).strip()


def migration_text_hash(text: str | None) -> str | None:
    """Copy of `core/collector/store.text_hash`: sha256 hex of the normalized text, or None."""
    normalized = migration_normalize(text)
    if not normalized:
        return None
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def upgrade() -> None:
    op.add_column("posts", sa.Column("reply_to_msg_id", sa.Integer()))
    op.add_column("posts", sa.Column("grouped_id", sa.BigInteger()))
    op.add_column("posts", sa.Column("media_kind", sa.String()))
    op.add_column("posts", sa.Column("reactions", sa.Integer()))
    op.add_column("posts", sa.Column("deleted_at", sa.DateTime(timezone=True)))
    op.add_column("posts", sa.Column("text_changed_at", sa.DateTime(timezone=True)))
    op.add_column("posts", sa.Column("text_hash", sa.String()))
    op.create_index("ix_posts_text_hash", "posts", ["text_hash"])

    op.create_table(
        "post_versions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("post_id", sa.Integer(), sa.ForeignKey("posts.id"), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("edit_date", sa.DateTime(timezone=True)),
        sa.Column("saved_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_post_versions_post_id", "post_versions", ["post_id"])

    op.add_column("channels", sa.Column("last_recheck_at", sa.DateTime(timezone=True)))

    _backfill_text_hash()


def _backfill_text_hash() -> None:
    conn = op.get_bind()
    last_id = 0
    while True:
        rows = conn.execute(
            sa.text(
                "SELECT id, text FROM posts WHERE id > :last AND text IS NOT NULL "
                "ORDER BY id LIMIT :n"
            ),
            {"last": last_id, "n": BATCH},
        ).all()
        if not rows:
            break
        last_id = rows[-1][0]
        updates = [
            {"id": post_id, "hash": digest}
            for post_id, body in rows
            if (digest := migration_text_hash(body)) is not None
        ]
        if updates:
            conn.execute(sa.text("UPDATE posts SET text_hash = :hash WHERE id = :id"), updates)


def downgrade() -> None:
    op.drop_column("channels", "last_recheck_at")
    op.drop_index("ix_post_versions_post_id", table_name="post_versions")
    op.drop_table("post_versions")
    op.drop_index("ix_posts_text_hash", table_name="posts")
    for column in (
        "text_hash",
        "text_changed_at",
        "deleted_at",
        "reactions",
        "media_kind",
        "grouped_id",
        "reply_to_msg_id",
    ):
        op.drop_column("posts", column)
