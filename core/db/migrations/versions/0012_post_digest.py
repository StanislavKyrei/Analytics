"""posts.digest_id: the digest that took the post

Revision ID: 0012
Revises: 0011
Create Date: 2026-11-10
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "posts", sa.Column("digest_id", sa.Integer(), sa.ForeignKey("digests.id"), nullable=True)
    )
    op.create_index("ix_posts_digest_id", "posts", ["digest_id"])
    # Already built digests: mark the posts that fall into their period.
    op.execute(
        """
        UPDATE posts SET digest_id = d.id
        FROM digests d
        WHERE posts.status = 'done'
          AND NOT posts.is_backfill
          AND posts.date >= d.period_from
          AND posts.date < d.period_to
          AND posts.digest_id IS NULL
        """
    )


def downgrade() -> None:
    op.drop_index("ix_posts_digest_id", table_name="posts")
    op.drop_column("posts", "digest_id")
