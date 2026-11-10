"""Telegram Bot API: sending messages through plain HTTP requests (no bot libraries).

The bot token is part of the request URL, so URLs and httpx exceptions (which embed the URL)
are never logged or put into error messages.
"""

import httpx

from core.config import get_settings

API_URL = "https://api.telegram.org/bot{token}/sendMessage"
MAX_TEXT_LENGTH = 4096
TIMEOUT_SECONDS = 15


class BotError(Exception):
    """The message was not sent. The text never contains the bot token."""


def _truncate(text: str) -> str:
    if len(text) <= MAX_TEXT_LENGTH:
        return text
    return text[: MAX_TEXT_LENGTH - 1] + "…"


def _post(client: httpx.Client, token: str, payload: dict) -> httpx.Response:
    try:
        return client.post(API_URL.format(token=token), json=payload)
    except httpx.HTTPError as exc:
        # Only the exception class: str(exc) may contain the URL with the token.
        raise BotError(f"Не удалось связаться с Bot API ({type(exc).__name__})") from None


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
        secret = get_settings().bot_token
        token = secret.get_secret_value() if secret else None
    if not token:
        raise BotError("BOT_TOKEN не задан")

    payload = {
        "chat_id": chat_id,
        "text": _truncate(text),
        "disable_web_page_preview": True,
    }
    own_client = client is None
    http = client or httpx.Client(timeout=TIMEOUT_SECONDS)
    try:
        response = _post(http, token, payload)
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
        description = data.get("description") or f"HTTP {response.status_code}"
        raise BotError(f"Bot API: {description}")
    try:
        return int(data["result"]["message_id"])
    except (KeyError, TypeError, ValueError):
        raise BotError("Bot API не вернул message_id") from None
