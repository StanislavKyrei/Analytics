"""Worker status block: what the worker writes at the end of every tick (`settings.worker_status`).

The status never contains secret values: keys, tokens and chat ids appear only as "set / not set".
`last_error` is kept between ticks until a new step error replaces it; its text is redacted.
"""

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from core.config import Settings
from core.db.models import Post
from core.db.settings import get_setting, set_setting

SETTING_KEY = "worker_status"
ERROR_TEXT_LIMIT = 300
WORKER_STALE = timedelta(minutes=5)  # no tick for this long -> the admin shows a banner

TELEGRAM_LABELS = {
    "ok": "ок",
    "no_credentials": "не заданы TG_API_ID и TG_API_HASH",
    "no_session": "нет файла сессии",
    "not_authorized": "сессия не авторизована",
}
DEEPSEEK_LABELS = {
    "ok": "ок",
    "no_key": "нет ключа",
    "rejected": "ключ не принят",
}


def _secret_values(settings: Settings) -> list[str]:
    values = []
    for secret in (
        settings.deepseek_api_key,
        settings.tg_api_hash,
        settings.bot_token,
        settings.postgres_password,
        settings.mcp_db_password,
    ):
        if secret is None:
            continue
        value = secret.get_secret_value()
        if value.strip():
            values.append(value)
    return values


def redact(text: str, settings: Settings) -> str:
    """Replace secret values with `***` and cut the text to 300 characters.

    Redaction goes first, so a secret cut by the length limit cannot leak.
    """
    for value in sorted(_secret_values(settings), key=len, reverse=True):
        text = text.replace(value, "***")
    return text[:ERROR_TEXT_LIMIT]


def _is_set(value: Any) -> bool:
    if value is None:
        return False
    if hasattr(value, "get_secret_value"):
        value = value.get_secret_value()
    return bool(str(value).strip())


def _deepseek_code(settings: Settings, auth_failed: bool) -> str:
    if not _is_set(settings.deepseek_api_key):
        return "no_key"
    return "rejected" if auth_failed else "ok"


def _count_posts(session: Session, status: str) -> int:
    return session.scalar(select(func.count()).select_from(Post).where(Post.status == status)) or 0


def build_status(
    settings: Settings,
    session: Session,
    *,
    telegram: str,
    auth_failed: bool,
    last_error: tuple[str, str] | None,
    now: datetime,
) -> dict[str, Any]:
    """The status dict for `worker_status`.

    `last_error` is the (step, text) of a new step error of this tick; without one the previous
    stored error is kept (it was redacted when it was written).
    """
    if last_error is not None:
        error: dict[str, str] | None = {
            "step": last_error[0],
            "text": redact(last_error[1], settings),
            "at": now.isoformat(),
        }
    else:
        previous = get_setting(session, SETTING_KEY)
        old = previous.get("last_error") if isinstance(previous, dict) else None
        error = old if isinstance(old, dict) else None
    return {
        "ts": now.isoformat(),
        "telegram": telegram,
        "deepseek": _deepseek_code(settings, auth_failed),
        "bot": _is_set(settings.bot_token),
        "notify_chat": _is_set(settings.notify_chat_id),
        "publish_chat": _is_set(settings.publish_chat_id),
        "posts_new": _count_posts(session, "new"),
        "posts_error": _count_posts(session, "error"),
        "last_error": error,
    }


def parse_ts(status: Any) -> datetime | None:
    """The tick time of a stored status as an aware UTC datetime; None if missing or broken."""
    raw = status.get("ts") if isinstance(status, dict) else None
    if not isinstance(raw, str):
        return None
    try:
        value = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def write_status(session: Session, status: dict[str, Any]) -> None:
    """Upsert `settings.worker_status`. The caller commits."""
    set_setting(session, SETTING_KEY, status)
