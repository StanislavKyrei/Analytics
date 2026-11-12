import json
import logging

import pytest
from sqlalchemy import text

from core.collector.accounts import start_login, submit_code, submit_password
from core.collector.login_errors import CodeExpired, LoginError, LoginFloodWait
from core.collector.telegram import CodeSent, LoginResult
from core.secrets_box import decrypt, encrypt
from core.telegram_setup import SetupError, create_account, set_active_account

CODE = "48151"
PASSWORD = "my-2fa-password-xyz"
API_HASH = "api-hash-secret-77"


class FakeFns:
    """Stands for the functions of core/collector/telegram.py; no network."""

    def __init__(self, *, code_result=None, password_result=None, send_error=None):
        self.calls = []
        self.send_error = send_error
        self.code_result = code_result or LoginResult("authorized", "final-session", "Иван (@ivan)")
        self.password_result = password_result or LoginResult(
            "authorized", "final-session-2fa", "Иван (@ivan)"
        )

    async def send_code(self, api_id, api_hash, phone):
        self.calls.append(("send_code", api_id, api_hash, phone))
        if self.send_error:
            raise self.send_error
        return CodeSent("temp-session", "hash-123")

    async def sign_in_code(self, api_id, api_hash, session, phone, code, phone_code_hash):
        self.calls.append(("sign_in_code", session, phone, code, phone_code_hash))
        if isinstance(self.code_result, Exception):
            raise self.code_result
        return self.code_result

    async def sign_in_password(self, api_id, api_hash, session, password):
        self.calls.append(("sign_in_password", session, password))
        if isinstance(self.password_result, Exception):
            raise self.password_result
        return self.password_result


def _account(db, phone="+995555123412"):
    return create_account(db, title="Вход", api_id=777, api_hash=API_HASH, phone=phone)


def _raw(db, account_id, column):
    return db.execute(
        text(f"SELECT {column} FROM tg_accounts WHERE id = :i"), {"i": account_id}
    ).scalar()


def test_full_path_without_2fa(db):
    acc = _account(db)
    fns = FakeFns()
    start_login(db, acc.id, fns)
    assert acc.status == "code_sent"
    assert fns.calls[0] == ("send_code", 777, API_HASH, "+995555123412")
    assert json.loads(decrypt(acc.login_state_enc)) == {
        "session": "temp-session",
        "phone_code_hash": "hash-123",
    }

    submit_code(db, acc.id, f" {CODE} ", fns)
    assert fns.calls[1] == ("sign_in_code", "temp-session", "+995555123412", CODE, "hash-123")
    assert acc.status == "authorized"
    assert acc.me == "Иван (@ivan)"
    assert acc.login_state_enc is None
    assert acc.last_error is None
    assert decrypt(acc.session_enc) == "final-session"
    assert acc.is_active is False


def test_full_path_with_2fa(db):
    acc = _account(db)
    fns = FakeFns(code_result=LoginResult("password_needed", "pw-session", None))
    start_login(db, acc.id, fns)
    submit_code(db, acc.id, CODE, fns)
    assert acc.status == "password_needed"
    assert acc.session_enc is None
    assert json.loads(decrypt(acc.login_state_enc)) == {
        "session": "pw-session",
        "phone_code_hash": "hash-123",
    }

    submit_password(db, acc.id, PASSWORD, fns)
    assert fns.calls[-1] == ("sign_in_password", "pw-session", PASSWORD)
    assert acc.status == "authorized"
    assert acc.me == "Иван (@ivan)"
    assert acc.login_state_enc is None
    assert decrypt(acc.session_enc) == "final-session-2fa"


def test_active_account_is_refused(db):
    acc = _account(db)
    acc.session_enc = encrypt("s")
    acc.status = "authorized"
    set_active_account(db, acc.id)
    fns = FakeFns()
    with pytest.raises(SetupError, match="неактивного"):
        start_login(db, acc.id, fns)
    with pytest.raises(SetupError):
        submit_code(db, acc.id, CODE, fns)
    with pytest.raises(SetupError):
        submit_password(db, acc.id, PASSWORD, fns)
    assert fns.calls == []


def test_no_phone_is_refused(db):
    acc = _account(db, phone=None)
    fns = FakeFns()
    with pytest.raises(SetupError, match="Укажите телефон"):
        start_login(db, acc.id, fns)
    assert fns.calls == []
    assert acc.status == "new"


def test_unknown_account(db):
    with pytest.raises(SetupError, match="не найден"):
        start_login(db, 987654, FakeFns())


def test_steps_out_of_order(db):
    acc = _account(db)
    fns = FakeFns()
    with pytest.raises(SetupError, match="запросите код"):
        submit_code(db, acc.id, CODE, fns)
    with pytest.raises(SetupError):
        submit_password(db, acc.id, PASSWORD, fns)
    start_login(db, acc.id, fns)
    with pytest.raises(SetupError):
        submit_password(db, acc.id, PASSWORD, fns)  # code step first
    assert [c[0] for c in fns.calls] == ["send_code"]


def test_wrong_code_keeps_code_sent_and_flushes_error(db):
    acc = _account(db)
    fns = FakeFns(code_result=LoginError("Неверный код"))
    start_login(db, acc.id, fns)
    with pytest.raises(LoginError, match="Неверный код"):
        submit_code(db, acc.id, "00000", fns)
    # The record is already flushed (visible through SQL) when the exception arrives.
    assert _raw(db, acc.id, "last_error") == "Неверный код"
    assert _raw(db, acc.id, "status") == "code_sent"
    assert acc.login_state_enc is not None

    # A retry with the right code works and clears the error.
    fns.code_result = LoginResult("authorized", "ok-session", "Иван")
    submit_code(db, acc.id, CODE, fns)
    assert acc.status == "authorized"
    assert acc.last_error is None


def test_wrong_password_keeps_password_needed(db):
    acc = _account(db)
    fns = FakeFns(
        code_result=LoginResult("password_needed", "pw-session", None),
        password_result=LoginError("Неверный пароль двухфакторной защиты"),
    )
    start_login(db, acc.id, fns)
    submit_code(db, acc.id, CODE, fns)
    with pytest.raises(LoginError):
        submit_password(db, acc.id, PASSWORD, fns)
    assert _raw(db, acc.id, "status") == "password_needed"
    assert _raw(db, acc.id, "last_error") == "Неверный пароль двухфакторной защиты"
    assert acc.login_state_enc is not None


def test_expired_code_resets_to_new(db):
    acc = _account(db)
    fns = FakeFns(code_result=CodeExpired("Код истёк — запросите новый"))
    start_login(db, acc.id, fns)
    with pytest.raises(CodeExpired):
        submit_code(db, acc.id, CODE, fns)
    assert _raw(db, acc.id, "status") == "new"
    assert _raw(db, acc.id, "login_state_enc") is None
    assert _raw(db, acc.id, "last_error") == "Код истёк — запросите новый"


def test_flood_wait_text_has_seconds(db):
    acc = _account(db)
    fns = FakeFns(send_error=LoginFloodWait(300))
    with pytest.raises(LoginFloodWait) as info:
        start_login(db, acc.id, fns)
    assert info.value.seconds == 300
    assert _raw(db, acc.id, "last_error") == "Telegram просит подождать 300 с"
    assert _raw(db, acc.id, "status") == "new"
    assert _raw(db, acc.id, "login_state_enc") is None


def test_unreadable_state_is_dropped(db):
    acc = _account(db)
    fns = FakeFns()
    start_login(db, acc.id, fns)
    acc.login_state_enc = "not-a-fernet-token"
    with pytest.raises(SetupError, match="не читается"):
        submit_code(db, acc.id, CODE, fns)
    assert _raw(db, acc.id, "status") == "new"
    assert _raw(db, acc.id, "login_state_enc") is None


def test_state_and_session_are_encrypted_in_db(db):
    acc = _account(db)
    fns = FakeFns(code_result=LoginResult("password_needed", "pw-session-plain", None))
    start_login(db, acc.id, fns)
    state_raw = _raw(db, acc.id, "login_state_enc")
    assert "temp-session" not in state_raw and "hash-123" not in state_raw
    submit_code(db, acc.id, CODE, fns)
    state_raw = _raw(db, acc.id, "login_state_enc")
    assert "pw-session-plain" not in state_raw
    submit_password(db, acc.id, PASSWORD, fns)
    session_raw = _raw(db, acc.id, "session_enc")
    assert "final-session-2fa" not in session_raw
    assert decrypt(session_raw) == "final-session-2fa"


def test_code_and_password_are_not_stored_or_logged(db, caplog):
    caplog.set_level(logging.DEBUG)
    acc = _account(db)
    fns = FakeFns(
        code_result=LoginResult("password_needed", "pw-session", None),
        password_result=LoginError("Неверный пароль двухфакторной защиты"),
    )
    start_login(db, acc.id, fns)
    submit_code(db, acc.id, CODE, fns)
    with pytest.raises(LoginError):
        submit_password(db, acc.id, PASSWORD, fns)
    fns.password_result = LoginResult("authorized", "final", "Иван")
    submit_password(db, acc.id, PASSWORD, fns)

    dump = db.execute(
        text("SELECT row_to_json(t)::text FROM tg_accounts t WHERE id = :i"), {"i": acc.id}
    )
    row = dump.scalar()
    for secret in (CODE, PASSWORD, API_HASH):
        assert secret not in row
        assert secret not in caplog.text
