"""Metric storage: create/update with versions, status, prompt block, saving values."""

import json
import logging
import re
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from core.db.models import METRIC_STATUSES, Channel, Metric, MetricValue, Post
from core.metrics.types import applies, validate_applies_to, validate_params, validate_value

logger = logging.getLogger(__name__)

CODE_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
# Upper bounds (characters, after strip) for the metric texts typed in the admin.
METRIC_NAME_MAX = 200
METRIC_INSTRUCTION_MAX = 4000
# Changing any of these creates a new metric version (old values stay under the old one).
VERSIONED_FIELDS = ("instruction", "type", "params")
PLAIN_FIELDS = ("name", "group_name", "applies_to")


def _check_status(status: str) -> None:
    if status not in METRIC_STATUSES:
        raise ValueError(f"Неизвестный статус метрики: {status!r}")


def _check_lengths(name: str, instruction: str) -> None:
    if len(name.strip()) > METRIC_NAME_MAX:
        raise ValueError(f"Название метрики не длиннее {METRIC_NAME_MAX} символов")
    if len(instruction.strip()) > METRIC_INSTRUCTION_MAX:
        raise ValueError(f"Инструкция метрики не длиннее {METRIC_INSTRUCTION_MAX} символов")


def create_metric(
    session: Session,
    *,
    code: str,
    name: str,
    instruction: str,
    type: str,  # noqa: A002 - mirrors the column name
    params: dict | None = None,
    applies_to: dict | None = None,
    group_name: str | None = None,
    status: str = "draft",
) -> Metric:
    """Create a metric (version 1). Validates everything; flushes, the caller commits."""
    if not isinstance(code, str) or not CODE_RE.match(code):
        raise ValueError(
            "Код метрики: латиница в нижнем регистре, цифры и _, начинается с буквы, 2–41 символ"
        )
    if not name or not name.strip():
        raise ValueError("Название метрики не может быть пустым")
    if not instruction or not instruction.strip():
        raise ValueError("Инструкция метрики не может быть пустой")
    _check_lengths(name, instruction)
    _check_status(status)
    clean_params = validate_params(type, params)
    clean_applies = validate_applies_to(applies_to if applies_to is not None else {"all": True})
    if session.scalar(select(Metric.id).where(Metric.code == code)) is not None:
        raise ValueError(f"Метрика с кодом {code} уже существует")

    metric = Metric(
        code=code,
        name=name.strip(),
        instruction=instruction.strip(),
        type=type,
        params=clean_params,
        applies_to=clean_applies,
        group_name=(group_name or "").strip() or None,
        status=status,
        version=1,
        history=[],
        updated_at=datetime.now(UTC),
    )
    session.add(metric)
    session.flush()
    return metric


def update_metric(session: Session, metric: Metric, **fields: Any) -> Metric:
    """Change a metric.

    instruction/type/params: if the value really differs, the previous state is appended to
    `history` and `version` grows by 1. name/group_name/applies_to never bump the version.
    `code` cannot be changed. Flushes, the caller commits.
    """
    unknown = sorted(set(fields) - set(VERSIONED_FIELDS) - set(PLAIN_FIELDS))
    if unknown:
        raise ValueError(f"Нельзя изменить поле: {', '.join(unknown)}")

    new_type = fields.get("type", metric.type)
    new_instruction = fields.get("instruction", metric.instruction)
    if not new_instruction or not new_instruction.strip():
        raise ValueError("Инструкция метрики не может быть пустой")
    new_instruction = new_instruction.strip()
    if len(new_instruction) > METRIC_INSTRUCTION_MAX:
        raise ValueError(f"Инструкция метрики не длиннее {METRIC_INSTRUCTION_MAX} символов")
    # Params are re-validated whenever type or params are touched (type may need other params).
    if "type" in fields or "params" in fields:
        new_params = validate_params(new_type, fields.get("params", metric.params))
    else:
        new_params = metric.params or {}

    new_name = metric.name
    if "name" in fields:
        new_name = (fields["name"] or "").strip()
        if not new_name:
            raise ValueError("Название метрики не может быть пустым")
        if len(new_name) > METRIC_NAME_MAX:
            raise ValueError(f"Название метрики не длиннее {METRIC_NAME_MAX} символов")
    new_group = metric.group_name
    if "group_name" in fields:
        new_group = (fields["group_name"] or "").strip() or None
    new_applies = metric.applies_to
    if "applies_to" in fields:
        new_applies = validate_applies_to(fields["applies_to"])

    changed = (
        new_instruction != metric.instruction
        or new_type != metric.type
        or new_params != (metric.params or {})
    )
    if changed:
        # Assign a new list: in-place mutation of JSONB is not tracked by SQLAlchemy.
        metric.history = [
            *(metric.history or []),
            {
                "version": metric.version,
                "instruction": metric.instruction,
                "type": metric.type,
                "params": metric.params or {},
                "changed_at": datetime.now(UTC).isoformat(),
            },
        ]
        metric.version = metric.version + 1
        metric.instruction = new_instruction
        metric.type = new_type
        metric.params = new_params

    plain_changed = (
        new_name != metric.name
        or new_group != metric.group_name
        or new_applies != metric.applies_to
    )
    metric.name = new_name
    metric.group_name = new_group
    metric.applies_to = new_applies
    if changed or plain_changed:
        metric.updated_at = datetime.now(UTC)
    session.flush()
    return metric


def set_status(session: Session, metric: Metric, status: str) -> Metric:
    _check_status(status)
    if metric.status != status:
        metric.status = status
        metric.updated_at = datetime.now(UTC)
    session.flush()
    return metric


def active_metrics_for(session: Session, channel: Channel) -> list[Metric]:
    """Active metrics that apply to the channel, ordered by code."""
    rows = session.scalars(select(Metric).where(Metric.status == "active").order_by(Metric.code))
    return [m for m in rows if applies(m, channel)]


def metrics_block(metrics: Sequence[Metric]) -> str:
    """Deterministic "Метрики" section of the extraction prompt prefix ("" if no metrics)."""
    if not metrics:
        return ""
    lines = [
        "## Метрики",
        "",
        "Для каждого поста дополнительно определи значения метрик из списка ниже. "
        "Положи их в поле `metrics` ответа в виде объекта «код метрики → значение». "
        "Если значения нет или оно не определяется по тексту, не включай этот ключ.",
    ]
    for m in sorted(metrics, key=lambda x: x.code):
        params = json.dumps(m.params or {}, sort_keys=True, ensure_ascii=False)
        lines += [
            "",
            f"### {m.code}",
            f"Тип: {m.type}",
            f"Параметры: {params}",
            f"Инструкция: {m.instruction}",
        ]
    return "\n".join(lines)


def save_values(
    session: Session,
    post: Post,
    metric_values: dict[str, Any],
    extraction_id: int | None,
    metrics: Sequence[Metric] | None = None,
) -> int:
    """Validate and upsert metric values of a post; return how many were saved.

    `metrics` is the allowed set (default: active metrics of the post's channel). Unknown codes
    and invalid values are logged and dropped. Upsert key: (post, metric, metric version).
    """
    if not metric_values:
        return 0
    if not isinstance(metric_values, dict):
        logger.warning("post %s: metrics answer is not an object, dropped", post.id)
        return 0
    if metrics is None:
        channel = session.get(Channel, post.channel_id)
        metrics = active_metrics_for(session, channel) if channel else []
    by_code = {m.code: m for m in metrics}

    saved = 0
    for code, raw in metric_values.items():
        metric = by_code.get(code)
        if metric is None:
            logger.warning("post %s: unknown or inactive metric %r, value dropped", post.id, code)
            continue
        try:
            value = validate_value(metric, raw)
        except ValueError as exc:
            logger.warning("post %s: metric %s: invalid value %r (%s)", post.id, code, raw, exc)
            continue
        stmt = pg_insert(MetricValue).values(
            post_id=post.id,
            metric_id=metric.id,
            metric_version=metric.version,
            value=value,
            extraction_id=extraction_id,
        )
        stmt = stmt.on_conflict_do_update(
            constraint="uq_metric_values_post_metric_version",
            set_={"value": stmt.excluded.value, "extraction_id": stmt.excluded.extraction_id},
        )
        session.execute(stmt)
        saved += 1
    return saved
