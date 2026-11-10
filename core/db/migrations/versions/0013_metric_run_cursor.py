"""metric_runs: cursor over history and the number of saved values

Revision ID: 0013
Revises: 0012
Create Date: 2026-11-10
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "metric_runs", sa.Column("cursor_date", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column("metric_runs", sa.Column("cursor_post_id", sa.Integer(), nullable=True))
    op.add_column(
        "metric_runs",
        sa.Column("values_saved", sa.Integer(), nullable=False, server_default="0"),
    )


def downgrade() -> None:
    op.drop_column("metric_runs", "values_saved")
    op.drop_column("metric_runs", "cursor_post_id")
    op.drop_column("metric_runs", "cursor_date")
