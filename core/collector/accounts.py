"""Login state machine for a collector account (no Telethon here).

Steps: `start_login` (send the code) -> `submit_code` -> `submit_password` (only with 2FA).
The Telegram calls come from `fns` (an object with async `send_code`, `sign_in_code`,
`sign_in_password`; in production the functions of `core/collector/telegram.py`), so tests pass
fakes. The state between steps (temporary session + phone_code_hash) is stored encrypted in
`tg_accounts.login_state_enc`. The code and the 2FA password are never stored or logged.

Login is allowed only for an account that is not active as the collector, so the worker and the
web never hold one session. Functions flush but do not commit: the caller commits. On a
`LoginError` the failure (`last_error`, maybe status) is flushed BEFORE the exception is re-raised,
so the caller must catch it and commit to keep the record.
"""

import asyncio
import json
from typing import Any

from sqlalchemy.orm import Session

from core.collector.login_errors import CodeExpired, LoginError
from core.db.models import TgAccount
from core.secrets_box import SecretUnreadable, decrypt, encrypt
from core.telegram_setup import SetupError


def _login_target(session: Session, account_id: int) -> TgAccount:
    account = session.get(TgAccount, account_id)
    if account is None:
        raise SetupError("Аккаунт не найден")
    if account.is_active:
        raise SetupError(
            "Вход выполняют для неактивного аккаунта: сначала сделайте активным другой "
            "или отключите этот"
        )
    if not account.phone:
        raise SetupError("Укажите телефон")
    return account


def _state(session: Session, account: TgAccount, expected_status: str) -> dict:
    """Decrypted login state; SetupError when the step is out of order or the state is lost."""
    if account.status != expected_status or not account.login_state_enc:
        hint = "запросите код" if expected_status == "code_sent" else "введите код заново"
        raise SetupError(f"Сначала {hint}")
    try:
        return json.loads(decrypt(account.login_state_enc))
    except (SecretUnreadable, ValueError):
        # An unreadable state cannot be continued: drop it (flushed; the caller may commit).
        account.login_state_enc = None
        account.status = "new"
        session.flush()
        raise SetupError("Состояние входа не читается — запросите код заново") from None


def _save_state(account: TgAccount, session_string: str, phone_code_hash: str) -> None:
    payload = json.dumps({"session": session_string, "phone_code_hash": phone_code_hash})
    account.login_state_enc = encrypt(payload)


def _record_failure(session: Session, account: TgAccount, exc: LoginError) -> None:
    """Keep the error text; an expired code also resets the account to 'new'."""
    account.last_error = str(exc)
    if isinstance(exc, CodeExpired):
        account.status = "new"
        account.login_state_enc = None
    session.flush()


def _finish(session: Session, account: TgAccount, session_string: str, me: str | None) -> None:
    account.session_enc = encrypt(session_string)
    account.me = me
    account.status = "authorized"
    account.login_state_enc = None
    account.last_error = None
    session.flush()


def start_login(session: Session, account_id: int, fns: Any) -> TgAccount:
    """Ask Telegram to send the code; status -> 'code_sent'."""
    account = _login_target(session, account_id)
    api_hash = decrypt(account.api_hash_enc)
    try:
        sent = asyncio.run(fns.send_code(account.api_id, api_hash, account.phone))
    except LoginError as exc:
        _record_failure(session, account, exc)
        raise
    _save_state(account, sent.session, sent.phone_code_hash)
    account.status = "code_sent"
    account.last_error = None
    session.flush()
    return account


def submit_code(session: Session, account_id: int, code: str, fns: Any) -> TgAccount:
    """Sign in with the code: 'authorized', or 'password_needed' when 2FA is on."""
    account = _login_target(session, account_id)
    state = _state(session, account, "code_sent")
    api_hash = decrypt(account.api_hash_enc)
    try:
        result = asyncio.run(
            fns.sign_in_code(
                account.api_id,
                api_hash,
                state["session"],
                account.phone,
                (code or "").strip(),
                state["phone_code_hash"],
            )
        )
    except LoginError as exc:
        _record_failure(session, account, exc)
        raise
    if result.status == "password_needed":
        _save_state(account, result.session, state["phone_code_hash"])
        account.status = "password_needed"
        account.last_error = None
        session.flush()
    else:
        _finish(session, account, result.session, result.me)
    return account


def submit_password(session: Session, account_id: int, password: str, fns: Any) -> TgAccount:
    """Sign in with the 2FA password (never stored or logged)."""
    account = _login_target(session, account_id)
    state = _state(session, account, "password_needed")
    api_hash = decrypt(account.api_hash_enc)
    try:
        result = asyncio.run(
            fns.sign_in_password(account.api_id, api_hash, state["session"], password or "")
        )
    except LoginError as exc:
        _record_failure(session, account, exc)
        raise
    _finish(session, account, result.session, result.me)
    return account
