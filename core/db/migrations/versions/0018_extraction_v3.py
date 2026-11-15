"""forecasts.condition / forecasts.hedge and the starting topics list

Revision ID: 0018
Revises: 0017
Create Date: 2026-11-15
"""

import json
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0018"
down_revision: str | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Literal copies: migrations must not import application code.
TOPICS = [
    {
        "code": "sanctions_trade",
        "title": "Санкции и торговля",
        "hint": "санкции, торговля, пошлины, экспортный и импортный контроль, торговые соглашения и споры",
    },
    {
        "code": "money_markets",
        "title": "Деньги и рынки",
        "hint": "валюты, ставки, инфляция, центральные банки, облигации, акции, долг, банки, бюджет",
    },
    {
        "code": "war_security",
        "title": "Война и безопасность",
        "hint": "войны, вооружённые конфликты, оборона, оружие, разведка, переговоры о безопасности",
    },
    {
        "code": "energy_commodities",
        "title": "Энергия и сырьё",
        "hint": (
            "нефть, газ, уголь, электроэнергия, металлы, зерно и другие сырьевые товары, "
            "их цены и поставки"
        ),
    },
    {
        "code": "politics",
        "title": "Политика",
        "hint": "выборы, правительства, внутренняя и внешняя политика, дипломатия, международные организации",
    },
    {
        "code": "other",
        "title": "Другое",
        "hint": "всё остальное, что относится к теме, но не подходит ни под один пункт выше",
    },
]


def upgrade() -> None:
    op.add_column("forecasts", sa.Column("condition", sa.Text()))
    op.add_column("forecasts", sa.Column("hedge", sa.Text()))

    op.get_bind().execute(
        sa.text(
            "INSERT INTO settings (key, value) VALUES ('topics', CAST(:value AS jsonb)) "
            "ON CONFLICT (key) DO NOTHING"
        ),
        {"value": json.dumps(TOPICS, ensure_ascii=False)},
    )


def downgrade() -> None:
    op.get_bind().execute(sa.text("DELETE FROM settings WHERE key = 'topics'"))
    op.drop_column("forecasts", "hedge")
    op.drop_column("forecasts", "condition")
