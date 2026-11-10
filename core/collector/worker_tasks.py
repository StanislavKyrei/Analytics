"""Worker tick logic: history backfill and polling of new posts, one channel at a time.

The queue is the `channels.status` column ('new' / 'backfill' / 'active'). Everything here is
testable without the loop: `run_tick` is a single pass, `worker/main.py` only repeats it.
"""

import logging
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from core.collector.channels import REVIEW_PERIODS, request_pause, subtract_months
from core.collector.store import save_posts
from core.collector.telegram import (
    ChannelNotFound,
    NotAChannel,
    TelegramCollector,
    TelegramNotAuthorized,
)
from core.config import Settings
from core.db.models import Channel
from core.db.settings import get_setting

log = logging.getLogger(__name__)

BACKFILL_BATCH = 500
DEFAULT_POLL_INTERVAL_HOURS = 3.0

SessionFactory = Callable[[], AbstractContextManager[Session]]
CollectorFactory = Callable[[Settings, Callable[[], float]], TelegramCollector]


class TickResult(NamedTuple):
    # 'new' channels that were resolved: 'backfill' or 'rejected'; for analyze_only channels
    # (quick_fetch_step) 'review' or 'rejected'
    resolved: int
    backfilled: int  # channels that got a history batch
    polled: int  # channels polled for new posts
    errors: int  # channels that failed (logged, the others went on)
    # Telegram status for the worker status block: 'ok' | 'no_credentials' | 'no_session' |
    # 'not_authorized'. 'ok' also covers a tick with no Telegram work (nothing was connected).
    telegram: str = "ok"


# Telegram status codes that were already logged in this process (one warning per code).
_warned_telegram: set[str] = set()

_TELEGRAM_WARNINGS = {
    "no_credentials": "TG_API_ID / TG_API_HASH are not set: Telegram is skipped",
    "no_session": "Telegram session file not found: skipping channel work (run the login)",
    "not_authorized": "Telegram session is not authorized: skipping channel work",
}


def _warn_once(code: str) -> None:
    if code not in _warned_telegram:
        _warned_telegram.add(code)
        log.warning(_TELEGRAM_WARNINGS[code])


def has_credentials(settings: Settings) -> bool:
    """TG_API_ID and TG_API_HASH are both set (the values are never logged)."""
    return bool(
        settings.tg_api_id
        and settings.tg_api_hash is not None
        and settings.tg_api_hash.get_secret_value()
    )


def session_file_exists(settings: Settings) -> bool:
    """Telethon appends '.session' to the path when it has no such suffix."""
    path = settings.tg_session_path
    if not path:
        return False
    return Path(path).is_file() or Path(path + ".session").is_file()


def poll_interval(session: Session) -> timedelta:
    """Poll interval from the settings table (`poll_interval_hours`)."""
    value: Any = get_setting(session, "poll_interval_hours")
    if isinstance(value, bool) or not isinstance(value, int | float) or value <= 0:
        value = DEFAULT_POLL_INTERVAL_HOURS
    return timedelta(hours=float(value))


def _label(channel: Channel) -> str:
    return f"@{channel.username}" if channel.username else str(channel.tg_id)


def _require_username(channel: Channel) -> str:
    if not channel.username:
        raise ValueError(f"channel {channel.tg_id} has no username")
    return channel.username


def _reject(channel: Channel, reason: str) -> str:
    channel.status = "rejected"
    channel.error = reason
    return channel.status


async def _fetch_info(
    session: Session, collector: TelegramCollector, channel: Channel
) -> dict[str, Any] | None:
    """Get the channel info from Telegram and fill the common fields.

    Returns the info dict on success (tg_id, canonical username, title, description are set on
    the channel; status is untouched). Unknown username, a chat/user instead of a channel, or a
    tg_id that belongs to another live channel -> the channel becomes 'rejected' (Russian
    `error`) and None is returned. Any other exception (network, FloodWait) propagates.
    """
    username = _require_username(channel)
    try:
        info = await collector.get_channel_info(username)
    except ChannelNotFound:
        _reject(channel, "Канал не найден")
        return None
    except NotAChannel:
        _reject(channel, "Это не канал (чат или пользователь)")
        return None

    other = session.scalar(
        select(Channel).where(
            Channel.tg_id == info["tg_id"], Channel.id != channel.id, Channel.status != "rejected"
        )
    )
    if other is not None:
        _reject(channel, f"Уже добавлен как @{other.username or other.tg_id}")
        return None

    channel.tg_id = info["tg_id"]
    channel.username = info["username"] or channel.username
    channel.title = info["title"]
    channel.description = info["description"]
    channel.error = None
    return info


async def resolve_step(
    session: Session,
    collector: TelegramCollector,
    channel: Channel,
    now: datetime | None = None,
) -> str:
    """Resolve a 'new' channel through Telegram; return its new status.

    Success -> 'backfill' (tg_id, canonical username, title, description, period and
    approximate total are filled). Unknown username, a chat/user instead of a channel, or a tg_id
    that belongs to another live channel -> 'rejected' with a Russian `error`. Any other
    exception (network, FloodWait) propagates: the channel stays 'new' and is retried next tick.
    `analyze_only` channels are left alone (see `quick_fetch_step`). The caller commits.
    """
    if channel.analyze_only:
        return channel.status
    now = now or datetime.now(UTC)
    info = await _fetch_info(session, collector, channel)
    if info is None:
        return channel.status
    channel.backfill_since = subtract_months(now, channel.backfill_months or 1)
    channel.backfill_total = info["total_messages"]
    channel.status = "backfill"
    session.flush()
    return channel.status


async def quick_fetch_step(
    session: Session,
    collector: TelegramCollector,
    channel: Channel,
    now: datetime | None = None,
) -> str:
    """Quick analysis data for a 'new' + `analyze_only` channel; return its new status.

    Same info and the same rejections as `resolve_step`. Success -> 'review' with
    `quick = {"counts": {"1": n, "3": n, "6": n, "12": n}, "sample": [...up to 50 latest texts],
    "suggestion": None}`; no backfill fields are set and no posts are saved. Other exceptions
    propagate (the channel stays 'new'). The caller commits.
    """
    now = now or datetime.now(UTC)
    info = await _fetch_info(session, collector, channel)
    if info is None:
        return channel.status
    username = _require_username(channel)
    counts = {
        str(k): await collector.count_since(username, subtract_months(now, k))
        for k in REVIEW_PERIODS
    }
    sample = await collector.fetch_sample(username)
    channel.quick = {"counts": counts, "sample": sample, "suggestion": None}
    channel.status = "review"
    session.flush()
    return channel.status


async def backfill_step(
    session: Session,
    collector: TelegramCollector,
    channel: Channel,
    limit: int = BACKFILL_BATCH,
    now: datetime | None = None,
) -> bool:
    """Load one batch of history (newest to oldest); return True when the backfill is done.

    The batch is finished (status -> 'active') when it is empty or its oldest message is
    older than `backfill_since` (older posts are not saved). A short batch does NOT end it:
    `limit` also counts service messages, so the next empty batch is the reliable signal.
    The caller commits.
    """
    now = now or datetime.now(UTC)
    username = _require_username(channel)
    messages = [
        m
        async for m in collector.iter_history(
            username, offset_id=channel.backfill_offset_id or 0, limit=limit
        )
    ]

    finished = not messages
    if messages:
        since = channel.backfill_since
        finished = since is not None and min(m["date"] for m in messages) < since
        keep = messages if since is None else [m for m in messages if m["date"] >= since]
        save_posts(session, channel, keep, is_backfill=True)
        channel.backfill_offset_id = min(m["tg_msg_id"] for m in messages)
        channel.backfill_done = (channel.backfill_done or 0) + len(messages)
        channel.last_msg_id = max(channel.last_msg_id or 0, max(m["tg_msg_id"] for m in messages))

    if finished:
        channel.status = "active"
        channel.last_polled_at = now
    session.flush()
    return finished


async def poll_step(
    session: Session,
    collector: TelegramCollector,
    channel: Channel,
    now: datetime | None = None,
) -> int:
    """Fetch posts newer than `last_msg_id`; return the number of NEW rows saved.

    `last_polled_at` is updated even when nothing new arrived. The caller commits.
    """
    now = now or datetime.now(UTC)
    username = _require_username(channel)
    messages = [m async for m in collector.iter_new(username, min_id=channel.last_msg_id or 0)]
    created = save_posts(session, channel, messages, is_backfill=False)
    if messages:
        channel.last_msg_id = max(channel.last_msg_id or 0, max(m["tg_msg_id"] for m in messages))
    channel.last_polled_at = now
    session.flush()
    return created


def _channel_ids(session: Session, *conditions: Any) -> list[int]:
    return list(session.scalars(select(Channel.id).where(*conditions).order_by(Channel.id)))


async def run_tick(
    session_factory: SessionFactory,
    collector_factory: CollectorFactory,
    settings: Settings,
    now: datetime | None = None,
    force_poll: bool = False,
    backfill_limit: int = BACKFILL_BATCH,
) -> TickResult:
    """One worker pass: resolve every 'new' channel, a history batch for every 'backfill'
    channel (including just resolved ones), then a poll of every 'active' channel that is due
    (`force_poll` ignores the interval).

    Without TG_API_ID/TG_API_HASH (checked first, the collector factory is not called) or
    without a session file Telegram is skipped; the result carries the status code
    (`TickResult.telegram`) and each warning is logged once per process. The collector is
    connected only when there is work; an unauthorized session -> 'not_authorized'. An error
    in one channel is logged and rolled back; the rest go on.
    """
    if not has_credentials(settings):
        _warn_once("no_credentials")
        return TickResult(0, 0, 0, 0, "no_credentials")
    if not session_file_exists(settings):
        _warn_once("no_session")
        return TickResult(0, 0, 0, 0, "no_session")
    now = now or datetime.now(UTC)

    with session_factory() as session:
        new_ids = _channel_ids(session, Channel.status == "new")
        backfill_ids = _channel_ids(session, Channel.status == "backfill")
        due = now - poll_interval(session)
        poll_ids = _channel_ids(
            session,
            Channel.status == "active",
            *(
                []
                if force_poll
                else [or_(Channel.last_polled_at.is_(None), Channel.last_polled_at <= due)]
            ),
        )
        if not new_ids and not backfill_ids and not poll_ids:
            return TickResult(0, 0, 0, 0)

        resolved = backfilled = polled = errors = 0
        telegram = "ok"
        try:
            async with collector_factory(settings, lambda: request_pause(session)) as collector:
                for channel_id in new_ids:
                    channel = session.get(Channel, channel_id)
                    if channel is None or channel.status != "new":
                        continue
                    label = _label(channel)
                    try:
                        step = quick_fetch_step if channel.analyze_only else resolve_step
                        status = await step(session, collector, channel, now)
                        session.commit()
                        resolved += 1
                        log.info("resolve %s: -> %s %s", label, status, channel.error or "")
                    except Exception:
                        session.rollback()
                        errors += 1
                        log.exception("resolve failed for %s", label)
                if new_ids:  # channels that just became 'backfill' start loading right away
                    backfill_ids = _channel_ids(session, Channel.status == "backfill")

                for channel_id in backfill_ids:
                    channel = session.get(Channel, channel_id)
                    if channel is None or channel.status != "backfill":
                        continue
                    label = _label(channel)
                    try:
                        done = await backfill_step(session, collector, channel, backfill_limit, now)
                        session.commit()
                        backfilled += 1
                        log.info(
                            "backfill %s: %s messages so far%s",
                            label,
                            channel.backfill_done,
                            ", done -> active" if done else "",
                        )
                    except Exception:
                        session.rollback()
                        errors += 1
                        log.exception("backfill failed for %s", label)

                for channel_id in poll_ids:
                    channel = session.get(Channel, channel_id)
                    if channel is None or channel.status != "active":
                        continue
                    label = _label(channel)
                    try:
                        created = await poll_step(session, collector, channel, now)
                        session.commit()
                        polled += 1
                        log.info("poll %s: %s new posts", label, created)
                    except Exception:
                        session.rollback()
                        errors += 1
                        log.exception("poll failed for %s", label)
        except TelegramNotAuthorized:
            telegram = "not_authorized"
            _warn_once("not_authorized")
    return TickResult(resolved, backfilled, polled, errors, telegram)
