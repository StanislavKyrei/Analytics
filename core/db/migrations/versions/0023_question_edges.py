"""question_edges (graph of questions), forecasts.condition_void

Revision ID: 0023
Revises: 0022
Create Date: 2026-11-17
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0023"
down_revision: str | None = "0022"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Literal copies: migrations must not import application code.
KINDS = ("condition", "cause", "implies", "excludes", "refines")
STATUSES = ("suggested", "confirmed", "rejected")


def _in_list(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def upgrade() -> None:
    op.create_table(
        "question_edges",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("from_id", sa.Integer(), sa.ForeignKey("questions.id"), nullable=False),
        sa.Column("to_id", sa.Integer(), sa.ForeignKey("questions.id"), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("channel_id", sa.Integer(), sa.ForeignKey("channels.id")),
        sa.Column("post_id", sa.Integer(), sa.ForeignKey("posts.id")),
        sa.Column("status", sa.String(), nullable=False, server_default="suggested"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("decided_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(_in_list("kind", KINDS), name="ck_question_edges_kind"),
        sa.CheckConstraint(_in_list("status", STATUSES), name="ck_question_edges_status"),
        sa.CheckConstraint("from_id <> to_id", name="ck_question_edges_not_self"),
    )
    # Author's edges are unique per post, logical ones per pair and kind.
    op.create_index(
        "uq_question_edges_author",
        "question_edges",
        ["from_id", "to_id", "kind", "post_id"],
        unique=True,
        postgresql_where=sa.text("post_id IS NOT NULL"),
    )
    op.create_index(
        "uq_question_edges_logic",
        "question_edges",
        ["from_id", "to_id", "kind"],
        unique=True,
        postgresql_where=sa.text("post_id IS NULL"),
    )
    op.create_index("ix_question_edges_to_id", "question_edges", ["to_id"])

    op.add_column(
        "forecasts",
        sa.Column("condition_void", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("forecasts", "condition_void")
    op.drop_index("ix_question_edges_to_id", table_name="question_edges")
    op.drop_index("uq_question_edges_logic", table_name="question_edges")
    op.drop_index("uq_question_edges_author", table_name="question_edges")
    op.drop_table("question_edges")
