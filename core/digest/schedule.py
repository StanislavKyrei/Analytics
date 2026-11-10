"""Digest schedule and notification: the worker step that builds a digest at the set times.

Slots are "HH:MM" strings from `settings.digest_times` in the local zone (Asia/Tbilisi); the
database stores UTC. A slot is covered when a digest was created at or after it.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from core.bot import BotError, send_message
from core.config import get_settings
from core.db.models import Digest
from core.db.settings import get_setting
from core.digest.build import build_digest
from core.llm_gateway import LLMResult, call_llm

logger = logging.getLogger(__name__)

# Slots older than this are not built after a long downtime.
SLOT_LOOKBACK = timedelta(hours=48)
MAX_TITLES = 10


def _parse_time(value: object) -> time | None:
    """ "HH:MM" -> time; anything else is None."""
    if not isinstance(value, str):
        return None
    parts = value.strip().split(":")
    if len(parts) != 2 or not all(p.isdigit() and len(p) <= 2 for p in parts):
        return None
    hour, minute = int(parts[0]), int(parts[1])
    if hour > 23 or minute > 59:
        return None
    return time(hour, minute)


def due_slot(
    now_utc: datetime,
    times: list[str],
    tz: ZoneInfo,
    last_created_at: datetime | None,
) -> datetime | None:
    """UTC moment of the latest slot that has come, is within 48 hours and is not covered.

    Only the latest slot is considered: slots missed during a downtime are built once, as one
    digest. Invalid time strings are skipped; None when nothing is due.
    """
    parsed = [t for t in (_parse_time(v) for v in times) if t is not None]
    if not parsed:
        return None

    local_today: date = now_utc.astimezone(tz).date()
    slots: list[datetime] = []
    for days_back in range(0, 4):
        day = local_today - timedelta(days=days_back)
        for t in parsed:
            slot = datetime.combine(day, t, tzinfo=tz).astimezone(UTC)
            if now_utc - SLOT_LOOKBACK <= slot <= now_utc:
                slots.append(slot)
    if not slots:
        return None
    latest = max(slots)
    if last_created_at is not None and last_created_at >= latest:
        return None
    return latest


def format_notification(digest: Digest, tz: ZoneInfo, admin_url: str) -> str:
    """Notification text: title with local date and time, story titles, link to the digest."""
    local = digest.created_at.astimezone(tz)
    titles = [s["title"] for s in digest.content.get("stories", []) if s.get("title")]
    lines = [f"Сводка {local:%d.%m %H:%M}", ""]
    lines += [f"• {title}" for title in titles[:MAX_TITLES]]
    if len(titles) > MAX_TITLES:
        lines.append(f"… и ещё {len(titles) - MAX_TITLES}")
    if titles:
        lines.append("")
    lines.append(f"{admin_url.rstrip('/')}/digests/{digest.id}")
    return "\n".join(lines)


def digest_step(
    session: Session,
    llm: Callable[..., LLMResult] = call_llm,
    send: Callable[..., int] = send_message,
    now: datetime | None = None,
) -> int:
    """Build the digest when a slot is due and notify. Returns 1 if a digest was created.

    No posts -> no digest and no notification; the slot stays uncovered, so the step looks
    again on every tick for up to 48 hours (cheap: no LLM call without posts). A failed
    notification is logged and not repeated (`sent_at` stays NULL); the digest is kept.
    """
    settings = get_settings()
    now = now or datetime.now(UTC)
    tz = ZoneInfo(settings.app_tz)
    times = get_setting(session, "digest_times", [])
    last_created_at = session.scalar(select(func.max(Digest.created_at)))

    slot = due_slot(now, times if isinstance(times, list) else [], tz, last_created_at)
    if slot is None:
        return 0
    digest = build_digest(session, now, llm)
    if digest is None:
        return 0
    # The digest is saved before the notification: a bot failure must not lose it.
    session.commit()
    logger.info("digest %s built for slot %s", digest.id, slot.isoformat())

    chat_id = settings.notify_chat_id
    if settings.bot_token is None or not chat_id:
        logger.info("digest %s: BOT_TOKEN or NOTIFY_CHAT_ID is not set, no notification", digest.id)
        return 1
    try:
        send(chat_id, format_notification(digest, tz, settings.admin_url))
    except BotError as exc:
        logger.warning("digest %s: notification not sent: %s", digest.id, exc)
        return 1
    digest.sent_at = now
    session.commit()
    return 1
