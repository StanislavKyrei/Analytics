"""Digest schedule and notification: the worker step that builds a digest at the set times.

Slots are "HH:MM" strings from `settings.digest_times` in the local zone (Asia/Tbilisi); the
database stores UTC. A slot is covered when a digest was created at or after it.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from core.bot import BotError, send_message
from core.config import get_settings
from core.db.models import Digest
from core.db.settings import get_setting, set_setting
from core.digest.build import DigestFailed, build_digest, digest_lock
from core.llm_gateway import LLMRejected, LLMResult, call_llm
from core.telegram_setup import notify_target, send_via_target

logger = logging.getLogger(__name__)

# Slots older than this are not built after a long downtime.
SLOT_LOOKBACK = timedelta(hours=48)
MAX_TITLES = 10
# At most this many failed attempts per slot, with a pause between them.
MAX_DIGEST_ATTEMPTS = 3
DIGEST_RETRY_PAUSE = timedelta(minutes=15)
DIGEST_ATTEMPTS_KEY = "digest_attempts"
ERROR_MAX = 500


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


def _parse_iso(value: object) -> datetime | None:
    """ISO string -> aware datetime (naive is taken as UTC); anything else is None."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _current_slot(session: Session, now: datetime, tz: ZoneInfo) -> datetime | None:
    """The due, not yet covered slot at `now` (None when nothing is due)."""
    times = get_setting(session, "digest_times", [])
    last_created_at = session.scalar(select(func.max(Digest.created_at)))
    return due_slot(now, times if isinstance(times, list) else [], tz, last_created_at)


def _slot_attempts(session: Session, slot: datetime) -> dict[str, Any] | None:
    """The stored attempts record when it belongs to `slot`; None for another slot or garbage."""
    record = get_setting(session, DIGEST_ATTEMPTS_KEY)
    if not isinstance(record, dict) or _parse_iso(record.get("slot")) != slot:
        return None
    count = record.get("count")
    if isinstance(count, bool) or not isinstance(count, int):
        return None
    return record


def last_digest_error(session: Session, now: datetime | None = None) -> str | None:
    """Error of the last failed attempt of the current slot, while the slot has no digest.

    None when no slot is due (it is covered by a digest) or the slot has no recorded failure.
    """
    now = now or datetime.now(UTC)
    slot = _current_slot(session, now, ZoneInfo(get_settings().app_tz))
    if slot is None:
        return None
    attempts = _slot_attempts(session, slot)
    error = attempts.get("error") if attempts else None
    return error if isinstance(error, str) and error else None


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
    notification (or no `digest` route in `settings.notify_routes`) is logged and not repeated
    (`sent_at` stays NULL); the digest is kept.

    Failed attempts are counted per slot in `settings.digest_attempts`: `DigestFailed` and
    `LLMRejected` are recorded (not raised); after `MAX_DIGEST_ATTEMPTS` the slot is left alone,
    and between attempts there is a pause of `DIGEST_RETRY_PAUSE`. A new slot starts from zero.
    Budget, peak-hours, auth and network errors propagate and are not counted.
    """
    settings = get_settings()
    now = now or datetime.now(UTC)
    tz = ZoneInfo(settings.app_tz)
    slot = _current_slot(session, now, tz)
    if slot is None:
        return 0
    attempts = _slot_attempts(session, slot)
    if attempts is not None:
        if attempts["count"] >= MAX_DIGEST_ATTEMPTS:
            return 0
        last_at = _parse_iso(attempts.get("last_at"))
        if last_at is not None and now - last_at < DIGEST_RETRY_PAUSE:
            return 0
    # The lock covers the build and the commit: another builder (the "build now" button) must
    # not see these posts without `digest_id`. The notification goes after the lock is released.
    with digest_lock(session) as got:
        if not got:
            logger.info("digest for slot %s: already being built elsewhere, skipped", slot)
            return 0
        try:
            digest = build_digest(session, now, llm)
        except (DigestFailed, LLMRejected) as exc:
            count = (attempts["count"] if attempts else 0) + 1
            logger.warning(
                "digest for slot %s failed (attempt %d of %d): %s",
                slot.isoformat(),
                count,
                MAX_DIGEST_ATTEMPTS,
                exc,
            )
            set_setting(
                session,
                DIGEST_ATTEMPTS_KEY,
                {
                    "slot": slot.isoformat(),
                    "count": count,
                    "last_at": now.isoformat(),
                    "error": str(exc)[:ERROR_MAX],
                },
            )
            session.commit()
            return 0
        if digest is None:
            return 0
        if attempts is not None:
            set_setting(session, DIGEST_ATTEMPTS_KEY, None)
        # The digest is saved before the notification: a bot failure must not lose it.
        session.commit()
    logger.info("digest %s built for slot %s", digest.id, slot.isoformat())

    target = notify_target(session, "digest")
    if target is None:
        logger.info("digest %s: no notification route for digests, no notification", digest.id)
        return 1
    try:
        send_via_target(
            session, target, format_notification(digest, tz, settings.admin_url), send=send
        )
    except BotError as exc:
        logger.warning("digest %s: notification not sent: %s", digest.id, exc)
        return 1
    digest.sent_at = now
    session.commit()
    return 1
