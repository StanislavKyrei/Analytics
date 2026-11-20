from contextlib import nullcontext

import pytest
from sqlalchemy import select

from core import secrets_rekey
from core.collector.subscriptions import queue_invite_channel
from core.config import Settings
from core.db.models import ChannelInvite, TgAccount, TgBot
from core.secrets_box import SecretUnreadable, decrypt, encrypt, rekey_value
from core.secrets_rekey import RekeyError, main, rekey_all

NEW_KEY = "brand-new-secrets-key"
OLD_PASSWORD = "fake-postgres-password"
API_HASH = "fake-api-hash-123"
SESSION = "fake-session-string-456"
LOGIN_STATE = '{"session": "fake-login-state-789"}'
BOT_TOKEN = "123456:fake-bot-token-abc"
INVITE = "FakeInviteHash_42"
SECRET_VALUES = (API_HASH, SESSION, LOGIN_STATE, BOT_TOKEN, INVITE, NEW_KEY, OLD_PASSWORD)


def _settings(**overrides) -> Settings:
    values = {
        "database_url": "postgresql+psycopg://owner:owner-pw@dbhost:5433/geo_db",
        "postgres_password": OLD_PASSWORD,
        "secrets_key": None,
    }
    values.update(overrides)
    return Settings(**values)


OLD = _settings()
NEW = _settings(secrets_key=NEW_KEY)


def _seed(db, *, account_state: bool = True) -> tuple[TgAccount, TgBot]:
    account = TgAccount(
        title="acc",
        api_id=1,
        api_hash_enc=encrypt(API_HASH, OLD),
        session_enc=encrypt(SESSION, OLD),
        login_state_enc=encrypt(LOGIN_STATE, OLD) if account_state else None,
    )
    bot = TgBot(title="bot", token_enc=encrypt(BOT_TOKEN, OLD))
    db.add_all([account, bot])
    db.flush()
    return account, bot


def test_rekey_value_moves_fallback_ciphertext_to_new_key():
    token = encrypt("value", OLD)
    new_token = rekey_value(token, NEW)
    assert new_token is not None
    assert decrypt(new_token, NEW) == "value"


def test_rekey_value_already_new_returns_none():
    assert rekey_value(encrypt("value", NEW), NEW) is None


def test_rekey_value_unreadable_by_both_keys():
    foreign = encrypt("value", _settings(postgres_password="some-other-password"))
    with pytest.raises(SecretUnreadable):
        rekey_value(foreign, NEW)
    with pytest.raises(SecretUnreadable):
        rekey_value("garbage", NEW)


def test_rekey_all_makes_secrets_readable_by_new_key(db):
    account, bot = _seed(db)
    counts = rekey_all(db, NEW)
    assert counts == {"rekeyed": 4, "already": 0, "empty": 0}
    assert decrypt(account.api_hash_enc, NEW) == API_HASH
    assert decrypt(account.session_enc, NEW) == SESSION
    assert decrypt(account.login_state_enc, NEW) == LOGIN_STATE
    assert decrypt(bot.token_enc, NEW) == BOT_TOKEN


def test_rekey_all_covers_channel_invites(db):
    channel = queue_invite_channel(db, INVITE, 1)
    invite = db.scalar(select(ChannelInvite).where(ChannelInvite.channel_id == channel.id))
    invite.invite_enc = encrypt(INVITE, OLD)
    db.flush()
    assert rekey_all(db, NEW) == {"rekeyed": 1, "already": 0, "empty": 0}
    assert decrypt(invite.invite_enc, NEW) == INVITE


def test_rekey_all_unreadable_invite_names_table(db):
    channel = queue_invite_channel(db, INVITE, 1)
    invite = db.scalar(select(ChannelInvite).where(ChannelInvite.channel_id == channel.id))
    invite.invite_enc = encrypt(INVITE, _settings(postgres_password="some-other-password"))
    db.flush()
    with pytest.raises(RekeyError) as exc_info:
        rekey_all(db, NEW)
    assert exc_info.value.table == "channel_invites"
    assert exc_info.value.row_id == invite.id
    assert INVITE not in str(exc_info.value)


def test_rekey_all_counts_empty_values(db):
    _seed(db, account_state=False)
    assert rekey_all(db, NEW) == {"rekeyed": 3, "already": 0, "empty": 1}


def test_rekey_all_second_run_is_all_already(db):
    _seed(db)
    rekey_all(db, NEW)
    assert rekey_all(db, NEW) == {"rekeyed": 0, "already": 4, "empty": 0}


def test_rekey_all_unreadable_value_changes_nothing(db):
    account, bot = _seed(db)
    broken = encrypt("x", _settings(postgres_password="some-other-password"))
    bot.token_enc = broken
    db.flush()
    before = (account.api_hash_enc, account.session_enc, account.login_state_enc)
    with pytest.raises(RekeyError) as exc_info:
        rekey_all(db, NEW)
    assert exc_info.value.table == "tg_bots"
    assert exc_info.value.row_id == bot.id
    text = str(exc_info.value)
    assert "tg_bots" in text and str(bot.id) in text
    assert not any(value in text for value in SECRET_VALUES + (broken,))
    assert (account.api_hash_enc, account.session_enc, account.login_state_enc) == before
    assert bot.token_enc == broken


def test_main_without_secrets_key_exits_1(monkeypatch, capsys, db):
    monkeypatch.setattr(secrets_rekey, "get_settings", lambda: OLD)
    monkeypatch.setattr(secrets_rekey, "SessionLocal", lambda: nullcontext(db))
    _seed(db)
    assert main() == 1
    out = capsys.readouterr()
    assert "SECRETS_KEY" in out.out + out.err
    assert not any(value in out.out + out.err for value in SECRET_VALUES)


def test_main_rekeys_and_prints_only_counters(monkeypatch, capsys, db):
    monkeypatch.setattr(secrets_rekey, "get_settings", lambda: NEW)
    monkeypatch.setattr(secrets_rekey, "SessionLocal", lambda: nullcontext(db))
    account, _ = _seed(db)
    assert main() == 0
    out = capsys.readouterr()
    text = out.out + out.err
    assert "4" in text
    assert not any(value in text for value in SECRET_VALUES)
    assert decrypt(account.api_hash_enc, NEW) == API_HASH


def test_main_unreadable_exits_1_with_table_and_id(monkeypatch, capsys, db):
    monkeypatch.setattr(secrets_rekey, "get_settings", lambda: NEW)
    monkeypatch.setattr(secrets_rekey, "SessionLocal", lambda: nullcontext(db))
    account, bot = _seed(db)
    broken = encrypt("x", _settings(postgres_password="some-other-password"))
    bot.token_enc = broken
    db.flush()
    api_hash_before = account.api_hash_enc
    assert main() == 1
    out = capsys.readouterr()
    text = out.out + out.err
    assert "tg_bots" in text and str(bot.id) in text
    assert not any(value in text for value in SECRET_VALUES + (broken,))
    assert account.api_hash_enc == api_hash_before
