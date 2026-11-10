"""metrics, metric_values and the starting (draft) metrics

Revision ID: 0006
Revises: 0005
Create Date: 2026-11-10
"""

import json
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Starting metrics: created as drafts, the author turns them on in the admin.
STARTING_METRICS = [
    {
        "code": "tone",
        "name": "Тон",
        "instruction": (
            "Оцени эмоциональный тон поста по шкале от -2 до +2: "
            "-2 — тревожный, паникёрский; -1 — скорее беспокойный; 0 — нейтральный; "
            "+1 — скорее спокойный; +2 — спокойный, уверенный."
        ),
        "type": "scale",
        "params": {"min": -2, "max": 2},
        "group_name": None,
    },
    {
        "code": "argument_type",
        "name": "Тип аргументации",
        "instruction": (
            "Определи, на чём автор строит главный довод поста: "
            "«факты» — цифры и проверяемые события; «мнение» — личная оценка автора; "
            "«ссылка на авторитет» — довод опирается на слова эксперта, чиновника или издания; "
            "«эмоции» — довод построен на чувствах и оценочных словах."
        ),
        "type": "choice",
        "params": {"options": ["факты", "мнение", "ссылка на авторитет", "эмоции"]},
        "group_name": None,
    },
    {
        "code": "has_primary_source",
        "name": "Есть первоисточник",
        "instruction": (
            "Верно (true), если пост ссылается на первоисточник: документ, официальное заявление, "
            "исследование, статистику с указанием, откуда она взята. "
            "Пересказ чужих слов без указания источника — false."
        ),
        "type": "boolean",
        "params": {},
        "group_name": None,
    },
    {
        "code": "country_needs",
        "name": "Потребности стран",
        "instruction": (
            "Перечисли потребности стран, о которых говорится в посте, в формате "
            "«страна: чего не хватает», например «Индия: газ». Одна потребность — одна строка. "
            "Если в посте о потребностях стран ничего нет, не заполняй метрику."
        ),
        "type": "list",
        "params": {},
        "group_name": None,
    },
    {
        "code": "sanctions_vs_russia_effective",
        "name": "Санкции против России достигают целей",
        "instruction": (
            "Оцени позицию автора поста: достигают ли санкции против России своих целей. "
            "-2 — явно не достигают; -1 — скорее не достигают; 0 — позиция нейтральна "
            "или неясна; +1 — скорее достигают; +2 — явно достигают. "
            "Если автор об этом не высказывается, не заполняй метрику."
        ),
        "type": "scale",
        "params": {"min": -2, "max": 2},
        "group_name": "Позиции",
    },
]


def upgrade() -> None:
    op.create_table(
        "metrics",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("code", sa.String(), nullable=False, unique=True),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("instruction", sa.Text(), nullable=False),
        sa.Column("type", sa.String(), nullable=False),
        sa.Column("params", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'")),
        sa.Column(
            "applies_to",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("""'{"all": true}'"""),
        ),
        sa.Column("group_name", sa.String()),
        sa.Column("status", sa.String(), nullable=False, server_default="draft"),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        # Earlier versions of instruction/type/params (never deleted).
        sa.Column("history", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "type IN ('number', 'scale', 'boolean', 'choice', 'text', 'list')",
            name="ck_metrics_type",
        ),
        sa.CheckConstraint("status IN ('draft', 'active', 'off')", name="ck_metrics_status"),
    )

    op.create_table(
        "metric_values",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("post_id", sa.Integer(), sa.ForeignKey("posts.id"), nullable=False),
        sa.Column("metric_id", sa.Integer(), sa.ForeignKey("metrics.id"), nullable=False),
        sa.Column("metric_version", sa.Integer(), nullable=False),
        sa.Column("value", postgresql.JSONB(), nullable=False),
        # NULL for values computed by a history run.
        sa.Column("extraction_id", sa.Integer(), sa.ForeignKey("extractions.id")),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint(
            "post_id", "metric_id", "metric_version", name="uq_metric_values_post_metric_version"
        ),
    )
    op.create_index("ix_metric_values_metric", "metric_values", ["metric_id"])

    insert = sa.text(
        "INSERT INTO metrics (code, name, instruction, type, params, group_name, status) "
        "VALUES (:code, :name, :instruction, :type, CAST(:params AS jsonb), :group_name, 'draft') "
        "ON CONFLICT (code) DO NOTHING"
    )
    bind = op.get_bind()
    for metric in STARTING_METRICS:
        bind.execute(insert, {**metric, "params": json.dumps(metric["params"], ensure_ascii=False)})


def downgrade() -> None:
    op.drop_index("ix_metric_values_metric", table_name="metric_values")
    op.drop_table("metric_values")
    op.drop_table("metrics")
