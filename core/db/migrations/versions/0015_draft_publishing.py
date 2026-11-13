"""drafts: status `publishing` (a claimed draft being sent to the channel)

Revision ID: 0015
Revises: 0014
Create Date: 2026-11-13
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0015"
down_revision: str | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_STATUSES_OLD = "status IN ('draft', 'approved', 'published')"
_STATUSES_NEW = "status IN ('draft', 'approved', 'publishing', 'published')"


def upgrade() -> None:
    op.drop_constraint("ck_drafts_status", "drafts", type_="check")
    op.create_check_constraint("ck_drafts_status", "drafts", _STATUSES_NEW)


def downgrade() -> None:
    # The old check has no `publishing`: such drafts go back to `approved`.
    op.execute("UPDATE drafts SET status = 'approved' WHERE status = 'publishing'")
    op.drop_constraint("ck_drafts_status", "drafts", type_="check")
    op.create_check_constraint("ck_drafts_status", "drafts", _STATUSES_OLD)
