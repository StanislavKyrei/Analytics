"""One-time import of the Telegram variables from `.env` into the database.

Runs at worker start (`worker/main.py::main`). After the import the variables `TG_*`,
`BOT_TOKEN`, `NOTIFY_CHAT_ID`, `PUBLISH_CHAT_ID` are not read by anyone: everything lives in
`tg_accounts` / `tg_bots` / `tg_targets` / `settings.notify_routes` (encrypted secrets).

`settings.env_import` = {"done_at": ISO, "imported": [labels]} marks the import as done; the mark
and everything created are written in one transaction. Labels never contain values or secrets.
"""

import logging
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import UTC, datetime

from sqlalchemy.orm import Session

from core import bot as bot_api
from core.config import Settings
from core.db.settings import get_setting, set_setting
from core.secrets_box import encrypt
from core.telegram_setup import (
    active_account,
    create_account,
    create_bot,
    create_target,
    is_valid_bot_token,
    notify_routes,
    set_active_account,
    set_notify_route,
)

log = logging.getLogger("worker")

ENV_IMPORT_KEY = "env_import"

BOT_TITLE = "Бот из .env"
NOTIFY_TITLE = "Уведомления из .env"
PUBLISH_TITLE = "Канал из .env"
ACCOUNT_TITLE = "Аккаунт из .env"


def _secret(value) -> str:
    return value.get_secret_value().strip() if value is not None else ""


def _default_session_from_file(path: str, api_id: int, api_hash: str) -> str:
    # Imported lazily: Telethon is needed only for this conversion.
    from core.collector.telegram import session_from_file

    return session_from_file(path, api_id, api_hash)


def import_from_env(
    session: Session,
    settings: Settings,
    *,
    get_me: Callable[[str], dict] = bot_api.get_me,
    session_from_file: Callable[[str, int, str], str] | None = None,
) -> list[str]:
    """Copy the Telegram variables into the database once; returns labels of what was imported.

    Does not commit: the caller commits (the mark and the created rows are one transaction).
    If `settings.env_import` already exists, nothing happens and the list is empty. Chat ids
    without a bot token are skipped (a target needs a bot). A bot username that cannot be
    fetched is stored as NULL. An account is created without a session (`new`, not active) when
    the session file is missing or not logged in; an already active account is never replaced.
    """
    if get_setting(session, ENV_IMPORT_KEY, None) is not None:
        return []
    convert = session_from_file or _default_session_from_file
    imported: list[str] = []

    token = _secret(settings.bot_token)
    bot = None
    if token and not is_valid_bot_token(token):
        # Skipped before any request; the label has no value. Chats need a bot: skipped too.
        imported.append("бот пропущен: неверный формат токена")
    elif token:
        try:
            username = get_me(token).get("username")
        except Exception:
            # Never log the exception text: it may carry request details.
            username = None
        bot = create_bot(session, title=BOT_TITLE, token=token, username=username)
        imported.append("бот")

    notify_chat = (settings.notify_chat_id or "").strip()
    if bot is not None and notify_chat:
        target = create_target(
            session, kind="notify", chat_id=notify_chat, title=NOTIFY_TITLE, bot_id=bot.id
        )
        routes = notify_routes(session)
        for route, current in routes.items():
            if current is None:
                set_notify_route(session, route, target.id)
        imported.append("чат уведомлений")
        imported.append("маршруты уведомлений")

    publish_chat = (settings.publish_chat_id or "").strip()
    if bot is not None and publish_chat:
        create_target(
            session, kind="publish", chat_id=publish_chat, title=PUBLISH_TITLE, bot_id=bot.id
        )
        imported.append("канал публикации")

    api_hash = _secret(settings.tg_api_hash)
    if settings.tg_api_id and api_hash:
        account = create_account(
            session,
            title=ACCOUNT_TITLE,
            api_id=settings.tg_api_id,
            api_hash=api_hash,
            phone=None,
        )
        session_string = None
        if settings.tg_session_path:
            try:
                session_string = convert(settings.tg_session_path, settings.tg_api_id, api_hash)
            except Exception:
                # No file, or the file is not logged in: the account stays 'new'.
                session_string = None
        if session_string:
            account.session_enc = encrypt(session_string)
            account.status = "authorized"
            session.flush()
            if active_account(session) is None:
                set_active_account(session, account.id)
            imported.append("аккаунт (сессия)")
        else:
            imported.append("аккаунт (без сессии)")

    set_setting(
        session,
        ENV_IMPORT_KEY,
        {"done_at": datetime.now(UTC).isoformat(), "imported": imported},
    )
    session.flush()
    return imported


def import_at_startup(
    settings: Settings,
    session_factory: Callable[[], AbstractContextManager[Session]],
    **kwargs,
) -> list[str] | None:
    """Run the import in its own session and commit; a failure is logged and never raised.

    Returns the imported labels (empty if already done), or None on failure (nothing is saved,
    the next start tries again).
    """
    try:
        with session_factory() as session:
            imported = import_from_env(session, settings, **kwargs)
            session.commit()
            return imported
    except Exception as exc:
        log.error("env import failed: %s", type(exc).__name__)
        return None
