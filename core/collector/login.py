"""Console login (a fallback to the "Разработчик" page): `python -m core.collector.login`.

Asks for a title, api_id, api_hash (hidden) and the phone, finds or creates the account in the
database by the phone and walks the login: code -> 2FA password (hidden, if enabled). The session
is saved encrypted in `tg_accounts`; the worker does not need to be stopped (the account is not
active until it is made active in the admin). The code and the password are never stored or
logged. Read-only account: nothing is sent.
"""

import getpass
import sys
from collections.abc import Callable
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.collector import accounts
from core.collector import telegram as telegram_fns
from core.collector.login_errors import CodeExpired, LoginError, LoginFloodWait
from core.db.models import TgAccount
from core.db.session import SessionLocal
from core.secrets_box import SecretsKeyMissing
from core.telegram_setup import (
    SetupError,
    create_account,
    normalize_phone,
    update_account,
)

MAX_ATTEMPTS = 3  # tries for the code and for the password

ACTIVE_ADVICE = (
    "Этот аккаунт сейчас активен как коллектор. Сначала сделайте активным другой аккаунт "
    "или отключите этот в разделе «Разработчик», затем повторите вход."
)

Input = Callable[[str], str]


def _find_or_create(
    session: Session, title: str, api_id: int, api_hash: str, phone: str
) -> TgAccount:
    stmt = select(TgAccount).where(TgAccount.phone == phone)
    account = session.execute(stmt).scalar_one_or_none()
    if account is None:
        return create_account(session, title=title, api_id=api_id, api_hash=api_hash, phone=phone)
    if account.is_active:
        raise SetupError(ACTIVE_ADVICE)
    return update_account(session, account.id, title=title, api_id=api_id, api_hash=api_hash)


def _ask_secret_step(
    session: Session,
    prompt: str,
    ask: Input,
    step: Callable[[str], TgAccount],
    out: Callable[[str], None],
) -> TgAccount | None:
    """Ask and submit up to MAX_ATTEMPTS times; None when the attempts are over or the step
    cannot be repeated (expired code, FloodWait). Errors are printed and committed."""
    for _ in range(MAX_ATTEMPTS):
        value = ask(prompt)
        try:
            account = step(value)
        except (CodeExpired, LoginFloodWait) as exc:
            session.commit()
            out(str(exc))
            return None
        except LoginError as exc:
            session.commit()
            out(str(exc))
            continue
        session.commit()
        return account
    return None


def run_login(
    session: Session,
    *,
    input_fn: Input,
    getpass_fn: Input,
    fns: Any,
    out: Callable[[str], None],
) -> str | None:
    """Run the whole dialog on `session`; returns 'who' of the account or None on failure."""
    title = input_fn("Подпись аккаунта (например, «Коллектор»): ").strip()
    raw_api_id = input_fn("api_id (с https://my.telegram.org): ").strip()
    try:
        api_id = int(raw_api_id)
    except ValueError:
        out("api_id должен быть числом")
        return None
    api_hash = getpass_fn("api_hash (ввод скрыт): ").strip()
    phone = normalize_phone(input_fn("Телефон аккаунта-коллектора (в формате +995...): "))
    if not phone:
        out("Укажите телефон")
        return None

    account = _find_or_create(session, title, api_id, api_hash, phone)
    session.commit()

    try:
        accounts.start_login(session, account.id, fns)
    except LoginError as exc:
        session.commit()
        out(str(exc))
        return None
    session.commit()
    out("Код отправлен в Telegram.")

    account = _ask_secret_step(
        session,
        "Код из Telegram: ",
        input_fn,
        lambda value: accounts.submit_code(session, account.id, value, fns),
        out,
    )
    if account is None:
        return None
    if account.status == "password_needed":
        account = _ask_secret_step(
            session,
            "Пароль двухфакторной защиты (ввод скрыт): ",
            getpass_fn,
            lambda value: accounts.submit_password(session, account.id, value, fns),
            out,
        )
        if account is None:
            return None
    return account.me or account.title


def main(
    input_fn: Input = input,
    getpass_fn: Input = getpass.getpass,
    fns: Any = telegram_fns,
    session_factory: Callable[[], Session] = SessionLocal,
) -> int:
    def out(text: str) -> None:
        print(text, file=sys.stderr)

    try:
        with session_factory() as session:
            who = run_login(session, input_fn=input_fn, getpass_fn=getpass_fn, fns=fns, out=out)
    except (KeyboardInterrupt, EOFError):
        out("\nВход отменён.")
        return 1
    except SetupError as exc:
        out(str(exc))
        return 1
    except SecretsKeyMissing:
        out("Не задан ключ шифрования: укажите SECRETS_KEY или POSTGRES_PASSWORD в .env.")
        return 1
    except Exception as exc:  # the text of the exception may hold secrets: only the class name
        out(f"Не удалось войти: {type(exc).__name__}")
        return 1
    if who is None:
        return 1
    print(
        f"Вход выполнен: {who}. Аккаунт сохранён в базе; сделайте его активным "
        "в разделе «Разработчик»."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
