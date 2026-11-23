"""Adding a channel.

`queue_channel` only creates a `channels` row with status 'new' (no Telegram); the worker
resolves it and loads the history. Shared by the CLI and the admin form.
Admin status transitions (review decision, pause/resume, archive) only `flush`; the route commits.
They also set the desired subscription (`core/collector/subscriptions.py`); pause/resume don't.

This module must not import `core.collector.telegram` (the web process does not need Telethon
to queue a channel).
"""

import calendar
import re
from datetime import datetime, timedelta
from typing import Any, NamedTuple

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from core.collector.subscriptions import mark_join, mark_leave, wants_subscription
from core.db.models import Channel
from core.db.settings import get_setting

DEFAULT_REQUEST_PAUSE_SECONDS = 1.0
DEFAULT_POLL_INTERVAL_MINUTES = 20
MIN_POLL_INTERVAL_MINUTES = 5
DEFAULT_COLLECT_CONCURRENCY = 3
MAX_COLLECT_CONCURRENCY = 5
USERNAME_RE = re.compile(r"^[a-z][a-z0-9_]{3,31}$")


class QueueResult(NamedTuple):
    channel: Channel
    created: bool  # False: a live (not rejected) channel with this username already exists


def normalize_username(value: str) -> str:
    """'@name', 't.me/name' or 'https://t.me/name' -> 'name'."""
    value = value.strip()
    value = re.sub(r"^(https?://)?(www\.)?(t\.me|telegram\.me)/", "", value)
    return value.lstrip("@").split("/")[0].split("?")[0]


def queue_channel(
    session: Session,
    username: str,
    months: int,
    role: str | None = None,
    purpose: str | None = None,
    analyze_only: bool = False,
) -> QueueResult:
    """Put a channel in the queue: a row with status 'new', no Telegram involved.

    `analyze_only=True`: the worker only makes a quick analysis (status 'review'), no backfill.
    Idempotent: if a channel with this username exists and is not rejected, it is returned
    untouched (`created=False`). A rejected channel does not block a new row. The caller commits.
    Raises ValueError (Russian text) for a bad username or months < 1.
    """
    name = normalize_username(username).lower()
    if not USERNAME_RE.fullmatch(name):
        raise ValueError(
            "Неверный username канала: нужно от 4 до 32 символов, латинские буквы, цифры "
            "и подчёркивание, первый символ — буква."
        )
    if months < 1:
        raise ValueError("Период истории должен быть не меньше 1 месяца.")

    def find_live() -> Channel | None:
        return session.scalar(
            select(Channel).where(
                func.lower(Channel.username) == name, Channel.status != "rejected"
            )
        )

    existing = find_live()
    if existing is not None:
        return QueueResult(existing, False)

    channel = Channel(
        username=name,
        status="new",
        backfill_months=months,
        role_main=role or None,
        purpose=purpose or None,
        analyze_only=analyze_only,
    )
    try:
        with session.begin_nested():  # a concurrent insert loses to the unique index
            session.add(channel)
    except IntegrityError:
        existing = find_live()
        if existing is None:
            raise
        return QueueResult(existing, False)
    return QueueResult(channel, True)


def subtract_months(moment: datetime, months: int) -> datetime:
    """Calendar months back; the day is clamped to the length of the target month."""
    index = moment.year * 12 + (moment.month - 1) - months
    year, month = divmod(index, 12)
    month += 1
    day = min(moment.day, calendar.monthrange(year, month)[1])
    return moment.replace(year=year, month=month, day=day)


REVIEW_PERIODS = (1, 3, 6, 12)


def approve_review(
    session: Session,
    channel: Channel,
    months: int,
    role: str | None,
    purpose: str | None,
    now: datetime,
) -> Channel:
    """'Add' after the quick analysis: a 'review' channel goes to 'backfill' (no Telegram).

    The period must be one of 1/3/6/12 months (the quick analysis counted exactly these);
    `backfill_total` is the counted number of posts for it. Raises ValueError (Russian text).
    The caller commits.
    """
    if channel.status != "review":
        raise ValueError("Канал не ожидает решения после быстрого анализа.")
    if months not in REVIEW_PERIODS:
        raise ValueError("Период истории должен быть 1, 3, 6 или 12 месяцев.")
    counts = (channel.quick or {}).get("counts") or {}
    channel.backfill_months = months
    channel.backfill_since = subtract_months(now, months)
    channel.backfill_total = counts.get(str(months))
    channel.role_main = role or None
    channel.purpose = purpose or None
    channel.analyze_only = False
    channel.status = "backfill"
    channel.error = None
    if channel.username is not None:  # a private one already asked to join when added
        mark_join(channel)
    session.flush()
    return channel


def reject_review(session: Session, channel: Channel) -> Channel:
    """'Reject' after the quick analysis: a 'review' channel becomes 'rejected'.

    Raises ValueError (Russian text) for another status. The caller commits.
    """
    if channel.status != "review":
        raise ValueError("Канал не ожидает решения после быстрого анализа.")
    channel.status = "rejected"
    channel.error = "Отклонён после быстрого анализа"
    mark_leave(session, channel)
    return channel


def history_finished(channel: Channel) -> bool:
    """The history backfill is over: the worker sets last_polled_at only when it finishes it."""
    return channel.status == "active" or (
        channel.status == "paused" and channel.last_polled_at is not None
    )


def pause_channel(session: Session, channel: Channel) -> Channel:
    """'Pause': a 'backfill' or 'active' channel becomes 'paused'.

    Raises ValueError (Russian text) for another status. The caller commits.
    """
    if channel.status not in ("backfill", "active"):
        raise ValueError("Поставить на паузу можно только канал в загрузке или в работе.")
    channel.status = "paused"
    session.flush()
    return channel


def resume_channel(session: Session, channel: Channel) -> Channel:
    """'Resume': a 'paused' channel goes to 'active' if its history is finished, else back
    to 'backfill'.

    Raises ValueError (Russian text) for another status. The caller commits.
    """
    if channel.status != "paused":
        raise ValueError("Возобновить можно только канал на паузе.")
    channel.status = "active" if history_finished(channel) else "backfill"
    session.flush()
    return channel


def archive_channel(session: Session, channel: Channel) -> Channel:
    """'To archive': a 'review', 'backfill', 'active' or 'paused' channel becomes 'archived'.

    The data stays; the username stays taken. Raises ValueError (Russian text) for another
    status ('new' is still being resolved by the worker). The caller commits.
    """
    if channel.status not in ("review", "backfill", "active", "paused"):
        raise ValueError(
            "В архив можно убрать только канал на проверке, в загрузке, в работе или на паузе."
        )
    channel.status = "archived"
    mark_leave(session, channel)
    return channel


def unarchive_channel(session: Session, channel: Channel) -> Channel:
    """'From archive': an 'archived' channel becomes 'paused'; one archived from 'review'
    (`analyze_only`, no history period chosen) goes back to 'review'.

    Raises ValueError (Russian text) for another status. The caller commits.
    """
    if channel.status != "archived":
        raise ValueError("Канал не в архиве.")
    channel.status = "review" if channel.analyze_only else "paused"
    if wants_subscription(channel):
        mark_join(channel)
    session.flush()
    return channel


CARD_TEXT_MAX = 200


def _setting_list(session: Session, key: str) -> list[str]:
    value = get_setting(session, key)
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def update_card(
    session: Session,
    channel: Channel,
    *,
    role_main: str | None,
    role_extra: str | None,
    purpose: str | None,
    side: str | None,
    school: str | None,
    side_code: str | None,
) -> Channel:
    """Set the channel card: roles (from `settings.roles`), school (from `settings.schools`),
    side_code (from `settings.sides`), purpose and side (free text, cut to 200 characters).
    Empty values become NULL.

    Raises ValueError (Russian text) before changing anything. The caller commits.
    """
    roles = _setting_list(session, "roles")
    schools = _setting_list(session, "schools")
    sides = _setting_list(session, "sides")
    role_main = (role_main or "").strip() or None
    role_extra = (role_extra or "").strip() or None
    school = (school or "").strip() or None
    side_code = (side_code or "").strip() or None
    purpose = (purpose or "").strip() or None
    side = (side or "").strip() or None

    if role_main is not None and role_main not in roles:
        raise ValueError("Основной роли нет в настройках.")
    if role_extra is not None and role_extra not in roles:
        raise ValueError("Дополнительной роли нет в настройках.")
    if school is not None and school not in schools:
        raise ValueError("Такой школы нет в настройках.")
    if side_code is not None and side_code not in sides:
        raise ValueError("Такой стороны нет в настройках.")

    channel.role_main = role_main
    channel.role_extra = role_extra
    channel.school = school
    channel.side_code = side_code
    channel.purpose = purpose[:CARD_TEXT_MAX].rstrip() if purpose else None
    channel.side = side[:CARD_TEXT_MAX].rstrip() if side else None
    session.flush()
    return channel


def request_pause(session: Session) -> float:
    """Pause between Telegram requests (seconds) from the settings table."""
    value: Any = get_setting(session, "request_pause_seconds")
    if isinstance(value, bool) or not isinstance(value, int | float) or value < 0:
        return DEFAULT_REQUEST_PAUSE_SECONDS
    return float(value)


def poll_interval(session: Session) -> timedelta:
    """Poll interval from the settings table (`poll_interval_minutes`), at least 5 minutes."""
    value: Any = get_setting(session, "poll_interval_minutes")
    if isinstance(value, bool) or not isinstance(value, int | float) or value <= 0:
        value = DEFAULT_POLL_INTERVAL_MINUTES
    return timedelta(minutes=max(float(value), MIN_POLL_INTERVAL_MINUTES))


def collect_concurrency(session: Session) -> int:
    """Channels read at once in a collection pass (`collect_concurrency`), clamped to 1–5."""
    value: Any = get_setting(session, "collect_concurrency")
    if isinstance(value, bool) or not isinstance(value, int):
        return DEFAULT_COLLECT_CONCURRENCY
    return min(max(value, 1), MAX_COLLECT_CONCURRENCY)
