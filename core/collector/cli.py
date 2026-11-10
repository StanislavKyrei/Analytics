"""Collector command line: `python -m core.collector.cli add-channel @username --months 12`.

Only queues the channel (status 'new'); the worker resolves it in Telegram and loads the
history. Telegram is not needed here.
"""

import argparse
import sys
from collections.abc import Callable
from contextlib import AbstractContextManager

from sqlalchemy.orm import Session

from core.collector.channels import queue_channel

SessionFactory = Callable[[], AbstractContextManager[Session]]


def _default_sessions() -> AbstractContextManager[Session]:
    from core.db.session import SessionLocal

    return SessionLocal()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m core.collector.cli")
    sub = parser.add_subparsers(dest="command", required=True)
    add = sub.add_parser("add-channel", help="поставить канал в очередь на загрузку истории")
    add.add_argument("username", help="@username, t.me/username или ссылка")
    add.add_argument("--months", type=int, default=12, help="за сколько месяцев загрузить историю")
    add.add_argument("--role", help="основная роль канала")
    add.add_argument("--purpose", help="зачем канал в системе")
    return parser


def main(
    argv: list[str] | None = None, *, session_factory: SessionFactory = _default_sessions
) -> int:
    args = build_parser().parse_args(argv)
    try:
        with session_factory() as session:
            result = queue_channel(session, args.username, args.months, args.role, args.purpose)
            session.commit()
            ch = result.channel
            if result.created:
                print(
                    f"Канал @{ch.username} поставлен в очередь, данные получит воркер "
                    f"(история за {ch.backfill_months} мес.)."
                )
            else:
                print(f"Канал @{ch.username} уже есть в базе (статус {ch.status}), без изменений.")
    except ValueError as e:
        print(f"Ошибка: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nОтменено.", file=sys.stderr)
        return 1
    except Exception as e:
        print(f"Не удалось поставить канал в очередь: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
