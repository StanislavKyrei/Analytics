from datetime import UTC, datetime, timedelta

from core.db.models import (
    Channel,
    Digest,
    Extraction,
    Post,
    PromptSnapshot,
    Story,
    StoryPost,
    Thesis,
    ThesisClaim,
)
from core.profile import positions as positions_module
from core.profile.positions import StanceChange, stance_changes, story_positions

NOW = datetime(2026, 11, 2, 8, 0, tzinfo=UTC)
_counter = {"n": 0}


def _channel(db) -> Channel:
    _counter["n"] += 1
    channel = Channel(status="active", username=f"posch{_counter['n']}", title=f"К{_counter['n']}")
    db.add(channel)
    db.flush()
    return channel


def _post(db, channel, topics=("politics",), url=None) -> Post:
    _counter["n"] += 1
    post = Post(
        channel_id=channel.id,
        tg_msg_id=_counter["n"],
        text="text",
        date=NOW,
        created_at=NOW,
        status="done",
        url=url,
    )
    db.add(post)
    db.flush()
    if db.get(PromptSnapshot, "profile-positions-test") is None:
        db.add(PromptSnapshot(hash="profile-positions-test", text="p"))
        db.flush()
    db.add(
        Extraction(
            post_id=post.id,
            snapshot_hash="profile-positions-test",
            model="m",
            data={"summary": "Итог", "claims": [], "topics": list(topics)},
            is_current=True,
        )
    )
    db.flush()
    return post


def _story(db, key, title="Сюжет") -> Story:
    row = Story(key=key, title=title, first_seen_at=NOW, last_seen_at=NOW)
    db.add(row)
    db.flush()
    return row


def _digest(db, created_at, stories=()) -> Digest:
    row = Digest(
        created_at=created_at,
        period_from=created_at - timedelta(hours=12),
        period_to=created_at,
        content={"stories": list(stories)},
    )
    db.add(row)
    db.flush()
    return row


def _entry(story, channel, posts, text):
    return {
        "story_id": story.id,
        "key": story.key,
        "positions": [
            {"channel_id": channel.id, "post_ids": [p.id for p in posts], "text": text},
        ],
    }


def _link(db, story, post, digest) -> None:
    db.add(StoryPost(story_id=story.id, post_id=post.id, digest_id=digest.id))
    db.flush()


def test_two_stories_sorted_by_freshness_with_text_and_post_links(db):
    channel = _channel(db)
    oil, gas = _story(db, "pos-oil", "Нефть"), _story(db, "pos-gas", "Газ")
    p_oil = _post(db, channel, url="https://t.me/x/1")
    p_gas = _post(db, channel)
    old = _digest(db, NOW - timedelta(days=1))
    old.content = {"stories": [_entry(oil, channel, [p_oil], "Нефть дорожает")]}
    new = _digest(db, NOW)
    new.content = {"stories": [_entry(gas, channel, [p_gas], "Газ дешевеет")]}
    db.flush()
    _link(db, oil, p_oil, old)
    _link(db, gas, p_gas, new)

    rows, total = story_positions(db, channel.id)

    assert total == 2
    assert [(r.story_id, r.title, r.text) for r in rows] == [
        (gas.id, "Газ", "Газ дешевеет"),
        (oil.id, "Нефть", "Нефть дорожает"),
    ]
    assert rows[0].at == NOW and rows[1].at == NOW - timedelta(days=1)
    assert rows[1].posts == [
        {"post_id": p_oil.id, "label": f"пост {p_oil.tg_msg_id}", "url": "https://t.me/x/1"}
    ]
    assert rows[0].posts[0]["url"] is None
    assert rows[0].changes == []


def test_same_freshness_orders_by_story_id_desc(db):
    channel = _channel(db)
    first, second = _story(db, "pos-a"), _story(db, "pos-b")
    digest = _digest(db, NOW)
    _link(db, first, _post(db, channel), digest)
    _link(db, second, _post(db, channel), digest)

    rows, _ = story_positions(db, channel.id)

    assert [r.story_id for r in rows] == [second.id, first.id]


def test_position_comes_from_latest_digest(db):
    channel = _channel(db)
    story = _story(db, "pos-latest")
    p1, p2 = _post(db, channel), _post(db, channel)
    early = _digest(db, NOW - timedelta(hours=12))
    early.content = {"stories": [_entry(story, channel, [p1], "Раньше")]}
    late = _digest(db, NOW)
    late.content = {"stories": [_entry(story, channel, [p2], "Теперь")]}
    db.flush()
    _link(db, story, p1, early)
    _link(db, story, p2, late)

    rows, total = story_positions(db, channel.id)

    assert total == 1
    assert rows[0].text == "Теперь" and rows[0].at == NOW
    assert [p["post_id"] for p in rows[0].posts] == [p2.id]


def test_old_digest_without_position_gives_none(db):
    channel = _channel(db)
    story = _story(db, "pos-old")
    post = _post(db, channel)
    # Old digests have no `story_id` in their stories.
    digest = _digest(db, NOW, stories=[{"key": "pos-old", "positions": []}])
    _link(db, story, post, digest)

    rows, _ = story_positions(db, channel.id)

    assert rows[0].text is None and rows[0].posts == []


def test_position_posts_of_other_channels_are_dropped(db):
    channel, other = _channel(db), _channel(db)
    story = _story(db, "pos-foreign-post")
    own, foreign = _post(db, channel), _post(db, other)
    digest = _digest(db, NOW)
    digest.content = {"stories": [_entry(story, channel, [own, foreign], "Т")]}
    db.flush()
    _link(db, story, own, digest)

    rows, _ = story_positions(db, channel.id)

    assert [p["post_id"] for p in rows[0].posts] == [own.id]


def test_topic_filter_and_unknown_topic_ignored(db):
    channel = _channel(db)
    war, money = _story(db, "pos-war"), _story(db, "pos-money")
    digest = _digest(db, NOW)
    _link(db, war, _post(db, channel, topics=("war_security",)), digest)
    _link(db, money, _post(db, channel, topics=("money_markets",)), digest)

    rows, total = story_positions(db, channel.id, topic="war_security")
    assert total == 1 and [r.story_id for r in rows] == [war.id]

    rows, total = story_positions(db, channel.id, topic="no_such_topic")
    assert total == 2


def test_other_channel_stories_are_not_seen(db):
    channel, other = _channel(db), _channel(db)
    mine, theirs = _story(db, "pos-mine"), _story(db, "pos-theirs")
    digest = _digest(db, NOW)
    _link(db, mine, _post(db, channel), digest)
    _link(db, theirs, _post(db, other), digest)

    rows, total = story_positions(db, channel.id)

    assert total == 1 and [r.story_id for r in rows] == [mine.id]
    assert story_positions(db, _channel(db).id) == ([], 0)


def test_second_page(db, monkeypatch):
    monkeypatch.setattr(positions_module, "POSITIONS_PAGE_SIZE", 2)
    channel = _channel(db)
    stories = [_story(db, f"pos-page-{i}") for i in range(3)]
    for i, story in enumerate(stories):
        _link(db, story, _post(db, channel), _digest(db, NOW - timedelta(hours=i)))

    rows, total = story_positions(db, channel.id, page=2)

    assert total == 3
    assert [r.story_id for r in rows] == [stories[2].id]


def _thesis(db, story, text="Тезис") -> Thesis:
    row = Thesis(story_id=story.id, text=text)
    db.add(row)
    db.flush()
    return row


def _claim(db, thesis, post, stance, digest, local_id="c1") -> ThesisClaim:
    row = ThesisClaim(
        thesis_id=thesis.id,
        post_id=post.id,
        claim_local_id=local_id,
        channel_id=post.channel_id,
        stance=stance,
        digest_id=digest.id,
    )
    db.add(row)
    db.flush()
    return row


def test_support_to_oppose_is_a_change_with_previous_date(db):
    channel = _channel(db)
    story = _story(db, "pos-change")
    thesis = _thesis(db, story, "Цены вырастут")
    first = _digest(db, NOW - timedelta(days=2))
    second = _digest(db, NOW - timedelta(days=1))
    third = _digest(db, NOW)
    p1, p2, p3 = _post(db, channel), _post(db, channel), _post(db, channel)
    _claim(db, thesis, p1, "support", first)
    _claim(db, thesis, p2, "support", second)
    _claim(db, thesis, p3, "oppose", third)
    _link(db, story, p3, third)

    rows, _ = story_positions(db, channel.id)

    assert rows[0].changes == [
        StanceChange(
            thesis_id=thesis.id,
            thesis_text="Цены вырастут",
            stance="oppose",
            at=NOW,
            prev_stance="support",
            prev_at=NOW - timedelta(days=1),
        )
    ]


def test_same_digest_later_id_wins(db):
    channel = _channel(db)
    story = _story(db, "pos-same-digest")
    thesis = _thesis(db, story)
    old, new = _digest(db, NOW - timedelta(days=1)), _digest(db, NOW)
    p_old, p_new = _post(db, channel), _post(db, channel)
    _claim(db, thesis, p_old, "support", old)
    # In the latest digest the later row (oppose) wins over the earlier one (support).
    _claim(db, thesis, p_new, "support", new, local_id="a")
    _claim(db, thesis, p_new, "oppose", new, local_id="b")

    changes = stance_changes(db, channel.id, [story.id])
    assert [(c.stance, c.prev_stance, c.prev_at) for c in changes[story.id]] == [
        ("oppose", "support", NOW - timedelta(days=1))
    ]

    # A still later row of the latest digest (support) wins: same stance as before, no change.
    _claim(db, thesis, p_new, "support", new, local_id="c")
    assert stance_changes(db, channel.id, [story.id]) == {}


def test_steady_stance_has_no_change(db):
    channel = _channel(db)
    story = _story(db, "pos-steady")
    thesis = _thesis(db, story)
    for days in (2, 1, 0):
        _claim(db, thesis, _post(db, channel), "oppose", _digest(db, NOW - timedelta(days=days)))
    post = _post(db, channel)
    _link(db, story, post, _digest(db, NOW))

    rows, _ = story_positions(db, channel.id)

    assert rows[0].changes == []
    assert stance_changes(db, channel.id, []) == {}


def test_other_channel_and_other_story_do_not_count(db):
    channel, other = _channel(db), _channel(db)
    story, foreign_story = _story(db, "pos-own"), _story(db, "pos-foreign")
    thesis, foreign_thesis = _thesis(db, story), _thesis(db, foreign_story)
    old, new = _digest(db, NOW - timedelta(days=1)), _digest(db, NOW)
    # Another channel opposed earlier: no change for this channel.
    _claim(db, thesis, _post(db, other), "oppose", old)
    _claim(db, thesis, _post(db, channel), "support", new)
    # A change in a story not asked for is not returned.
    _claim(db, foreign_thesis, _post(db, channel), "oppose", old)
    _claim(db, foreign_thesis, _post(db, channel), "support", new)

    assert stance_changes(db, channel.id, [story.id]) == {}
    assert set(stance_changes(db, channel.id, [story.id, foreign_story.id])) == {foreign_story.id}
    assert stance_changes(db, other.id, [story.id]) == {}
