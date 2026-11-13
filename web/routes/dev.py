"""Section "Разработчик": Telegram accounts, bots, publishing channels and notification chats.

Everything is stored in the database (secrets encrypted). The page never shows a secret: only
"set / not set", usernames, `me` and a masked phone. Telegram is touched only by an explicit
press of a button in this section (see web/CLAUDE.md).
"""

from datetime import UTC, datetime
from html import escape
from typing import Annotated, Any

from fastapi import APIRouter, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from core.bot import BotError
from core.collector.accounts import start_login, submit_code, submit_password
from core.collector.login_errors import LoginError
from core.db.models import TgAccount, TgBot, TgTarget
from core.db.settings import get_setting
from core.secrets_box import SecretsKeyMissing, SecretUnreadable, decrypt
from core.telegram_setup import (
    BOT_TOKEN_HINT,
    ROUTES,
    SetupError,
    bot_token,
    create_account,
    create_bot,
    create_target,
    delete_account,
    delete_bot,
    delete_target,
    disable_account,
    is_valid_bot_token,
    mask_phone,
    notify_routes,
    notify_target,
    send_via_target,
    set_active_account,
    set_check_result,
    set_default_target,
    set_notify_route,
    update_account,
)
from web.deps import BotApiDep, SessionDep, TgLoginDep
from web.templating import templates

LIMIT = 50  # rows per table; there are only a few records, so there is no paging

# Notices are fixed texts chosen by a key (nothing from the URL is shown).
NOTICES: dict[str, str] = {
    "account_added": "Аккаунт добавлен. Он не активен: сначала нужно войти.",
    "account_updated": "Аккаунт сохранён.",
    "account_activated": "Аккаунт активен. Воркер переключится со следующего тика.",
    "account_disabled": "Аккаунт отключён.",
    "account_deleted": "Аккаунт удалён.",
    "login_done": "Вход выполнен. Чтобы воркер начал собирать посты, сделайте аккаунт активным.",
    "bot_added": "Бот добавлен.",
    "bot_deleted": "Бот удалён.",
    "target_added": "Канал добавлен.",
    "target_deleted": "Канал удалён.",
    "target_default": "Канал публикации по умолчанию изменён.",
    "target_checked": "Проверка выполнена, результат — в таблице.",
    "routes_saved": "Маршруты уведомлений сохранены.",
}

ACCOUNT_STATUS_LABELS = {
    "new": "новый",
    "code_sent": "код отправлен",
    "password_needed": "нужен пароль 2FA",
    "authorized": "авторизован",
    "error": "ошибка",
    "disabled": "отключён",
}

KIND_TITLES = {"publish": "Каналы публикации", "notify": "Чаты уведомлений"}
ROUTE_TITLES = {"urgent": "Срочные уведомления", "digest": "Уведомление о сводке"}

router = APIRouter()


def _fail(session: Session, text: str) -> HTMLResponse:
    session.rollback()
    return HTMLResponse(f'<p class="status fail">{escape(text)}</p>', status_code=400)


def _done(request: Request, url: str) -> Response:
    if request.headers.get("HX-Request"):
        return Response(status_code=200, headers={"HX-Redirect": url})
    return RedirectResponse(url, status_code=303)


def _readable(token: str | None) -> bool:
    """True if the encrypted value can be decrypted now; the plain text is dropped at once."""
    if not token:
        return True
    try:
        decrypt(token)
    except SecretUnreadable:
        return False
    return True


def _limited(session: Session, model: type, *where: Any) -> tuple[list[Any], bool]:
    """The first LIMIT rows of the model (oldest first) and whether there are more."""
    rows = list(
        session.execute(select(model).where(*where).order_by(model.id).limit(LIMIT + 1))
        .scalars()
        .all()
    )
    return rows[:LIMIT], len(rows) > LIMIT


def _login_step(account: TgAccount) -> str:
    """Which login form to show: start (the button), code, password, or none (active account)."""
    if account.is_active:
        return "none"
    return {"code_sent": "code", "password_needed": "password"}.get(account.status, "start")


def account_views(session: Session) -> tuple[list[dict[str, Any]], bool]:
    accounts, more = _limited(session, TgAccount)
    views = []
    for a in accounts:
        views.append(
            {
                "id": a.id,
                "title": a.title,
                "api_id": a.api_id,
                "phone": mask_phone(a.phone) if a.phone else "не указан",
                "phone_set": bool(a.phone),
                "can_activate": a.status == "authorized",
                "can_disable": a.status != "disabled",
                "login_step": _login_step(a),
                "me": a.me,
                "status": ACCOUNT_STATUS_LABELS.get(a.status, a.status),
                "is_active": a.is_active,
                "last_check_at": a.last_check_at,
                "last_error": a.last_error,
                "api_hash_set": bool(a.api_hash_enc),
                "session_set": bool(a.session_enc),
                "unreadable": not (_readable(a.api_hash_enc) and _readable(a.session_enc)),
            }
        )
    return views, more


def bot_views(session: Session) -> tuple[list[dict[str, Any]], bool]:
    bots, more = _limited(session, TgBot)
    return [
        {
            "id": b.id,
            "title": b.title,
            "username": b.username,
            "unreadable": not _readable(b.token_enc),
        }
        for b in bots
    ], more


def target_views(session: Session, kind: str, bot_titles: dict[int, str]) -> dict[str, Any]:
    targets, more = _limited(session, TgTarget, TgTarget.kind == kind)
    return {
        "kind": kind,
        "title": KIND_TITLES[kind],
        "more": more,
        "rows": [
            {
                "id": t.id,
                "chat_id": t.chat_id,
                "title": t.title,
                "bot": bot_titles.get(t.bot_id, "—"),
                "is_default": t.is_default,
                "checked_at": t.checked_at,
                "check_result": t.check_result,
            }
            for t in targets
        ],
    }


def route_views(session: Session) -> list[dict[str, Any]]:
    routes = notify_routes(session)
    titles = {
        t.id: t.title
        for t in session.execute(select(TgTarget).where(TgTarget.kind == "notify")).scalars()
    }
    return [
        {
            "route": route,
            "title": ROUTE_TITLES[route],
            "target": titles.get(routes.get(route)),
            "target_id": routes.get(route) if routes.get(route) in titles else None,
        }
        for route in ROUTES
    ]


def import_info(session: Session) -> dict[str, Any] | None:
    """The record of the one-time import from .env, or None if it has not run."""
    stored = get_setting(session, "env_import", None)
    if not isinstance(stored, dict):
        return None
    done_at = None
    try:
        done_at = datetime.fromisoformat(str(stored.get("done_at")))
        if done_at.tzinfo is None:
            done_at = done_at.replace(tzinfo=UTC)
    except ValueError:
        pass
    imported = stored.get("imported")
    return {
        "done_at": done_at,
        "imported": [str(x) for x in imported] if isinstance(imported, list) else [],
    }


@router.get("/dev")
def dev_page(
    request: Request,
    session: SessionDep,
    notice: Annotated[str | None, Query()] = None,
):
    accounts, accounts_more = account_views(session)
    bots, bots_more = bot_views(session)
    bot_titles = {b["id"]: b["title"] for b in bots}
    context = {
        "accounts": accounts,
        "accounts_more": accounts_more,
        "bots": bots,
        "bots_more": bots_more,
        "target_groups": [target_views(session, kind, bot_titles) for kind in KIND_TITLES],
        "routes": route_views(session),
        "notify_options": [
            {"id": t.id, "title": t.title}
            for t in session.execute(
                select(TgTarget).where(TgTarget.kind == "notify").order_by(TgTarget.id)
            ).scalars()
        ],
        "env_import": import_info(session),
        "limit": LIMIT,
        "notice": NOTICES.get(notice or ""),
    }
    return templates.TemplateResponse(request, "dev.html", context)


# --- accounts -----------------------------------------------------------------------------------


def _parse_api_id(raw: str) -> int | None:
    """api_id from a form field: empty -> None, not a whole number -> ValueError."""
    raw = raw.strip()
    return int(raw) if raw else None


@router.post("/dev/accounts")
def account_create(
    request: Request,
    session: SessionDep,
    title: Annotated[str, Form()] = "",
    api_id: Annotated[str, Form()] = "",
    api_hash: Annotated[str, Form()] = "",
    phone: Annotated[str, Form()] = "",
):
    try:
        number = _parse_api_id(api_id)
    except ValueError:
        return _fail(session, "api_id должен быть целым числом")
    if number is None:
        return _fail(session, "Укажите api_id")
    try:
        create_account(session, title=title, api_id=number, api_hash=api_hash, phone=phone)
    except SecretsKeyMissing:
        return _fail(session, "Не задан ключ шифрования (SECRETS_KEY или POSTGRES_PASSWORD)")
    except SetupError as e:
        return _fail(session, str(e))
    session.commit()
    return _done(request, "/dev?notice=account_added")


@router.post("/dev/accounts/{account_id}")
def account_update(
    request: Request,
    account_id: int,
    session: SessionDep,
    title: Annotated[str, Form()] = "",
    api_id: Annotated[str, Form()] = "",
    api_hash: Annotated[str, Form()] = "",
    phone: Annotated[str, Form()] = "",
):
    try:
        number = _parse_api_id(api_id)
    except ValueError:
        return _fail(session, "api_id должен быть целым числом")
    try:
        # Empty fields keep the stored values (an empty api_hash never replaces the secret).
        update_account(
            session,
            account_id,
            title=title.strip() or None,
            api_id=number,
            api_hash=api_hash,
            phone=phone.strip() or None,
        )
    except SecretsKeyMissing:
        return _fail(session, "Не задан ключ шифрования (SECRETS_KEY или POSTGRES_PASSWORD)")
    except SetupError as e:
        return _fail(session, str(e))
    session.commit()
    return _done(request, "/dev?notice=account_updated")


@router.post("/dev/accounts/{account_id}/activate")
def account_activate(request: Request, account_id: int, session: SessionDep):
    try:
        set_active_account(session, account_id)
    except SetupError as e:
        return _fail(session, str(e))
    session.commit()
    return _done(request, "/dev?notice=account_activated")


@router.post("/dev/accounts/{account_id}/disable")
def account_disable(request: Request, account_id: int, session: SessionDep):
    try:
        disable_account(session, account_id)
    except SetupError as e:
        return _fail(session, str(e))
    session.commit()
    return _done(request, "/dev?notice=account_disabled")


@router.post("/dev/accounts/{account_id}/delete")
def account_delete(request: Request, account_id: int, session: SessionDep):
    try:
        delete_account(session, account_id)
    except SetupError as e:
        return _fail(session, str(e))
    session.commit()
    return _done(request, "/dev?notice=account_deleted")


# --- account login (code -> optional 2FA password) ------------------------------------------------


def _login_panel(
    request: Request, account_id: int, step: str, error: str | None = None, status_code: int = 200
) -> HTMLResponse:
    context = {"account_id": account_id, "step": step, "error": error}
    return templates.TemplateResponse(request, "_dev_login.html", context, status_code=status_code)


def _login_failed(request: Request, session: Session, account_id: int, text: str) -> Response:
    """400 with the text. Commits first: accounts.py flushed `last_error` (and maybe the reset to
    'new') before raising, and that record must survive. The text never has the code or password."""
    session.commit()
    account = session.get(TgAccount, account_id)
    if account is None:
        return _fail(session, text)
    return _login_panel(request, account_id, _login_step(account), error=text, status_code=400)


def _login_step_run(request: Request, session: Session, account_id: int, action) -> Response:
    try:
        account = action()
    except LoginError as e:  # Russian text, no Telethon message; FloodWait has its seconds
        return _login_failed(request, session, account_id, str(e))
    except SetupError as e:
        return _login_failed(request, session, account_id, str(e))
    except SecretUnreadable:
        return _fail(session, "api_hash не читается — введите его заново («Изменить»)")
    except SecretsKeyMissing:
        return _fail(session, "Не задан ключ шифрования (SECRETS_KEY или POSTGRES_PASSWORD)")
    session.commit()
    if account.status == "authorized":
        return _done(request, "/dev?notice=login_done")
    return _login_panel(request, account_id, _login_step(account))


@router.post("/dev/accounts/{account_id}/login/start")
def account_login_start(request: Request, account_id: int, session: SessionDep, fns: TgLoginDep):
    return _login_step_run(
        request, session, account_id, lambda: start_login(session, account_id, fns)
    )


@router.post("/dev/accounts/{account_id}/login/code")
def account_login_code(
    request: Request,
    account_id: int,
    session: SessionDep,
    fns: TgLoginDep,
    code: Annotated[str, Form()] = "",
):
    return _login_step_run(
        request, session, account_id, lambda: submit_code(session, account_id, code, fns)
    )


@router.post("/dev/accounts/{account_id}/login/password")
def account_login_password(
    request: Request,
    account_id: int,
    session: SessionDep,
    fns: TgLoginDep,
    password: Annotated[str, Form()] = "",
):
    return _login_step_run(
        request, session, account_id, lambda: submit_password(session, account_id, password, fns)
    )


# --- bots ---------------------------------------------------------------------------------------


@router.post("/dev/bots")
def bot_create(
    request: Request,
    session: SessionDep,
    api: BotApiDep,
    title: Annotated[str, Form()] = "",
    token: Annotated[str, Form()] = "",
):
    title = title.strip()
    token = token.strip()
    if not title:
        return _fail(session, "Укажите подпись бота")
    if not token:
        return _fail(session, "Укажите токен бота")
    if not is_valid_bot_token(token):  # before any request: the token goes into a URL path
        return _fail(session, BOT_TOKEN_HINT)
    try:
        # getMe goes first: nothing is stored for a token Telegram does not accept.
        me = api.get_me(token)
    except BotError as e:  # the text never contains the token
        return _fail(session, f"Токен не принят: {e}")
    username = me.get("username") if isinstance(me, dict) else None
    try:
        create_bot(session, title=title, token=token, username=username)
    except SetupError as e:
        return _fail(session, str(e))
    session.commit()
    return _done(request, "/dev?notice=bot_added")


@router.post("/dev/bots/{bot_id}/delete")
def bot_delete(request: Request, bot_id: int, session: SessionDep):
    try:
        delete_bot(session, bot_id)
    except SetupError as e:
        return _fail(session, str(e))
    session.commit()
    return _done(request, "/dev?notice=bot_deleted")


# --- targets ------------------------------------------------------------------------------------


@router.post("/dev/targets")
def target_create(
    request: Request,
    session: SessionDep,
    kind: Annotated[str, Form()] = "publish",
    title: Annotated[str, Form()] = "",
    chat_id: Annotated[str, Form()] = "",
    bot_id: Annotated[str, Form()] = "",
):
    try:
        bot = int(bot_id)
    except ValueError:
        return _fail(session, "Выберите бота")
    try:
        create_target(session, kind=kind, chat_id=chat_id, title=title, bot_id=bot)
    except SetupError as e:
        return _fail(session, str(e))
    session.commit()
    return _done(request, "/dev?notice=target_added")


@router.post("/dev/targets/{target_id}/check")
def target_check(request: Request, target_id: int, session: SessionDep, api: BotApiDep):
    target = session.get(TgTarget, target_id)
    if target is None:
        return _fail(session, "Канал не найден")
    try:
        token = bot_token(session, target.bot_id)
    except SecretUnreadable:
        return _fail(session, "Токен бота не читается — введите его заново")
    # check_publish_target never raises BotError: every failure becomes the verdict text.
    verdict = api.check_publish_target(token, target.chat_id)
    try:
        set_check_result(session, target_id, verdict, datetime.now(UTC))
    except SetupError as e:
        return _fail(session, str(e))
    session.commit()
    return _done(request, "/dev?notice=target_checked")


@router.post("/dev/targets/{target_id}/default")
def target_default(request: Request, target_id: int, session: SessionDep):
    try:
        set_default_target(session, target_id)
    except SetupError as e:
        return _fail(session, str(e))
    session.commit()
    return _done(request, "/dev?notice=target_default")


@router.post("/dev/targets/{target_id}/delete")
def target_delete(request: Request, target_id: int, session: SessionDep):
    try:
        delete_target(session, target_id)
    except SetupError as e:
        return _fail(session, str(e))
    session.commit()
    return _done(request, "/dev?notice=target_deleted")


# --- notification routes ------------------------------------------------------------------------


@router.post("/dev/routes")
def routes_save(
    request: Request,
    session: SessionDep,
    urgent: Annotated[str, Form()] = "",
    digest: Annotated[str, Form()] = "",
):
    chosen: dict[str, int | None] = {}
    for route, raw in (("urgent", urgent), ("digest", digest)):
        raw = raw.strip()
        try:
            chosen[route] = int(raw) if raw else None  # empty = do not send
        except ValueError:
            return _fail(session, "Выберите чат из списка")
    try:
        for route, target_id in chosen.items():
            set_notify_route(session, route, target_id)
    except SetupError as e:
        return _fail(session, str(e))
    session.commit()
    return _done(request, "/dev?notice=routes_saved")


@router.post("/dev/routes/{route}/test")
def route_test(route: str, session: SessionDep, api: BotApiDep):
    if route not in ROUTES:
        return _fail(session, "Неизвестный маршрут уведомлений")
    target = notify_target(session, route)
    if target is None:
        return _fail(session, "Маршрут не задан — выберите чат и сохраните")
    text = f"Тестовое сообщение geo-analytics: {ROUTE_TITLES[route]}"
    try:
        send_via_target(session, target, text, send=api.send_message)
    except BotError as e:  # the text never contains the token
        return _fail(session, f"Не удалось отправить: {e}")
    return HTMLResponse('<p class="status ok">Тестовое сообщение отправлено.</p>')
