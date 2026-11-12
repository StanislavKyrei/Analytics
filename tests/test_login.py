from contextlib import nullcontext

import pytest
from sqlalchemy import select

from core.collector import login
from core.collector.login_errors import CodeExpired, LoginError, LoginFloodWait
from core.collector.telegram import CodeSent, LoginResult
from core.db.models import TgAccount
from core.secrets_box import decrypt
from core.telegram_setup import create_account, set_active_account

API_HASH = "api-hash-secret-77"
PASSWORD = "my-2fa-password-xyz"
CODE = "48151"
PHONE = "+995555123412"


class FakeFns:
    """Stands for the functions of core/collector/telegram.py; no network."""

    def __init__(self, *, code_results=None, password_result=None, send_error=None):
        self.calls = []
        self.send_error = send_error
        ok = LoginResult("authorized", "sess", "Иван (@ivan)")
        self.code_results = list(code_results or [ok])
        self.password_result = password_result or LoginResult(
            "authorized", "sess-2fa", "Иван (@ivan)"
        )

    async def send_code(self, api_id, api_hash, phone):
        self.calls.append(("send_code", api_id, api_hash, phone))
        if self.send_error:
            raise self.send_error
        return CodeSent("temp-session", "hash-1")

    async def sign_in_code(self, api_id, api_hash, session, phone, code, phone_code_hash):
        self.calls.append(("sign_in_code", code))
        result = self.code_results.pop(0) if len(self.code_results) > 1 else self.code_results[0]
        if isinstance(result, Exception):
            raise result
        return result

    async def sign_in_password(self, api_id, api_hash, session, password):
        self.calls.append(("sign_in_password", password))
        if isinstance(self.password_result, Exception):
            raise self.password_result
        return self.password_result


def run(db, fns, inputs, secrets, capsys):
    """Run main() with scripted answers; returns (exit code, stdout, stderr)."""
    inputs, secrets = list(inputs), list(secrets)
    prompts = []

    def input_fn(prompt):
        prompts.append(prompt)
        if not inputs:
            raise EOFError
        return inputs.pop(0)

    def getpass_fn(prompt):
        prompts.append(prompt)
        return secrets.pop(0)

    code = login.main(
        input_fn=input_fn,
        getpass_fn=getpass_fn,
        fns=fns,
        session_factory=lambda: nullcontext(db),
    )
    captured = capsys.readouterr()
    return code, captured.out, captured.err, prompts


def accounts(db):
    return list(db.execute(select(TgAccount)).scalars())


def head(phone=PHONE, api_id="777"):
    return ["Коллектор", api_id, phone]  # title, api_id, phone (api_hash goes through getpass)


def test_full_path_creates_authorized_account(db, capsys):
    fns = FakeFns()
    # input order: title, api_id, phone, code; getpass: api_hash
    code, out, err, prompts = run(
        db, fns, ["Коллектор", "777", " +995 555 123 412 ", CODE], [API_HASH], capsys
    )
    assert code == 0, err
    (acc,) = accounts(db)
    assert acc.status == "authorized" and acc.me == "Иван (@ivan)"
    assert acc.phone == PHONE and acc.api_id == 777 and acc.title == "Коллектор"
    assert not acc.is_active  # the admin makes it active
    assert decrypt(acc.session_enc) == "sess" and acc.login_state_enc is None
    assert decrypt(acc.api_hash_enc) == API_HASH
    assert fns.calls[0] == ("send_code", 777, API_HASH, PHONE)
    assert "Вход выполнен: Иван (@ivan)" in out
    assert not any("password" in p.lower() for p in prompts)


def test_2fa_asks_password_through_getpass(db, capsys):
    fns = FakeFns(code_results=[LoginResult("password_needed", "pw-sess", None)])
    code, out, err, prompts = run(db, fns, [*head(), CODE], [API_HASH, PASSWORD], capsys)
    assert code == 0, err
    (acc,) = accounts(db)
    assert acc.status == "authorized"
    assert ("sign_in_password", PASSWORD) in fns.calls
    # the password and the api_hash are never printed
    assert PASSWORD not in out + err and API_HASH not in out + err


def test_existing_account_by_phone_is_reused(db, capsys):
    old = create_account(db, title="Старый", api_id=1, api_hash="old-hash", phone=PHONE)
    code, out, err, _ = run(db, FakeFns(), [*head("+995 555 123 412"), CODE], [API_HASH], capsys)
    assert code == 0, err
    (acc,) = accounts(db)
    assert acc.id == old.id and acc.title == "Коллектор" and acc.api_id == 777
    assert decrypt(acc.api_hash_enc) == API_HASH


def test_active_account_is_refused_with_advice(db, capsys):
    acc = create_account(db, title="А", api_id=1, api_hash="h", phone=PHONE)
    acc.status = "authorized"
    set_active_account(db, acc.id)
    fns = FakeFns()
    code, out, err, _ = run(db, fns, head(), [API_HASH], capsys)
    assert code == 1
    assert "активен" in err and "Разработчик" in err
    assert fns.calls == []


def test_wrong_code_is_asked_again(db, capsys):
    fns = FakeFns(code_results=[LoginError("Неверный код"), LoginResult("authorized", "s", "Я")])
    code, out, err, _ = run(db, fns, [*head(), "00000", CODE], [API_HASH], capsys)
    assert code == 0, err
    assert "Неверный код" in err
    assert [c for c in fns.calls if c[0] == "sign_in_code"] == [
        ("sign_in_code", "00000"),
        ("sign_in_code", CODE),
    ]
    assert accounts(db)[0].status == "authorized"


def test_wrong_code_three_times_gives_up(db, capsys):
    fns = FakeFns(code_results=[LoginError("Неверный код")])
    code, _, err, _ = run(db, fns, [*head(), "1", "2", "3"], [API_HASH], capsys)
    assert code == 1
    assert len([c for c in fns.calls if c[0] == "sign_in_code"]) == login.MAX_ATTEMPTS
    acc = accounts(db)[0]
    assert acc.status == "code_sent" and acc.last_error == "Неверный код"


def test_expired_code_stops_and_resets(db, capsys):
    fns = FakeFns(code_results=[CodeExpired("Код истёк — запросите новый")])
    code, _, err, _ = run(db, fns, [*head(), CODE], [API_HASH], capsys)
    assert code == 1 and "Код истёк" in err
    assert len([c for c in fns.calls if c[0] == "sign_in_code"]) == 1
    acc = accounts(db)[0]
    assert acc.status == "new" and acc.login_state_enc is None


def test_wrong_password_is_asked_again(db, capsys):
    fns = FakeFns(
        code_results=[LoginResult("password_needed", "pw", None)],
        password_result=LoginError("Неверный пароль двухфакторной защиты"),
    )
    code, _, err, _ = run(db, fns, [*head(), CODE], [API_HASH, "a", "b", "c"], capsys)
    assert code == 1
    assert [c for c in fns.calls if c[0] == "sign_in_password"] == [
        ("sign_in_password", "a"),
        ("sign_in_password", "b"),
        ("sign_in_password", "c"),
    ]
    assert accounts(db)[0].status == "password_needed"


def test_flood_wait_on_send_code_keeps_error(db, capsys):
    fns = FakeFns(send_error=LoginFloodWait(300))
    code, _, err, _ = run(db, fns, head(), [API_HASH], capsys)
    assert code == 1 and "300" in err
    acc = accounts(db)[0]
    assert acc.status == "new" and "300" in acc.last_error


def test_api_id_must_be_a_number(db, capsys):
    code, _, err, _ = run(db, FakeFns(), ["Т", "abc"], [], capsys)
    assert code == 1 and "api_id" in err
    assert accounts(db) == []


def test_empty_phone_is_refused(db, capsys):
    code, _, err, _ = run(db, FakeFns(), ["Т", "1", "  "], [API_HASH], capsys)
    assert code == 1 and "телефон" in err
    assert accounts(db) == []


def test_empty_api_hash_is_a_setup_error(db, capsys):
    code, _, err, _ = run(db, FakeFns(), head(), ["  "], capsys)
    assert code == 1 and "api_hash" in err


def test_eof_cancels(db, capsys):
    code, _, err, _ = run(db, FakeFns(), ["Т"], [], capsys)  # the second input() has no answer
    assert code == 1 and "отменён" in err


def test_unexpected_error_shows_only_class_name(db, capsys):
    class Boom(FakeFns):
        async def send_code(self, api_id, api_hash, phone):
            raise RuntimeError(f"secret {API_HASH}")

    code, _, err, _ = run(db, Boom(), head(), [API_HASH], capsys)
    assert code == 1
    assert "RuntimeError" in err and API_HASH not in err


def test_telegram_module_has_no_legacy_console_login():
    from core.collector import telegram

    for name in ("interactive_login", "missing_settings", "make_file_client"):
        assert not hasattr(telegram, name)


@pytest.mark.parametrize("module", ["core.collector.login"])
def test_login_module_does_not_import_telethon_directly(module):
    import importlib
    import inspect

    assert "telethon" not in inspect.getsource(importlib.import_module(module))
