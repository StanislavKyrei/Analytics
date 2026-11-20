"""Telegram setup stored in the database: collector accounts, bots, publish/notify targets.

No Telethon and no network here. Secrets (api_hash, session strings, login state, bot tokens)
are written only through `core.secrets_box.encrypt` and decrypted at the moment of use; callers
and templates get only "is set", usernames and masked phones. No function commits: the caller does.
"""

import json
import re
from collections.abc import Callable
from datetime import datetime
from typing import NamedTuple

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from core.bot import BotError, send_message
from core.db.models import TG_TARGET_KINDS, ChannelInvite, TgAccount, TgBot, TgTarget
from core.db.settings import get_setting, set_setting
from core.secrets_box import SecretUnreadable, decrypt, encrypt

ROUTES = ("urgent", "digest")
# Bot token: `<digits>:<letters, digits, _ or ->`; `fullmatch` so a trailing newline does not pass.
BOT_TOKEN_RE = re.compile(r"\d+:[A-Za-z0-9_-]+", re.ASCII)
BOT_TOKEN_HINT = "Токен бота должен иметь вид 123456:ABC…"


class SetupError(ValueError):
    """An error for the admin UI; the text is Russian and never contains secrets."""


class ClientParams(NamedTuple):
    api_id: int
    api_hash: str
    session: str


# --- phones -------------------------------------------------------------------------------------


def normalize_phone(raw: str | None) -> str:
    """Keep digits and a leading '+'."""
    text = (raw or "").strip()
    digits = "".join(ch for ch in text if ch.isdigit())
    return ("+" if text.startswith("+") else "") + digits


def mask_phone(phone: str | None) -> str:
    """'+995555123412' -> '+995 *** ** 12' (country code and last two digits only)."""
    if not phone:
        return ""
    digits = "".join(ch for ch in phone if ch.isdigit())
    if len(digits) < 7:
        return "***"
    return f"+{digits[:3]} *** ** {digits[-2:]}"


# --- accounts -----------------------------------------------------------------------------------


def _account(session: Session, account_id: int) -> TgAccount:
    account = session.get(TgAccount, account_id)
    if account is None:
        raise SetupError("Аккаунт не найден")
    return account


def _check_phone_free(session: Session, phone: str, own_id: int | None) -> None:
    stmt = select(TgAccount.id).where(TgAccount.phone == phone)
    if own_id is not None:
        stmt = stmt.where(TgAccount.id != own_id)
    if session.execute(stmt).first() is not None:
        raise SetupError("Аккаунт с таким телефоном уже есть")


def _check_api_id(api_id: int) -> int:
    if isinstance(api_id, bool) or not isinstance(api_id, int) or api_id <= 0:
        raise SetupError("api_id должен быть положительным числом")
    return api_id


def create_account(
    session: Session, *, title: str, api_id: int, api_hash: str, phone: str | None
) -> TgAccount:
    """Create an account in status 'new' (not active). An empty phone is stored as NULL."""
    title = (title or "").strip()
    if not title:
        raise SetupError("Укажите название аккаунта")
    _check_api_id(api_id)
    api_hash = (api_hash or "").strip()
    if not api_hash:
        raise SetupError("Укажите api_hash")
    norm = normalize_phone(phone) or None
    if norm is not None:
        _check_phone_free(session, norm, None)
    account = TgAccount(
        title=title,
        api_id=api_id,
        api_hash_enc=encrypt(api_hash),
        phone=norm,
        status="new",
        is_active=False,
    )
    session.add(account)
    session.flush()
    return account


def update_account(
    session: Session,
    account_id: int,
    *,
    title: str | None = None,
    api_id: int | None = None,
    api_hash: str | None = None,
    phone: str | None = None,
) -> TgAccount:
    """Edit an account. `None` means "keep"; an empty `api_hash` keeps the secret.

    A changed api_id / api_hash / phone drops the session and the login state and sets the status
    to 'new'; for the active account such a change is refused (the title can always be changed).
    """
    account = _account(session, account_id)

    new_hash = (api_hash or "").strip()
    new_api_id = _check_api_id(api_id) if api_id is not None else None
    new_phone = normalize_phone(phone) or None if phone is not None else account.phone

    credentials_changed = (
        (new_api_id is not None and new_api_id != account.api_id)
        or bool(new_hash)
        or new_phone != account.phone
    )
    if credentials_changed and account.is_active:
        raise SetupError(
            "Активный аккаунт нельзя менять: сначала сделайте активным другой или отключите этот"
        )

    if title is not None:
        title = title.strip()
        if not title:
            raise SetupError("Укажите название аккаунта")
        account.title = title

    if credentials_changed:
        if new_phone is not None and new_phone != account.phone:
            _check_phone_free(session, new_phone, account.id)
        if new_api_id is not None:
            account.api_id = new_api_id
        if new_hash:
            account.api_hash_enc = encrypt(new_hash)
        account.phone = new_phone
        account.session_enc = None
        account.login_state_enc = None
        account.status = "new"
        account.me = None
        account.last_error = None
    session.flush()
    return account


def delete_account(session: Session, account_id: int) -> None:
    account = _account(session, account_id)
    if account.is_active:
        raise SetupError("Активный аккаунт нельзя удалить: сначала отключите его")
    session.delete(account)
    session.flush()


def set_active_account(session: Session, account_id: int) -> TgAccount:
    """Make an authorized account the only active one."""
    account = _account(session, account_id)
    if account.status != "authorized":
        raise SetupError("Активным можно сделать только аккаунт, в который выполнен вход")
    session.execute(
        update(TgAccount)
        .where(TgAccount.is_active, TgAccount.id != account.id)
        .values(is_active=False)
    )
    session.flush()
    account.is_active = True
    session.flush()
    return account


def disable_account(session: Session, account_id: int) -> TgAccount:
    account = _account(session, account_id)
    account.status = "disabled"
    account.is_active = False
    account.login_state_enc = None
    session.flush()
    return account


def active_account(session: Session) -> TgAccount | None:
    return session.execute(select(TgAccount).where(TgAccount.is_active)).scalar_one_or_none()


def account_client_params(account: TgAccount) -> ClientParams:
    """Decrypted credentials for the Telegram client.

    No session -> SetupError; an unreadable secret -> SecretUnreadable.
    """
    if not account.session_enc:
        raise SetupError("У аккаунта нет сессии: выполните вход")
    api_hash = decrypt(account.api_hash_enc)
    session_string = decrypt(account.session_enc)
    return ClientParams(account.api_id, api_hash, session_string)


# --- bots ---------------------------------------------------------------------------------------


def _bot(session: Session, bot_id: int) -> TgBot:
    bot = session.get(TgBot, bot_id)
    if bot is None:
        raise SetupError("Бот не найден")
    return bot


def is_valid_bot_token(token: str) -> bool:
    """Format check only: the token goes into a Bot API URL path, so no '/', '?' or '..'."""
    return BOT_TOKEN_RE.fullmatch(token) is not None


def create_bot(session: Session, *, title: str, token: str, username: str | None) -> TgBot:
    title = (title or "").strip()
    if not title:
        raise SetupError("Укажите название бота")
    token = (token or "").strip()
    if not token:
        raise SetupError("Укажите токен бота")
    if not is_valid_bot_token(token):
        raise SetupError(BOT_TOKEN_HINT)  # never echo the value
    bot = TgBot(title=title, token_enc=encrypt(token), username=(username or "").strip() or None)
    session.add(bot)
    session.flush()
    return bot


def delete_bot(session: Session, bot_id: int) -> None:
    bot = _bot(session, bot_id)
    used = session.execute(
        select(TgTarget.title).where(TgTarget.bot_id == bot.id).order_by(TgTarget.id).limit(1)
    ).first()
    if used is not None:
        raise SetupError(
            f"Бот используется в канале «{used[0]}» — сначала удалите или перенесите канал"
        )
    session.delete(bot)
    session.flush()


def bot_token(session: Session, bot_id: int) -> str:
    """Decrypted bot token; SecretUnreadable if it cannot be read."""
    return decrypt(_bot(session, bot_id).token_enc)


# --- targets ------------------------------------------------------------------------------------


def _target(session: Session, target_id: int) -> TgTarget:
    target = session.get(TgTarget, target_id)
    if target is None:
        raise SetupError("Канал не найден")
    return target


def create_target(
    session: Session, *, kind: str, chat_id: str, title: str, bot_id: int
) -> TgTarget:
    """Create a target; the first publishing target becomes the default one."""
    if kind not in TG_TARGET_KINDS:
        raise SetupError("Неизвестный вид канала")
    chat_id = (chat_id or "").strip()
    if not chat_id:
        raise SetupError("Укажите идентификатор чата")
    title = (title or "").strip()
    if not title:
        raise SetupError("Укажите название")
    _bot(session, bot_id)
    exists = session.execute(
        select(TgTarget.id).where(TgTarget.kind == kind, TgTarget.chat_id == chat_id)
    ).first()
    if exists is not None:
        raise SetupError("Такой чат уже добавлен")
    is_default = kind == "publish" and default_publish_target(session) is None
    target = TgTarget(kind=kind, chat_id=chat_id, title=title, bot_id=bot_id, is_default=is_default)
    session.add(target)
    session.flush()
    return target


def delete_target(session: Session, target_id: int) -> None:
    """Delete a target; one used in a notification route cannot be deleted.

    If it was the default publishing target, the oldest remaining one becomes the default.
    """
    target = _target(session, target_id)
    if target_id in notify_routes(session).values():
        raise SetupError("Канал используется в маршрутах уведомлений — сначала уберите его оттуда")
    was_default = target.is_default
    session.delete(target)
    session.flush()
    if was_default:
        oldest = session.execute(
            select(TgTarget).where(TgTarget.kind == "publish").order_by(TgTarget.id).limit(1)
        ).scalar_one_or_none()
        if oldest is not None:
            oldest.is_default = True
            session.flush()


def set_default_target(session: Session, target_id: int) -> TgTarget:
    target = _target(session, target_id)
    if target.kind != "publish":
        raise SetupError("Основным может быть только канал публикации")
    session.execute(
        update(TgTarget)
        .where(TgTarget.is_default, TgTarget.id != target.id)
        .values(is_default=False)
    )
    session.flush()
    target.is_default = True
    session.flush()
    return target


def set_check_result(session: Session, target_id: int, text: str, now: datetime) -> TgTarget:
    target = _target(session, target_id)
    target.checked_at = now
    target.check_result = text
    session.flush()
    return target


def publish_targets(session: Session) -> list[TgTarget]:
    return list(
        session.execute(select(TgTarget).where(TgTarget.kind == "publish").order_by(TgTarget.id))
        .scalars()
        .all()
    )


def default_publish_target(session: Session) -> TgTarget | None:
    return session.execute(
        select(TgTarget).where(TgTarget.kind == "publish", TgTarget.is_default)
    ).scalar_one_or_none()


def notify_targets(session: Session) -> list[TgTarget]:
    return list(
        session.execute(select(TgTarget).where(TgTarget.kind == "notify").order_by(TgTarget.id))
        .scalars()
        .all()
    )


# --- notification routes ------------------------------------------------------------------------


def notify_routes(session: Session) -> dict:
    """{"urgent": target_id | None, "digest": target_id | None} (missing keys are None)."""
    stored = get_setting(session, "notify_routes", None)
    if not isinstance(stored, dict):
        stored = {}
    return {route: stored.get(route) for route in ROUTES}


def set_notify_route(session: Session, route: str, target_id: int | None) -> None:
    if route not in ROUTES:
        raise SetupError("Неизвестный маршрут уведомлений")
    if target_id is not None:
        target = _target(session, target_id)
        if target.kind != "notify":
            raise SetupError("В маршрут можно выбрать только чат уведомлений")
    routes = notify_routes(session)
    routes[route] = target_id
    set_setting(session, "notify_routes", routes)


def notify_target(session: Session, route: str) -> TgTarget | None:
    target_id = notify_routes(session).get(route)
    if target_id is None:
        return None
    return session.get(TgTarget, target_id)


# --- sending ------------------------------------------------------------------------------------


def send_via_target(
    session: Session,
    target: TgTarget,
    text: str,
    send: Callable[..., int] = send_message,
) -> int:
    """Send `text` to the target with its bot's token; returns message_id."""
    try:
        token = bot_token(session, target.bot_id)
    except SecretUnreadable:
        raise BotError(
            "Токен бота не читается — введите его заново в разделе «Разработчик»"
        ) from None
    return send(target.chat_id, text, token=token)


# --- secrets for redaction ----------------------------------------------------------------------


def known_secrets(session: Session) -> list[str]:
    """All readable secret values (api_hash, sessions, login states, tokens, channel invites)
    for `redact`.

    Unreadable ones are skipped. The login state JSON is added both whole and by its parts.
    """
    values: list[str] = []

    def add(token: str | None, *, state: bool = False) -> None:
        if not token:
            return
        try:
            plain = decrypt(token)
        except SecretUnreadable:
            return
        if plain:
            values.append(plain)
        if state:
            try:
                parts = json.loads(plain)
            except ValueError:
                return
            if isinstance(parts, dict):
                values.extend(str(v) for v in parts.values() if v)

    for row in session.execute(
        select(TgAccount.api_hash_enc, TgAccount.session_enc, TgAccount.login_state_enc)
    ):
        add(row.api_hash_enc)
        add(row.session_enc)
        add(row.login_state_enc, state=True)
    for (token_enc,) in session.execute(select(TgBot.token_enc)):
        add(token_enc)
    for (invite_enc,) in session.execute(select(ChannelInvite.invite_enc)):
        add(invite_enc)
    return list(dict.fromkeys(values))
