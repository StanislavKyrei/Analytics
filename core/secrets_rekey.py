"""One-off command: re-encrypt Telegram secrets from the fallback key to SECRETS_KEY.

Run `python -m core.secrets_rekey` (inside the web container) after setting SECRETS_KEY in .env.
It reads every secret column readable with the key derived from POSTGRES_PASSWORD and writes it
back encrypted with SECRETS_KEY. All in one transaction: any unreadable value rolls everything
back. Only counters and the table/id of a bad row are printed, never values.
"""

import sys

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.config import Settings, get_settings
from core.db.models import ChannelInvite, TgAccount, TgBot
from core.db.session import SessionLocal
from core.secrets_box import SecretUnreadable, rekey_value

# (model, table name, secret columns)
_TARGETS = (
    (TgAccount, "tg_accounts", ("api_hash_enc", "session_enc", "login_state_enc")),
    (TgBot, "tg_bots", ("token_enc",)),
    (ChannelInvite, "channel_invites", ("invite_enc",)),
)


class RekeyError(Exception):
    """A secret cannot be read with either key. Names the table and row id, never the value."""

    def __init__(self, table: str, row_id: int, column: str) -> None:
        self.table = table
        self.row_id = row_id
        self.column = column
        super().__init__(
            f"Секрет не читается ни новым, ни запасным ключом: таблица {table}, id {row_id}, "
            f"колонка {column}. Перешифрование отменено, в базе ничего не изменено."
        )


def rekey_all(session: Session, settings: Settings) -> dict[str, int]:
    """Re-encrypt all secret columns; does not commit.

    All new values are computed first and applied only if every value is readable, so a failure
    leaves the session's objects untouched too.
    """
    counts = {"rekeyed": 0, "already": 0, "empty": 0}
    changes: list[tuple[object, str, str]] = []
    for model, table, columns in _TARGETS:
        for row in session.scalars(select(model).order_by(model.id)):
            for column in columns:
                token = getattr(row, column)
                if not token:
                    counts["empty"] += 1
                    continue
                try:
                    new_token = rekey_value(token, settings)
                except SecretUnreadable:
                    raise RekeyError(table, row.id, column) from None
                if new_token is None:
                    counts["already"] += 1
                else:
                    changes.append((row, column, new_token))
                    counts["rekeyed"] += 1
    for row, column, new_token in changes:
        setattr(row, column, new_token)
    session.flush()
    return counts


def main() -> int:
    settings = get_settings()
    if settings.secrets_key is None or not settings.secrets_key.get_secret_value():
        print(
            "Не задан SECRETS_KEY: добавьте его в .env, пересоздайте контейнеры "
            "и запустите команду снова."
        )
        return 1
    with SessionLocal() as session:
        try:
            counts = rekey_all(session, settings)
            session.commit()
        except RekeyError as exc:
            session.rollback()
            print(str(exc))
            return 1
    print(
        f"Перешифровано: {counts['rekeyed']}, уже под новым ключом: {counts['already']}, "
        f"пустых: {counts['empty']}."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
