from core.db.settings import set_setting
from core.topics import DEFAULT_TOPICS, load_topics, topic_codes

GOOD = {"code": "ai_tech", "title": "ИИ и технологии", "hint": "модели, чипы"}


def test_default_topics_shape():
    assert topic_codes(DEFAULT_TOPICS) == (
        "sanctions_trade",
        "money_markets",
        "war_security",
        "energy_commodities",
        "politics",
        "other",
    )
    assert all(t["title"] and t["hint"] for t in DEFAULT_TOPICS)


def test_load_topics_equals_default_after_migration(db):
    # migration 0018 and the default in code are the same six topics
    assert load_topics(db) == DEFAULT_TOPICS


def test_load_topics_reads_setting(db):
    set_setting(db, "topics", [GOOD])
    assert load_topics(db) == [GOOD]


def test_load_topics_missing_key_gives_default(db):
    from sqlalchemy import delete

    from core.db.models import Setting

    db.execute(delete(Setting).where(Setting.key == "topics"))
    assert load_topics(db) == DEFAULT_TOPICS


def test_load_topics_bad_value_gives_default(db):
    for bad in ("text", {"code": "x"}, 5, None, [], [1, "a"], [{"code": "", "title": "T"}]):
        set_setting(db, "topics", bad)
        assert load_topics(db) == DEFAULT_TOPICS, bad


def test_load_topics_skips_bad_rows_and_fills_hint(db):
    set_setting(
        db,
        "topics",
        [
            "garbage",
            {"title": "нет кода"},
            {"code": "no_title"},
            {"code": 5, "title": "T"},
            {"code": "  ", "title": "T"},
            {"code": "ok", "title": "Хорошая"},
            {"code": "ok", "title": "Дубль", "hint": "x"},
            {"code": "h", "title": "H", "hint": 7},
        ],
    )
    assert load_topics(db) == [
        {"code": "ok", "title": "Хорошая", "hint": ""},
        {"code": "h", "title": "H", "hint": ""},
    ]


def test_load_topics_returns_copy_of_default(db):
    set_setting(db, "topics", "bad")
    topics = load_topics(db)
    topics[0]["code"] = "changed"
    assert DEFAULT_TOPICS[0]["code"] == "sanctions_trade"


def test_topic_codes_keeps_order():
    assert topic_codes([GOOD, {"code": "a", "title": "A", "hint": ""}]) == ("ai_tech", "a")
    assert topic_codes([]) == ()
