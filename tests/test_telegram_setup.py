from datetime import UTC, datetime

import pytest
from sqlalchemy import select, text

from core import secrets_box
from core.bot import BotError
from core.collector.subscriptions import queue_invite_channel
from core.config import Settings
from core.db.models import TgAccount, TgBot, TgTarget
from core.secrets_box import SecretUnreadable, decrypt, encrypt
from core.telegram_setup import (
    ClientParams,
    SetupError,
    account_client_params,
    active_account,
    bot_token,
    create_account,
    create_bot,
    create_target,
    default_publish_target,
    delete_account,
    delete_bot,
    delete_target,
    disable_account,
    known_secrets,
    mask_phone,
    normalize_phone,
    notify_routes,
    notify_target,
    notify_targets,
    publish_targets,
    send_via_target,
    set_active_account,
    set_check_result,
    set_default_target,
    set_notify_route,
    update_account,
)

NOW = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)


def _account(db, phone="+995555123412", api_hash="hash-secret-1", authorized=False, **kw):
    account = create_account(db, title="Основной", api_id=12345, api_hash=api_hash, phone=phone)
    if authorized:
        account.session_enc = encrypt("session-string-1")
        account.status = "authorized"
        db.flush()
    return account


def _bot(db, title="Бот", token="111:bot-token"):
    return create_bot(db, title=title, token=token, username="my_bot")


# --- phones ---


def test_normalize_phone():
    assert normalize_phone(" +995 (555) 12-34-12 ") == "+995555123412"
    assert normalize_phone("8 900 123") == "8900123"
    assert normalize_phone("") == ""
    assert normalize_phone(None) == ""


def test_mask_phone():
    assert mask_phone("+995555123412") == "+995 *** ** 12"
    assert mask_phone("123") == "***"
    assert mask_phone(None) == ""


# --- accounts ---


def test_create_account_encrypts_api_hash(db):
    account = _account(db)
    assert account.status == "new"
    assert account.is_active is False
    assert account.phone == "+995555123412"
    row = db.execute(text("SELECT api_hash_enc FROM tg_accounts WHERE id = :i"), {"i": account.id})
    stored = row.scalar_one()
    assert "hash-secret-1" not in stored
    assert decrypt(stored) == "hash-secret-1"


def test_create_account_without_phone_and_validation(db):
    assert _account(db, phone="").phone is None
    assert _account(db, phone=None).phone is None  # NULL does not conflict
    with pytest.raises(SetupError):
        create_account(db, title="", api_id=1, api_hash="h", phone=None)
    with pytest.raises(SetupError):
        create_account(db, title="x", api_id=0, api_hash="h", phone=None)
    with pytest.raises(SetupError):
        create_account(db, title="x", api_id=1, api_hash=" ", phone=None)


def test_create_account_duplicate_phone(db):
    _account(db)
    with pytest.raises(SetupError, match="телефоном"):
        create_account(db, title="Второй", api_id=1, api_hash="h", phone="+995 555 123 412")


def test_update_account_resets_session(db):
    account = _account(db)
    account.session_enc = encrypt("sess")
    account.login_state_enc = encrypt("{}")
    account.status = "authorized"
    account.me = "Имя"
    db.flush()

    update_account(db, account.id, phone="+995 555 000 000")
    assert account.phone == "+995555000000"
    assert account.session_enc is None
    assert account.login_state_enc is None
    assert account.status == "new"
    assert account.me is None


def test_update_account_title_only_keeps_session(db):
    account = _account(db, authorized=True)
    update_account(
        db, account.id, title="Новое имя", api_id=12345, api_hash="", phone=account.phone
    )
    assert account.title == "Новое имя"
    assert account.status == "authorized"
    assert account.session_enc is not None


def test_update_account_empty_api_hash_keeps_secret(db):
    account = _account(db, authorized=True)
    before = account.api_hash_enc
    update_account(db, account.id, api_hash="")
    assert account.api_hash_enc == before
    assert account.status == "authorized"


def test_update_account_new_api_hash_and_api_id_reset(db):
    account = _account(db, authorized=True)
    update_account(db, account.id, api_hash="hash-secret-2")
    assert decrypt(account.api_hash_enc) == "hash-secret-2"
    assert account.session_enc is None
    assert account.status == "new"

    account.status = "authorized"
    account.session_enc = encrypt("s")
    db.flush()
    update_account(db, account.id, api_id=99)
    assert account.api_id == 99
    assert account.session_enc is None


def test_update_account_phone_duplicate(db):
    _account(db)
    other = _account(db, phone="+995500000000")
    with pytest.raises(SetupError, match="телефоном"):
        update_account(db, other.id, phone="+995555123412")


def test_update_active_account_credentials_refused(db):
    account = _account(db, authorized=True)
    set_active_account(db, account.id)
    with pytest.raises(SetupError):
        update_account(db, account.id, api_hash="new-hash")
    with pytest.raises(SetupError):
        update_account(db, account.id, phone="+995500000001")
    update_account(db, account.id, title="Переименован")  # title is allowed
    assert account.title == "Переименован"
    assert account.session_enc is not None


def test_set_active_only_authorized_and_switch(db):
    first = _account(db, authorized=True)
    second = _account(db, phone="+995500000000", authorized=True)
    new = _account(db, phone="+995500000001")
    with pytest.raises(SetupError):
        set_active_account(db, new.id)

    set_active_account(db, first.id)
    assert active_account(db).id == first.id
    set_active_account(db, second.id)
    assert active_account(db).id == second.id
    db.refresh(first)
    assert first.is_active is False
    active_count = db.execute(select(TgAccount).where(TgAccount.is_active)).scalars().all()
    assert len(active_count) == 1


def test_active_account_none(db):
    assert active_account(db) is None


def test_disable_account(db):
    account = _account(db, authorized=True)
    account.login_state_enc = encrypt("{}")
    set_active_account(db, account.id)
    disable_account(db, account.id)
    assert account.status == "disabled"
    assert account.is_active is False
    assert account.login_state_enc is None
    assert active_account(db) is None
    with pytest.raises(SetupError):
        set_active_account(db, account.id)


def test_delete_account(db):
    active = _account(db, authorized=True)
    other = _account(db, phone="+995500000000")
    set_active_account(db, active.id)
    with pytest.raises(SetupError):
        delete_account(db, active.id)
    delete_account(db, other.id)
    assert db.get(TgAccount, other.id) is None
    with pytest.raises(SetupError, match="не найден"):
        delete_account(db, other.id)


def test_account_client_params(db):
    account = _account(db, authorized=True)
    assert account_client_params(account) == ClientParams(
        12345, "hash-secret-1", "session-string-1"
    )


def test_account_client_params_without_session(db):
    account = _account(db)
    with pytest.raises(SetupError, match="сессии"):
        account_client_params(account)


def test_account_client_params_foreign_key(db, monkeypatch):
    account = _account(db, authorized=True)
    other = Settings(
        database_url="postgresql+psycopg://u:p@h:5432/d", postgres_password=None, secrets_key="x"
    )
    monkeypatch.setattr(secrets_box, "get_settings", lambda: other)
    with pytest.raises(SecretUnreadable):
        account_client_params(account)


# --- bots ---


def test_create_bot_encrypts_token_and_bot_token(db):
    bot = _bot(db)
    stored = db.execute(text("SELECT token_enc FROM tg_bots WHERE id = :i"), {"i": bot.id})
    assert "bot-token" not in stored.scalar_one()
    assert bot_token(db, bot.id) == "111:bot-token"
    assert bot.username == "my_bot"
    with pytest.raises(SetupError):
        create_bot(db, title="x", token=" ", username=None)
    with pytest.raises(SetupError):
        bot_token(db, 999999)


@pytest.mark.parametrize("token", ["123:abc/../x", "abc", "123:abc?x=1", "123:", ":abc", "1 2:a"])
def test_create_bot_rejects_bad_token_format(db, token):
    with pytest.raises(SetupError) as info:
        create_bot(db, title="x", token=token, username=None)
    assert str(info.value) == "Токен бота должен иметь вид 123456:ABC…"
    assert token not in str(info.value)
    assert db.execute(select(TgBot.id)).first() is None


def test_create_bot_accepts_valid_token_format(db):
    bot = create_bot(db, title="x", token="123456:AA-b_c", username=None)
    assert bot_token(db, bot.id) == "123456:AA-b_c"


def test_delete_bot_in_use(db):
    bot = _bot(db)
    create_target(db, kind="notify", chat_id="-100", title="Мои алерты", bot_id=bot.id)
    with pytest.raises(SetupError) as info:
        delete_bot(db, bot.id)
    assert str(info.value) == (
        "Бот используется в канале «Мои алерты» — сначала удалите или перенесите канал"
    )
    # after the target is gone the bot can be deleted
    delete_target(db, db.execute(select(TgTarget.id)).scalar_one())
    delete_bot(db, bot.id)


def test_bot_token_unreadable(db, monkeypatch):
    bot = _bot(db)
    other = Settings(
        database_url="postgresql+psycopg://u:p@h:5432/d", postgres_password=None, secrets_key="x"
    )
    monkeypatch.setattr(secrets_box, "get_settings", lambda: other)
    with pytest.raises(SecretUnreadable):
        bot_token(db, bot.id)


def test_delete_bot_free(db):
    bot = _bot(db)
    delete_bot(db, bot.id)
    with pytest.raises(SetupError):
        bot_token(db, bot.id)


# --- targets ---


def test_first_publish_target_is_default(db):
    bot = _bot(db)
    first = create_target(db, kind="publish", chat_id="-1001", title="A", bot_id=bot.id)
    second = create_target(db, kind="publish", chat_id="-1002", title="B", bot_id=bot.id)
    note = create_target(db, kind="notify", chat_id="-1003", title="N", bot_id=bot.id)
    assert first.is_default and not second.is_default and not note.is_default
    assert default_publish_target(db).id == first.id
    assert [t.id for t in publish_targets(db)] == [first.id, second.id]
    assert [t.id for t in notify_targets(db)] == [note.id]


def test_create_target_validation(db):
    bot = _bot(db)
    create_target(db, kind="publish", chat_id="@chan", title="A", bot_id=bot.id)
    with pytest.raises(SetupError, match="уже добавлен"):
        create_target(db, kind="publish", chat_id="@chan", title="B", bot_id=bot.id)
    # same chat for another kind is fine
    create_target(db, kind="notify", chat_id="@chan", title="B", bot_id=bot.id)
    with pytest.raises(SetupError):
        create_target(db, kind="other", chat_id="1", title="B", bot_id=bot.id)
    with pytest.raises(SetupError):
        create_target(db, kind="publish", chat_id="", title="B", bot_id=bot.id)
    with pytest.raises(SetupError, match="Бот не найден"):
        create_target(db, kind="publish", chat_id="2", title="B", bot_id=999999)


def test_set_default_target(db):
    bot = _bot(db)
    first = create_target(db, kind="publish", chat_id="1", title="A", bot_id=bot.id)
    second = create_target(db, kind="publish", chat_id="2", title="B", bot_id=bot.id)
    note = create_target(db, kind="notify", chat_id="3", title="N", bot_id=bot.id)
    set_default_target(db, second.id)
    db.refresh(first)
    assert not first.is_default and second.is_default
    with pytest.raises(SetupError):
        set_default_target(db, note.id)


def test_delete_default_target_moves_default_to_oldest(db):
    bot = _bot(db)
    first = create_target(db, kind="publish", chat_id="1", title="A", bot_id=bot.id)
    second = create_target(db, kind="publish", chat_id="2", title="B", bot_id=bot.id)
    third = create_target(db, kind="publish", chat_id="3", title="C", bot_id=bot.id)
    set_default_target(db, third.id)
    delete_target(db, third.id)
    assert default_publish_target(db).id == first.id
    delete_target(db, first.id)
    assert default_publish_target(db).id == second.id
    delete_target(db, second.id)
    assert default_publish_target(db) is None


def test_delete_non_default_keeps_default(db):
    bot = _bot(db)
    first = create_target(db, kind="publish", chat_id="1", title="A", bot_id=bot.id)
    second = create_target(db, kind="publish", chat_id="2", title="B", bot_id=bot.id)
    delete_target(db, second.id)
    assert default_publish_target(db).id == first.id


def test_delete_target_in_route_refused(db):
    bot = _bot(db)
    note = create_target(db, kind="notify", chat_id="1", title="N", bot_id=bot.id)
    set_notify_route(db, "urgent", note.id)
    with pytest.raises(SetupError, match="маршрут"):
        delete_target(db, note.id)
    set_notify_route(db, "urgent", None)
    delete_target(db, note.id)
    with pytest.raises(SetupError):
        delete_target(db, note.id)


def test_set_check_result(db):
    bot = _bot(db)
    target = create_target(db, kind="publish", chat_id="1", title="A", bot_id=bot.id)
    set_check_result(db, target.id, "ок", NOW)
    assert target.check_result == "ок"
    assert target.checked_at == NOW


# --- routes ---


def test_notify_routes_default_and_set(db):
    assert notify_routes(db) == {"urgent": None, "digest": None}
    assert notify_target(db, "urgent") is None
    bot = _bot(db)
    note = create_target(db, kind="notify", chat_id="1", title="N", bot_id=bot.id)
    set_notify_route(db, "digest", note.id)
    assert notify_routes(db) == {"urgent": None, "digest": note.id}
    assert notify_target(db, "digest").id == note.id
    set_notify_route(db, "digest", None)
    assert notify_target(db, "digest") is None


def test_set_notify_route_validation(db):
    bot = _bot(db)
    pub = create_target(db, kind="publish", chat_id="1", title="P", bot_id=bot.id)
    with pytest.raises(SetupError):
        set_notify_route(db, "urgent", pub.id)
    with pytest.raises(SetupError):
        set_notify_route(db, "weekly", None)
    with pytest.raises(SetupError):
        set_notify_route(db, "urgent", 999999)


# --- sending ---


def test_send_via_target_uses_bot_token(db):
    bot = _bot(db)
    target = create_target(db, kind="notify", chat_id="-100500", title="N", bot_id=bot.id)
    calls = []

    def send(chat_id, text, *, token):
        calls.append((chat_id, text, token))
        return 42

    assert send_via_target(db, target, "привет", send=send) == 42
    assert calls == [("-100500", "привет", "111:bot-token")]


def test_send_via_target_unreadable_token(db, monkeypatch):
    bot = _bot(db)
    target = create_target(db, kind="notify", chat_id="1", title="N", bot_id=bot.id)
    other = Settings(
        database_url="postgresql+psycopg://u:p@h:5432/d", postgres_password=None, secrets_key="x"
    )
    monkeypatch.setattr(secrets_box, "get_settings", lambda: other)

    def send(*args, **kwargs):
        raise AssertionError("must not be called")

    with pytest.raises(BotError, match="не читается") as info:
        send_via_target(db, target, "t", send=send)
    assert "111:bot-token" not in str(info.value)


# --- known_secrets ---


def test_known_secrets(db, monkeypatch):
    account = _account(db, authorized=True)
    account.login_state_enc = encrypt('{"session": "login-sess", "phone_code_hash": "hash-code"}')
    _bot(db)
    queue_invite_channel(db, "InviteHash_secret1", 1)
    db.flush()
    values = known_secrets(db)
    secrets = ("hash-secret-1", "session-string-1", "111:bot-token", "login-sess", "hash-code")
    for secret in (*secrets, "InviteHash_secret1"):
        assert secret in values
    assert len(values) == len(set(values))


def test_known_secrets_skips_unreadable(db, monkeypatch):
    _account(db, authorized=True)
    _bot(db)
    queue_invite_channel(db, "InviteHash_secret1", 1)
    other = Settings(
        database_url="postgresql+psycopg://u:p@h:5432/d", postgres_password=None, secrets_key="x"
    )
    monkeypatch.setattr(secrets_box, "get_settings", lambda: other)
    assert known_secrets(db) == []
