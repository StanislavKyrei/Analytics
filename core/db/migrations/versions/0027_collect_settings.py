"""settings: poll interval in minutes, collect concurrency

Revision ID: 0027
Revises: 0026
Create Date: 2026-11-23
"""

import json
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0027"
down_revision: str | None = "0026"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_KEY = "poll_interval_hours"
NEW_KEY = "poll_interval_minutes"
CONCURRENCY_KEY = "collect_concurrency"
# The 0002 value: never edited in the admin, so it becomes the new default.
UNTOUCHED_HOURS = 3
DEFAULT_MINUTES = 20
MIN_MINUTES = 5
DEFAULT_CONCURRENCY = 3
# Downgrade fallback when the minutes key is missing or broken (0002 value).
DEFAULT_HOURS = 3

INSERT = sa.text(
    "INSERT INTO settings (key, value) VALUES (:key, CAST(:value AS jsonb)) "
    "ON CONFLICT (key) DO NOTHING"
)
SELECT = sa.text("SELECT value FROM settings WHERE key = :key")


def _is_number(value) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _minutes(hours) -> int:
    if not _is_number(hours) or hours <= 0 or hours == UNTOUCHED_HOURS:
        return DEFAULT_MINUTES
    return max(MIN_MINUTES, round(hours * 60))


def upgrade() -> None:
    bind = op.get_bind()
    hours = bind.execute(SELECT, {"key": OLD_KEY}).scalar()
    bind.execute(INSERT, {"key": NEW_KEY, "value": json.dumps(_minutes(hours))})
    bind.execute(INSERT, {"key": CONCURRENCY_KEY, "value": json.dumps(DEFAULT_CONCURRENCY)})
    bind.execute(sa.text("DELETE FROM settings WHERE key = :key"), {"key": OLD_KEY})


def downgrade() -> None:
    bind = op.get_bind()
    minutes = bind.execute(SELECT, {"key": NEW_KEY}).scalar()
    hours = minutes / 60 if _is_number(minutes) and minutes > 0 else DEFAULT_HOURS
    bind.execute(INSERT, {"key": OLD_KEY, "value": json.dumps(hours)})
    bind.execute(
        sa.text("DELETE FROM settings WHERE key = ANY(:keys)"),
        {"keys": [NEW_KEY, CONCURRENCY_KEY]},
    )
