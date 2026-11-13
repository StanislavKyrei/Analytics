"""llm_providers, llm_models, llm_usage.model_id and settings.llm_routes

Revision ID: 0016
Revises: 0015
Create Date: 2026-11-13
"""

import json
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0016"
down_revision: str | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SEED_PROVIDER = {"name": "DeepSeek", "kind": "deepseek", "base_url": "https://api.deepseek.com"}
SEED_MODEL_NAME = "deepseek-flash"
SEED_MODEL_LABEL = "DeepSeek Flash"
# Fallbacks when settings.llm_prices / settings.peak_hours_utc are missing or broken.
FALLBACK_PRICES = {"input": 0.15, "input_cached": 0.003, "output": 0.60, "peak_multiplier": 2}
FALLBACK_PEAK_HOURS = [[1, 4], [6, 10]]
ROUTE_KEYS = ("extraction", "metric_run", "digest", "draft", "channel_quick", "profile")


def _setting(bind, key):
    row = bind.execute(sa.text("SELECT value FROM settings WHERE key = :key"), {"key": key}).first()
    return None if row is None else row[0]


def upgrade() -> None:
    op.create_table(
        "llm_providers",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("base_url", sa.String(), nullable=False),
        sa.Column("api_key_enc", sa.Text()),
        sa.Column("is_enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("last_check_at", sa.DateTime(timezone=True)),
        sa.Column("last_check_result", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("kind IN ('deepseek', 'openai_compat')", name="ck_llm_providers_kind"),
        sa.UniqueConstraint("name", name="uq_llm_providers_name"),
    )
    op.create_table(
        "llm_models",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "provider_id",
            sa.Integer(),
            sa.ForeignKey("llm_providers.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("model_name", sa.String(), nullable=False),
        sa.Column("label", sa.String(), nullable=False),
        sa.Column("prices", JSONB(), nullable=False),
        sa.Column("peak_hours_utc", JSONB(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column("json_mode", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("max_output_tokens", sa.Integer()),
        sa.Column("is_enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("note", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("provider_id", "model_name", name="uq_llm_models_provider_model"),
    )
    op.add_column(
        "llm_usage",
        sa.Column("model_id", sa.Integer(), sa.ForeignKey("llm_models.id", ondelete="SET NULL")),
    )
    op.create_index("ix_llm_usage_model_id", "llm_usage", ["model_id"])

    bind = op.get_bind()
    prices = _setting(bind, "llm_prices")
    if not isinstance(prices, dict):
        prices = FALLBACK_PRICES
    peak_hours = _setting(bind, "peak_hours_utc")
    if not isinstance(peak_hours, list):
        peak_hours = FALLBACK_PEAK_HOURS

    provider_id = bind.execute(
        sa.text(
            "INSERT INTO llm_providers (name, kind, base_url) "
            "VALUES (:name, :kind, :base_url) RETURNING id"
        ),
        SEED_PROVIDER,
    ).scalar_one()
    model_id = bind.execute(
        sa.text(
            "INSERT INTO llm_models (provider_id, model_name, label, prices, peak_hours_utc, json_mode) "
            "VALUES (:provider_id, :model_name, :label, CAST(:prices AS jsonb), "
            "CAST(:peak AS jsonb), true) RETURNING id"
        ),
        {
            "provider_id": provider_id,
            "model_name": SEED_MODEL_NAME,
            "label": SEED_MODEL_LABEL,
            "prices": json.dumps(prices),
            "peak": json.dumps(peak_hours),
        },
    ).scalar_one()
    bind.execute(
        sa.text("UPDATE llm_usage SET model_id = :id WHERE model = :name"),
        {"id": model_id, "name": SEED_MODEL_NAME},
    )

    routes = {"default": model_id, **dict.fromkeys(ROUTE_KEYS)}
    bind.execute(
        sa.text(
            "INSERT INTO settings (key, value) VALUES ('llm_routes', CAST(:value AS jsonb)) "
            "ON CONFLICT (key) DO NOTHING"
        ),
        {"value": json.dumps(routes)},
    )


def downgrade() -> None:
    # llm_prices and peak_hours_utc were never removed: the old gateway reads them again.
    bind = op.get_bind()
    bind.execute(sa.text("DELETE FROM settings WHERE key = 'llm_routes'"))
    op.drop_index("ix_llm_usage_model_id", table_name="llm_usage")
    op.drop_column("llm_usage", "model_id")
    op.drop_table("llm_models")
    op.drop_table("llm_providers")
