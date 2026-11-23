"""Thin wrapper around Telethon: the only module that imports telethon.

Channels are only read, except exactly four write calls of the subscription (`join_public`,
`check_invite`, `join_invite`, `leave`); like every read they go through `_request` (pause,
FloodWait). No other write request may be added. The account sends nothing; login calls are
separate functions. All public methods return plain dicts, never Telethon objects. The client
is injected, so tests use a fake one; creating the real client (`make_client`) does not connect.
"""

import asyncio
import logging
import os
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, NamedTuple

from telethon import TelegramClient
from telethon.errors import (
    ApiIdInvalidError,
    ChannelPrivateError,
    ChannelsTooMuchError,
    FloodWaitError,
    InviteHashEmptyError,
    InviteHashExpiredError,
    InviteHashInvalidError,
    InviteRequestSentError,
    PasswordHashInvalidError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    PhoneNumberInvalidError,
    RPCError,
    SessionPasswordNeededError,
    UserAlreadyParticipantError,
    UsernameInvalidError,
    UsernameNotOccupiedError,
    UserNotParticipantError,
)
from telethon.sessions import SQLiteSession, StringSession
from telethon.tl.functions.channels import (
    GetFullChannelRequest,
    JoinChannelRequest,
    LeaveChannelRequest,
)
from telethon.tl.functions.messages import CheckChatInviteRequest, ImportChatInviteRequest
from telethon.tl.types import (
    ChatInvite,
    ChatInviteAlready,
    InputPeerChannel,
    MessageMediaDocument,
    MessageMediaPhoto,
    MessageMediaPoll,
    MessageMediaWebPage,
)

from core.collector.channels import normalize_username
from core.collector.login_errors import CodeExpired, LoginError, LoginFloodWait
from core.collector.subscriptions import ChannelRef, SubscriptionFailed

log = logging.getLogger(__name__)

PAGE_SIZE = 100
FLOOD_WAIT_EXTRA_SECONDS = 5
MAX_FLOOD_RETRIES = 2
# A FloodWait up to this many seconds is waited out inside the tick; a longer one is raised as
# FloodWaitTooLong and the worker pauses Telegram until `settings.telegram_flood_until`.
FLOOD_WAIT_INLINE_MAX = 30
SAMPLE_SIZE = 50  # posts with text in the quick-analysis sample
SAMPLE_SCAN = 200  # raw messages looked through to find them
SAMPLE_TEXT_LIMIT = 2000
RECHECK_CHUNK = 100  # message ids per request of the re-check pass (`fetch_by_ids`)

Sleep = Callable[[float], Awaitable[None]]
Clock = Callable[[], float]
# A channel to read: a username (public) or a ChannelRef (a private one has no username and is
# addressed by tg_id + access_hash).
ChannelKey = str | ChannelRef


class TelegramNotAuthorized(RuntimeError):
    """The session file is missing or not logged in."""


class ChannelNotFound(ValueError):
    """No Telegram entity with this username."""


class NotAChannel(ValueError):
    """The username belongs to a chat or a user, not to a broadcast channel."""


class ChannelAccessLost(RuntimeError):
    """Telegram refused to read the channel (ChannelPrivateError: removed, banned, left).

    The text is fixed: the Telethon message never gets into it.
    """

    def __init__(self) -> None:
        super().__init__("Channel is private for this account")


def _ref_key(ref: ChannelKey) -> str | int:
    """Cache key: the normalized username, or tg_id for a ref without a username."""
    if isinstance(ref, str):
        return normalize_username(ref)
    if ref.username:
        return normalize_username(ref.username)
    if ref.tg_id is None or ref.access_hash is None:
        raise TypeError("ChannelRef without username needs tg_id and access_hash")
    return ref.tg_id


def _ref_label(ref: ChannelKey) -> str:
    key = _ref_key(ref)
    return f"@{key}" if isinstance(key, str) else f"channel {key}"


class FloodWaitTooLong(RuntimeError):
    """Telegram asked for a pause longer than FLOOD_WAIT_INLINE_MAX; no sleep, no retry."""

    def __init__(self, seconds: int) -> None:
        super().__init__(f"FloodWait of {seconds} s")
        self.seconds = int(seconds)


def _subscription_failed(exc: Exception) -> SubscriptionFailed:
    """Map a Telethon error of a join/leave/invite check; only the class name is kept."""
    if isinstance(exc, (InviteHashExpiredError, InviteHashInvalidError, InviteHashEmptyError)):
        return SubscriptionFailed("invite")
    if isinstance(exc, ChannelsTooMuchError):
        return SubscriptionFailed("too_many")
    if isinstance(exc, (ChannelPrivateError, ChannelAccessLost)):
        return SubscriptionFailed("private")
    return SubscriptionFailed("other", type(exc).__name__)


def _membership(chat: Any, member: bool) -> dict[str, Any]:
    """Result of a write call: `tg_id`, `access_hash`, `title`, `broadcast`, `member`.

    Fields the call did not learn are None (`broadcast` too, e.g. for an `InputPeerChannel`).
    """
    known = chat is not None and not isinstance(chat, InputPeerChannel)
    return {
        "tg_id": getattr(chat, "id", None) or getattr(chat, "channel_id", None),
        "access_hash": getattr(chat, "access_hash", None),
        "title": getattr(chat, "title", None),
        "broadcast": bool(getattr(chat, "broadcast", None)) if known else None,
        "member": member,
    }


def _updates_chat(updates: Any, tg_id: int | None = None) -> Any:
    """The joined chat from the `Updates` of a join (by id if given), None if absent."""
    chats = getattr(updates, "chats", None) or []
    return next((c for c in chats if tg_id is None or getattr(c, "id", None) == tg_id), None)


def make_client(api_id: int, api_hash: str, session_string: str = "") -> TelegramClient:
    """Create a (not yet connected) Telethon client with a string session.

    `receive_updates=False`: Telegram pushes no updates, so Telethon makes no background
    update requests that would bypass `TelegramCollector._request`.
    `flood_sleep_threshold=0`: Telethon never sleeps out a FloodWait itself, so every one
    reaches `_request` (shared pause or `FloodWaitTooLong`) and login calls (`LoginFloodWait`).
    """
    return TelegramClient(
        StringSession(session_string),
        api_id,
        api_hash,
        receive_updates=False,
        flood_sleep_threshold=0,
    )


def session_from_file(path: str, api_id: int, api_hash: str) -> str:
    """Convert a file (SQLite) session to a StringSession string; does not connect.

    `api_id` and `api_hash` are not needed for the conversion (the auth key is already in
    the file); they stay in the signature for symmetry with `make_client`.
    Raises FileNotFoundError (the file is not created) or TelegramNotAuthorized (no auth key).
    """
    filename = path if path.endswith(".session") else path + ".session"
    if not os.path.isfile(filename):
        raise FileNotFoundError("Telegram session file not found")
    file_session = SQLiteSession(path)
    try:
        if file_session.auth_key is None or not file_session.server_address:
            raise TelegramNotAuthorized("Telegram session file is not logged in")
        string_session = StringSession()
        string_session.set_dc(file_session.dc_id, file_session.server_address, file_session.port)
        string_session.auth_key = file_session.auth_key
        return string_session.save()
    finally:
        file_session.close()


def describe_me(me: Any) -> str:
    """'First Last (@username)' for a Telethon user; the name part is 'без имени' if empty."""
    name = " ".join(
        p for p in (getattr(me, "first_name", None), getattr(me, "last_name", None)) if p
    )
    username = getattr(me, "username", None)
    return f"{name or 'без имени'}" + (f" (@{username})" if username else "")


def _login_error(exc: RPCError) -> LoginError:
    """Map a Telethon error to LoginError; the Telethon message never gets into the text."""
    if isinstance(exc, FloodWaitError):
        return LoginFloodWait(int(exc.seconds))
    if isinstance(exc, PhoneCodeExpiredError):
        return CodeExpired("Код истёк — запросите новый")
    if isinstance(exc, PhoneNumberInvalidError):
        return LoginError("Неверный номер телефона")
    if isinstance(exc, PhoneCodeInvalidError):
        return LoginError("Неверный код")
    if isinstance(exc, PasswordHashInvalidError):
        return LoginError("Неверный пароль двухфакторной защиты")
    if isinstance(exc, ApiIdInvalidError):
        return LoginError("Неверные api_id или api_hash")
    return LoginError(f"Ошибка Telegram: {type(exc).__name__}")


class CodeSent(NamedTuple):
    session: str  # string session holding the temporary auth key
    phone_code_hash: str


class LoginResult(NamedTuple):
    status: str  # "authorized" or "password_needed"
    session: str
    me: str | None  # describe_me(...) when authorized


async def send_code(api_id: int, api_hash: str, phone: str, *, client: Any = None) -> CodeSent:
    """Step 1 of the login: ask Telegram to send the code to the phone."""
    if client is None:
        client = make_client(api_id, api_hash)
    try:
        await client.connect()
        sent = await client.send_code_request(phone)
        return CodeSent(client.session.save(), sent.phone_code_hash)
    except RPCError as e:
        raise _login_error(e) from None
    finally:
        await client.disconnect()


async def sign_in_code(
    api_id: int,
    api_hash: str,
    session: str,
    phone: str,
    code: str,
    phone_code_hash: str,
    *,
    client: Any = None,
) -> LoginResult:
    """Step 2: sign in with the code; `password_needed` if two-factor protection is on."""
    if client is None:
        client = make_client(api_id, api_hash, session)
    try:
        await client.connect()
        try:
            me = await client.sign_in(phone, code, phone_code_hash=phone_code_hash)
        except SessionPasswordNeededError:
            return LoginResult("password_needed", client.session.save(), None)
        return LoginResult("authorized", client.session.save(), describe_me(me))
    except RPCError as e:
        raise _login_error(e) from None
    finally:
        await client.disconnect()


async def sign_in_password(
    api_id: int, api_hash: str, session: str, password: str, *, client: Any = None
) -> LoginResult:
    """Step 3 (only after `password_needed`): sign in with the two-factor password."""
    if client is None:
        client = make_client(api_id, api_hash, session)
    try:
        await client.connect()
        me = await client.sign_in(password=password)
        return LoginResult("authorized", client.session.save(), describe_me(me))
    except RPCError as e:
        raise _login_error(e) from None
    finally:
        await client.disconnect()


def _to_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _media_kind(msg: Any) -> str | None:
    """photo, video, document, audio, voice, poll, webpage, other; None without media."""
    media = getattr(msg, "media", None)
    if media is None:
        return None
    if isinstance(media, MessageMediaPhoto):
        return "photo"
    if isinstance(media, MessageMediaPoll):
        return "poll"
    if isinstance(media, MessageMediaWebPage):
        return "webpage"
    if isinstance(media, MessageMediaDocument):
        # Message.voice/.audio/.video are Telethon's document-kind properties
        for kind in ("voice", "audio", "video"):
            if getattr(msg, kind, None) is not None:
                return kind
        return "document"
    return "other"


def _reactions_total(msg: Any) -> int | None:
    """Sum of reaction counts, None without reactions."""
    results = getattr(getattr(msg, "reactions", None), "results", None)
    if not results:
        return None
    return sum(getattr(r, "count", 0) or 0 for r in results)


def normalize_message(msg: Any) -> dict[str, Any] | None:
    """Telethon message -> dict with posts fields; None for service/empty messages."""
    if getattr(msg, "action", None) is not None:  # MessageService (pin, join, ...)
        return None
    msg_id = getattr(msg, "id", None)
    date = _to_utc(getattr(msg, "date", None))
    if msg_id is None or date is None:  # MessageEmpty
        return None

    fwd = getattr(msg, "fwd_from", None)
    fwd_chat_id = fwd_msg_id = None
    if fwd is not None:
        # Only forwards from channels carry a post id; other sources give no chat id.
        fwd_chat_id = getattr(getattr(fwd, "from_id", None), "channel_id", None)
        if fwd_chat_id is not None:
            fwd_msg_id = getattr(fwd, "channel_post", None)

    return {
        "tg_msg_id": msg_id,
        "date": date,
        "edit_date": _to_utc(getattr(msg, "edit_date", None)),
        "text": getattr(msg, "message", None) or None,
        "views": getattr(msg, "views", None),
        "forwards": getattr(msg, "forwards", None),
        "fwd_from_chat_id": fwd_chat_id,
        "fwd_from_msg_id": fwd_msg_id,
        "reply_to_msg_id": getattr(getattr(msg, "reply_to", None), "reply_to_msg_id", None),
        "grouped_id": getattr(msg, "grouped_id", None),
        "media_kind": _media_kind(msg),
        "reactions": _reactions_total(msg),
    }


class TelegramCollector:
    """Channel reads: public by username, private (joined) by `ChannelRef`; four write calls.

    `pause` is the minimal gap in seconds between the starts of any two requests (a number or
    a callable returning it), shared by all asyncio tasks using this collector. `sleep` and
    `clock` are replaceable for tests.
    """

    def __init__(
        self,
        client: Any,
        pause: float | Callable[[], float] = 1.0,
        sleep: Sleep = asyncio.sleep,
        clock: Clock = time.monotonic,
    ) -> None:
        self._client = client
        self._pause = pause
        self._sleep = sleep
        self._clock = clock
        self._lock = asyncio.Lock()
        self._next_start = float("-inf")  # the first request starts at once
        self._entities: dict[str | int, Any] = {}

    async def __aenter__(self) -> "TelegramCollector":
        await self._client.connect()
        if not await self._client.is_user_authorized():
            await self._client.disconnect()
            raise TelegramNotAuthorized("Telegram session is not authorized; run the login first")
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self._client.disconnect()

    async def whoami(self) -> str:
        """'First Last (@username)' of the logged-in account (`get_me`, a read request)."""
        return describe_me(await self._request(self._client.get_me))

    async def _wait_turn(self) -> None:
        """Rate limiter: under the lock wait for `_next_start`, then book the next slot.

        The lock is released before the request runs. If a short FloodWait of another task
        moved `_next_start` during the sleep, sleep again until the new start.
        """
        async with self._lock:
            while True:
                target = self._next_start
                delay = target - self._clock()
                if delay <= 0:
                    break
                await self._sleep(delay)
                if self._next_start == target:
                    break
            pause = self._pause() if callable(self._pause) else self._pause
            self._next_start = self._clock() + max(pause, 0)

    async def _request(self, func: Callable[..., Awaitable[Any]], *args: Any, **kwargs: Any) -> Any:
        """One Telegram request through the shared limiter; wait out a short FloodWait.

        A FloodWait up to FLOOD_WAIT_INLINE_MAX seconds moves the shared `_next_start` to
        `now + seconds + 5` (every task waits) and retries through the limiter (at most
        MAX_FLOOD_RETRIES times, then the FloodWaitError propagates); a longer one raises
        FloodWaitTooLong at once, without sleeping.
        """
        for attempt in range(MAX_FLOOD_RETRIES + 1):
            await self._wait_turn()
            try:
                return await func(*args, **kwargs)
            except FloodWaitError as e:
                if e.seconds > FLOOD_WAIT_INLINE_MAX:
                    raise FloodWaitTooLong(e.seconds) from e
                if attempt == MAX_FLOOD_RETRIES:
                    raise
                wait = e.seconds + FLOOD_WAIT_EXTRA_SECONDS
                log.warning("FloodWait: waiting %s s (attempt %s)", wait, attempt + 1)
                self._next_start = max(self._next_start, self._clock() + wait)
        raise AssertionError("unreachable")

    async def _read(self, func: Callable[..., Awaitable[Any]], *args: Any, **kwargs: Any) -> Any:
        """A channel read through `_request`; ChannelPrivateError -> ChannelAccessLost."""
        try:
            return await self._request(func, *args, **kwargs)
        except ChannelPrivateError:
            raise ChannelAccessLost() from None

    async def _entity(self, ref: ChannelKey) -> Any:
        """Username -> `get_entity` (one request, cached); a ChannelRef without a username ->
        `InputPeerChannel(tg_id, access_hash)` without a request."""
        key = _ref_key(ref)
        if key not in self._entities:
            if isinstance(key, str):
                self._entities[key] = await self._read(self._client.get_entity, key)
            else:
                self._entities[key] = InputPeerChannel(key, ref.access_hash)
        return self._entities[key]

    async def get_channel_info(self, ref: ChannelKey) -> dict[str, Any]:
        """tg_id, access_hash, username, title, description and the approximate message count.

        Raises ChannelNotFound (no such username), NotAChannel (a chat or a user) or
        ChannelAccessLost (Telegram refuses to read it).
        """
        key = _ref_key(ref)
        try:
            entity = await self._entity(ref)
        except (ValueError, UsernameInvalidError, UsernameNotOccupiedError) as e:
            raise ChannelNotFound(f"{_ref_label(ref)} not found") from e
        if isinstance(key, str) and not getattr(entity, "broadcast", False):
            raise NotAChannel(f"{_ref_label(ref)} is not a channel")
        full = await self._read(self._client, GetFullChannelRequest(entity))
        about = getattr(getattr(full, "full_chat", None), "about", None)
        if not isinstance(key, str):
            # By id: the channel object (title, broadcast) comes with the full info.
            chats = getattr(full, "chats", None) or []
            entity = next((c for c in chats if getattr(c, "id", None) == key), None)
            if entity is None:
                raise ChannelAccessLost()
            if not getattr(entity, "broadcast", False):
                raise NotAChannel(f"{_ref_label(ref)} is not a channel")
        page = await self._read(self._client.get_messages, self._entities[key], limit=0)
        return {
            "tg_id": entity.id,
            "access_hash": getattr(entity, "access_hash", None)
            or (None if isinstance(key, str) else ref.access_hash),
            "username": getattr(entity, "username", None)
            or (key if isinstance(key, str) else None),
            "title": getattr(entity, "title", None),
            "description": about or None,
            "total_messages": getattr(page, "total", None),
        }

    async def count_since(self, ref: ChannelKey, since: datetime) -> int:
        """Approximate number of messages posted at or after `since`.

        Telethon's `offset_date` selects messages OLDER than the date, and `.total` of a
        `limit=0` request is the server-side `count`; so the count of newer ones is
        `total - older_total`. Never negative. Two requests, both through the shared pause.
        """
        entity = await self._entity(ref)
        total = await self._read(self._client.get_messages, entity, limit=0)
        older = await self._read(
            self._client.get_messages, entity, limit=0, offset_date=_to_utc(since)
        )
        return max(0, (getattr(total, "total", None) or 0) - (getattr(older, "total", None) or 0))

    async def fetch_sample(self, ref: ChannelKey, limit: int = SAMPLE_SIZE) -> list[dict[str, Any]]:
        """The latest posts with text (newest first): `{"id", "date" (ISO UTC), "text"}`.

        Messages without text are skipped, texts are cut to SAMPLE_TEXT_LIMIT characters.
        Nothing is saved; this feeds the quick analysis of a channel.
        """
        sample: list[dict[str, Any]] = []
        if limit <= 0:
            return sample
        async for item in self.iter_history(ref, limit=SAMPLE_SCAN):
            if not item["text"]:
                continue
            sample.append(
                {
                    "id": item["tg_msg_id"],
                    "date": item["date"].isoformat(),
                    "text": item["text"][:SAMPLE_TEXT_LIMIT],
                }
            )
            if len(sample) >= limit:
                break
        return sample

    async def iter_history(
        self, ref: ChannelKey, offset_id: int = 0, limit: int = 500
    ) -> AsyncIterator[dict[str, Any]]:
        """Up to `limit` messages older than offset_id (0 = from the newest), newest first.

        `limit` counts raw messages; service messages are skipped and not yielded.
        """
        entity = await self._entity(ref)
        cursor = offset_id
        left = limit
        while left > 0:
            page = await self._read(
                self._client.get_messages,
                entity,
                limit=min(PAGE_SIZE, left),
                offset_id=cursor,
            )
            if not page:
                return
            for msg in page:
                item = normalize_message(msg)
                if item is not None:
                    yield item
            cursor = min(m.id for m in page)
            left -= len(page)

    async def iter_new(self, ref: ChannelKey, min_id: int = 0) -> AsyncIterator[dict[str, Any]]:
        """Messages with id > min_id, oldest first (so a failure midway can be resumed)."""
        entity = await self._entity(ref)
        cursor = min_id
        while True:
            page = await self._read(
                self._client.get_messages,
                entity,
                limit=PAGE_SIZE,
                min_id=cursor,
                reverse=True,
            )
            page = sorted((m for m in page if m.id > cursor), key=lambda m: m.id)
            if not page:
                return
            for msg in page:
                item = normalize_message(msg)
                if item is not None:
                    yield item
            cursor = page[-1].id

    async def fetch_by_ids(
        self, ref: ChannelKey, ids: list[int]
    ) -> dict[int, dict[str, Any] | None]:
        """Messages by id for the re-check pass: `id -> normalized dict`, None if the message is
        gone, empty or a service one. Read-only; ids go in chunks of RECHECK_CHUNK, each chunk is
        one `_request` (pause and FloodWait handling are the shared ones). No ids, no requests.
        """
        unique = list(dict.fromkeys(ids))
        result: dict[int, dict[str, Any] | None] = {}
        if not unique:
            return result
        entity = await self._entity(ref)
        for start in range(0, len(unique), RECHECK_CHUNK):
            part = unique[start : start + RECHECK_CHUNK]
            page = await self._read(self._client.get_messages, entity, ids=part)
            found: dict[int, dict[str, Any] | None] = {}
            for msg in page or []:
                msg_id = getattr(msg, "id", None) if msg is not None else None
                if msg_id in part:
                    found[msg_id] = normalize_message(msg)
            for msg_id in part:
                result[msg_id] = found.get(msg_id)
        return result

    # The four write calls (root Hard rules 5). The invite hash is never logged and never
    # gets into an exception: errors are SubscriptionFailed with a fixed text.

    async def _write(self, request: Any, keep: tuple[type[Exception], ...] = ()) -> Any:
        """A write request through `_request`; a Telethon error -> SubscriptionFailed.

        Errors in `keep` are re-raised for the caller; FloodWait is handled as for reads
        (waited out, or FloodWaitTooLong); non-Telethon errors (network) pass through.
        """
        try:
            return await self._request(self._client, request)
        except keep:
            raise
        except FloodWaitError:
            raise
        except RPCError as e:
            raise _subscription_failed(e) from None

    async def _write_entity(self, ref: ChannelKey) -> Any:
        """`_entity` for a write call; a failed lookup -> SubscriptionFailed."""
        try:
            return await self._entity(ref)
        except FloodWaitError:
            raise
        except (ChannelAccessLost, ValueError, RPCError) as e:
            raise _subscription_failed(e) from None

    async def join_public(self, username: str) -> dict[str, Any]:
        """Join a public channel (`JoinChannelRequest`). `member` False: a join request was
        sent (the channel approves joins). Raises SubscriptionFailed."""
        entity = await self._write_entity(username)
        try:
            updates = await self._write(JoinChannelRequest(entity), keep=(InviteRequestSentError,))
        except InviteRequestSentError:
            return _membership(entity, member=False)
        return _membership(_updates_chat(updates, entity.id) or entity, member=True)

    async def check_invite(self, invite_hash: str) -> dict[str, Any]:
        """Check an invite (`CheckChatInviteRequest`), without joining.

        Already a member → the chat with `member` True; otherwise `member` False, and for a
        plain invite `tg_id`/`access_hash` are None (only `title` and `broadcast` are known).
        Raises SubscriptionFailed (`invite` for an expired or invalid hash).
        """
        invite = await self._write(CheckChatInviteRequest(invite_hash))
        if isinstance(invite, ChatInvite):
            info = _membership(None, member=False)
            return {**info, "title": invite.title, "broadcast": bool(invite.broadcast)}
        return _membership(
            getattr(invite, "chat", None), member=isinstance(invite, ChatInviteAlready)
        )

    async def join_invite(self, invite_hash: str) -> dict[str, Any]:
        """Join by invite (`ImportChatInviteRequest`). `member` False with all fields None: a
        join request was sent. Already a member → the `check_invite` result. Raises
        SubscriptionFailed."""
        try:
            updates = await self._write(
                ImportChatInviteRequest(invite_hash),
                keep=(InviteRequestSentError, UserAlreadyParticipantError),
            )
        except InviteRequestSentError:
            return _membership(None, member=False)
        except UserAlreadyParticipantError:
            return await self.check_invite(invite_hash)
        return _membership(_updates_chat(updates), member=True)

    async def leave(self, ref: ChannelKey) -> dict[str, Any]:
        """Leave a channel (`LeaveChannelRequest`); `member` is always False.

        Not a member (`UserNotParticipantError`) or no access any more (`ChannelPrivateError`:
        removed or banned) counts as success. Raises SubscriptionFailed.
        """
        try:
            entity = await self._entity(ref)
        except ChannelAccessLost:
            return _membership(None, member=False)
        except FloodWaitError:
            raise
        except (ValueError, RPCError) as e:
            raise _subscription_failed(e) from None
        try:
            await self._write(
                LeaveChannelRequest(entity), keep=(UserNotParticipantError, ChannelPrivateError)
            )
        except (UserNotParticipantError, ChannelPrivateError):
            pass
        return _membership(entity, member=False)
