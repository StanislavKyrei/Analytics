"""Worker tick logic: history backfill and polling of new posts, channel jobs run in parallel.

The queue is the `channels.status` column ('new' / 'backfill' / 'active'). Everything here is
testable without the loop: `run_tick` is a single pass, `worker/main.py` only repeats it.
"""

import asyncio
import logging
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

from sqlalchemy import and_, or_, select, update
from sqlalchemy.orm import Session

from core.collector.channels import (
    REVIEW_PERIODS,
    collect_concurrency,
    poll_interval,
    request_pause,
    subtract_months,
)
from core.collector.store import apply_text_change, save_posts
from core.collector.subscriptions import (
    SUB_ERR_PRIVATE,
    SUBSCRIBED_STATUSES,
    UNSUBSCRIBED_STATUSES,
    ChannelRef,
    due_subscription_ids,
    mark_join,
    mark_leave,
    subscription_step,
)
from core.collector.telegram import (
    ChannelAccessLost,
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
# a backfill job takes batches in a row until the history ends or this much time (by `clock`)
# has passed since the job started
BACKFILL_PASS_SECONDS = 300
DEFAULT_RECHECK_INTERVAL_HOURS = 24
DEFAULT_RECHECK_WINDOW_DAYS = 3
# settings key: ISO UTC time before which no Telegram request is made (after a long FloodWait)
FLOOD_UNTIL_KEY = "telegram_flood_until"
FLOOD_UNTIL_MARGIN_SECONDS = 5

SessionFactory = Callable[[], AbstractContextManager[Session]]
# (params, pause): the pause in seconds is read once per pass (`request_pause`)
CollectorFactory = Callable[[ClientParams, float], TelegramCollector]

# Fixed texts for `tg_accounts.last_error` (never the text of an exception: it may carry secrets).
ERROR_NOT_AUTHORIZED = "Сессия не авторизована — войдите в аккаунт заново"
ERROR_SECRET_UNREADABLE = "Секреты аккаунта не читаются — введите api_hash и войдите заново"


class TickResult(NamedTuple):
    # 'new' channels that were resolved: 'backfill' or 'rejected'; for analyze_only channels
    # (quick_fetch_step) 'review' or 'rejected'
    resolved: int
    backfilled: int  # channels that got at least one history batch
    polled: int  # channels polled for new posts
    errors: int  # channels that failed (logged, the others went on)
    # Telegram status for the worker status block: 'ok' | 'no_account' | 'not_authorized' |
    # 'secret_unreadable' | 'flood_wait' (Telegram paused until `telegram_flood_until`).
    # 'ok' also covers a tick with no Telegram work (nothing was connected).
    telegram: str = "ok"
    rechecked: int = 0  # posts asked about by the re-check pass (not channels)
    subscribed: int = 0  # subscription operations (`subscription_step`) done

    @property
    def did_work(self) -> bool:
        """Something was collected or subscribed (errors alone are not work)."""
        return any((self.resolved, self.backfilled, self.polled, self.rechecked, self.subscribed))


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
    if channel.username:
        return f"@{channel.username}"
    return str(channel.tg_id) if channel.tg_id is not None else f"channel {channel.id}"


def _readable_clause(account_id: int) -> Any:
    """SQL twin of `_readable`."""
    return or_(
        Channel.username.is_not(None),
        and_(Channel.subscription == "joined", Channel.subscribed_account_id == account_id),
    )


def _readable(channel: Channel, account_id: int) -> bool:
    """A public channel is always readable; a private one only when joined by the active
    account (its `access_hash` belongs to that account)."""
    if channel.username:
        return True
    return channel.subscription == "joined" and channel.subscribed_account_id == account_id


def _rebind_subscriptions(session: Session, account_id: int) -> int:
    """The active account changed: 'joined'/'pending' rows held by another account (or none)
    that still need the subscription (`wants_subscription`) -> 'want_join'. No Telegram,
    only flushes; returns the number of rows."""
    result = session.execute(
        update(Channel)
        .where(
            Channel.subscription.in_(("joined", "pending")),
            Channel.subscribed_account_id.is_distinct_from(account_id),
            Channel.status.not_in(UNSUBSCRIBED_STATUSES),
            or_(Channel.username.is_(None), Channel.status.in_(SUBSCRIBED_STATUSES)),
        )
        .values(subscription="want_join", subscription_error=None)
        .execution_options(synchronize_session=False)
    )
    session.flush()
    return result.rowcount or 0


def _access_lost(session: Session, channel_id: int, label: str) -> None:
    """Telegram refused to read the channel (`ChannelAccessLost`): the step is rolled back,
    the subscription -> 'error' `SUB_ERR_PRIVATE`; commits."""
    session.rollback()
    channel = session.get(Channel, channel_id)
    if channel is not None:
        channel.subscription = "error"
        channel.subscription_error = SUB_ERR_PRIVATE
        session.commit()
    log.warning("no access to %s: subscription -> error", label)


def _ref(channel: Channel) -> ChannelRef:
    """How the collector addresses the channel: username (public) or tg_id + access_hash.

    A private channel (no username) without tg_id/access_hash (not joined yet) is unreadable:
    ValueError, the channel is rolled back like any other step failure.
    """
    if not channel.username and (channel.tg_id is None or channel.access_hash is None):
        raise ValueError(f"channel {channel.id} has neither username nor tg_id + access_hash")
    return ChannelRef(channel.username or None, channel.tg_id, channel.access_hash)


def _reject(session: Session, channel: Channel, reason: str) -> str:
    """-> 'rejected' with a Russian `error`; the subscription is dropped (`mark_leave`)."""
    channel.status = "rejected"
    channel.error = reason
    mark_leave(session, channel)
    return channel.status


async def _fetch_info(
    session: Session, collector: TelegramCollector, channel: Channel
) -> dict[str, Any] | None:
    """Get the channel info from Telegram and fill the common fields.

    Returns the info dict on success (tg_id, canonical username, title, description are set on
    the channel; status is untouched; a private channel keeps `username` NULL). Unknown
    username, a chat/user instead of a channel, or a tg_id that belongs to another live channel
    -> the channel becomes 'rejected' (Russian `error`, `mark_leave`) and None is returned. Any
    other exception (network, FloodWait, ChannelAccessLost) propagates.
    """
    ref = _ref(channel)
    try:
        info = await collector.get_channel_info(ref)
    except ChannelNotFound:
        _reject(session, channel, "Канал не найден")
        return None
    except NotAChannel:
        _reject(session, channel, "Это не канал (чат или пользователь)")
        return None

    other = session.scalar(
        select(Channel).where(
            Channel.tg_id == info["tg_id"], Channel.id != channel.id, Channel.status != "rejected"
        )
    )
    if other is not None:
        _reject(session, channel, f"Уже добавлен как @{other.username or other.tg_id}")
        return None

    channel.tg_id = info["tg_id"]
    if ref.username:  # a private channel stays without a username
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
    approximate total are filled; a public channel gets `mark_join`, a private one is already
    joined). Unknown username, a chat/user instead of a channel, or a tg_id that belongs to
    another live channel -> 'rejected' with a Russian `error`. Any other exception (network,
    FloodWait) propagates: the channel stays 'new' and is retried next tick.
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
    if channel.username:
        mark_join(channel)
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
    ref = _ref(channel)
    counts = {
        str(k): await collector.count_since(ref, subtract_months(now, k)) for k in REVIEW_PERIODS
    }
    sample = await collector.fetch_sample(ref)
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
    ref = _ref(channel)
    messages = [
        m
        async for m in collector.iter_history(
            ref, offset_id=channel.backfill_offset_id or 0, limit=limit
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
    ref = _ref(channel)
    messages = [m async for m in collector.iter_new(ref, min_id=channel.last_msg_id or 0)]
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
    ref = _ref(channel)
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
    found = await collector.fetch_by_ids(ref, [p.tg_msg_id for p in posts])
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


class _Job(NamedTuple):
    """One channel's work in a pass: its steps in order (`_JOB_STATUS` keys)."""

    channel_id: int
    kinds: tuple[str, ...]


# the status a channel must have for a step to run (checked before each step)
_JOB_STATUS = {"resolve": "new", "backfill": "backfill", "poll": "active", "recheck": "active"}


def _build_jobs(
    new_ids: list[int], backfill_ids: list[int], poll_ids: list[int], recheck_ids: list[int]
) -> list[_Job]:
    """One job per channel, in order resolve (+ backfill) -> poll (+ recheck) -> backfill ->
    recheck. A channel that is due for both poll and recheck gets one `poll` job doing both."""
    rechecks = set(recheck_ids)
    planned = [
        *((i, ("resolve", "backfill")) for i in new_ids),
        *((i, ("poll", "recheck") if i in rechecks else ("poll",)) for i in poll_ids),
        *((i, ("backfill",)) for i in backfill_ids),
        *((i, ("recheck",)) for i in recheck_ids),
    ]
    jobs: list[_Job] = []
    taken: set[int] = set()
    for channel_id, kinds in planned:
        if channel_id not in taken:
            taken.add(channel_id)
            jobs.append(_Job(channel_id, kinds))
    return jobs


@dataclass
class _Pass:
    """What the channel jobs of one `run_tick` share: inputs and the `TickResult` counters."""

    session_factory: SessionFactory
    account_id: int
    now: datetime
    backfill_limit: int
    should_stop: Callable[[], bool]
    heartbeat: Callable[[], None]
    clock: Callable[[], float]
    resolved: int = 0
    backfilled: int = 0
    polled: int = 0
    rechecked: int = 0
    subscribed: int = 0
    errors: int = 0
    # a job hit `FloodWaitTooLong`: no job or step starts after it (the TaskGroup cancels the rest)
    aborted: bool = False

    def stopped(self) -> bool:
        return self.aborted or self.should_stop()


async def _backfill(
    run: _Pass, session: Session, collector: TelegramCollector, channel: Channel, deadline: float
) -> None:
    """History batches of one channel in a row (`backfill_step`), each committed and logged.

    Stops when the history is over, `run.stopped()`, `run.clock()` reached `deadline` or the
    re-read channel (`refresh`, after `heartbeat()`) is no longer 'backfill' (admin pause or
    archive). A failed batch propagates: the batches before it stay committed, the cursor
    resumes from them. The channel counts in `backfilled` once, after its first batch.
    """
    label = _label(channel)
    counted = False
    while True:
        done = await backfill_step(session, collector, channel, run.backfill_limit, run.now)
        session.commit()
        if not counted:
            run.backfilled += 1
            counted = True
        log.info(
            "backfill %s: %s messages so far%s",
            label,
            channel.backfill_done,
            ", done -> active" if done else "",
        )
        if done or run.stopped() or run.clock() >= deadline:
            return
        run.heartbeat()
        session.refresh(channel)
        if channel.status != "backfill":
            return


async def _run_step(
    run: _Pass,
    session: Session,
    collector: TelegramCollector,
    kind: str,
    channel: Channel,
    deadline: float,
) -> None:
    """One step of a job: the `*_step`, commit, its counter and log line (`backfill`: batches
    in a row until `deadline`, see `_backfill`)."""
    label = _label(channel)
    if kind == "resolve":
        step = quick_fetch_step if channel.analyze_only else resolve_step
        status = await step(session, collector, channel, run.now)
        session.commit()
        run.resolved += 1
        log.info("resolve %s: -> %s %s", label, status, channel.error or "")
    elif kind == "backfill":
        await _backfill(run, session, collector, channel, deadline)
    elif kind == "poll":
        created = await poll_step(session, collector, channel, run.now)
        session.commit()
        run.polled += 1
        log.info("poll %s: %s new posts", label, created)
    else:
        asked = await recheck_step(session, collector, channel, run.now)
        session.commit()
        run.rechecked += asked
        log.info("recheck %s: %s posts", label, asked)


async def _channel_job(run: _Pass, collector: TelegramCollector, job: _Job) -> None:
    """Run the steps of one channel in its own session from `session_factory`.

    Before each step the channel is re-read: gone, another status (`_JOB_STATUS`) or unreadable
    -> the step is skipped; `run.stopped()` -> no step after the first. A failed step is
    rolled back and counted in `errors` (`ChannelAccessLost` -> `_access_lost`), the next step
    still runs; `heartbeat()` after every step tried. `FloodWaitTooLong` -> rollback, re-raised.
    Cancelled (another job's `FloodWaitTooLong`) -> closing the session rolls back the step.
    The history time budget `BACKFILL_PASS_SECONDS` counts from the job start.
    """
    deadline = run.clock() + BACKFILL_PASS_SECONDS
    with run.session_factory() as session:
        for index, kind in enumerate(job.kinds):
            if index and run.stopped():
                break
            channel = session.get(Channel, job.channel_id)
            if (
                channel is None
                or channel.status != _JOB_STATUS[kind]
                or not _readable(channel, run.account_id)
            ):
                continue
            label = _label(channel)
            try:
                await _run_step(run, session, collector, kind, channel, deadline)
            except FloodWaitTooLong:
                session.rollback()
                raise
            except ChannelAccessLost:
                _access_lost(session, job.channel_id, label)
                run.errors += 1
            except Exception:
                session.rollback()
                run.errors += 1
                log.exception("%s failed for %s", kind, label)
            run.heartbeat()


async def _run_jobs(
    run: _Pass, collector: TelegramCollector, jobs: list[_Job], concurrency: int
) -> None:
    """All jobs as tasks of one `TaskGroup`, at most `concurrency` at a time.

    The `Semaphore` is FIFO, so jobs start in list order (poll before backfill). `run.stopped()`
    is checked when a job gets its slot: true -> the job is skipped. A job's
    `FloodWaitTooLong` sets `run.aborted` and leaves the group, which cancels the other tasks
    (their sessions close with rollback) and raises it in an `ExceptionGroup`.
    """
    semaphore = asyncio.Semaphore(max(concurrency, 1))

    async def guarded(job: _Job) -> None:
        async with semaphore:
            if run.stopped():
                return
            try:
                await _channel_job(run, collector, job)
            except FloodWaitTooLong:
                run.aborted = True  # set before the slot is freed: no next job starts
                raise

    async with asyncio.TaskGroup() as group:
        for job in jobs:
            group.create_task(guarded(job))


async def run_tick(
    session_factory: SessionFactory,
    collector_factory: CollectorFactory,
    now: datetime | None = None,
    force_poll: bool = False,
    backfill_limit: int = BACKFILL_BATCH,
    should_stop: Callable[[], bool] = lambda: False,
    heartbeat: Callable[[], None] = lambda: None,
    concurrency: int | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> TickResult:
    """One worker pass: subscription operations first (`subscription_step` for the channels of
    `due_subscription_ids`: 'want_leave', 'want_join', due 'pending') in the main session, then
    one job per channel (`_build_jobs`, `_channel_job`: own session from `session_factory`;
    `_run_jobs`: at most `concurrency` at a time, `None` -> `collect_concurrency`, read once per
    pass): resolve of every 'new' channel plus its history when it became 'backfill',
    a poll of every due 'active' channel (`force_poll` ignores the interval) plus the re-check
    when that is due too, the history of every 'backfill' channel (`_backfill`: batches in a
    row until it ends, a pause, `should_stop` or `BACKFILL_PASS_SECONDS` by `clock`), a
    re-check of recent posts of every other 'active' channel whose `last_recheck_at` is empty
    or older than `recheck_interval_hours`. A private channel is read only when joined by the
    active account (`_readable`); the channel lists are taken after the subscription loop, so a
    private 'new' joined in this tick is resolved in it.

    The active Telegram account is read from the database on every tick, so a change in the
    admin applies on the next tick. Checked in order (the collector factory is not called until
    the last step, each warning is logged once per process): no active account ->
    'no_account'; status not 'authorized' or no session -> 'not_authorized' (no connection);
    secrets that do not decrypt -> 'secret_unreadable' (account -> 'error'); then
    'joined'/'pending' rows of another account -> 'want_join' (`_rebind_subscriptions`, no
    Telegram); `settings.telegram_flood_until` in the future -> 'flood_wait' (no connection, no
    requests); no work (an empty subscription queue, limits included, is no work) -> 'ok' (no
    connection); the server says the session is not authorized -> 'not_authorized' (account ->
    'error'). A successful connection writes `last_check_at` and `me` of the account. A
    FloodWait over FLOOD_WAIT_INLINE_MAX (`FloodWaitTooLong`) stops the tick: the other jobs are
    cancelled (rolled back), `telegram_flood_until = now + seconds + 5 s`, 'flood_wait'.
    `last_error` is always a fixed Russian text. An error in one channel is logged and
    rolled back; the rest go on. `ChannelAccessLost` while reading -> the channel's
    subscription becomes 'error' `SUB_ERR_PRIVATE` (`_access_lost`), counted in `errors`.

    `request_pause_seconds` is read once per pass and given to the factory as a number. The
    session commits after reading the channel lists. `should_stop()` true -> no further
    job, step or history batch is started (the running ones end with their commit);
    `heartbeat()` runs after every channel step and between history batches. A pass with work
    (`TickResult.did_work`) logs one `collect: …` line (duration by `clock`).
    """
    started = clock()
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
        rebound = _rebind_subscriptions(session, account_id)
        if rebound:
            session.commit()
            log.info("active account changed: %s channels -> want_join", rebound)
        paused_until = flood_until(session)
        if paused_until is not None and paused_until > now:
            return TickResult(0, 0, 0, 0, "flood_wait")

        readable = _readable_clause(account_id)

        def read_ids() -> tuple[list[int], list[int], list[int], list[int]]:
            """Channels to resolve, backfill, poll and re-check (private: joined only)."""
            due = now - poll_interval(session)
            recheck_due = now - recheck_interval(session)
            return (
                _channel_ids(session, Channel.status == "new", readable),
                _channel_ids(session, Channel.status == "backfill", readable),
                _channel_ids(
                    session,
                    Channel.status == "active",
                    readable,
                    *(
                        []
                        if force_poll
                        else [or_(Channel.last_polled_at.is_(None), Channel.last_polled_at <= due)]
                    ),
                ),
                _channel_ids(
                    session,
                    Channel.status == "active",
                    readable,
                    or_(Channel.last_recheck_at.is_(None), Channel.last_recheck_at <= recheck_due),
                ),
            )

        subscription_ids = due_subscription_ids(session, now)
        new_ids, backfill_ids, poll_ids, recheck_ids = read_ids()
        if not subscription_ids and not any((new_ids, backfill_ids, poll_ids, recheck_ids)):
            return TickResult(0, 0, 0, 0)
        pause = request_pause(session)
        if concurrency is None:
            concurrency = collect_concurrency(session)
        session.commit()  # no open transaction while Telegram is read

        run = _Pass(session_factory, account_id, now, backfill_limit, should_stop, heartbeat, clock)
        telegram = "ok"
        try:
            async with collector_factory(params, pause) as collector:
                await _record_connection(session, collector, account_id, now)
                for channel_id in subscription_ids:
                    if should_stop():
                        break
                    channel = session.get(Channel, channel_id)
                    if channel is None:
                        continue
                    label = _label(channel)
                    try:
                        state = await subscription_step(
                            session, collector, channel, account_id, now
                        )
                        session.commit()
                        run.subscribed += 1
                        log.info("subscription %s: -> %s", label, state)
                    except FloodWaitTooLong:
                        raise
                    except Exception as exc:  # no traceback: Telethon text may hold the invite
                        session.rollback()
                        run.errors += 1
                        log.warning("subscription failed for %s: %s", label, type(exc).__name__)
                    heartbeat()
                if subscription_ids:  # joined channels are read in this tick
                    new_ids, backfill_ids, poll_ids, recheck_ids = read_ids()
                    session.commit()

                jobs = _build_jobs(new_ids, backfill_ids, poll_ids, recheck_ids)
                await _run_jobs(run, collector, jobs, concurrency)
        except* TelegramNotAuthorized:
            telegram = "not_authorized"
            _mark_account_error(session, account_id, ERROR_NOT_AUTHORIZED)
            _warn_once("not_authorized")
        except* FloodWaitTooLong as group:
            # several jobs may hit it before the cancellation: the longest wait wins
            seconds = max(exc.seconds for exc in group.exceptions)
            session.rollback()
            until = now + timedelta(seconds=seconds + FLOOD_UNTIL_MARGIN_SECONDS)
            set_setting(session, FLOOD_UNTIL_KEY, until.isoformat())
            session.commit()
            telegram = "flood_wait"
            log.warning(
                "Telegram FloodWait of %s s: no requests until %s", seconds, until.isoformat()
            )
    result = TickResult(
        run.resolved,
        run.backfilled,
        run.polled,
        run.errors,
        telegram,
        run.rechecked,
        run.subscribed,
    )
    if result.did_work:
        log.info(
            "collect: resolved=%s backfill=%s polled=%s rechecked=%s subscribed=%s errors=%s "
            "telegram=%s in %.0f s",
            result.resolved,
            result.backfilled,
            result.polled,
            result.rechecked,
            result.subscribed,
            result.errors,
            telegram,
            clock() - started,
        )
    return result
