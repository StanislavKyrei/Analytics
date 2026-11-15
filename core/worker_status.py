"""Worker status block: what the worker writes at the end of every tick (`settings.worker_status`).

The status never contains secret values: keys, tokens and chat ids appear only as "set / not set".
The bot and the chats come from the database (`core.telegram_setup`), not from `.env`.
`last_error` is kept between ticks until a new step error replaces it; its text is redacted.
"""

import shutil
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote, quote_plus

from sqlalchemy import func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from core.config import Settings
from core.db.models import Post, TgBot
from core.db.settings import get_setting, set_setting
from core.digest.input import expired_without_digest
from core.llm_gateway.registry import llm_routes, model_ready, provider_secrets
from core.secrets_box import fallback_key_in_use, key_material
from core.telegram_setup import default_publish_target, known_secrets, notify_routes

SETTING_KEY = "worker_status"
ERROR_TEXT_LIMIT = 300
WORKER_STALE = timedelta(minutes=5)  # no tick for this long -> the admin shows a banner
GB = 1024**3

TELEGRAM_LABELS = {
    "ok": "ок",
    "no_account": "нет активного аккаунта",
    "not_authorized": "аккаунт не авторизован",
    "secret_unreadable": "секрет не читается",
    "flood_wait": "Telegram просит паузу (FloodWait)",
}
DEEPSEEK_LABELS = {
    "ok": "ок",
    "no_key": "модель не готова (нет ключа или выключена)",
    "rejected": "ключ не принят",
}


def _derived_values(settings: Settings) -> list[str]:
    """Secrets computed from the settings: key material, DATABASE_URL password, reader password."""
    values: list[str] = []
    try:
        values.append(key_material(settings))
    except Exception:  # no key material: nothing to hide
        pass
    try:
        password = make_url(settings.database_url.get_secret_value()).password
    except Exception:  # unparsable URL (its text is never shown)
        password = None
    if password:
        values.extend([password, quote(password, safe=""), quote_plus(password)])
    try:
        from mcp_server.db_role import reader_password  # imported here: pulls psycopg

        values.append(reader_password(settings))
    except Exception:  # no password for the role: nothing to hide
        pass
    return values


def _secret_values(settings: Settings) -> list[str]:
    values = []
    for secret in (
        settings.deepseek_api_key,
        settings.postgres_password,
        settings.mcp_db_password,
        settings.secrets_key,
        settings.healthcheck_url,
    ):
        if secret is None:
            continue
        value = secret.get_secret_value()
        if value.strip():
            values.append(value)
    values.extend(v for v in _derived_values(settings) if v.strip())
    return values


def redact(text: str, settings: Settings, extra: Iterable[str] = ()) -> str:
    """Replace secret values with `***` and cut the text to 300 characters.

    `extra` are secrets stored in the database (`known_secrets(session)`: api_hash, sessions,
    bot tokens). Redaction goes first, so a secret cut by the length limit cannot leak.
    """
    values = [*_secret_values(settings), *(v for v in extra if v and v.strip())]
    for value in sorted(set(values), key=len, reverse=True):
        text = text.replace(value, "***")
    return text[:ERROR_TEXT_LIMIT]


def _deepseek_code(settings: Settings, session: Session, auth_failed: bool) -> str:
    """State of the LLM (the field keeps its old name `deepseek`).

    `no_key`: some model of `llm_routes` (default or assigned) is not ready (`model_ready`);
    `rejected`: a provider did not accept the key; otherwise `ok`.
    """
    routes = llm_routes(session)
    if routes["default"] is None:
        return "no_key"
    for model_id in {v for v in routes.values() if v is not None}:
        if model_ready(session, model_id, settings) is not None:
            return "no_key"
    return "rejected" if auth_failed else "ok"


def _count_posts(session: Session, status: str) -> int:
    return session.scalar(select(func.count()).select_from(Post).where(Post.status == status)) or 0


def measure_disk(
    disk_usage: Callable[[str], Any] = shutil.disk_usage,
) -> tuple[float | None, float | None]:
    """(free %, free GB) of the root filesystem, 1 decimal each; (None, None) on failure."""
    try:
        usage = disk_usage("/")
        if not usage.total:
            return None, None
        return round(usage.free * 100 / usage.total, 1), round(usage.free / GB, 1)
    except Exception:  # a failed measurement must not stop the status from being written
        return None, None


def db_size_bytes(session: Session) -> int | None:
    """Size of the current database; None on failure (a savepoint keeps the transaction usable)."""
    try:
        with session.begin_nested():
            return int(session.scalar(text("SELECT pg_database_size(current_database())")))
    except Exception:
        return None


def build_status(
    settings: Settings,
    session: Session,
    *,
    telegram: str,
    auth_failed: bool,
    last_error: tuple[str, str] | None,
    now: datetime,
    disk_usage: Callable[[str], Any] = shutil.disk_usage,
) -> dict[str, Any]:
    """The status dict for `worker_status`.

    `last_error` is the (step, text) of a new step error of this tick; without one the previous
    stored error is kept (it was redacted when it was written). `disk_usage` is replaced in tests.
    """
    if last_error is not None:
        error: dict[str, str] | None = {
            "step": last_error[0],
            "text": redact(
                last_error[1],
                settings,
                extra=[*known_secrets(session), *provider_secrets(session)],
            ),
            "at": now.isoformat(),
        }
    else:
        previous = get_setting(session, SETTING_KEY)
        old = previous.get("last_error") if isinstance(previous, dict) else None
        error = old if isinstance(old, dict) else None
    routes = notify_routes(session)
    disk_free_pct, disk_free_gb = measure_disk(disk_usage)
    return {
        "ts": now.isoformat(),
        "telegram": telegram,
        "deepseek": _deepseek_code(settings, session, auth_failed),
        "bot": (session.scalar(select(func.count()).select_from(TgBot)) or 0) > 0,
        "urgent_chat": routes["urgent"] is not None,
        "digest_chat": routes["digest"] is not None,
        "publish_chat": default_publish_target(session) is not None,
        "secrets_key_fallback": fallback_key_in_use(settings),
        "posts_new": _count_posts(session, "new"),
        "posts_error": _count_posts(session, "error"),
        "digest_expired_7d": expired_without_digest(session, now),
        "disk_free_pct": disk_free_pct,
        "disk_free_gb": disk_free_gb,
        "db_size_bytes": db_size_bytes(session),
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
