"""Collector account subscriptions: desired state of `channels.subscription`, invite links.

No Telethon here (the web process imports this module): the admin and channel transitions
only set the desired state; the worker performs join/leave. Functions only `flush`; the
caller commits. The invite hash is a secret: stored encrypted in `channel_invites`
(`core/secrets_box.py`), never put into exception texts or logs.
"""

import re
from datetime import datetime, timedelta
from typing import Any, NamedTuple, Protocol

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from core.db.models import Channel, ChannelInvite
from core.db.settings import get_setting
from core.secrets_box import SecretUnreadable, decrypt, encrypt

# Rows in these states hold (or are about to hold) the account's membership.
HOLDING_SUBSCRIPTION = ("joined", "pending", "want_join")
# Statuses of a public channel that is read regularly and needs the subscription.
SUBSCRIBED_STATUSES = ("backfill", "active", "paused")
UNSUBSCRIBED_STATUSES = ("archived", "rejected")

SUB_ERR_INVITE = "Инвайт-ссылка истекла или неверна — нужна новая ссылка"
SUB_ERR_TOO_MANY = "У аккаунта слишком много каналов — отпишите его от лишних в Telegram"
SUB_ERR_PRIVATE = "Канал закрыт для аккаунта (удалили или заблокировали)"
SUB_ERR_NO_INVITE = "Ссылка не читается — вставьте её заново"
SUB_ERR_OTHER = "Не удалось подписаться: {}"
REJECT_NOT_A_CHANNEL = "Это не канал (чат или группа)"
REJECT_DUPLICATE = "Уже добавлен как {}"

# Limits of the worker's subscription calls (`settings` keys; defaults when missing or bad).
SUBSCRIBE_PER_TICK_KEY = "subscribe_per_tick"
SUBSCRIBE_PER_HOUR_KEY = "subscribe_per_hour"
DEFAULT_SUBSCRIBE_PER_TICK = 1
DEFAULT_SUBSCRIBE_PER_HOUR = 20
# A 'pending' join request is re-checked this often.
PENDING_CHECK_INTERVAL = timedelta(hours=1)

FAILURE_TEXTS = {"invite": SUB_ERR_INVITE, "too_many": SUB_ERR_TOO_MANY, "private": SUB_ERR_PRIVATE}
FAILURE_CODES = (*FAILURE_TEXTS, "other")

INVITE_HASH_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_LINK_PREFIX_RE = re.compile(r"^(https?://)?(www\.)?(t\.me|telegram\.me)/", re.IGNORECASE)

REF_ERROR = (
    "Не удалось разобрать канал: нужен @username, ссылка t.me/username "
    "или инвайт-ссылка t.me/+… / t.me/joinchat/…"
)


class SubscriptionFailed(Exception):
    """A join/leave/invite check failed; `code` is one of FAILURE_CODES.

    `cls_name` is the Telethon error class name (only for 'other'); the text never holds
    the invite or a foreign error message.
    """

    def __init__(self, code: str, cls_name: str | None = None) -> None:
        if code not in FAILURE_CODES:
            raise ValueError(f"unknown subscription failure code: {code}")
        self.code = code
        self.cls_name = cls_name
        super().__init__(self.text)

    @property
    def text(self) -> str:
        """Fixed Russian text for `channels.subscription_error`."""
        if self.code in FAILURE_TEXTS:
            return FAILURE_TEXTS[self.code]
        return SUB_ERR_OTHER.format(self.cls_name or "ошибка")


class ChannelRef(NamedTuple):
    """How the collector addresses a channel: by username (public) or id + access hash."""

    username: str | None
    tg_id: int | None
    access_hash: int | None


def parse_channel_ref(text: str) -> tuple[str, str]:
    """'@name', 'name', 't.me/name', 'https://t.me/name' -> ('username', 'name');
    't.me/+HASH', 't.me/joinchat/HASH' -> ('invite', 'HASH').

    The username is lowercased; a trailing path or query of a username link (a post link)
    is ignored. Anything else raises ValueError with a Russian text (never the input).
    """
    # Imported here: channels.py imports this module for the transitions.
    from core.collector.channels import USERNAME_RE

    value = (text or "").strip()
    is_link = _LINK_PREFIX_RE.match(value) is not None
    rest = _LINK_PREFIX_RE.sub("", value).split("?")[0].split("#")[0].strip("/")
    head = rest.split("/")[0]
    if is_link and (rest.startswith("+") or head.lower() == "joinchat"):
        invite = rest[1:] if rest.startswith("+") else rest[len(head) + 1 :]
        # 't.me/+<digits>' is a phone number link, not an invite.
        if not INVITE_HASH_RE.fullmatch(invite) or invite.isdigit():
            raise ValueError(REF_ERROR)
        return ("invite", invite)
    if is_link:
        name = head
    elif value.startswith("@"):
        name = value[1:]
    else:
        name = value
    name = name.lower()
    if not USERNAME_RE.fullmatch(name):
        raise ValueError(REF_ERROR)
    return ("username", name)


def save_invite(session: Session, channel: Channel, invite_hash: str) -> None:
    """Store (or replace) the channel's invite hash, encrypted. Only flushes."""
    row = session.scalar(select(ChannelInvite).where(ChannelInvite.channel_id == channel.id))
    if row is None:
        row = ChannelInvite(channel_id=channel.id)
        session.add(row)
    row.invite_enc = encrypt(invite_hash)
    session.flush()


def read_invite(session: Session, channel: Channel) -> str | None:
    """The channel's invite hash; None if there is none or it is unreadable (key changed)."""
    token = session.scalar(
        select(ChannelInvite.invite_enc).where(ChannelInvite.channel_id == channel.id)
    )
    if token is None:
        return None
    try:
        return decrypt(token)
    except SecretUnreadable:
        return None


def wants_subscription(channel: Channel) -> bool:
    """The account should be in the channel: not archived/rejected, and private (no username,
    unreadable otherwise) or a public channel in 'backfill'/'active'/'paused'."""
    if channel.status in UNSUBSCRIBED_STATUSES:
        return False
    return channel.username is None or channel.status in SUBSCRIBED_STATUSES


def mark_join(channel: Channel) -> None:
    """Ask the worker to join: -> 'want_join'. 'joined'/'pending' stay (nothing to do).

    No flush: called inside a transition that flushes.
    """
    if channel.subscription in ("joined", "pending"):
        return
    channel.subscription = "want_join"
    channel.subscription_error = None


def _set_none(channel: Channel) -> None:
    channel.subscription = "none"
    channel.subscription_error = None
    channel.subscribed_account_id = None


def _held_elsewhere(session: Session, channel: Channel) -> bool:
    """Another row with the same `tg_id` holds the subscription (joined/pending/want_join)."""
    if channel.tg_id is None:
        return False
    other = session.scalar(
        select(Channel.id)
        .where(
            Channel.tg_id == channel.tg_id,
            Channel.id != channel.id,
            Channel.subscription.in_(HOLDING_SUBSCRIPTION),
        )
        .limit(1)
    )
    return other is not None


def mark_leave(session: Session, channel: Channel) -> None:
    """Ask the worker to leave: 'joined'/'pending' -> 'want_leave'; 'want_join'/'error' -> 'none'.

    If another row with the same `tg_id` holds the subscription (joined/pending/want_join),
    the account stays in the channel: -> 'none' without a leave. Only flushes.
    """
    if channel.subscription in ("want_join", "error"):
        _set_none(channel)
    elif channel.subscription in ("joined", "pending"):
        if _held_elsewhere(session, channel):
            _set_none(channel)
        else:
            channel.subscription = "want_leave"
            channel.subscription_error = None
    session.flush()


def retry_subscription(session: Session, channel: Channel, invite_text: str | None = None) -> None:
    """'Retry' in the admin: 'error' -> 'want_join' ('want_leave' for a channel that no longer
    needs the subscription). An optional new link must be an invite and only for a private
    channel; it replaces the stored one.

    Raises ValueError (Russian text) before any change. Only flushes.
    """
    if channel.subscription != "error":
        raise ValueError("Повторить можно только подписку с ошибкой.")
    if invite_text is not None and invite_text.strip():
        if channel.username is not None:
            raise ValueError("Новую ссылку можно задать только закрытому каналу.")
        kind, invite = parse_channel_ref(invite_text)
        if kind != "invite":
            raise ValueError("Нужна инвайт-ссылка вида t.me/+… или t.me/joinchat/…")
        save_invite(session, channel, invite)
    channel.subscription = "want_join" if wants_subscription(channel) else "want_leave"
    channel.subscription_error = None
    session.flush()


def queue_invite_channel(
    session: Session,
    invite_hash: str,
    months: int,
    role: str | None = None,
    purpose: str | None = None,
    analyze_only: bool = False,
) -> Channel:
    """Queue a private channel by invite: a 'new' row without username, 'want_join', the
    invite stored encrypted. Duplicates are found by the worker after joining (tg_id).

    Raises ValueError (Russian text) for a bad invite or months < 1. Only flushes.
    """
    if not INVITE_HASH_RE.fullmatch(invite_hash or "") or invite_hash.isdigit():
        raise ValueError(REF_ERROR)
    if months < 1:
        raise ValueError("Период истории должен быть не меньше 1 месяца.")
    channel = Channel(
        username=None,
        status="new",
        backfill_months=months,
        role_main=role or None,
        purpose=purpose or None,
        analyze_only=analyze_only,
        subscription="want_join",
    )
    session.add(channel)
    session.flush()
    save_invite(session, channel, invite_hash)
    return channel


# --- worker: one subscription operation per channel ----------------------------------------


class SubscriptionCollector(Protocol):
    """The four write calls of `TelegramCollector` (`core/collector/telegram.py`)."""

    async def join_public(self, username: str) -> dict[str, Any]: ...
    async def check_invite(self, invite_hash: str) -> dict[str, Any]: ...
    async def join_invite(self, invite_hash: str) -> dict[str, Any]: ...
    async def leave(self, ref: ChannelRef) -> dict[str, Any]: ...


def _limit_value(session: Session, key: str, default: int) -> int:
    value: Any = get_setting(session, key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return default
    return value


def subscription_limits(session: Session) -> tuple[int, int]:
    """`(per_tick, per_hour)`: `subscribe_per_tick` (1) and `subscribe_per_hour` (20).

    A missing key, a non-integer or a negative value -> the default; 0 stops subscriptions.
    """
    return (
        _limit_value(session, SUBSCRIBE_PER_TICK_KEY, DEFAULT_SUBSCRIBE_PER_TICK),
        _limit_value(session, SUBSCRIBE_PER_HOUR_KEY, DEFAULT_SUBSCRIBE_PER_HOUR),
    )


def due_subscription_ids(session: Session, now: datetime) -> list[int]:
    """Channel ids for this tick's `subscription_step`, in order: 'want_leave', then
    'want_join', then 'pending' not checked for PENDING_CHECK_INTERVAL (each by id).

    At most `per_tick` ids and no more than the hourly room: `per_hour` minus the channels
    with `subscription_at` in the last hour (approximate: the latest call per channel).
    Empty when a limit is used up.
    """
    per_tick, per_hour = subscription_limits(session)
    used = session.scalar(
        select(func.count(Channel.id)).where(Channel.subscription_at >= now - timedelta(hours=1))
    )
    room = min(per_tick, per_hour - (used or 0))
    ids: list[int] = []
    pending_due = Channel.subscription_at.is_(None) | (
        Channel.subscription_at <= now - PENDING_CHECK_INTERVAL
    )
    for condition in (
        Channel.subscription == "want_leave",
        Channel.subscription == "want_join",
        (Channel.subscription == "pending") & pending_due,
    ):
        left = room - len(ids)
        if left <= 0:
            break
        ids += session.scalars(select(Channel.id).where(condition).order_by(Channel.id).limit(left))
    return ids


def _reject(session: Session, channel: Channel, reason: str) -> None:
    """-> 'rejected' with a Russian `error`, the subscription dropped (as `_reject` in
    `worker_tasks.py`, which is not imported: it imports this module)."""
    channel.status = "rejected"
    channel.error = reason
    mark_leave(session, channel)


def _apply_membership(
    session: Session, channel: Channel, info: dict[str, Any], account_id: int
) -> None:
    """A join/check result: `member` -> 'joined', else 'pending'; `subscribed_account_id`,
    `tg_id`/`access_hash` when known. The `tg_id` of another live row -> this row is
    'rejected' (`REJECT_DUPLICATE`); the account leaves only if no other row holds it."""
    tg_id = info.get("tg_id")
    other = None
    if tg_id is not None:
        other = session.scalar(
            select(Channel).where(
                Channel.tg_id == tg_id, Channel.id != channel.id, Channel.status != "rejected"
            )
        )
    if other is not None:
        # In the same UPDATE as the tg_id: the row leaves the live tg_id index first.
        channel.status = "rejected"
    if tg_id is not None:
        channel.tg_id = tg_id
    if info.get("access_hash") is not None:
        channel.access_hash = info["access_hash"]
    channel.subscription = "joined" if info.get("member") else "pending"
    channel.subscription_error = None
    channel.subscribed_account_id = account_id
    if other is not None:
        label = f"@{other.username}" if other.username else str(other.tg_id)
        _reject(session, channel, REJECT_DUPLICATE.format(label))


async def _join(
    session: Session,
    collector: SubscriptionCollector,
    channel: Channel,
    account_id: int,
    now: datetime,
) -> None:
    """'want_join' or a 'pending' re-check. Public: `join_public` (repeating it re-checks a
    public 'pending'). Private: `check_invite` (a group -> rejected without joining; already
    a member -> joined), then for 'want_join' `join_invite`."""
    if channel.username:
        info = await collector.join_public(channel.username)
        channel.subscription_at = now
        _apply_membership(session, channel, info, account_id)
        return
    invite = read_invite(session, channel)
    if invite is None:
        channel.subscription = "error"
        channel.subscription_error = SUB_ERR_NO_INVITE
        return
    info = await collector.check_invite(invite)
    channel.subscription_at = now
    if info.get("broadcast") is False:
        _reject(session, channel, REJECT_NOT_A_CHANNEL)
        return
    if not info.get("member") and channel.subscription == "want_join":
        info = await collector.join_invite(invite)
        channel.subscription_at = now
    _apply_membership(session, channel, info, account_id)


async def _leave(
    session: Session,
    collector: SubscriptionCollector,
    channel: Channel,
    account_id: int,
    now: datetime,
) -> None:
    """'want_leave' -> 'none'. No call when another account holds it (it cannot be left from
    here), another row with the tg_id holds the subscription, or a private channel has no
    tg_id + access_hash (only a join request was sent: no membership)."""
    unaddressable = not channel.username and (channel.tg_id is None or channel.access_hash is None)
    if (
        channel.subscribed_account_id != account_id
        or unaddressable
        or _held_elsewhere(session, channel)
    ):
        _set_none(channel)
        return
    await collector.leave(ChannelRef(channel.username or None, channel.tg_id, channel.access_hash))
    channel.subscription_at = now
    _set_none(channel)


async def subscription_step(
    session: Session,
    collector: SubscriptionCollector,
    channel: Channel,
    account_id: int,
    now: datetime,
) -> str:
    """One subscription operation of the active account on one channel; returns the new
    `channel.subscription`.

    'want_join' -> 'joined' / 'pending' (or a 'rejected' row: a group invite, a duplicate
    `tg_id`); 'pending' -> re-checked; 'want_leave' -> 'none'; other states: nothing.
    No readable invite of a private channel -> 'error' `SUB_ERR_NO_INVITE` without a call.
    `subscription_at = now` after each Telegram call. SubscriptionFailed -> 'error' with its
    fixed text. Any other exception (network, FloodWaitTooLong) propagates; the caller rolls
    back. Only flushes.
    """
    try:
        if channel.subscription == "want_leave":
            await _leave(session, collector, channel, account_id, now)
        elif channel.subscription in ("want_join", "pending"):
            await _join(session, collector, channel, account_id, now)
    except SubscriptionFailed as e:
        channel.subscription = "error"
        channel.subscription_error = e.text
        channel.subscription_at = now
    session.flush()
    return channel.subscription
