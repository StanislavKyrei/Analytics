"""Worker tick logic: history backfill and polling of new posts, one channel at a time.

The queue is the `channels.status` column ('new' / 'backfill' / 'active'). Everything here is
testable without the loop: `run_tick` is a single pass, `worker/main.py` only repeats it.
"""

import logging
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from core.collector.channels import REVIEW_PERIODS, request_pause, subtract_months
from core.collector.store import apply_text_change, save_posts
from core.collector.telegram import (
    ChannelNotFound,
    FloodWaitTooLong,
    NotAChannel,
    TelegramCollector,
    TelegramNotAuthorized,
)
from core.db.models import Channel, Post, TgAccount
from core.db.settings import get_setting, set_setting
from core.secrets_box import SecretUnreadable
from core.telegram_setup import ClientParams, account_client_params, active_account

log = logging.getLogger(__name__)

BACKFILL_BATCH = 500
DEFAULT_POLL_INTERVAL_HOURS = 3.0
DEFAULT_RECHECK_INTERVAL_HOURS = 24
DEFAULT_RECHECK_WINDOW_DAYS = 3
# settings key: ISO UTC time before which no Telegram request is made (after a long FloodWait)
FLOOD_UNTIL_KEY = "telegram_flood_until"
FLOOD_UNTIL_MARGIN_SECONDS = 5

SessionFactory = Callable[[], AbstractContextManager[Session]]
CollectorFactory = Callable[[ClientParams, Callable[[], float]], TelegramCollector]

# Fixed texts for `tg_accounts.last_error` (never the text of an exception: it may carry secrets).
ERROR_NOT_AUTHORIZED = "Сессия не авторизована — войдите в аккаунт заново"
ERROR_SECRET_UNREADABLE = "Секреты аккаунта не читаются — введите api_hash и войдите заново"


class TickResult(NamedTuple):
    # 'new' channels that were resolved: 'backfill' or 'rejected'; for analyze_only channels
    # (quick_fetch_step) 'review' or 'rejected'
    resolved: int
    backfilled: int  # channels that got a history batch
    polled: int  # channels polled for new posts
    errors: int  # channels that failed (logged, the others went on)
    # Telegram status for the worker status block: 'ok' | 'no_account' | 'not_authorized' |
    # 'secret_unreadable' | 'flood_wait' (Telegram paused until `telegram_flood_until`).
    # 'ok' also covers a tick with no Telegram work (nothing was connected).
    telegram: str = "ok"
    rechecked: int = 0  # posts asked about by the re-check pass (not channels)


# Telegram status codes that were already logged in this process (one warning per code).
_warned_telegram: set[str] = set()

_TELEGRAM_WARNINGS = {
    "no_account": "No active Telegram account: skipping channel work (add one in /dev)",
    "not_authorized": "Telegram account is not authorized: skipping channel work",
    "secret_unreadable": "Telegram account secrets are unreadable: skipping channel work",
}


def _warn_once(code: str) -> None:
    if code not in _warned_telegram:
        _warned_telegram.add(code)
        log.warning(_TELEGRAM_WARNINGS[code])


def _mark_account_error(session: Session, account_id: int, text: str) -> None:
    """Account -> 'error' with a fixed Russian `last_error`; commits."""
    account = session.get(TgAccount, account_id)
    if account is not None:
        account.status = "error"
        account.last_error = text
        session.commit()


def poll_interval(session: Session) -> timedelta:
    """Poll interval from the settings table (`poll_interval_hours`)."""
    value: Any = get_setting(session, "poll_interval_hours")
    if isinstance(value, bool) or not isinstance(value, int | float) or value <= 0:
        value = DEFAULT_POLL_INTERVAL_HOURS
    return timedelta(hours=float(value))


def recheck_interval(session: Session) -> timedelta:
    """How often the recent posts of a channel are re-checked (`recheck_interval_hours`)."""
    value: Any = get_setting(session, "recheck_interval_hours")
    if isinstance(value, bool) or not isinstance(value, int | float) or value <= 0:
        value = DEFAULT_RECHECK_INTERVAL_HOURS
    return timedelta(hours=float(value))


def recheck_window(session: Session) -> timedelta:
    """How far back the re-check goes: posts not older than this (`recheck_window_days`)."""
    value: Any = get_setting(session, "recheck_window_days")
    if isinstance(value, bool) or not isinstance(value, int | float) or value <= 0:
        value = DEFAULT_RECHECK_WINDOW_DAYS
    return timedelta(days=float(value))


def flood_until(session: Session) -> datetime | None:
    """The time Telegram is paused until (`telegram_flood_until`); None when absent or garbage."""
    value: Any = get_setting(session, FLOOD_UNTIL_KEY)
    if not isinstance(value, str):
        return None
    try:
        until = datetime.fromisoformat(value)
    except ValueError:
        return None
    return until if until.tzinfo else until.replace(tzinfo=UTC)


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

    session.flush()  # the cursors above are written first
    if finished:
        # Conditional: an admin pause set during the batch must not be overwritten.
        session.execute(
            update(Channel)
            .where(Channel.id == channel.id, Channel.status == "backfill")
            .values(status="active", last_polled_at=now, last_recheck_at=now)
        )
        session.refresh(channel)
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


async def recheck_step(
    session: Session,
    collector: TelegramCollector,
    channel: Channel,
    now: datetime | None = None,
) -> int:
    """Re-read the recent posts of a channel; return the number of posts asked about.

    Posts with `date >= now - recheck_window` and `deleted_at IS NULL` go to `fetch_by_ids`.
    Found: `views`, `forwards`, `reactions` are updated and the text goes through
    `apply_text_change` (version, maybe back to 'new'). Not found (None): `deleted_at = now`, the
    row stays. `last_recheck_at = now` even when there was nothing to ask. The caller commits.
    """
    now = now or datetime.now(UTC)
    username = _require_username(channel)
    posts = list(
        session.scalars(
            select(Post)
            .where(
                Post.channel_id == channel.id,
                Post.date >= now - recheck_window(session),
                Post.deleted_at.is_(None),
            )
            .order_by(Post.tg_msg_id)
        )
    )
    found = await collector.fetch_by_ids(username, [p.tg_msg_id for p in posts])
    for post in posts:
        message = found.get(post.tg_msg_id)
        if message is None:
            post.deleted_at = now
            continue
        post.views = message["views"]
        post.forwards = message["forwards"]
        post.reactions = message["reactions"]
        apply_text_change(session, post, message["text"], message["edit_date"], now)
    channel.last_recheck_at = now
    session.flush()
    return len(posts)


def _channel_ids(session: Session, *conditions: Any) -> list[int]:
    return list(session.scalars(select(Channel.id).where(*conditions).order_by(Channel.id)))


async def _record_connection(
    session: Session, collector: TelegramCollector, account_id: int, now: datetime
) -> None:
    """The connection worked: `last_check_at = now`, and `me` if it is still empty.

    `whoami` failing (network, FloodWait) is logged and does not stop the tick.
    """
    account = session.get(TgAccount, account_id)
    if account is None:
        return
    account.last_check_at = now
    if not account.me:
        try:
            account.me = await collector.whoami()
        except FloodWaitTooLong:
            session.commit()  # the connection worked; `run_tick` records the pause
            raise
        except Exception as exc:
            log.warning("could not read the Telegram account name: %s", type(exc).__name__)
    session.commit()


async def run_tick(
    session_factory: SessionFactory,
    collector_factory: CollectorFactory,
    now: datetime | None = None,
    force_poll: bool = False,
    backfill_limit: int = BACKFILL_BATCH,
) -> TickResult:
    """One worker pass: resolve every 'new' channel, a history batch for every 'backfill'
    channel (including just resolved ones), then a poll of every 'active' channel that is due
    (`force_poll` ignores the interval), then a re-check of recent posts of every 'active'
    channel whose `last_recheck_at` is empty or older than `recheck_interval_hours`.

    The active Telegram account is read from the database on every tick, so a change in the
    admin applies on the next tick. Checked in order (the collector factory is not called until
    the last step, each warning is logged once per process): no active account ->
    'no_account'; status not 'authorized' or no session -> 'not_authorized' (no connection);
    secrets that do not decrypt -> 'secret_unreadable' (account -> 'error');
    `settings.telegram_flood_until` in the future -> 'flood_wait' (no connection, no requests);
    no work -> 'ok' (no connection); the server says the session is not authorized ->
    'not_authorized' (account -> 'error'). A successful connection writes `last_check_at` and
    `me` of the account. A FloodWait over FLOOD_WAIT_INLINE_MAX (`FloodWaitTooLong`) stops the tick:
    rollback, `telegram_flood_until = now + seconds + 5 s`, 'flood_wait'.
    `last_error` is always a fixed Russian text. An error in one channel is logged and
    rolled back; the rest go on.
    """
    now = now or datetime.now(UTC)

    with session_factory() as session:
        account = active_account(session)
        if account is None:
            _warn_once("no_account")
            return TickResult(0, 0, 0, 0, "no_account")
        account_id = account.id
        if account.status != "authorized" or not account.session_enc:
            _warn_once("not_authorized")
            return TickResult(0, 0, 0, 0, "not_authorized")
        try:
            params = account_client_params(account)
        except SecretUnreadable:
            _mark_account_error(session, account_id, ERROR_SECRET_UNREADABLE)
            _warn_once("secret_unreadable")
            return TickResult(0, 0, 0, 0, "secret_unreadable")
        paused_until = flood_until(session)
        if paused_until is not None and paused_until > now:
            return TickResult(0, 0, 0, 0, "flood_wait")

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
        recheck_due = now - recheck_interval(session)
        recheck_ids = _channel_ids(
            session,
            Channel.status == "active",
            or_(Channel.last_recheck_at.is_(None), Channel.last_recheck_at <= recheck_due),
        )
        if not new_ids and not backfill_ids and not poll_ids and not recheck_ids:
            return TickResult(0, 0, 0, 0)

        resolved = backfilled = polled = errors = rechecked = 0
        telegram = "ok"
        try:
            async with collector_factory(params, lambda: request_pause(session)) as collector:
                await _record_connection(session, collector, account_id, now)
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
                    except FloodWaitTooLong:
                        raise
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
                    except FloodWaitTooLong:
                        raise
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
                    except FloodWaitTooLong:
                        raise
                    except Exception:
                        session.rollback()
                        errors += 1
                        log.exception("poll failed for %s", label)

                for channel_id in recheck_ids:
                    channel = session.get(Channel, channel_id)
                    if channel is None or channel.status != "active":
                        continue
                    label = _label(channel)
                    try:
                        asked = await recheck_step(session, collector, channel, now)
                        session.commit()
                        rechecked += asked
                        log.info("recheck %s: %s posts", label, asked)
                    except FloodWaitTooLong:
                        raise
                    except Exception:
                        session.rollback()
                        errors += 1
                        log.exception("recheck failed for %s", label)
        except TelegramNotAuthorized:
            telegram = "not_authorized"
            _mark_account_error(session, account_id, ERROR_NOT_AUTHORIZED)
            _warn_once("not_authorized")
        except FloodWaitTooLong as exc:
            session.rollback()
            until = now + timedelta(seconds=exc.seconds + FLOOD_UNTIL_MARGIN_SECONDS)
            set_setting(session, FLOOD_UNTIL_KEY, until.isoformat())
            session.commit()
            telegram = "flood_wait"
            log.warning(
                "Telegram FloodWait of %s s: no requests until %s", exc.seconds, until.isoformat()
            )
    return TickResult(resolved, backfilled, polled, errors, telegram, rechecked)
