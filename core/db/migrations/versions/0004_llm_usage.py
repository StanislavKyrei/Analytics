"""llm_usage table and starting settings for the LLM gateway

Revision ID: 0004
Revises: 0003
Create Date: 2026-11-10
"""

import json
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_SETTINGS = {
    # USD per 1M tokens; peak hours multiply the price.
    "llm_prices": {"input": 0.15, "input_cached": 0.003, "output": 0.60, "peak_multiplier": 2},
    # [start, end) hours UTC.
    "peak_hours_utc": [[1, 4], [6, 10]],
    "monthly_limit_usd": 20,
    "reserve_usd": 8,
    "confidence_scale": [
        {"level": 6, "hedges": "неизбежно, точно, гарантированно", "probability": 0.95},
        {
            "level": 5,
            "hedges": "почти наверняка, с высокой вероятностью",
            "probability": 0.85,
        },
        {
            "level": 4,
            "hedges": "скорее всего, вероятно; прогноз без оговорок",
            "probability": 0.70,
        },
        {"level": 3, "hedges": "50 на 50", "probability": 0.50},
        {"level": 2, "hedges": "возможно, не исключено, может", "probability": 0.30},
        {"level": 1, "hedges": "маловероятно, вряд ли", "probability": 0.15},
        {"level": 0, "hedges": "исключено, точно нет", "probability": 0.05},
    ],
    # Local time (Asia/Tbilisi).
    "digest_times": ["08:30", "19:00"],
}


def upgrade() -> None:
    op.create_table(
        "llm_usage",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("ts", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("purpose", sa.String(), nullable=False),
        sa.Column("priority", sa.String(), nullable=False),
        sa.Column("model", sa.String(), nullable=False),
        sa.Column("input_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cached_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("output_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cost_usd", sa.Float(), nullable=False, server_default="0"),
        sa.Column("is_peak", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("ok", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("error", sa.Text()),
        sa.Column("items", sa.Integer()),
        sa.CheckConstraint("priority IN ('daily', 'backfill')", name="ck_llm_usage_priority"),
    )
    op.create_index("ix_llm_usage_ts", "llm_usage", ["ts"])

    insert = sa.text(
        "INSERT INTO settings (key, value) VALUES (:key, CAST(:value AS jsonb)) "
        "ON CONFLICT (key) DO NOTHING"
    )
    bind = op.get_bind()
    for key, value in NEW_SETTINGS.items():
        bind.execute(insert, {"key": key, "value": json.dumps(value, ensure_ascii=False)})


def downgrade() -> None:
    bind = op.get_bind()
    bind.execute(sa.text("DELETE FROM settings WHERE key = ANY(:keys)"), {"keys": list(NEW_SETTINGS)})
    op.drop_index("ix_llm_usage_ts", table_name="llm_usage")
    op.drop_table("llm_usage")
