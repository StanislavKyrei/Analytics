"""metric_runs: recomputing a metric over channel history

Revision ID: 0007
Revises: 0006
Create Date: 2026-11-10
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "metric_runs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("metric_id", sa.Integer(), sa.ForeignKey("metrics.id"), nullable=False),
        sa.Column("metric_version", sa.Integer(), nullable=False),
        sa.Column("channel_ids", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'")),
        # Lower bound of post dates; NULL means the whole history.
        sa.Column("since", sa.Date()),
        sa.Column("status", sa.String(), nullable=False, server_default="pending"),
        sa.Column("done", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("total", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cost_usd", sa.Float(), nullable=False, server_default="0"),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'running', 'done', 'stopped')", name="ck_metric_runs_status"
        ),
    )
    op.create_index("ix_metric_runs_metric", "metric_runs", ["metric_id"])
    op.create_index("ix_metric_runs_status", "metric_runs", ["status"])


def downgrade() -> None:
    op.drop_index("ix_metric_runs_status", table_name="metric_runs")
    op.drop_index("ix_metric_runs_metric", table_name="metric_runs")
    op.drop_table("metric_runs")
