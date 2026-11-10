import json
import logging
from datetime import UTC, datetime, timedelta

from core.db.models import Channel, Digest, Extraction, Post, PromptSnapshot
from core.digest.input import MAX_POSTS, collect_input

T0 = datetime(2026, 11, 1, 8, 0, tzinfo=UTC)
FROM = T0
TO = T0 + timedelta(hours=12)

_counter = {"n": 0}


def _channel(db, **kwargs) -> Channel:
    _counter["n"] += 1
    kwargs.setdefault("title", f"Канал {_counter['n']}")
    kwargs.setdefault("username", f"chan{_counter['n']}")
    channel = Channel(status="active", **kwargs)
    db.add(channel)
    db.flush()
    return channel


def _snapshot(db) -> None:
    if db.get(PromptSnapshot, "digest-input-test") is None:
        db.add(PromptSnapshot(hash="digest-input-test", text="p"))
        db.flush()


def _post(db, channel, *, date=None, status="done", data=None, current=True, msg_id=None):
    """A post with an extraction (data=None: no extraction at all)."""
    _counter["n"] += 1
    post = Post(
        channel_id=channel.id,
        tg_msg_id=msg_id or _counter["n"],
        date=date or T0 + timedelta(hours=1),
        text="text",
        status=status,
    )
    db.add(post)
    db.flush()
    if data is not None:
        _snapshot(db)
        db.add(
            Extraction(
                post_id=post.id,
                snapshot_hash="digest-input-test",
                model="m",
                data=data,
                is_current=current,
            )
        )
        db.flush()
    return post


def _data(**kwargs) -> dict:
    base = {"summary": "Итог", "topics": ["politics"], "countries": ["RU"], "claims": []}
    base.update(kwargs)
    return base


def test_empty_period(db):
    result = collect_input(db, FROM, TO)

    assert result["posts"] == []
    assert result["channels"] == {}
    assert result["previous_stories"] == []
    assert result["period"] == {"from": FROM.isoformat(), "to": TO.isoformat()}


def test_post_format_and_channel_roles(db):
    channel = _channel(db, title="Аналитик РФ", role_main="Аналитик", role_extra="Инсайдер")
    other = _channel(db, title=None, username="only_user", role_main=None)
    claims = [
        {
            "id": "c1",
            "kind": "fact",
            "text": "Факт",
            "confidence": 4,
            "quote": "q",
            "quote_ok": True,
        }
    ]
    post = _post(db, channel, data=_data(claims=claims, numbers=[{"quote_ok": True}]))
    _post(db, other, data=_data())

    result = collect_input(db, FROM, TO)

    assert result["channels"] == {
        str(channel.id): {"title": "Аналитик РФ", "role": "Аналитик, Инсайдер"},
        str(other.id): {"title": "only_user", "role": None},
    }
    first = result["posts"][0]
    assert first == {
        "id": post.id,
        "channel_id": channel.id,
        "date": (T0 + timedelta(hours=1)).isoformat(),
        "summary": "Итог",
        "topics": ["politics"],
        "countries": ["RU"],
        "claims": [{"text": "Факт", "kind": "fact", "confidence": 4}],
    }
    # The result is JSON-serialisable as is.
    json.dumps(result, ensure_ascii=False)


def test_unconfirmed_quotes_are_dropped(db):
    channel = _channel(db)
    claims = [
        {"id": "c1", "kind": "fact", "text": "верно", "confidence": 4, "quote_ok": True},
        {"id": "c2", "kind": "rumor", "text": "не найдена", "confidence": 2, "quote_ok": False},
        {"id": "c3", "kind": "opinion", "text": "нет отметки", "confidence": 3},
    ]
    events = [
        {"who": "A", "action": "did", "quote": "q", "quote_ok": True, "event_date": "2026-11-01"},
        {"who": "B", "action": "ghost", "quote": "z", "quote_ok": False},
    ]
    _post(db, channel, data=_data(claims=claims, events=events))

    post = collect_input(db, FROM, TO)["posts"][0]

    assert [c["text"] for c in post["claims"]] == ["верно"]
    assert post["events"] == [
        {"who": "A", "action": "did", "whom": None, "place": None, "event_date": "2026-11-01"}
    ]


def test_post_without_confirmed_events_has_no_events_key(db):
    channel = _channel(db)
    _post(db, channel, data=_data(events=[{"who": "B", "quote_ok": False}]))

    assert "events" not in collect_input(db, FROM, TO)["posts"][0]


def test_post_selection(db):
    channel = _channel(db)
    good = _post(db, channel, data=_data())
    _post(db, channel, status="new", data=_data())  # not done
    _post(db, channel, status="done", data=None)  # no extraction
    _post(db, channel, data=_data(), current=False)  # old extraction only
    _post(db, channel, data=_data(skip=True, skip_reason="ad"))  # skipped by the model
    explicit_false = _post(db, channel, data=_data(skip=False))

    ids = [p["id"] for p in collect_input(db, FROM, TO)["posts"]]

    assert ids == [good.id, explicit_false.id]


def test_period_is_half_open(db):
    channel = _channel(db)
    before = _post(db, channel, date=FROM - timedelta(seconds=1), data=_data())
    at_from = _post(db, channel, date=FROM, data=_data())
    inside = _post(db, channel, date=TO - timedelta(seconds=1), data=_data())
    at_to = _post(db, channel, date=TO, data=_data())

    ids = [p["id"] for p in collect_input(db, FROM, TO)["posts"]]

    assert ids == [at_from.id, inside.id]
    assert before.id not in ids and at_to.id not in ids


def test_posts_sorted_by_date_ascending(db):
    channel = _channel(db)
    late = _post(db, channel, date=T0 + timedelta(hours=5), data=_data())
    early = _post(db, channel, date=T0 + timedelta(hours=2), data=_data())

    ids = [p["id"] for p in collect_input(db, FROM, TO)["posts"]]

    assert ids == [early.id, late.id]


def test_only_the_newest_posts_are_kept_with_warning(db, caplog):
    channel = _channel(db)
    posts = [
        _post(db, channel, date=T0 + timedelta(seconds=i), data=_data())
        for i in range(MAX_POSTS + 3)
    ]

    with caplog.at_level(logging.WARNING, logger="core.digest.input"):
        result = collect_input(db, FROM, TO)

    ids = [p["id"] for p in result["posts"]]
    assert len(ids) == MAX_POSTS
    assert ids == [p.id for p in posts[3:]]  # the 3 oldest are cut, order is ascending
    assert any("cut" in r.getMessage() for r in caplog.records)


def test_no_warning_up_to_the_limit(db, caplog):
    channel = _channel(db)
    _post(db, channel, data=_data())

    with caplog.at_level(logging.WARNING, logger="core.digest.input"):
        collect_input(db, FROM, TO)

    assert not caplog.records


def _digest(db, created_at, stories) -> Digest:
    row = Digest(
        created_at=created_at,
        period_from=FROM - timedelta(days=1),
        period_to=FROM,
        content={"stories": stories},
    )
    db.add(row)
    db.flush()
    return row


def test_previous_stories_come_from_the_latest_digest(db):
    _digest(db, T0 - timedelta(days=2), [{"key": "old", "title": "Старый"}])
    _digest(
        db,
        T0 - timedelta(days=1),
        [
            {"key": "oil", "title": "Нефть", "what_happened": "x", "positions": []},
            {"key": "gas", "title": "Газ"},
            {"title": "без ключа"},
        ],
    )

    result = collect_input(db, FROM, TO)

    assert result["previous_stories"] == [
        {"key": "oil", "title": "Нефть"},
        {"key": "gas", "title": "Газ"},
    ]


def test_previous_before_limits_the_previous_digest(db):
    _digest(db, T0 - timedelta(days=2), [{"key": "old", "title": "Старый"}])
    _digest(db, T0 - timedelta(days=1), [{"key": "new", "title": "Новый"}])

    result = collect_input(db, FROM, TO, previous_before=T0 - timedelta(days=1))

    assert result["previous_stories"] == [{"key": "old", "title": "Старый"}]


def test_previous_digest_without_stories(db):
    _digest(db, T0 - timedelta(days=1), [])

    assert collect_input(db, FROM, TO)["previous_stories"] == []
