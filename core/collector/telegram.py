"""Thin read-only wrapper around Telethon: the only module that imports telethon.

All public methods return plain dicts, never Telethon objects. The client is injected, so
tests use a fake one; creating the real client (`make_client`) does not connect.
"""

import asyncio
import getpass
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from telethon import TelegramClient
from telethon.errors import FloodWaitError, UsernameInvalidError, UsernameNotOccupiedError
from telethon.tl.functions.channels import GetFullChannelRequest

from core.collector.channels import normalize_username
from core.config import Settings

log = logging.getLogger(__name__)

PAGE_SIZE = 100
FLOOD_WAIT_EXTRA_SECONDS = 5
MAX_FLOOD_RETRIES = 5
SAMPLE_SIZE = 50  # posts with text in the quick-analysis sample
SAMPLE_SCAN = 200  # raw messages looked through to find them
SAMPLE_TEXT_LIMIT = 2000

Sleep = Callable[[float], Awaitable[None]]


class TelegramNotAuthorized(RuntimeError):
    """The session file is missing or not logged in."""


class ChannelNotFound(ValueError):
    """No Telegram entity with this username."""


class NotAChannel(ValueError):
    """The username belongs to a chat or a user, not to a broadcast channel."""


def make_client(settings: Settings) -> TelegramClient:
    """Create a (not yet connected) Telethon client from settings."""
    if not settings.tg_api_id or settings.tg_api_hash is None or not settings.tg_session_path:
        raise RuntimeError("TG_API_ID, TG_API_HASH and TG_SESSION_PATH must be set")
    return TelegramClient(
        settings.tg_session_path, settings.tg_api_id, settings.tg_api_hash.get_secret_value()
    )


def missing_settings(settings: Settings) -> list[str]:
    """Names of the environment variables the Telegram client needs but that are empty."""
    missing = []
    if not settings.tg_api_id:
        missing.append("TG_API_ID")
    if settings.tg_api_hash is None or not settings.tg_api_hash.get_secret_value():
        missing.append("TG_API_HASH")
    if not settings.tg_session_path:
        missing.append("TG_SESSION_PATH")
    return missing


async def interactive_login(
    settings: Settings,
    input_fn: Callable[[str], str] = input,
    getpass_fn: Callable[[str], str] = getpass.getpass,
    client: Any = None,
) -> str:
    """Interactive login (phone, code, 2FA password if needed); saves the session file.

    Returns a short description of the logged-in account. Only reads the account profile;
    nothing is sent. `client` is injectable for tests.
    """
    missing = missing_settings(settings)
    if missing:
        raise RuntimeError("Не заданы переменные окружения: " + ", ".join(missing))
    if client is None:
        client = make_client(settings)
    try:
        await client.start(
            phone=lambda: input_fn("Телефон аккаунта-коллектора (в формате +995...): ").strip(),
            code_callback=lambda: input_fn("Код из Telegram: ").strip(),
            password=lambda: getpass_fn("Пароль двухфакторной защиты (ввод скрыт): "),
        )
        me = await client.get_me()
    finally:
        await client.disconnect()
    name = " ".join(
        p for p in (getattr(me, "first_name", None), getattr(me, "last_name", None)) if p
    )
    username = getattr(me, "username", None)
    return f"{name or 'без имени'}" + (f" (@{username})" if username else "")


def _to_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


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
    }


class TelegramCollector:
    """Read-only access to public channels.

    `pause` is the delay between requests in seconds (a number or a callable returning it,
    so the caller can read it from the settings table). `sleep` is replaceable for tests.
    """

    def __init__(
        self,
        client: Any,
        pause: float | Callable[[], float] = 1.0,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self._client = client
        self._pause = pause
        self._sleep = sleep
        self._requests = 0
        self._entities: dict[str, Any] = {}

    async def __aenter__(self) -> "TelegramCollector":
        await self._client.connect()
        if not await self._client.is_user_authorized():
            await self._client.disconnect()
            raise TelegramNotAuthorized("Telegram session is not authorized; run the login first")
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self._client.disconnect()

    async def _request(self, func: Callable[..., Awaitable[Any]], *args: Any, **kwargs: Any) -> Any:
        """One Telegram request: pause after the previous one, wait out FloodWait and retry."""
        if self._requests:
            pause = self._pause() if callable(self._pause) else self._pause
            if pause > 0:
                await self._sleep(pause)
        self._requests += 1
        for attempt in range(MAX_FLOOD_RETRIES + 1):
            try:
                return await func(*args, **kwargs)
            except FloodWaitError as e:
                if attempt == MAX_FLOOD_RETRIES:
                    raise
                wait = e.seconds + FLOOD_WAIT_EXTRA_SECONDS
                log.warning("FloodWait: waiting %s s (attempt %s)", wait, attempt + 1)
                await self._sleep(wait)
        raise AssertionError("unreachable")

    async def _entity(self, username: str) -> Any:
        name = normalize_username(username)
        if name not in self._entities:
            self._entities[name] = await self._request(self._client.get_entity, name)
        return self._entities[name]

    async def get_channel_info(self, username: str) -> dict[str, Any]:
        """tg_id, username, title, description and the approximate number of messages.

        Raises ChannelNotFound (no such username) or NotAChannel (a chat or a user).
        """
        try:
            entity = await self._entity(username)
        except (ValueError, UsernameInvalidError, UsernameNotOccupiedError) as e:
            raise ChannelNotFound(f"@{normalize_username(username)} not found") from e
        if not getattr(entity, "broadcast", False):
            raise NotAChannel(f"@{normalize_username(username)} is not a channel")
        full = await self._request(self._client, GetFullChannelRequest(entity))
        about = getattr(getattr(full, "full_chat", None), "about", None)
        page = await self._request(self._client.get_messages, entity, limit=0)
        return {
            "tg_id": entity.id,
            "username": getattr(entity, "username", None) or normalize_username(username),
            "title": getattr(entity, "title", None),
            "description": about or None,
            "total_messages": getattr(page, "total", None),
        }

    async def count_since(self, username: str, since: datetime) -> int:
        """Approximate number of messages posted at or after `since`.

        Telethon's `offset_date` selects messages OLDER than the date, and `.total` of a
        `limit=0` request is the server-side `count`; so the count of newer ones is
        `total - older_total`. Never negative. Two requests, both through the shared pause.
        """
        entity = await self._entity(username)
        total = await self._request(self._client.get_messages, entity, limit=0)
        older = await self._request(
            self._client.get_messages, entity, limit=0, offset_date=_to_utc(since)
        )
        return max(0, (getattr(total, "total", None) or 0) - (getattr(older, "total", None) or 0))

    async def fetch_sample(self, username: str, limit: int = SAMPLE_SIZE) -> list[dict[str, Any]]:
        """The latest posts with text (newest first): `{"id", "date" (ISO UTC), "text"}`.

        Messages without text are skipped, texts are cut to SAMPLE_TEXT_LIMIT characters.
        Nothing is saved; this feeds the quick analysis of a channel.
        """
        sample: list[dict[str, Any]] = []
        if limit <= 0:
            return sample
        async for item in self.iter_history(username, limit=SAMPLE_SCAN):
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
        self, username: str, offset_id: int = 0, limit: int = 500
    ) -> AsyncIterator[dict[str, Any]]:
        """Up to `limit` messages older than offset_id (0 = from the newest), newest first.

        `limit` counts raw messages; service messages are skipped and not yielded.
        """
        entity = await self._entity(username)
        cursor = offset_id
        left = limit
        while left > 0:
            page = await self._request(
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

    async def iter_new(self, username: str, min_id: int = 0) -> AsyncIterator[dict[str, Any]]:
        """Messages with id > min_id, oldest first (so a failure midway can be resumed)."""
        entity = await self._entity(username)
        cursor = min_id
        while True:
            page = await self._request(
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
