"""Admin "Разработчик": read-only page (accounts, bots, targets, routes, import record)."""

from collections.abc import Iterator
from contextlib import nullcontext
from datetime import UTC, datetime
from types import ModuleType, SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from core import secrets_box
from core.bot import BotError
from core.collector.login_errors import CodeExpired, LoginError, LoginFloodWait
from core.collector.telegram import CodeSent, LoginResult
from core.config import Settings
from core.db.models import TgAccount, TgBot, TgTarget
from core.db.settings import set_setting
from core.secrets_box import decrypt, encrypt
from core.telegram_setup import (
    create_account,
    create_bot,
    create_target,
    notify_routes,
    set_notify_route,
)
from web.app import app
from web.deps import get_app_settings, get_bot_api, get_session, get_tg_login
from web.templating import MENU

SETTINGS = Settings(
    database_url="postgresql://x/x", tg_api_id=1, tg_api_hash="h", tg_session_path="/nonexistent/s"
)

API_HASH = "hash-secret-0123456789abcdef"
SESSION = "session-secret-STRING-XYZ"
TOKEN = "123456:bot-token-secret"
LOGIN_STATE = "login-state-secret"


@pytest.fixture
def client(db: Session, monkeypatch) -> Iterator[TestClient]:
    monkeypatch.setattr("web.templating.session_factory", lambda: nullcontext(db))
    app.dependency_overrides[get_session] = lambda: db
    app.dependency_overrides[get_app_settings] = lambda: SETTINGS
    yield TestClient(app, follow_redirects=False)
    app.dependency_overrides.clear()


def make_account(db: Session, **kw) -> TgAccount:
    account = create_account(
        db,
        title=kw.pop("title", "Основной"),
        api_id=12345,
        api_hash=API_HASH,
        phone=kw.pop("phone", "+995555123412"),
    )
    account.session_enc = encrypt(SESSION)
    account.login_state_enc = encrypt(LOGIN_STATE)
    account.status = "authorized"
    account.me = "Иван Петров (@ivan)"
    for key, value in kw.items():
        setattr(account, key, value)
    db.flush()
    return account


def test_menu_has_developer_last():
    assert MENU[-1] == ("/dev", "Разработчик")


def test_page_opens_with_menu(client):
    response = client.get("/dev")

    assert response.status_code == 200
    assert "Разработчик" in response.text
    assert "Аккаунтов нет." in response.text
    assert "Импорт из .env не выполнялся." in response.text


def test_page_shows_everything_without_secrets(client, db):
    make_account(db, is_active=True, last_check_at=datetime(2026, 1, 1, 8, 0, tzinfo=UTC))
    bot = create_bot(db, title="Бот уведомлений", token=TOKEN, username="notify_bot")
    create_target(db, kind="publish", chat_id="-1001", title="Мой канал", bot_id=bot.id)
    alerts = create_target(db, kind="notify", chat_id="-1002", title="Чат тревог", bot_id=bot.id)
    set_notify_route(db, "urgent", alerts.id)
    set_setting(
        db,
        "env_import",
        {"done_at": "2026-01-02T10:00:00+00:00", "imported": ["Бот из .env", "Канал из .env"]},
    )
    db.commit()

    html = client.get("/dev").text

    assert "Основной" in html
    assert "+995 *** ** 12" in html
    assert "+995555123412" not in html
    assert "Иван Петров (@ivan)" in html
    assert "авторизован" in html
    assert "01.01.2026 12:00" in html  # UTC -> Asia/Tbilisi
    assert "@notify_bot" in html
    assert "Мой канал" in html and "-1001" in html
    assert "Чат тревог" in html
    assert "Срочные уведомления" in html and "не задан" in html  # the digest route
    assert "Импорт из .env выполнен 02.01.2026 14:00" in html
    assert "перенесено Бот из .env, Канал из .env" in html
    assert "эти переменные можно удалить из .env" in html
    for secret in (API_HASH, SESSION, TOKEN, LOGIN_STATE):
        assert secret not in html
    for enc in (
        db.query(TgAccount).one().api_hash_enc,
        db.query(TgAccount).one().session_enc,
    ):
        assert enc not in html


def test_unreadable_secret_is_shown_by_label(client, db, monkeypatch):
    make_account(db)
    create_bot(db, title="Бот", token=TOKEN, username=None)
    db.commit()
    other = Settings(
        database_url="postgresql+psycopg://u:p@h:5432/d", postgres_password=None, secrets_key="x"
    )
    monkeypatch.setattr(secrets_box, "get_settings", lambda: other)

    html = client.get("/dev").text

    assert html.count("секрет не читается") == 2
    assert "Основной" in html


def test_readable_secret_has_no_unreadable_label(client, db):
    make_account(db)
    db.commit()

    html = client.get("/dev").text

    assert "секрет не читается" not in html
    assert "сессия задана" in html


SUBSCRIPTION_HINT = "Подписки привязаны к активному аккаунту."


def test_subscription_hint_needs_two_accounts(client, db):
    make_account(db, is_active=True)
    db.commit()
    assert SUBSCRIPTION_HINT not in client.get("/dev").text

    make_account(db, title="Запасной", phone="+995555000001")
    db.commit()
    html = client.get("/dev").text
    assert SUBSCRIPTION_HINT in html
    assert "старый останется подписан — отпишите его в приложении Telegram" in html


def test_unknown_notice_is_ignored(client):
    html = client.get("/dev?notice=<script>").text

    assert "<script>" not in html.split("</h1>")[1].split("<h2>")[0]


def test_tables_are_limited_to_50_rows(client, db):
    for i in range(52):
        create_bot(db, title=f"Бот {i}", token=f"1:t{i}", username=None)
    db.commit()

    html = client.get("/dev").text

    assert "Бот 49" in html
    assert "Бот 50" not in html
    assert "Показаны первые 50." in html


def test_dependencies_provide_modules():
    import core.bot

    assert get_bot_api() is core.bot
    login = get_tg_login()
    assert isinstance(login, ModuleType)
    for name in ("send_code", "sign_in_code", "sign_in_password"):
        assert callable(getattr(login, name))


# --- bots ---------------------------------------------------------------------------------------


class FakeBotApi(SimpleNamespace):
    """Bot API fake: `get_me` returns the given answer or raises it."""

    def __init__(
        self, answer, verdict="ок: бот — администратор, может публиковать", send_error=None
    ):
        self.tokens: list[str] = []
        self.checks: list[tuple[str, str]] = []
        self.sent: list[dict] = []

        def send_message(chat_id, text, *, token, client=None):
            if send_error is not None:
                raise send_error
            self.sent.append({"chat_id": chat_id, "text": text, "token": token})
            return 77

        def get_me(token):
            self.tokens.append(token)
            if isinstance(answer, Exception):
                raise answer
            return answer

        def check_publish_target(token, chat_id, **kwargs):
            self.checks.append((token, chat_id))
            return verdict

        super().__init__(
            get_me=get_me, check_publish_target=check_publish_target, send_message=send_message
        )


def use_bot_api(
    answer, verdict="ок: бот — администратор, может публиковать", send_error=None
) -> FakeBotApi:
    api = FakeBotApi(answer, verdict, send_error)
    app.dependency_overrides[get_bot_api] = lambda: api
    return api


def test_bot_form_has_password_field(client):
    html = client.get("/dev").text

    assert 'type="password" name="token"' in html
    assert "hx-confirm" not in html  # no bots yet, so no delete buttons


def test_add_bot_saves_encrypted_token_and_username(client, db):
    api = use_bot_api({"id": 7, "username": "my_bot"})

    response = client.post("/dev/bots", data={"title": "Мой бот", "token": f" {TOKEN} "})

    assert response.status_code == 303
    assert response.headers["location"] == "/dev?notice=bot_added"
    bot = db.query(TgBot).one()
    assert (bot.title, bot.username) == ("Мой бот", "my_bot")
    assert bot.token_enc != TOKEN and decrypt(bot.token_enc) == TOKEN
    assert api.tokens == [TOKEN]


def test_add_bot_htmx_redirects_and_page_shows_no_token(client, db):
    use_bot_api({"id": 7, "username": "my_bot"})

    response = client.post(
        "/dev/bots", data={"title": "Мой бот", "token": TOKEN}, headers={"HX-Request": "true"}
    )

    assert response.status_code == 200
    assert response.headers["HX-Redirect"] == "/dev?notice=bot_added"
    assert TOKEN not in response.text
    page = client.get("/dev?notice=bot_added").text
    assert "Бот добавлен." in page and "@my_bot" in page
    assert TOKEN not in page
    assert 'name="token" required autocomplete="off">' in page  # the field is empty again
    assert "value=" not in page.split("Токен бота")[1].split(">")[0]


def test_wrong_token_creates_nothing_and_is_not_echoed(client, db):
    use_bot_api(BotError("Unauthorized"))

    response = client.post("/dev/bots", data={"title": "Мой бот", "token": TOKEN})

    assert response.status_code == 400
    assert "Unauthorized" in response.text
    assert TOKEN not in response.text
    assert db.query(TgBot).count() == 0


@pytest.mark.parametrize(
    "data", [{"title": "", "token": TOKEN}, {"title": "Бот", "token": "  "}, {"title": "Бот"}]
)
def test_add_bot_requires_title_and_token(client, db, data):
    api = use_bot_api({"id": 7, "username": "x"})

    response = client.post("/dev/bots", data=data)

    assert response.status_code == 400
    assert db.query(TgBot).count() == 0
    assert api.tokens == []  # Telegram is not asked for an incomplete form


@pytest.mark.parametrize("token", ["123:abc/../x", "abc", "123:abc?x=1"])
def test_add_bot_bad_token_format_is_rejected_before_get_me(client, db, token):
    api = use_bot_api({"id": 7, "username": "x"})

    response = client.post("/dev/bots", data={"title": "Бот", "token": token})

    assert response.status_code == 400
    assert "Токен бота должен иметь вид 123456:ABC…" in response.text
    assert token not in response.text
    assert api.tokens == []  # get_me was not called
    assert db.query(TgBot).count() == 0


def test_add_bot_valid_token_format_is_accepted(client, db):
    api = use_bot_api({"id": 7, "username": "x"})

    response = client.post("/dev/bots", data={"title": "Бот", "token": "123456:AA-b_c"})

    assert response.status_code == 303
    assert api.tokens == ["123456:AA-b_c"]


def test_add_bot_without_username_in_answer(client, db):
    use_bot_api({"id": 7})

    client.post("/dev/bots", data={"title": "Бот", "token": TOKEN})

    assert db.query(TgBot).one().username is None


def test_delete_unused_bot(client, db):
    bot = create_bot(db, title="Бот", token=TOKEN, username="b")
    db.commit()

    response = client.post(f"/dev/bots/{bot.id}/delete")

    assert response.status_code == 303
    assert response.headers["location"] == "/dev?notice=bot_deleted"
    assert db.query(TgBot).count() == 0


def test_delete_used_bot_is_rejected(client, db):
    bot = create_bot(db, title="Бот", token=TOKEN, username="b")
    create_target(db, kind="publish", chat_id="-1001", title="Мой канал", bot_id=bot.id)
    db.commit()

    response = client.post(f"/dev/bots/{bot.id}/delete", headers={"HX-Request": "true"})

    assert response.status_code == 400
    assert "Бот используется в канале «Мой канал»" in response.text
    assert db.query(TgBot).count() == 1


def test_delete_unknown_bot_is_rejected(client):
    response = client.post("/dev/bots/9999/delete")

    assert response.status_code == 400


def test_page_has_delete_button_with_confirm(client, db):
    bot = create_bot(db, title="Бот", token=TOKEN, username="b")
    db.commit()

    html = client.get("/dev").text

    assert f'hx-post="/dev/bots/{bot.id}/delete"' in html
    assert "hx-confirm" in html
    assert TOKEN not in html


# --- publishing channels ------------------------------------------------------------------------


def make_bot(db: Session, title="Бот") -> TgBot:
    bot = create_bot(db, title=title, token=TOKEN, username="b")
    db.commit()
    return bot


def test_target_form_lists_bots_and_needs_a_bot(client, db):
    assert "сначала добавьте бота" in client.get("/dev").text
    bot = make_bot(db, "Мой бот")

    html = client.get("/dev").text

    assert 'hx-post="/dev/targets"' in html
    assert f'<option value="{bot.id}">Мой бот</option>' in html
    assert 'name="kind" value="publish"' in html


def test_add_target(client, db):
    bot = make_bot(db)

    response = client.post(
        "/dev/targets",
        data={"title": "Канал", "chat_id": " @my_channel ", "bot_id": str(bot.id)},
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/dev?notice=target_added"
    target = db.query(TgTarget).one()
    assert (target.kind, target.chat_id, target.title) == ("publish", "@my_channel", "Канал")
    assert target.bot_id == bot.id and target.is_default
    page = client.get("/dev?notice=target_added").text
    assert "Канал добавлен." in page and "@my_channel" in page


def test_add_target_accepts_notify_kind(client, db):
    bot = make_bot(db)

    response = client.post(
        "/dev/targets",
        data={"kind": "notify", "title": "Чат", "chat_id": "-100", "bot_id": str(bot.id)},
        headers={"HX-Request": "true"},
    )

    assert response.status_code == 200
    target = db.query(TgTarget).one()
    assert target.kind == "notify" and not target.is_default


def test_add_duplicate_target_is_rejected(client, db):
    bot = make_bot(db)
    create_target(db, kind="publish", chat_id="-1001", title="Первый", bot_id=bot.id)
    db.commit()

    response = client.post(
        "/dev/targets", data={"title": "Второй", "chat_id": "-1001", "bot_id": str(bot.id)}
    )

    assert response.status_code == 400
    assert "Такой чат уже добавлен" in response.text
    assert db.query(TgTarget).count() == 1


@pytest.mark.parametrize(
    "data",
    [
        {"title": "", "chat_id": "-1"},
        {"title": "К", "chat_id": " "},
        {"title": "К", "chat_id": "-1", "bot_id": "abc"},
        {"title": "К", "chat_id": "-1", "bot_id": "9999"},
        {"kind": "other", "title": "К", "chat_id": "-1"},
    ],
)
def test_add_target_validates_form(client, db, data):
    bot = make_bot(db)
    if data.get("bot_id") is None:
        data = {**data, "bot_id": str(bot.id)}

    response = client.post("/dev/targets", data=data)

    assert response.status_code == 400
    assert db.query(TgTarget).count() == 0


def test_check_writes_result_with_bot_token(client, db):
    bot = make_bot(db)
    target = create_target(db, kind="publish", chat_id="-1001", title="К", bot_id=bot.id)
    db.commit()
    api = use_bot_api({"id": 1}, verdict="ок: проверено")

    response = client.post(f"/dev/targets/{target.id}/check")

    assert response.status_code == 303
    assert response.headers["location"] == "/dev?notice=target_checked"
    assert api.checks == [(TOKEN, "-1001")]
    db.refresh(target)
    assert target.check_result == "ок: проверено"
    assert abs((datetime.now(UTC) - target.checked_at).total_seconds()) < 60
    page = client.get("/dev").text
    assert "ок: проверено" in page and TOKEN not in page


def test_check_failure_verdict_is_stored(client, db):
    bot = make_bot(db)
    target = create_target(db, kind="publish", chat_id="-1001", title="К", bot_id=bot.id)
    db.commit()
    use_bot_api({"id": 1}, verdict="бот не администратор канала")

    client.post(f"/dev/targets/{target.id}/check", headers={"HX-Request": "true"})

    db.refresh(target)
    assert target.check_result == "бот не администратор канала"


def test_check_with_unreadable_token_is_rejected(client, db, monkeypatch):
    bot = make_bot(db)
    target = create_target(db, kind="publish", chat_id="-1001", title="К", bot_id=bot.id)
    db.commit()
    api = use_bot_api({"id": 1})
    other = Settings(
        database_url="postgresql+psycopg://u:p@h:5432/d", postgres_password=None, secrets_key="x"
    )
    monkeypatch.setattr(secrets_box, "get_settings", lambda: other)

    response = client.post(f"/dev/targets/{target.id}/check")

    assert response.status_code == 400
    assert "Токен бота не читается — введите его заново" in response.text
    assert api.checks == []
    db.refresh(target)
    assert target.checked_at is None and target.check_result is None


def test_check_unknown_target_is_rejected(client):
    use_bot_api({"id": 1})

    assert client.post("/dev/targets/9999/check").status_code == 400


def test_change_default_target(client, db):
    bot = make_bot(db)
    first = create_target(db, kind="publish", chat_id="-1", title="Первый", bot_id=bot.id)
    second = create_target(db, kind="publish", chat_id="-2", title="Второй", bot_id=bot.id)
    db.commit()
    assert first.is_default and not second.is_default

    response = client.post(f"/dev/targets/{second.id}/default")

    assert response.status_code == 303
    assert response.headers["location"] == "/dev?notice=target_default"
    db.refresh(first)
    db.refresh(second)
    assert not first.is_default and second.is_default


def test_default_of_notify_target_is_rejected(client, db):
    bot = make_bot(db)
    target = create_target(db, kind="notify", chat_id="-5", title="Чат", bot_id=bot.id)
    db.commit()

    response = client.post(f"/dev/targets/{target.id}/default")

    assert response.status_code == 400
    db.refresh(target)
    assert not target.is_default


def test_delete_target_moves_default(client, db):
    bot = make_bot(db)
    first = create_target(db, kind="publish", chat_id="-1", title="Первый", bot_id=bot.id)
    second = create_target(db, kind="publish", chat_id="-2", title="Второй", bot_id=bot.id)
    db.commit()

    response = client.post(f"/dev/targets/{first.id}/delete")

    assert response.status_code == 303
    assert response.headers["location"] == "/dev?notice=target_deleted"
    assert db.query(TgTarget).count() == 1
    db.refresh(second)
    assert second.is_default


def test_delete_target_used_in_route_is_rejected(client, db):
    bot = make_bot(db)
    target = create_target(db, kind="notify", chat_id="-5", title="Чат", bot_id=bot.id)
    set_notify_route(db, "urgent", target.id)
    db.commit()

    response = client.post(f"/dev/targets/{target.id}/delete", headers={"HX-Request": "true"})

    assert response.status_code == 400
    assert db.query(TgTarget).count() == 1


def test_delete_unknown_target_is_rejected(client):
    assert client.post("/dev/targets/9999/delete").status_code == 400


def test_target_buttons_on_page(client, db):
    bot = make_bot(db)
    first = create_target(db, kind="publish", chat_id="-1", title="Первый", bot_id=bot.id)
    second = create_target(db, kind="publish", chat_id="-2", title="Второй", bot_id=bot.id)
    db.commit()

    html = client.get("/dev").text

    assert f'hx-post="/dev/targets/{first.id}/check"' in html
    assert f'hx-post="/dev/targets/{second.id}/default"' in html
    assert f'hx-post="/dev/targets/{first.id}/default"' not in html  # already the default
    assert 'hx-confirm="Удалить канал «Первый»?"' in html


# --- notification chats and routes --------------------------------------------------------------


def make_notify(db: Session, bot: TgBot, chat_id="-5", title="Чат") -> TgTarget:
    target = create_target(db, kind="notify", chat_id=chat_id, title=title, bot_id=bot.id)
    db.commit()
    return target


def test_notify_section_has_add_form_and_delete_without_publish_buttons(client, db):
    bot = make_bot(db)
    target = make_notify(db, bot, title="Мой чат")

    html = client.get("/dev").text

    assert 'name="kind" value="notify"' in html
    assert "Добавить чат" in html
    assert f'hx-post="/dev/targets/{target.id}/delete"' in html
    assert 'hx-confirm="Удалить чат «Мой чат»?"' in html
    assert f'hx-post="/dev/targets/{target.id}/check"' not in html
    assert f'hx-post="/dev/targets/{target.id}/default"' not in html


def test_routes_form_lists_only_notify_targets(client, db):
    bot = make_bot(db)
    notify = make_notify(db, bot, title="Чат уведомлений")
    create_target(db, kind="publish", chat_id="-9", title="Канал публикации", bot_id=bot.id)
    db.commit()

    html = client.get("/dev").text

    assert 'hx-post="/dev/routes"' in html
    assert 'name="urgent"' in html and 'name="digest"' in html
    assert f'<option value="{notify.id}">Чат уведомлений</option>' in html
    assert "не отправлять" in html and "Уведомление о сводке" in html
    assert 'value="' + str(notify.id) + '" selected' not in html


def test_routes_form_needs_notify_target(client):
    html = client.get("/dev").text

    assert "сначала добавьте чат уведомлений" in html
    assert 'hx-post="/dev/routes"' not in html


def test_save_routes(client, db):
    bot = make_bot(db)
    first = make_notify(db, bot, "-1", "Первый")
    second = make_notify(db, bot, "-2", "Второй")

    response = client.post("/dev/routes", data={"urgent": str(first.id), "digest": str(second.id)})

    assert response.status_code == 303
    assert response.headers["location"] == "/dev?notice=routes_saved"
    assert notify_routes(db) == {"urgent": first.id, "digest": second.id}
    page = client.get("/dev?notice=routes_saved").text
    assert "Маршруты уведомлений сохранены." in page
    assert f'value="{first.id}" selected' in page and f'value="{second.id}" selected' in page


def test_empty_choice_clears_route(client, db):
    bot = make_bot(db)
    target = make_notify(db, bot)
    set_notify_route(db, "urgent", target.id)
    set_notify_route(db, "digest", target.id)
    db.commit()

    response = client.post(
        "/dev/routes", data={"urgent": "", "digest": str(target.id)}, headers={"HX-Request": "true"}
    )

    assert response.status_code == 200
    assert notify_routes(db) == {"urgent": None, "digest": target.id}


@pytest.mark.parametrize("field", ["abc", "9999"])
def test_save_routes_rejects_bad_choice(client, db, field):
    bot = make_bot(db)
    target = make_notify(db, bot)
    set_notify_route(db, "urgent", target.id)
    db.commit()

    response = client.post("/dev/routes", data={"urgent": "", "digest": field})

    assert response.status_code == 400
    assert notify_routes(db)["urgent"] == target.id  # nothing was changed


def test_save_routes_rejects_publish_target(client, db):
    bot = make_bot(db)
    publish = create_target(db, kind="publish", chat_id="-9", title="К", bot_id=bot.id)
    db.commit()

    response = client.post("/dev/routes", data={"urgent": str(publish.id), "digest": ""})

    assert response.status_code == 400
    assert "только чат уведомлений" in response.text
    assert notify_routes(db) == {"urgent": None, "digest": None}


def test_test_message_goes_to_route_chat_with_its_bot_token(client, db):
    other_bot = create_bot(db, title="Другой", token="999:other-token", username="o")
    bot = make_bot(db)
    urgent = make_notify(db, bot, "-100", "Срочные")
    digest = make_notify(db, other_bot, "-200", "Сводки")
    set_notify_route(db, "urgent", urgent.id)
    set_notify_route(db, "digest", digest.id)
    db.commit()
    api = use_bot_api({"id": 1})

    first = client.post("/dev/routes/digest/test")
    second = client.post("/dev/routes/urgent/test")

    assert first.status_code == 200 and "Тестовое сообщение отправлено" in first.text
    assert second.status_code == 200
    assert api.sent == [
        {
            "chat_id": "-200",
            "text": "Тестовое сообщение geo-analytics: Уведомление о сводке",
            "token": "999:other-token",
        },
        {
            "chat_id": "-100",
            "text": "Тестовое сообщение geo-analytics: Срочные уведомления",
            "token": TOKEN,
        },
    ]
    assert "token" not in first.text and "999:other-token" not in first.text


def test_test_message_without_route_is_rejected(client, db):
    api = use_bot_api({"id": 1})

    response = client.post("/dev/routes/urgent/test")

    assert response.status_code == 400
    assert "Маршрут не задан" in response.text
    assert api.sent == []


def test_test_message_unknown_route_is_rejected(client):
    api = use_bot_api({"id": 1})

    assert client.post("/dev/routes/other/test").status_code == 400
    assert api.sent == []


def test_test_message_bot_error_is_shown_without_token(client, db):
    bot = make_bot(db)
    target = make_notify(db, bot)
    set_notify_route(db, "urgent", target.id)
    db.commit()
    use_bot_api({"id": 1}, send_error=BotError("Bad Request: chat not found"))

    response = client.post("/dev/routes/urgent/test")

    assert response.status_code == 400
    assert "chat not found" in response.text and TOKEN not in response.text


def test_test_message_unreadable_token_is_rejected(client, db, monkeypatch):
    bot = make_bot(db)
    target = make_notify(db, bot)
    set_notify_route(db, "urgent", target.id)
    db.commit()
    api = use_bot_api({"id": 1})
    other = Settings(
        database_url="postgresql+psycopg://u:p@h:5432/d", postgres_password=None, secrets_key="x"
    )
    monkeypatch.setattr(secrets_box, "get_settings", lambda: other)

    response = client.post("/dev/routes/urgent/test")

    assert response.status_code == 400
    assert "Токен бота не читается" in response.text
    assert api.sent == []


def test_test_button_only_for_set_route(client, db):
    bot = make_bot(db)
    target = make_notify(db, bot)
    set_notify_route(db, "digest", target.id)
    db.commit()

    html = client.get("/dev").text

    assert 'hx-post="/dev/routes/digest/test"' in html
    assert 'hx-post="/dev/routes/urgent/test"' not in html


def test_delete_notify_target_in_route_is_rejected_then_allowed(client, db):
    bot = make_bot(db)
    target = make_notify(db, bot)
    set_notify_route(db, "urgent", target.id)
    db.commit()

    assert client.post(f"/dev/targets/{target.id}/delete").status_code == 400
    assert db.query(TgTarget).count() == 1

    client.post("/dev/routes", data={"urgent": "", "digest": ""})
    assert client.post(f"/dev/targets/{target.id}/delete").status_code == 303
    assert db.query(TgTarget).count() == 0


# --- accounts -----------------------------------------------------------------------------------

NEW_HASH = "new-hash-secret-fedcba9876"


def account_form(**kw) -> dict[str, str]:
    data = {"title": "Запасной", "api_id": "777", "api_hash": API_HASH, "phone": "+995 555 000 111"}
    data.update(kw)
    return data


def test_account_form_has_password_field(client):
    html = client.get("/dev").text

    assert 'type="password" name="api_hash" required' in html
    assert "hx-confirm" not in html  # no accounts yet, so no action buttons


def test_add_account_saves_encrypted_hash(client, db):
    response = client.post("/dev/accounts", data=account_form(api_hash=f" {API_HASH} "))

    assert response.status_code == 303
    assert response.headers["location"] == "/dev?notice=account_added"
    account = db.query(TgAccount).one()
    assert (account.title, account.api_id, account.phone) == ("Запасной", 777, "+995555000111")
    assert (account.status, account.is_active, account.session_enc) == ("new", False, None)
    assert account.api_hash_enc != API_HASH and decrypt(account.api_hash_enc) == API_HASH


def test_add_account_htmx_and_page_never_show_hash(client, db):
    response = client.post("/dev/accounts", data=account_form(), headers={"HX-Request": "true"})

    assert response.status_code == 200
    assert response.headers["HX-Redirect"] == "/dev?notice=account_added"
    assert API_HASH not in response.text
    page = client.get("/dev?notice=account_added").text
    assert "Аккаунт добавлен." in page and "Запасной" in page and "+995 *** ** 11" in page
    assert API_HASH not in page
    assert db.query(TgAccount).one().api_hash_enc not in page


def test_add_account_without_phone(client, db):
    response = client.post("/dev/accounts", data=account_form(phone=""))

    assert response.status_code == 303
    assert db.query(TgAccount).one().phone is None


@pytest.mark.parametrize(
    "data",
    [
        {"api_id": "abc"},
        {"api_id": ""},
        {"api_id": "-5"},
        {"api_hash": "  "},
        {"title": " "},
    ],
)
def test_add_account_validates_form(client, db, data):
    response = client.post("/dev/accounts", data=account_form(**data))

    assert response.status_code == 400
    assert API_HASH not in response.text
    assert db.query(TgAccount).count() == 0


def test_add_account_with_taken_phone_is_rejected(client, db):
    make_account(db)
    db.commit()

    response = client.post("/dev/accounts", data=account_form(phone="+995555123412"))

    assert response.status_code == 400
    assert "телефоном" in response.text
    assert db.query(TgAccount).count() == 1


def test_activate_authorized_account_switches_active(client, db):
    old = make_account(db, title="Старый", is_active=True)
    new = make_account(db, title="Новый", phone="+995555000999")
    db.commit()

    response = client.post(f"/dev/accounts/{new.id}/activate")

    assert response.status_code == 303
    assert response.headers["location"] == "/dev?notice=account_activated"
    db.refresh(old)
    db.refresh(new)
    assert (old.is_active, new.is_active) == (False, True)


def test_activate_unauthorized_account_is_rejected(client, db):
    account = make_account(db, status="code_sent")
    db.commit()

    response = client.post(f"/dev/accounts/{account.id}/activate", headers={"HX-Request": "true"})

    assert response.status_code == 400
    assert "Активным можно сделать только аккаунт, в который выполнен вход" in response.text
    db.refresh(account)
    assert account.is_active is False


def test_activate_unknown_account_is_rejected(client):
    assert client.post("/dev/accounts/9999/activate").status_code == 400


def test_disable_account(client, db):
    account = make_account(db, is_active=True)
    db.commit()

    response = client.post(f"/dev/accounts/{account.id}/disable")

    assert response.headers["location"] == "/dev?notice=account_disabled"
    db.refresh(account)
    assert (account.status, account.is_active, account.login_state_enc) == ("disabled", False, None)


def test_delete_account(client, db):
    account = make_account(db, is_active=False)
    db.commit()

    response = client.post(f"/dev/accounts/{account.id}/delete")

    assert response.status_code == 303
    assert response.headers["location"] == "/dev?notice=account_deleted"
    assert db.query(TgAccount).count() == 0


def test_delete_active_account_is_rejected(client, db):
    account = make_account(db, is_active=True)
    db.commit()

    response = client.post(f"/dev/accounts/{account.id}/delete", headers={"HX-Request": "true"})

    assert response.status_code == 400
    assert "Активный аккаунт нельзя удалить" in response.text
    assert db.query(TgAccount).count() == 1


def test_update_without_api_hash_keeps_the_stored_one(client, db):
    account = make_account(db)
    db.commit()
    stored = account.api_hash_enc

    response = client.post(
        f"/dev/accounts/{account.id}",
        data={"title": "Переименован", "api_id": "12345", "api_hash": "", "phone": ""},
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/dev?notice=account_updated"
    db.refresh(account)
    assert account.title == "Переименован"
    assert account.api_hash_enc == stored and decrypt(account.api_hash_enc) == API_HASH
    # nothing credential-like changed, so the login survives
    assert (account.status, account.phone) == ("authorized", "+995555123412")
    assert decrypt(account.session_enc) == SESSION


def test_update_with_new_api_hash_replaces_it_and_drops_session(client, db):
    account = make_account(db)
    db.commit()

    response = client.post(
        f"/dev/accounts/{account.id}",
        data={"title": "Основной", "api_id": "12345", "api_hash": NEW_HASH, "phone": ""},
    )

    assert response.status_code == 303
    db.refresh(account)
    assert decrypt(account.api_hash_enc) == NEW_HASH
    assert (account.status, account.session_enc, account.login_state_enc) == ("new", None, None)
    assert NEW_HASH not in client.get("/dev").text


def test_update_changes_api_id_and_phone(client, db):
    account = make_account(db)
    db.commit()

    client.post(
        f"/dev/accounts/{account.id}",
        data={"title": "Основной", "api_id": "999", "api_hash": "", "phone": "+995 555 777 888"},
    )

    db.refresh(account)
    assert (account.api_id, account.phone, account.status) == (999, "+995555777888", "new")


def test_update_active_account_credentials_is_rejected_but_title_is_allowed(client, db):
    account = make_account(db, is_active=True)
    db.commit()

    bad = client.post(
        f"/dev/accounts/{account.id}",
        data={"title": "Другой", "api_id": "12345", "api_hash": NEW_HASH, "phone": ""},
    )
    ok = client.post(
        f"/dev/accounts/{account.id}",
        data={"title": "Другой", "api_id": "12345", "api_hash": "", "phone": ""},
    )

    assert bad.status_code == 400 and NEW_HASH not in bad.text
    assert ok.status_code == 303
    db.refresh(account)
    assert (account.title, account.status) == ("Другой", "authorized")
    assert decrypt(account.api_hash_enc) == API_HASH


def test_update_validates_form(client, db):
    account = make_account(db)
    db.commit()
    form = {"title": "Основной", "api_id": "abc", "api_hash": "", "phone": ""}

    response = client.post(f"/dev/accounts/{account.id}", data=form)

    assert response.status_code == 400
    db.refresh(account)
    assert account.title == "Основной" and account.api_id == 12345


@pytest.mark.parametrize("title", ["", "   "])
def test_update_with_empty_title_keeps_title_and_applies_new_phone(client, db, title):
    account = make_account(db)
    db.commit()
    old_title = account.title

    response = client.post(
        f"/dev/accounts/{account.id}",
        data={"title": title, "api_id": "12345", "api_hash": "", "phone": "+995 555 777 888"},
    )

    assert response.status_code == 303
    db.refresh(account)
    assert account.title == old_title
    assert (account.phone, account.status) == ("+995555777888", "new")


def test_update_unknown_account_is_rejected(client):
    response = client.post(
        "/dev/accounts/9999", data={"title": "x", "api_id": "1", "api_hash": "", "phone": ""}
    )

    assert response.status_code == 400


def test_account_buttons_and_edit_form_on_page(client, db):
    active = make_account(db, title="Активный", is_active=True)
    spare = make_account(db, title="Запасной", phone="+995555000999")
    fresh = make_account(db, title="Новый", phone="+995555000888", status="new")
    db.commit()

    html = client.get("/dev").text

    assert f'hx-post="/dev/accounts/{spare.id}/activate"' in html
    assert f'hx-post="/dev/accounts/{active.id}/activate"' not in html  # already active
    assert f'hx-post="/dev/accounts/{fresh.id}/activate"' not in html  # not authorized
    assert f'hx-post="/dev/accounts/{active.id}/delete"' not in html
    assert f'hx-post="/dev/accounts/{spare.id}/delete"' in html
    assert f'hx-post="/dev/accounts/{spare.id}/disable"' in html
    assert "воркер переключится со следующего тика" in html.lower()
    assert "задан — введите новый, чтобы заменить" in html
    assert 'type="password" name="api_hash" autocomplete="off"' in html
    assert 'value="12345"' in html
    for secret in (API_HASH, SESSION, LOGIN_STATE):
        assert secret not in html


# --- account login ------------------------------------------------------------------------------

CODE = "48151"
PASSWORD_2FA = "pw-2fa-secret-777"
HX = {"HX-Request": "true"}


class FakeTgLogin(SimpleNamespace):
    """Telegram login fake: records the calls; an exception in `errors[name]` is raised instead."""

    def __init__(self, *, two_fa=False, errors=None):
        self.calls: list[str] = []
        self.args: list[tuple] = []
        errors = errors or {}

        async def send_code(api_id, api_hash, phone, **kw):
            self.calls.append("send_code")
            self.args.append((api_id, api_hash, phone))
            if "send_code" in errors:
                raise errors["send_code"]
            return CodeSent("temp-session", "hash-1")

        async def sign_in_code(api_id, api_hash, session, phone, code, phone_code_hash, **kw):
            self.calls.append("sign_in_code")
            self.args.append((session, phone, code, phone_code_hash))
            if "sign_in_code" in errors:
                raise errors["sign_in_code"]
            if two_fa:
                return LoginResult("password_needed", "pw-session", None)
            return LoginResult("authorized", "final-session", "Иван (@ivan)")

        async def sign_in_password(api_id, api_hash, session, password, **kw):
            self.calls.append("sign_in_password")
            self.args.append((session, password))
            if "sign_in_password" in errors:
                raise errors["sign_in_password"]
            return LoginResult("authorized", "final-session", "Иван (@ivan)")

        super().__init__(
            send_code=send_code, sign_in_code=sign_in_code, sign_in_password=sign_in_password
        )


def use_tg_login(**kw) -> FakeTgLogin:
    fake = FakeTgLogin(**kw)
    app.dependency_overrides[get_tg_login] = lambda: fake
    return fake


def new_account(db: Session, **kw) -> TgAccount:
    kw.setdefault("status", "new")
    kw.setdefault("session_enc", None)
    kw.setdefault("login_state_enc", None)
    kw.setdefault("me", None)
    account = make_account(db, **kw)
    db.commit()
    return account


def assert_no_secrets(*texts: str) -> None:
    for text in texts:
        for secret in (CODE, PASSWORD_2FA, API_HASH, "temp-session", "pw-session", "final-session"):
            assert secret not in text


def post_code(client, account, code=CODE):
    return client.post(f"/dev/accounts/{account.id}/login/code", data={"code": code}, headers=HX)


def test_login_button_only_for_inactive_account(client, db):
    active = new_account(db, title="Активный", is_active=True, status="authorized")
    spare = new_account(db, title="Запасной", phone="+995555000999")

    html = client.get("/dev").text

    assert f'hx-post="/dev/accounts/{spare.id}/login/start"' in html
    assert f'hx-post="/dev/accounts/{active.id}/login/start"' not in html
    assert f'id="login-{spare.id}"' in html and f'id="login-{active.id}"' not in html


def test_login_forms_follow_account_status_on_page(client, db):
    waiting = new_account(db, title="Ждёт код", status="code_sent", phone="+995555000111")
    two_fa = new_account(db, title="Ждёт пароль", status="password_needed", phone="+995555000222")

    html = client.get("/dev").text

    assert f'hx-post="/dev/accounts/{waiting.id}/login/code"' in html
    assert f'hx-post="/dev/accounts/{two_fa.id}/login/password"' in html
    assert 'type="password" name="password" autocomplete="off"' in html
    assert 'name="code" inputmode="numeric" autocomplete="off"' in html


def test_login_without_2fa(client, db):
    account = new_account(db)
    fake = use_tg_login()

    started = client.post(f"/dev/accounts/{account.id}/login/start", headers=HX)

    assert started.status_code == 200
    assert f'hx-post="/dev/accounts/{account.id}/login/code"' in started.text
    assert 'name="code"' in started.text and 'type="password"' not in started.text
    db.refresh(account)
    assert account.status == "code_sent" and account.login_state_enc
    assert fake.args[0] == (12345, API_HASH, "+995555123412")

    done = post_code(client, account, f" {CODE} ")

    assert done.status_code == 200
    assert done.headers["HX-Redirect"] == "/dev?notice=login_done"
    assert_no_secrets(done.text)
    db.refresh(account)
    assert (account.status, account.me, account.is_active) == ("authorized", "Иван (@ivan)", False)
    assert account.login_state_enc is None and decrypt(account.session_enc) == "final-session"
    assert fake.calls == ["send_code", "sign_in_code"]
    assert fake.args[1] == ("temp-session", "+995555123412", CODE, "hash-1")
    page = client.get("/dev?notice=login_done").text
    assert "Вход выполнен." in page
    assert_no_secrets(page)


def test_login_without_htmx_redirects(client, db):
    account = new_account(db)
    use_tg_login()
    client.post(f"/dev/accounts/{account.id}/login/start")

    response = client.post(f"/dev/accounts/{account.id}/login/code", data={"code": CODE})

    assert response.status_code == 303
    assert response.headers["location"] == "/dev?notice=login_done"


def test_login_with_2fa(client, db):
    account = new_account(db)
    fake = use_tg_login(two_fa=True)
    client.post(f"/dev/accounts/{account.id}/login/start", headers=HX)

    coded = post_code(client, account)

    assert coded.status_code == 200 and "HX-Redirect" not in coded.headers
    assert 'type="password" name="password" autocomplete="off"' in coded.text
    assert f'hx-post="/dev/accounts/{account.id}/login/password"' in coded.text
    assert_no_secrets(coded.text)
    db.refresh(account)
    assert account.status == "password_needed" and account.session_enc is None

    done = client.post(
        f"/dev/accounts/{account.id}/login/password", data={"password": PASSWORD_2FA}, headers=HX
    )

    assert done.status_code == 200
    assert done.headers["HX-Redirect"] == "/dev?notice=login_done"
    assert_no_secrets(done.text)
    db.refresh(account)
    assert account.status == "authorized" and decrypt(account.session_enc) == "final-session"
    assert fake.calls == ["send_code", "sign_in_code", "sign_in_password"]
    assert fake.args[2] == ("pw-session", PASSWORD_2FA)
    assert_no_secrets(client.get("/dev").text)


def test_wrong_code_keeps_the_code_form_and_saves_the_error(client, db):
    account = new_account(db)
    use_tg_login(errors={"sign_in_code": LoginError("Неверный код")})
    client.post(f"/dev/accounts/{account.id}/login/start", headers=HX)

    response = post_code(client, account)

    assert response.status_code == 400
    assert "Неверный код" in response.text
    assert f'hx-post="/dev/accounts/{account.id}/login/code"' in response.text  # try again
    assert_no_secrets(response.text)
    db.rollback()  # whatever the route did not commit is gone
    db.refresh(account)
    assert account.status == "code_sent" and account.last_error == "Неверный код"
    assert "Неверный код" in client.get("/dev").text


def test_wrong_2fa_password_keeps_the_password_form(client, db):
    account = new_account(db)
    use_tg_login(two_fa=True, errors={"sign_in_password": LoginError("Неверный пароль")})
    client.post(f"/dev/accounts/{account.id}/login/start", headers=HX)
    post_code(client, account)

    response = client.post(
        f"/dev/accounts/{account.id}/login/password", data={"password": PASSWORD_2FA}, headers=HX
    )

    assert response.status_code == 400
    assert "Неверный пароль" in response.text and 'name="password"' in response.text
    assert_no_secrets(response.text)
    db.rollback()
    db.refresh(account)
    assert account.status == "password_needed" and account.last_error == "Неверный пароль"


def test_expired_code_resets_to_start(client, db):
    account = new_account(db)
    use_tg_login(errors={"sign_in_code": CodeExpired("Код истёк — запросите новый")})
    client.post(f"/dev/accounts/{account.id}/login/start", headers=HX)

    response = post_code(client, account)

    assert response.status_code == 400
    assert "Код истёк" in response.text
    assert f'hx-post="/dev/accounts/{account.id}/login/start"' in response.text
    assert 'name="code"' not in response.text
    db.rollback()
    db.refresh(account)
    assert account.status == "new" and account.login_state_enc is None


def test_flood_wait_shows_seconds(client, db):
    account = new_account(db)
    use_tg_login(errors={"send_code": LoginFloodWait(300)})

    response = client.post(f"/dev/accounts/{account.id}/login/start", headers=HX)

    assert response.status_code == 400
    assert "Telegram просит подождать 300 с" in response.text
    db.rollback()
    db.refresh(account)
    assert account.status == "new" and account.last_error == "Telegram просит подождать 300 с"


@pytest.mark.parametrize("step", ["start", "code", "password"])
def test_login_of_active_account_is_rejected_without_telegram_calls(client, db, step):
    account = new_account(db, is_active=True, status="authorized")
    fake = use_tg_login()
    data = {"code": CODE, "password": PASSWORD_2FA}

    response = client.post(f"/dev/accounts/{account.id}/login/{step}", data=data, headers=HX)

    assert response.status_code == 400
    assert "неактивного аккаунта" in response.text
    assert fake.calls == []
    assert_no_secrets(response.text)
    db.refresh(account)
    assert account.status == "authorized"


def test_login_without_phone_is_rejected(client, db):
    account = new_account(db, phone=None)
    fake = use_tg_login()

    response = client.post(f"/dev/accounts/{account.id}/login/start", headers=HX)

    assert response.status_code == 400 and "Укажите телефон" in response.text
    assert fake.calls == []


def test_code_before_start_is_rejected(client, db):
    account = new_account(db)
    fake = use_tg_login()

    response = post_code(client, account)

    assert response.status_code == 400 and "Сначала запросите код" in response.text
    assert fake.calls == []
    assert_no_secrets(response.text)


def test_login_of_unknown_account_is_rejected(client):
    fake = use_tg_login()

    response = client.post("/dev/accounts/9999/login/start", headers=HX)

    assert response.status_code == 400 and "Аккаунт не найден" in response.text
    assert fake.calls == []


def test_lost_login_state_is_reset_and_saved(client, db):
    account = new_account(db, status="code_sent", login_state_enc=encrypt("{not json"))
    fake = use_tg_login()

    response = post_code(client, account)

    assert response.status_code == 400 and "Состояние входа не читается" in response.text
    assert f'hx-post="/dev/accounts/{account.id}/login/start"' in response.text
    assert fake.calls == []
    db.rollback()
    db.refresh(account)
    assert account.status == "new" and account.login_state_enc is None


def test_unreadable_api_hash_gives_message_not_500(client, db):
    account = new_account(db)
    fake = use_tg_login()
    account.api_hash_enc = "garbage-token"
    db.commit()

    response = client.post(f"/dev/accounts/{account.id}/login/start", headers=HX)

    assert response.status_code == 400 and "api_hash не читается" in response.text
    assert fake.calls == []
