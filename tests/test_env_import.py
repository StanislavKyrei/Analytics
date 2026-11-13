from contextlib import nullcontext

import pytest
from sqlalchemy import func, select

from core import secrets_box
from core.config import Settings
from core.db.models import TgAccount, TgBot, TgTarget
from core.db.settings import get_setting, set_setting
from core.env_import import import_at_startup, import_from_env
from core.secrets_box import decrypt
from core.telegram_setup import (
    active_account,
    bot_token,
    default_publish_target,
    notify_routes,
)

TOKEN = "111:env-bot-token"
API_HASH = "env-api-hash-secret"
SESSION = "env-session-string"


def make_settings(**kw) -> Settings:
    # Every Telegram field is explicit: the container environment must not leak into the test.
    values = dict(
        database_url="postgresql+psycopg://u:p@h:5432/d",
        tg_api_id=None,
        tg_api_hash=None,
        tg_session_path=None,
        bot_token=None,
        notify_chat_id=None,
        publish_chat_id=None,
        postgres_password="pg-test",
        secrets_key="test-key",
    )
    values.update(kw)
    return Settings(**values)


def full_settings(**kw) -> Settings:
    return make_settings(
        tg_api_id=12345,
        tg_api_hash=API_HASH,
        tg_session_path="/secrets/collector.session",
        bot_token=TOKEN,
        notify_chat_id="-1001",
        publish_chat_id="-1002",
        **kw,
    )


def fake_get_me(token):
    assert token == TOKEN
    return {"id": 1, "username": "env_bot"}


def fake_session(path, api_id, api_hash):
    assert (path, api_id, api_hash) == ("/secrets/collector.session", 12345, API_HASH)
    return SESSION


def missing_session(path, api_id, api_hash):
    raise FileNotFoundError("Telegram session file not found")


def counts(db):
    return tuple(
        db.execute(select(func.count()).select_from(model)).scalar_one()
        for model in (TgAccount, TgBot, TgTarget)
    )


def test_full_import(db):
    imported = import_from_env(
        db, full_settings(), get_me=fake_get_me, session_from_file=fake_session
    )

    assert imported == [
        "бот",
        "чат уведомлений",
        "маршруты уведомлений",
        "канал публикации",
        "аккаунт (сессия)",
    ]
    bot = db.execute(select(TgBot)).scalar_one()
    assert (bot.title, bot.username) == ("Бот из .env", "env_bot")
    assert bot.token_enc != TOKEN
    assert bot_token(db, bot.id) == TOKEN

    targets = {t.kind: t for t in db.execute(select(TgTarget)).scalars()}
    assert targets["notify"].chat_id == "-1001"
    assert targets["notify"].title == "Уведомления из .env"
    assert targets["publish"].chat_id == "-1002"
    assert targets["publish"].title == "Канал из .env"
    assert targets["publish"].is_default is True
    assert default_publish_target(db).id == targets["publish"].id
    assert notify_routes(db) == {"urgent": targets["notify"].id, "digest": targets["notify"].id}
    assert all(t.bot_id == bot.id for t in targets.values())

    account = active_account(db)
    assert account.title == "Аккаунт из .env"
    assert account.status == "authorized"
    assert account.phone is None
    assert account.api_id == 12345
    assert decrypt(account.api_hash_enc) == API_HASH
    assert decrypt(account.session_enc) == SESSION

    mark = get_setting(db, "env_import")
    assert mark["imported"] == imported
    assert mark["done_at"]
    # The mark holds labels only, never values.
    text = str(mark)
    for secret in (TOKEN, API_HASH, SESSION, "-1001", "-1002"):
        assert secret not in text


def test_partial_only_bot(db):
    imported = import_from_env(
        db, make_settings(bot_token=TOKEN), get_me=fake_get_me, session_from_file=missing_session
    )

    assert imported == ["бот"]
    assert counts(db) == (0, 1, 0)
    assert notify_routes(db) == {"urgent": None, "digest": None}
    assert get_setting(db, "env_import")["imported"] == ["бот"]


def test_chat_ids_without_bot_are_skipped(db):
    imported = import_from_env(db, make_settings(notify_chat_id="-1001", publish_chat_id="-1002"))

    assert imported == []
    assert counts(db) == (0, 0, 0)
    assert get_setting(db, "env_import")["imported"] == []


def test_partial_account_without_session_file(db):
    imported = import_from_env(
        db,
        make_settings(tg_api_id=12345, tg_api_hash=API_HASH, tg_session_path="/x/none.session"),
        session_from_file=missing_session,
    )

    assert imported == ["аккаунт (без сессии)"]
    account = db.execute(select(TgAccount)).scalar_one()
    assert account.status == "new"
    assert account.is_active is False
    assert account.session_enc is None
    assert active_account(db) is None


def test_partial_account_without_session_path(db):
    imported = import_from_env(db, make_settings(tg_api_id=12345, tg_api_hash=API_HASH))

    assert imported == ["аккаунт (без сессии)"]
    assert db.execute(select(TgAccount)).scalar_one().status == "new"


@pytest.mark.parametrize("kw", [{"tg_api_id": 12345}, {"tg_api_hash": API_HASH}])
def test_account_needs_both_api_id_and_hash(db, kw):
    assert import_from_env(db, make_settings(**kw)) == []
    assert counts(db) == (0, 0, 0)


def test_not_logged_in_session_file_gives_new_account(db):
    def not_logged_in(path, api_id, api_hash):
        raise RuntimeError("no auth key")

    import_from_env(db, full_settings(), get_me=fake_get_me, session_from_file=not_logged_in)

    account = db.execute(select(TgAccount)).scalar_one()
    assert (account.status, account.is_active) == ("new", False)


def test_existing_active_account_is_kept(db):
    from core.secrets_box import encrypt

    other = TgAccount(
        title="Свой",
        api_id=1,
        api_hash_enc=encrypt("h"),
        session_enc=encrypt("s"),
        status="authorized",
        is_active=True,
    )
    db.add(other)
    db.flush()

    import_from_env(db, full_settings(), get_me=fake_get_me, session_from_file=fake_session)

    assert active_account(db).id == other.id
    imported = db.execute(select(TgAccount).where(TgAccount.id != other.id)).scalar_one()
    assert (imported.status, imported.is_active) == ("authorized", False)


def test_repeated_call_duplicates_nothing(db):
    kwargs = dict(get_me=fake_get_me, session_from_file=fake_session)
    first = import_from_env(db, full_settings(), **kwargs)
    mark = get_setting(db, "env_import")
    before = counts(db)

    assert import_from_env(db, full_settings(), **kwargs) == []

    assert counts(db) == before == (1, 1, 2)
    assert first
    assert get_setting(db, "env_import") == mark


def test_done_mark_leaves_database_untouched(db):
    set_setting(db, "env_import", {"done_at": "2026-01-01T00:00:00+00:00", "imported": []})

    def boom(*args):
        raise AssertionError("must not be called")

    result = import_from_env(db, full_settings(), get_me=boom, session_from_file=boom)

    assert result == []
    assert counts(db) == (0, 0, 0)
    assert get_setting(db, "env_import")["imported"] == []


def test_get_me_error_leaves_username_null(db):
    def failing(token):
        raise RuntimeError(f"network down for {token}")

    imported = import_from_env(db, make_settings(bot_token=TOKEN), get_me=failing)

    assert imported == ["бот"]
    assert db.execute(select(TgBot)).scalar_one().username is None


def test_bad_token_format_is_skipped_with_label_without_value(db):
    bad = "abc/../secret-value"
    calls = []

    def spy(token):
        calls.append(token)
        return {}

    settings = make_settings(bot_token=bad, notify_chat_id="-1001", publish_chat_id="-1002")
    imported = import_from_env(db, settings, get_me=spy, session_from_file=missing_session)

    assert imported == ["бот пропущен: неверный формат токена"]
    assert calls == []  # the bad value is not sent anywhere
    assert counts(db) == (0, 0, 0)
    assert bad not in str(get_setting(db, "env_import"))


def test_import_at_startup_commits_and_returns_labels(db):
    result = import_at_startup(
        make_settings(bot_token=TOKEN),
        lambda: nullcontext(db),
        get_me=fake_get_me,
    )

    assert result == ["бот"]
    assert get_setting(db, "env_import")["imported"] == ["бот"]


def test_import_at_startup_failure_is_logged_not_raised(db, caplog, monkeypatch):
    # No encryption key at all: the import fails, must not escape and must not leak secrets.
    monkeypatch.setattr(
        secrets_box,
        "get_settings",
        lambda: make_settings(postgres_password=None, secrets_key=None),
    )
    with caplog.at_level("ERROR"):
        result = import_at_startup(
            make_settings(bot_token=TOKEN), lambda: nullcontext(db), get_me=fake_get_me
        )

    assert result is None
    assert TOKEN not in caplog.text
    assert get_setting(db, "env_import") is None


@pytest.mark.parametrize("path", ["/secrets/collector.session", "/secrets/collector"])
def test_session_path_is_passed_as_configured(db, path):
    seen = []

    def spy(p, api_id, api_hash):
        seen.append(p)
        return SESSION

    import_from_env(
        db,
        make_settings(tg_api_id=1, tg_api_hash=API_HASH, tg_session_path=path),
        session_from_file=spy,
    )

    assert seen == [path]
