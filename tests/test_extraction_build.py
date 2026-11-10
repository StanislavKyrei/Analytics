from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace

from core.extraction.build import build_prefix, build_user, prefix_hash
from core.extraction.schema import schema_description


def _post(pid, date, text):
    return SimpleNamespace(id=pid, date=date, text=text)


def test_prefix_order_and_determinism():
    prefix = build_prefix("ПРОМПТ", "БЛОК МЕТРИК")
    assert prefix == build_prefix("ПРОМПТ", "БЛОК МЕТРИК")
    assert prefix.index("ПРОМПТ") < prefix.index(schema_description()) < prefix.index("БЛОК МЕТРИК")
    assert prefix == "ПРОМПТ\n\n" + schema_description() + "\n\nБЛОК МЕТРИК"


def test_prefix_without_metrics_has_no_trailing_separator():
    prefix = build_prefix("ПРОМПТ", "")
    assert prefix == "ПРОМПТ\n\n" + schema_description()
    assert build_prefix("ПРОМПТ", "  \n") == prefix


def test_hash_is_sha256_hex_and_stable_across_posts():
    prefix = build_prefix("ПРОМПТ", "М")
    h = prefix_hash(prefix)
    assert len(h) == 64 and int(h, 16) >= 0
    # posts are not part of the prefix, so different batches give the same hash
    build_user([_post(1, datetime(2026, 1, 1, tzinfo=UTC), "a")])
    build_user([_post(2, datetime(2026, 2, 2, tzinfo=UTC), "b")])
    assert prefix_hash(build_prefix("ПРОМПТ", "М")) == h


def test_hash_changes_with_metrics_block_or_prompt():
    base = prefix_hash(build_prefix("ПРОМПТ", "М1"))
    assert prefix_hash(build_prefix("ПРОМПТ", "М2")) != base
    assert prefix_hash(build_prefix("ПРОМПТ", "")) != base
    assert prefix_hash(build_prefix("ДРУГОЙ", "М1")) != base


def test_build_user_lists_id_date_text():
    posts = [
        _post(10, datetime(2026, 11, 3, 12, 0, tzinfo=UTC), "первый"),
        _post(11, datetime(2026, 11, 4, 0, 5), "второй\nстрока"),
    ]
    user = build_user(posts)
    assert user.startswith("Разбери посты ниже и верни JSON")
    assert "=== Пост 10 | 2026-11-03 ===\nпервый" in user
    assert "=== Пост 11 | 2026-11-04 ===\nвторой\nстрока" in user
    assert user.index("Пост 10") < user.index("Пост 11")
    assert build_user(posts) == user


def test_build_user_date_is_utc():
    # 01:00 in UTC+3 is still the previous day in UTC
    tz = timezone(timedelta(hours=3))
    user = build_user([_post(1, datetime(2026, 11, 4, 1, 0, tzinfo=tz), "x")])
    assert "=== Пост 1 | 2026-11-03 ===" in user


def test_build_user_empty_text():
    user = build_user([_post(5, datetime(2026, 1, 1, tzinfo=UTC), None)])
    assert "=== Пост 5 | 2026-01-01 ===\n" in user
