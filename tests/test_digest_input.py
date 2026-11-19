import json
import logging
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from core.db.models import Channel, Digest, Extraction, Post, PromptSnapshot, Story
from core.digest.input import EXPIRED_WINDOW, MAX_AGE, collect_input, expired_without_digest

T0 = datetime(2026, 11, 1, 8, 0, tzinfo=UTC)
NOW = T0 + timedelta(hours=12)

_counter = {"n": 0}


def _channel(db, **kwargs) -> Channel:
    _counter["n"] += 1
    kwargs.setdefault("title", f"Канал {_counter['n']}")
    kwargs.setdefault("username", f"chan{_counter['n']}")
    kwargs.setdefault("status", "active")
    channel = Channel(**kwargs)
    db.add(channel)
    db.flush()
    return channel


def _snapshot(db) -> None:
    if db.get(PromptSnapshot, "digest-input-test") is None:
        db.add(PromptSnapshot(hash="digest-input-test", text="p"))
        db.flush()


def _post(
    db,
    channel,
    *,
    date=None,
    created_at=None,
    status="done",
    data=None,
    current=True,
    is_backfill=False,
    digest_id=None,
    deleted_at=None,
    origin_post_id=None,
    fwd_from_chat_id=None,
):
    """A post with an extraction (data=None: no extraction at all).

    `created_at` defaults to one hour before NOW (collected recently).
    """
    _counter["n"] += 1
    post = Post(
        channel_id=channel.id,
        tg_msg_id=_counter["n"],
        date=date or T0 + timedelta(hours=1),
        created_at=created_at or NOW - timedelta(hours=1),
        text="text",
        status=status,
        is_backfill=is_backfill,
        digest_id=digest_id,
        deleted_at=deleted_at,
        origin_post_id=origin_post_id,
        fwd_from_chat_id=fwd_from_chat_id,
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


def _digest(db, created_at, stories, **kwargs) -> Digest:
    kwargs.setdefault("period_from", created_at - timedelta(hours=12))
    kwargs.setdefault("period_to", created_at)
    row = Digest(created_at=created_at, content={"stories": stories}, **kwargs)
    db.add(row)
    db.flush()
    return row


def _story(db, key, title, last_seen_at, **kwargs) -> Story:
    row = Story(
        key=key, title=title, first_seen_at=last_seen_at, last_seen_at=last_seen_at, **kwargs
    )
    db.add(row)
    db.flush()
    return row


def _ids(db, now=NOW, **kwargs) -> list[int]:
    return [p["id"] for p in collect_input(db, now, **kwargs)[0]["posts"]]


def test_empty_input(db):
    data, ids, _ = collect_input(db, NOW)

    assert data["posts"] == []
    assert ids == []
    assert data["channels"] == {}
    assert data["previous_stories"] == []
    assert data["period"]["from"] == (NOW - timedelta(hours=24)).isoformat()
    assert data["period"]["to"] == NOW.isoformat()


def test_period_starts_at_the_latest_digest(db):
    _digest(db, NOW - timedelta(hours=6), [])

    data, _, _ = collect_input(db, NOW)

    assert data["period"]["from"] == (NOW - timedelta(hours=6)).isoformat()
    assert data["period"]["to"] == NOW.isoformat()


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

    result, ids, _ = collect_input(db, NOW)

    assert result["channels"] == {
        str(channel.id): {
            "title": "Аналитик РФ",
            "role": "Аналитик, Инсайдер",
            "side_code": None,
            "school": None,
        },
        str(other.id): {"title": "only_user", "role": None, "side_code": None, "school": None},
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
    assert sorted(ids) == sorted(p["id"] for p in result["posts"])
    # The result is JSON-serialisable as is.
    json.dumps(result, ensure_ascii=False)


def test_channels_carry_side_code_and_school(db):
    sided = _channel(db, side_code="west", school="realists")
    plain = _channel(db)
    _post(db, sided, data=_data())
    _post(db, plain, data=_data())

    result, _, _ = collect_input(db, NOW)

    assert result["channels"][str(sided.id)]["side_code"] == "west"
    assert result["channels"][str(sided.id)]["school"] == "realists"
    assert result["channels"][str(plain.id)]["side_code"] is None
    assert result["channels"][str(plain.id)]["school"] is None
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

    post = collect_input(db, NOW)[0]["posts"][0]

    assert [c["text"] for c in post["claims"]] == ["верно"]
    assert post["events"] == [
        {"who": "A", "action": "did", "whom": None, "place": None, "event_date": "2026-11-01"}
    ]


def test_post_without_confirmed_events_has_no_events_key(db):
    channel = _channel(db)
    _post(db, channel, data=_data(events=[{"who": "B", "quote_ok": False}]))

    assert "events" not in collect_input(db, NOW)[0]["posts"][0]


def test_post_selection(db):
    channel = _channel(db)
    good = _post(db, channel, data=_data())
    _post(db, channel, status="new", data=_data())  # not done
    _post(db, channel, status="done", data=None)  # no extraction
    _post(db, channel, data=_data(), current=False)  # old extraction only
    _post(db, channel, data=_data(skip=True, skip_reason="ad"))  # skipped by the model
    explicit_false = _post(db, channel, data=_data(skip=False))

    assert _ids(db) == [good.id, explicit_false.id]


def test_late_collected_post_with_old_date_goes_to_the_next_digest(db):
    channel = _channel(db)
    previous = _digest(db, NOW - timedelta(hours=6), [])
    # Published before the previous digest, but collected after it.
    late = _post(
        db,
        channel,
        date=previous.period_to - timedelta(days=1),
        created_at=previous.created_at + timedelta(hours=1),
        data=_data(),
    )

    assert _ids(db) == [late.id]


def test_post_with_digest_id_is_not_waiting(db):
    channel = _channel(db)
    digest = _digest(db, NOW - timedelta(hours=6), [])
    _post(db, channel, data=_data(), digest_id=digest.id)
    waiting = _post(db, channel, data=_data())

    assert _ids(db) == [waiting.id]


def test_backfill_post_is_not_waiting(db):
    channel = _channel(db)
    _post(db, channel, data=_data(), is_backfill=True)
    waiting = _post(db, channel, data=_data())

    assert _ids(db) == [waiting.id]


def test_repeat_is_not_waiting(db):
    channel = _channel(db)
    other = _channel(db)
    origin = _post(db, channel, data=_data())
    repeat = _post(db, other, data=_data(), origin_post_id=origin.id, fwd_from_chat_id=-100123)

    data, ids, left = collect_input(db, NOW)

    assert [p["id"] for p in data["posts"]] == [origin.id]
    assert ids == [origin.id]
    assert left == 0
    assert repeat.digest_id is None


def test_forwarded_flag_only_for_forward_from_outside_the_base(db):
    channel = _channel(db)
    plain = _post(db, channel, data=_data())
    forwarded = _post(db, channel, data=_data(), fwd_from_chat_id=-100123)

    result = collect_input(db, NOW)[0]
    posts = {p["id"]: p for p in result["posts"]}

    assert "forwarded" not in posts[plain.id]
    assert posts[forwarded.id]["forwarded"] is True
    json.dumps(result, ensure_ascii=False)


def test_trial_run_keeps_posts_with_digest_id(db):
    channel = _channel(db)
    digest = _digest(db, NOW - timedelta(hours=6), [])
    origin = _post(db, channel, data=_data(), digest_id=digest.id)

    assert _ids(db, digest=digest) == [origin.id]


def test_deleted_post_is_not_waiting(db):
    channel = _channel(db)
    _post(db, channel, data=_data(), deleted_at=NOW - timedelta(minutes=5))
    waiting = _post(db, channel, data=_data())

    data, ids, left = collect_input(db, NOW)

    assert [p["id"] for p in data["posts"]] == [waiting.id]
    assert ids == [waiting.id]
    assert left == 0


@pytest.mark.parametrize("status", ["paused", "archived", "rejected"])
def test_post_of_idle_channel_is_not_waiting(db, status):
    idle = _channel(db)
    _post(db, idle, data=_data())
    idle.status = status
    waiting = _post(db, _channel(db), data=_data())
    db.flush()

    data, ids, left = collect_input(db, NOW)

    assert ids == [waiting.id]
    assert list(data["channels"]) == [str(waiting.channel_id)]
    assert left == 0


def test_trial_run_keeps_posts_of_idle_channels(db):
    channel = _channel(db)
    digest = _digest(db, NOW - timedelta(hours=6), [])
    post = _post(db, channel, data=_data(), digest_id=digest.id)
    channel.status = "archived"
    db.flush()

    assert _ids(db, digest=digest) == [post.id]


def test_post_older_than_72_hours_is_not_waiting(db):
    channel = _channel(db)
    _post(db, channel, created_at=NOW - MAX_AGE - timedelta(seconds=1), data=_data())
    edge = _post(db, channel, created_at=NOW - MAX_AGE, data=_data())

    assert MAX_AGE == timedelta(hours=72)
    assert _ids(db) == [edge.id]


def test_publication_date_does_not_matter(db):
    channel = _channel(db)
    old = _post(db, channel, date=NOW - timedelta(days=30), data=_data())
    future = _post(db, channel, date=NOW + timedelta(days=1), data=_data())

    assert sorted(_ids(db)) == sorted([old.id, future.id])


def test_posts_sorted_by_date_ascending(db):
    channel = _channel(db)
    late = _post(db, channel, date=T0 + timedelta(hours=5), data=_data())
    early = _post(db, channel, date=T0 + timedelta(hours=2), data=_data())

    assert _ids(db) == [early.id, late.id]


def test_only_the_newest_posts_go_to_the_model_and_the_older_are_left(db, caplog, monkeypatch):
    monkeypatch.setattr("core.digest.input.MAX_POSTS", 3)
    channel = _channel(db)
    posts = [_post(db, channel, date=T0 + timedelta(seconds=i), data=_data()) for i in range(5)]

    with caplog.at_level(logging.WARNING, logger="core.digest.input"):
        result, ids, left = collect_input(db, NOW)

    sent = [p["id"] for p in result["posts"]]
    assert sent == [p.id for p in posts[2:]]  # the 2 oldest are cut, order is ascending
    assert ids == sorted(p.id for p in posts[2:])  # only the sent posts are returned
    assert left == 2
    assert any("cut" in r.getMessage() for r in caplog.records)


def test_left_is_zero_up_to_the_limit(db, monkeypatch):
    monkeypatch.setattr("core.digest.input.MAX_POSTS", 2)
    channel = _channel(db)
    posts = [_post(db, channel, data=_data()) for _ in range(2)]

    _, ids, left = collect_input(db, NOW)

    assert sorted(ids) == sorted(p.id for p in posts)
    assert left == 0


def test_no_warning_up_to_the_limit(db, caplog):
    channel = _channel(db)
    _post(db, channel, data=_data())

    with caplog.at_level(logging.WARNING, logger="core.digest.input"):
        collect_input(db, NOW)

    assert not caplog.records


def test_previous_stories_are_active_stories_newest_first(db):
    _story(db, "oil", "Нефть", NOW - timedelta(days=1))
    _story(db, "gas", "Газ", NOW - timedelta(hours=2))
    _story(db, "old", "Старый", NOW - timedelta(days=15))  # not seen for more than 14 days
    # Digest content is no longer the source.
    _digest(db, T0 - timedelta(days=1), [{"key": "from-content", "title": "Из сводки"}])

    result = collect_input(db, NOW)[0]

    assert result["previous_stories"] == [
        {"key": "gas", "title": "Газ"},
        {"key": "oil", "title": "Нефть"},
    ]


def test_previous_stories_are_cut_to_the_40_freshest(db):
    for i in range(45):
        _story(db, f"s{i}", f"Сюжет {i}", NOW - timedelta(days=13, minutes=i))

    keys = [s["key"] for s in collect_input(db, NOW)[0]["previous_stories"]]

    assert len(keys) == 40
    assert keys == [f"s{i}" for i in range(40)]


def test_previous_stories_empty_without_stories(db):
    assert collect_input(db, NOW)[0]["previous_stories"] == []


def test_with_digest_takes_its_posts_and_the_stories_before_it(db):
    channel = _channel(db)
    _story(db, "old", "Старый", T0 - timedelta(days=1, hours=1))
    _story(db, "own", "Свой", T0 - timedelta(days=1))  # seen by the digest itself: not previous
    _story(db, "later", "Позже", T0)  # updated by a later digest: not previous either
    last = _digest(db, T0 - timedelta(days=1), [{"key": "own", "title": "Свой"}])
    other = _digest(db, T0 - timedelta(hours=1), [])
    mine = _post(db, channel, data=_data(), digest_id=last.id)
    _post(db, channel, data=_data(), digest_id=other.id)  # marked by another digest
    _post(db, channel, data=_data())  # still waiting
    _post(db, channel, data=_data(skip=True), digest_id=last.id)  # skipped after re-extraction

    result, ids, _ = collect_input(db, NOW, digest=last)

    assert [p["id"] for p in result["posts"]] == [mine.id]
    assert ids == [mine.id]
    assert result["previous_stories"] == [{"key": "old", "title": "Старый"}]
    assert result["period"] == {
        "from": last.period_from.isoformat(),
        "to": last.period_to.isoformat(),
    }


def test_with_digest_ignores_age_and_is_not_limited_by_waiting_rules(db):
    channel = _channel(db)
    digest = _digest(db, T0, [])
    old = _post(db, channel, created_at=T0 - timedelta(days=10), data=_data(), digest_id=digest.id)

    assert _ids(db, digest=digest) == [old.id]
    assert db.scalar(select(Post.digest_id).where(Post.id == old.id)) == digest.id


def _expired_ago(days: float) -> datetime:
    """`created_at` of a post that left the `MAX_AGE` window `days` ago."""
    return NOW - MAX_AGE - timedelta(days=days)


def test_expired_without_digest_window_bounds(db):
    channel = _channel(db)
    _post(db, channel, created_at=_expired_ago(6), data=_data())
    _post(db, channel, created_at=_expired_ago(8), data=_data())
    # the ends of `[now - 7 days, now)`: the left one counts, the right one does not
    _post(db, channel, created_at=_expired_ago(7), data=_data())
    _post(db, channel, created_at=NOW - MAX_AGE, data=_data())
    # still waiting for a digest: not expired yet
    _post(db, channel, created_at=NOW - MAX_AGE + timedelta(seconds=1), data=_data())

    assert EXPIRED_WINDOW == timedelta(days=7)
    assert expired_without_digest(db, NOW) == 2


def test_expired_without_digest_ignores_posts_that_never_wait_for_a_digest(db):
    channel = _channel(db)
    created = _expired_ago(1)
    digest = _digest(db, NOW - timedelta(days=2), [])
    _post(db, channel, created_at=created, data=_data(), digest_id=digest.id)
    _post(db, channel, created_at=created, data=_data(), is_backfill=True)
    _post(db, channel, created_at=created, data=_data(skip=True))
    _post(db, channel, created_at=created, data=_data(), status="error")
    _post(db, channel, created_at=created)  # no extraction
    _post(db, channel, created_at=created, data=_data(), current=False)  # no current extraction
    _post(db, channel, created_at=created, data=_data(), deleted_at=NOW - timedelta(hours=1))
    origin = _post(db, channel, created_at=_expired_ago(10), data=_data(), is_backfill=True)
    _post(db, channel, created_at=created, data=_data(), origin_post_id=origin.id)  # a repeat
    for status in ("paused", "archived", "rejected"):  # idle channels
        _post(db, _channel(db, status=status), created_at=created, data=_data())
    assert expired_without_digest(db, NOW) == 0

    _post(db, channel, created_at=created, data=_data(skip=False))
    assert expired_without_digest(db, NOW) == 1


def test_expired_without_digest_is_zero_without_posts(db):
    assert expired_without_digest(db, NOW) == 0
