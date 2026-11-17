"""prompt kind outcome_hint

Revision ID: 0024
Revises: 0023
Create Date: 2026-11-17
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0024"
down_revision: str | None = "0023"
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
)
KINDS_NEW = (*KINDS_OLD, "outcome_hint")


def _in_list(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def upgrade() -> None:
    op.drop_constraint("ck_prompts_kind", "prompts", type_="check")
    op.create_check_constraint("ck_prompts_kind", "prompts", _in_list("kind", KINDS_NEW))


def downgrade() -> None:
    # The old check has no `outcome_hint`: drop those prompts (snapshots keep their text, lose the link).
    op.execute(
        "UPDATE prompt_snapshots SET prompt_id = NULL "
        "WHERE prompt_id IN (SELECT id FROM prompts WHERE kind = 'outcome_hint')"
    )
    op.execute("DELETE FROM prompts WHERE kind = 'outcome_hint'")
    op.drop_constraint("ck_prompts_kind", "prompts", type_="check")
    op.create_check_constraint("ck_prompts_kind", "prompts", _in_list("kind", KINDS_OLD))
