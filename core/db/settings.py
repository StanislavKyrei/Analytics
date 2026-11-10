"""Access to the `settings` table (key -> JSON value). The only place that reads or writes it."""

from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from core.db.models import Setting


def get_setting(session: Session, key: str, default: Any = None) -> Any:
    """Value of the setting, or `default` when the key does not exist."""
    row = session.execute(select(Setting.value).where(Setting.key == key)).first()
    return default if row is None else row[0]


def set_setting(session: Session, key: str, value: Any) -> None:
    """Insert or replace the setting. The caller commits."""
    stmt = insert(Setting).values(key=key, value=value)
    session.execute(stmt.on_conflict_do_update(index_elements=[Setting.key], set_={"value": value}))
