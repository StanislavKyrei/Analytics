"""Telegram Bot API: plain HTTP requests (no bot libraries).

The bot token is part of the request URL, so URLs and httpx exceptions (which embed the URL)
are never logged or put into error messages.
"""

import sys

import httpx

from core.config import get_settings

API_URL = "https://api.telegram.org/bot{token}/{method}"
MAX_TEXT_LENGTH = 4096
TIMEOUT_SECONDS = 15


class BotError(Exception):
    """A Bot API call failed. The text never contains the bot token."""


def _truncate(text: str) -> str:
    if len(text) <= MAX_TEXT_LENGTH:
        return text
    return text[: MAX_TEXT_LENGTH - 1] + "…"


def _post(client: httpx.Client, token: str, method: str, payload: dict) -> httpx.Response:
    try:
        return client.post(API_URL.format(token=token, method=method), json=payload)
    except httpx.HTTPError as exc:
        # Only the exception class: str(exc) may contain the URL with the token.
        raise BotError(f"Не удалось связаться с Bot API ({type(exc).__name__})") from None


def _call(method: str, token: str, payload: dict, client: httpx.Client | None = None) -> dict:
    """Call a Bot API method and return its `result` object.

    Raises BotError (never containing the token) on an empty token, a network failure,
    a non-JSON answer, `ok=false` (the text carries Telegram's `description`) or a result
    that is not an object.
    """
    if not token:
        raise BotError("Токен бота не задан")
    own_client = client is None
    http = client or httpx.Client(timeout=TIMEOUT_SECONDS)
    try:
        response = _post(http, token, method, payload)
    finally:
        if own_client:
            http.close()

    try:
        data = response.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise BotError(f"Bot API вернул неожиданный ответ (HTTP {response.status_code})")
    if not data.get("ok"):
        description = str(data.get("description") or f"HTTP {response.status_code}")
        raise BotError(f"Bot API: {description.replace(token, '***')}")
    result = data.get("result")
    if not isinstance(result, dict):
        raise BotError("Bot API не вернул результат")
    return result


def send_message(
    chat_id: str | int,
    text: str,
    *,
    token: str | None = None,
    client: httpx.Client | None = None,
) -> int:
    """Send a text message and return its message_id.

    Text longer than 4096 characters is cut and ends with an ellipsis.
    Raises BotError when there is no token, the network fails or Bot API answers with an error.
    """
    if token is None:
        # Fallback to the env token; removed when all callers pass the token (P5 step 2.5).
        secret = get_settings().bot_token
        token = secret.get_secret_value() if secret else None
    if not token:
        raise BotError("BOT_TOKEN не задан")

    payload = {
        "chat_id": chat_id,
        "text": _truncate(text),
        "disable_web_page_preview": True,
    }
    result = _call("sendMessage", token, payload, client)
    try:
        return int(result["message_id"])
    except (KeyError, TypeError, ValueError):
        raise BotError("Bot API не вернул message_id") from None


def get_me(token: str, client: httpx.Client | None = None) -> dict:
    """The bot itself (`id`, `username`, ...)."""
    return _call("getMe", token, {}, client)


def get_chat(token: str, chat_id: str | int, client: httpx.Client | None = None) -> dict:
    """Chat info; BotError if the chat does not exist or the bot has no access."""
    return _call("getChat", token, {"chat_id": chat_id}, client)


def get_chat_member(
    token: str, chat_id: str | int, user_id: int, client: httpx.Client | None = None
) -> dict:
    """Membership record (`status`, and `can_post_messages` for channel admins)."""
    return _call("getChatMember", token, {"chat_id": chat_id, "user_id": user_id}, client)


def check_publish_target(token: str, chat_id: str | int, *, api=None) -> str:
    """Check that the bot can publish to the chat; return a human-readable verdict (Russian).

    Never raises BotError: every failure becomes the verdict text. `api` is the module with
    `get_me`, `get_chat`, `get_chat_member` (defaults to this module; tests pass a fake).
    """
    api = api or sys.modules[__name__]
    try:
        bot_id = api.get_me(token)["id"]
        api.get_chat(token, chat_id)  # raises when the chat is unknown to the bot
    except BotError as exc:
        if "chat not found" in str(exc).lower():
            return "чат не найден: проверьте ID и добавьте бота в канал или группу"
        return f"ошибка проверки: {exc}"
    except (KeyError, TypeError):
        return "ошибка проверки: Bot API вернул неожиданный ответ"
    try:
        member = api.get_chat_member(token, chat_id, bot_id)
    except BotError as exc:
        return f"ошибка проверки: {exc}"

    status = member.get("status") if isinstance(member, dict) else None
    if status == "creator":
        return "ок: бот — владелец чата, может публиковать"
    if status == "administrator":
        # Channels carry can_post_messages; in groups the field is absent and admin is enough.
        if member.get("can_post_messages", True):
            return "ок: бот — администратор, может публиковать"
        return "бот — администратор, но без права публикации сообщений"
    if status in ("member", "restricted"):
        return "бот не администратор чата: добавьте его администратором"
    return f"бот не состоит в чате (статус: {status or 'неизвестен'})"
