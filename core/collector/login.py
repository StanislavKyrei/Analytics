"""One-time interactive Telegram login: `python -m core.collector.login`.

Asks for the phone, the code and (if enabled) the 2FA password, then saves the session
file to TG_SESSION_PATH. Read-only account: nothing is sent.
"""

import asyncio
import sys

from core.collector.telegram import interactive_login, missing_settings
from core.config import Settings


def main() -> int:
    try:
        settings = Settings()
    except Exception as e:  # e.g. DATABASE_URL is missing
        print(f"Ошибка настроек: {e}", file=sys.stderr)
        return 1

    missing = missing_settings(settings)
    if missing:
        print(
            "Не заданы переменные окружения: " + ", ".join(missing) + ".\n"
            "Укажите их в .env (TG_API_ID и TG_API_HASH берутся на "
            "https://my.telegram.org, TG_SESSION_PATH=/secrets/collector.session) "
            "и перезапустите контейнер.",
            file=sys.stderr,
        )
        return 1

    try:
        who = asyncio.run(interactive_login(settings))
    except (KeyboardInterrupt, EOFError):
        print("\nВход отменён.", file=sys.stderr)
        return 1
    except Exception as e:
        print(f"Не удалось войти: {type(e).__name__}: {e}", file=sys.stderr)
        return 1

    print(f"Вход выполнен: {who}. Сессия сохранена в {settings.tg_session_path}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
