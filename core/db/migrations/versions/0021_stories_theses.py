"""stories, story_posts, theses, thesis_claims, channels.side_code, digests.theses_*, prompt kind theses

Revision ID: 0021
Revises: 0020
Create Date: 2026-11-17
"""

from collections.abc import Sequence
from datetime import datetime, timedelta

import sqlalchemy as sa
from alembic import op

revision: str = "0021"
down_revision: str | None = "0020"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Literal copies: migrations must not import application code.
KINDS_OLD = ("extraction", "metric_only", "digest", "channel_quick", "profile", "draft")
KINDS_NEW = (*KINDS_OLD, "theses")
STANCES = ("support", "oppose")
CARRY_OVER_DAYS = 14


def _in_list(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def upgrade() -> None:
    op.add_column("channels", sa.Column("side_code", sa.String()))

    op.create_table(
        "stories",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("key", sa.String(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("key", name="uq_stories_key"),
    )
    op.create_index("ix_stories_last_seen_at", "stories", ["last_seen_at"])

    op.create_table(
        "story_posts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("story_id", sa.Integer(), sa.ForeignKey("stories.id"), nullable=False),
        sa.Column("post_id", sa.Integer(), sa.ForeignKey("posts.id"), nullable=False),
        sa.Column("digest_id", sa.Integer(), sa.ForeignKey("digests.id"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("story_id", "post_id", name="uq_story_posts_story_post"),
    )
    op.create_index("ix_story_posts_post_id", "story_posts", ["post_id"])

    op.create_table(
        "theses",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("story_id", sa.Integer(), sa.ForeignKey("stories.id"), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_theses_story_id", "theses", ["story_id"])

    op.create_table(
        "thesis_claims",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("thesis_id", sa.Integer(), sa.ForeignKey("theses.id"), nullable=False),
        sa.Column("post_id", sa.Integer(), sa.ForeignKey("posts.id"), nullable=False),
        sa.Column("claim_local_id", sa.String(), nullable=False),
        sa.Column("channel_id", sa.Integer(), sa.ForeignKey("channels.id"), nullable=False),
        sa.Column("stance", sa.String(), nullable=False),
        sa.Column("digest_id", sa.Integer(), sa.ForeignKey("digests.id"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("thesis_id", "post_id", "claim_local_id", name="uq_thesis_claims_thesis_claim"),
        sa.CheckConstraint(_in_list("stance", STANCES), name="ck_thesis_claims_stance"),
    )

    op.add_column("digests", sa.Column("theses_at", sa.DateTime(timezone=True)))
    op.add_column(
        "digests", sa.Column("theses_attempts", sa.Integer(), nullable=False, server_default="0")
    )
    op.add_column("digests", sa.Column("theses_error", sa.Text()))

    op.drop_constraint("ck_prompts_kind", "prompts", type_="check")
    op.create_check_constraint("ck_prompts_kind", "prompts", _in_list("kind", KINDS_NEW))

    _carry_over_stories()


def _carry_over_stories() -> None:
    """Stories of digests of the last 14 days become `stories` so `previous_stories` continues."""
    conn = op.get_bind()
    since = datetime.now().astimezone() - timedelta(days=CARRY_OVER_DAYS)
    digests = conn.execute(
        sa.text(
            "SELECT id, created_at, content FROM digests WHERE created_at >= :since "
            "ORDER BY created_at, id"
        ),
        {"since": since},
    ).all()
    if not digests:
        return

    existing_posts = {row[0] for row in conn.execute(sa.text("SELECT id FROM posts")).all()}
    # key -> [title, first_seen, last_seen]; digests go oldest first, so the last title wins.
    stories: dict[str, list] = {}
    links: dict[str, dict[int, int]] = {}  # key -> {post_id: id of the first digest with it}
    for digest_id, created_at, content in digests:
        items = content.get("stories") if isinstance(content, dict) else None
        for story in items if isinstance(items, list) else []:
            if not isinstance(story, dict):
                continue
            key, title = story.get("key"), story.get("title")
            if not isinstance(key, str) or not key or not isinstance(title, str) or not title:
                continue
            entry = stories.setdefault(key, [title, created_at, created_at])
            entry[0], entry[2] = title, created_at
            story_links = links.setdefault(key, {})
            for position in story.get("positions") or []:
                if not isinstance(position, dict):
                    continue
                for post_id in position.get("post_ids") or []:
                    if isinstance(post_id, int) and post_id in existing_posts:
                        story_links.setdefault(post_id, digest_id)

    for key, (title, first_seen, last_seen) in stories.items():
        story_id = conn.execute(
            sa.text(
                "INSERT INTO stories (key, title, first_seen_at, last_seen_at) "
                "VALUES (:key, :title, :first, :last) RETURNING id"
            ),
            {"key": key, "title": title, "first": first_seen, "last": last_seen},
        ).scalar()
        for post_id, digest_id in links[key].items():
            conn.execute(
                sa.text(
                    "INSERT INTO story_posts (story_id, post_id, digest_id) "
                    "VALUES (:story, :post, :digest) ON CONFLICT DO NOTHING"
                ),
                {"story": story_id, "post": post_id, "digest": digest_id},
            )


def downgrade() -> None:
    op.drop_table("thesis_claims")
    op.drop_index("ix_theses_story_id", table_name="theses")
    op.drop_table("theses")
    op.drop_index("ix_story_posts_post_id", table_name="story_posts")
    op.drop_table("story_posts")
    op.drop_index("ix_stories_last_seen_at", table_name="stories")
    op.drop_table("stories")

    op.drop_column("digests", "theses_error")
    op.drop_column("digests", "theses_attempts")
    op.drop_column("digests", "theses_at")
    op.drop_column("channels", "side_code")

    # The old check has no `theses`: drop those prompts (snapshots keep their text, lose the link).
    op.execute(
        "UPDATE prompt_snapshots SET prompt_id = NULL "
        "WHERE prompt_id IN (SELECT id FROM prompts WHERE kind = 'theses')"
    )
    op.execute("DELETE FROM prompts WHERE kind = 'theses'")
    op.drop_constraint("ck_prompts_kind", "prompts", type_="check")
    op.create_check_constraint("ck_prompts_kind", "prompts", _in_list("kind", KINDS_OLD))
