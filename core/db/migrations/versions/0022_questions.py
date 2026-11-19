"""questions, forecasts.question_id/polarity/link_attempts, pg_trgm, prompt kind forecast_link

Revision ID: 0022
Revises: 0021
Create Date: 2026-11-17
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0022"
down_revision: str | None = "0021"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Literal copies: migrations must not import application code.
KINDS_OLD = ("extraction", "metric_only", "digest", "channel_quick", "profile", "draft", "theses")
KINDS_NEW = (*KINDS_OLD, "forecast_link")
OUTCOMES = ("yes", "no", "void")
POLARITIES = ("same", "opposite")


def _in_list(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def upgrade() -> None:
    # Needed for similarity() and the trigram index; downgrade keeps the extension.
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")

    op.create_table(
        "questions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("criterion", sa.Text()),
        sa.Column("deadline", sa.Date()),
        sa.Column("outcome", sa.String()),
        sa.Column("resolved_at", sa.DateTime(timezone=True)),
        sa.Column("hint", postgresql.JSONB()),
        sa.Column("hint_at", sa.DateTime(timezone=True)),
        sa.Column(
            "merged_into_id", sa.Integer(), sa.ForeignKey("questions.id", ondelete="SET NULL")
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(_in_list("outcome", OUTCOMES), name="ck_questions_outcome"),
    )
    op.create_index("ix_questions_deadline", "questions", ["deadline"])
    op.create_index(
        "ix_questions_text_trgm",
        "questions",
        ["text"],
        postgresql_using="gin",
        postgresql_ops={"text": "gin_trgm_ops"},
    )

    op.add_column("forecasts", sa.Column("question_id", sa.Integer(), sa.ForeignKey("questions.id")))
    op.add_column("forecasts", sa.Column("polarity", sa.String()))
    op.add_column(
        "forecasts", sa.Column("link_attempts", sa.Integer(), nullable=False, server_default="0")
    )
    op.create_index("ix_forecasts_question_id", "forecasts", ["question_id"])
    op.create_check_constraint("ck_forecasts_polarity", "forecasts", _in_list("polarity", POLARITIES))
    op.create_check_constraint(
        "ck_forecasts_question_polarity",
        "forecasts",
        "question_id IS NULL OR polarity IS NOT NULL",
    )

    op.drop_constraint("ck_prompts_kind", "prompts", type_="check")
    op.create_check_constraint("ck_prompts_kind", "prompts", _in_list("kind", KINDS_NEW))


def downgrade() -> None:
    op.drop_constraint("ck_forecasts_question_polarity", "forecasts", type_="check")
    op.drop_constraint("ck_forecasts_polarity", "forecasts", type_="check")
    op.drop_index("ix_forecasts_question_id", table_name="forecasts")
    op.drop_column("forecasts", "link_attempts")
    op.drop_column("forecasts", "polarity")
    op.drop_column("forecasts", "question_id")

    op.drop_index("ix_questions_text_trgm", table_name="questions")
    op.drop_index("ix_questions_deadline", table_name="questions")
    op.drop_table("questions")

    # The old check has no `forecast_link`: drop those prompts (snapshots keep their text, lose the link).
    op.execute(
        "UPDATE prompt_snapshots SET prompt_id = NULL "
        "WHERE prompt_id IN (SELECT id FROM prompts WHERE kind = 'forecast_link')"
    )
    op.execute("DELETE FROM prompts WHERE kind = 'forecast_link'")
    op.drop_constraint("ck_prompts_kind", "prompts", type_="check")
    op.create_check_constraint("ck_prompts_kind", "prompts", _in_list("kind", KINDS_OLD))
