from sqlalchemy import func, select

from core.db.models import Setting
from core.db.settings import get_setting, set_setting


def test_get_setting_returns_stored_value(db):
    assert get_setting(db, "poll_interval_minutes") == 20
    assert get_setting(db, "schools") == []


def test_get_setting_default_for_missing_key(db):
    assert get_setting(db, "no_such_key") is None
    assert get_setting(db, "no_such_key", 42) == 42


def test_set_setting_inserts_and_updates(db):
    set_setting(db, "custom", {"a": [1, 2]})
    assert get_setting(db, "custom") == {"a": [1, 2]}

    set_setting(db, "custom", "text")  # upsert: replaces, no duplicate row
    db.commit()
    assert get_setting(db, "custom") == "text"
    assert db.scalar(select(func.count()).select_from(Setting).where(Setting.key == "custom")) == 1


def test_set_setting_overwrites_initial_value(db):
    set_setting(db, "monthly_limit_usd", 30)

    assert get_setting(db, "monthly_limit_usd") == 30


def test_set_setting_keeps_non_ascii(db):
    set_setting(db, "note", "Привет")

    assert get_setting(db, "note") == "Привет"
