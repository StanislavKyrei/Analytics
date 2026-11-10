"""prompts, prompt_snapshots, extractions, forecasts

Revision ID: 0005
Revises: 0004
Create Date: 2026-11-10
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "prompts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("note", sa.Text()),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("kind", "version", name="uq_prompts_kind_version"),
        sa.CheckConstraint(
            "kind IN ('extraction', 'metric_only', 'digest', 'channel_quick', 'profile', 'draft')",
            name="ck_prompts_kind",
        ),
    )
    op.create_index(
        "uq_prompts_active_kind",
        "prompts",
        ["kind"],
        unique=True,
        postgresql_where=sa.text("is_active"),
    )

    op.create_table(
        "prompt_snapshots",
        sa.Column("hash", sa.String(), primary_key=True),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("prompt_id", sa.Integer(), sa.ForeignKey("prompts.id")),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )

    op.create_table(
        "extractions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("post_id", sa.Integer(), sa.ForeignKey("posts.id"), nullable=False),
        sa.Column(
            "snapshot_hash", sa.String(), sa.ForeignKey("prompt_snapshots.hash"), nullable=False
        ),
        sa.Column("model", sa.String(), nullable=False),
        sa.Column("data", postgresql.JSONB(), nullable=False),
        sa.Column("quote_ok_share", sa.Float()),
        sa.Column("cost_usd", sa.Float(), nullable=False, server_default="0"),
        sa.Column("is_current", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("review", sa.String()),
        sa.Column("review_note", sa.Text()),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint("review IN ('ok', 'wrong')", name="ck_extractions_review"),
    )
    op.create_index("ix_extractions_post", "extractions", ["post_id"])
    op.create_index("ix_extractions_snapshot", "extractions", ["snapshot_hash"])
    op.create_index(
        "uq_extractions_current",
        "extractions",
        ["post_id"],
        unique=True,
        postgresql_where=sa.text("is_current"),
    )

    op.create_table(
        "forecasts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("post_id", sa.Integer(), sa.ForeignKey("posts.id"), nullable=False),
        sa.Column("extraction_id", sa.Integer(), sa.ForeignKey("extractions.id"), nullable=False),
        sa.Column("claim_local_id", sa.String(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("deadline", sa.Date()),
        sa.Column("deadline_text", sa.String()),
        sa.Column("criterion", sa.Text()),
        sa.Column("confidence_level", sa.Integer()),
        sa.Column("probability", sa.Float()),
        sa.Column("outcome", sa.String()),
        sa.Column("resolved_at", sa.DateTime(timezone=True)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("extraction_id", "claim_local_id", name="uq_forecasts_extraction_claim"),
        sa.CheckConstraint("outcome IN ('yes', 'no', 'void')", name="ck_forecasts_outcome"),
    )
    op.create_index("ix_forecasts_deadline", "forecasts", ["deadline"])
    op.create_index("ix_forecasts_post", "forecasts", ["post_id"])


def downgrade() -> None:
    op.drop_index("ix_forecasts_post", table_name="forecasts")
    op.drop_index("ix_forecasts_deadline", table_name="forecasts")
    op.drop_table("forecasts")
    op.drop_index("uq_extractions_current", table_name="extractions")
    op.drop_index("ix_extractions_snapshot", table_name="extractions")
    op.drop_index("ix_extractions_post", table_name="extractions")
    op.drop_table("extractions")
    op.drop_table("prompt_snapshots")
    op.drop_index("uq_prompts_active_kind", table_name="prompts")
    op.drop_table("prompts")
